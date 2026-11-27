"""Read-only Roblox audit mirror. Never grants rewards or changes game data."""
import asyncio
import hashlib
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import discord

log = logging.getLogger('fighter.game_logs')
CHANNEL_ID = 1575670701619281960
UNIVERSE_ID = 8695047515
STORE = 'BeAFighter_CityCouncil_v1'


def validated_events(payload):
    if not isinstance(payload, dict):
        raise ValueError('Audit response must be an object')
    events = []
    for key, event in payload.items():
        if not isinstance(event, dict) or event.get('id') != key:
            continue
        if not isinstance(key, str) or not 1 <= len(key) <= 128:
            continue
        if not isinstance(event.get('action'), str):
            continue
        if any(type(event.get(k)) is not int or event[k] < 0 for k in ('actor', 'target', 'at')):
            continue
        try:
            datetime.fromtimestamp(event['at'], timezone.utc)
        except (ValueError, OSError, OverflowError):
            continue
        events.append(event)
    return sorted(events, key=lambda e: (e['at'], e['id']))


def event_embed(event):
    safe = lambda value: discord.utils.escape_markdown(str(value))[:900]
    embed = discord.Embed(title='SENSEI · GAME AUDIT', color=0x829BCB,
                          timestamp=datetime.fromtimestamp(event['at'], timezone.utc))
    embed.add_field(name='Action', value=safe(event['action']), inline=False)
    for label, key in (('Staff / system', 'actor'), ('Recipient / target', 'target')):
        value = event[key]
        embed.add_field(name=label, value=f'[Roblox user {value}](https://www.roblox.com/users/{value}/profile)' if value else 'System')
    embed.add_field(name='Reason', value=safe(event.get('reason') or '—'), inline=False)
    extra = event.get('extra')
    if isinstance(extra, dict):
        for key, label in (('rerolls', 'Rerolls'), ('starcoins', 'Starcoins'), ('status', 'Delivery status'), ('transactionId', 'Transaction ID')):
            if key in extra:
                embed.add_field(name=label, value=safe(extra[key]), inline=key != 'transactionId')
    elif extra:
        embed.add_field(name='Details', value=safe(extra), inline=False)
    if event.get('duration'):
        embed.add_field(name='Duration', value=f"{event['duration'] // 60} minutes")
    embed.set_footer(text=f"Game event: {event['id']}")
    return embed


class GameLogMirror:
    def __init__(self, bot, root: Path):
        self.bot = bot
        self.db_path = root / 'settings.db'
        self.api_key = os.getenv('ROBLOX_AUDIT_READ_KEY', '').strip()
        self.enabled = os.getenv('ROBLOX_GAME_LOGS_ENABLED', '').lower() == 'true'
        self.task = None
        self.cursor = 0
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS game_log_delivery (event TEXT PRIMARY KEY, state TEXT NOT NULL, started REAL NOT NULL, message INTEGER)')
            db.commit()

    def start(self):
        if not self.enabled or not self.api_key:
            log.info('Game log mirror disabled; enable it after configuring a read-only Roblox key.')
            return
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run(), name='sensei-game-logs')

    async def close(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

    def state(self, event_id):
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute('SELECT state, started FROM game_log_delivery WHERE event=?', (event_id,)).fetchone()

    def mark(self, event_id, state, started, message=None):
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute('INSERT INTO game_log_delivery VALUES (?, ?, ?, ?) ON CONFLICT(event) DO UPDATE SET state=excluded.state, message=excluded.message',
                       (event_id, state, started, message))
            db.commit()

    async def deliver(self, channel, event):
        previous = self.state(event['id'])
        if previous and previous[0] == 'sent':
            return
        footer = f"Game event: {event['id']}"
        if previous:
            # A timeout may mean Discord accepted the message. Reconcile before retrying.
            after = datetime.fromtimestamp(previous[1] - 5, timezone.utc)
            async for message in channel.history(limit=None, after=after):
                if message.author.id == self.bot.user.id and any(e.footer.text == footer for e in message.embeds):
                    self.mark(event['id'], 'sent', previous[1], message.id)
                    return
        started = previous[1] if previous else datetime.now(timezone.utc).timestamp()
        self.mark(event['id'], 'sending', started)
        nonce = int.from_bytes(hashlib.sha256(event['id'].encode()).digest()[:8], 'big')
        message = await channel.send(embed=event_embed(event), allowed_mentions=discord.AllowedMentions.none(), nonce=nonce)
        self.mark(event['id'], 'sent', started, message.id)

    async def fetch(self, session, day):
        url = f'https://apis.roblox.com/datastores/v1/universes/{UNIVERSE_ID}/standard-datastores/datastore/entries/entry'
        async with session.get(url, params={'datastoreName': STORE, 'scope': 'global', 'entryKey': 'audit_' + day},
                               headers={'x-api-key': self.api_key}, allow_redirects=False) as response:
            if response.status == 404:
                return []
            if response.status != 200:
                # Do not log response bodies, credentials, or request headers.
                raise RuntimeError(f'Roblox audit read returned HTTP {response.status}')
            return validated_events(await response.json())

    async def run(self):
        await self.bot.wait_until_ready()
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while not self.bot.is_closed():
                try:
                    channel = self.bot.get_channel(CHANNEL_ID) or await self.bot.fetch_channel(CHANNEL_ID)
                    if not isinstance(channel, discord.TextChannel) or channel.guild.id != self.bot.server_id:
                        raise RuntimeError('Game log channel is not a text channel in the configured server')
                    perms = channel.permissions_for(channel.guild.me)
                    if not all((perms.view_channel, perms.send_messages, perms.embed_links, perms.read_message_history)):
                        raise RuntimeError('Game logs need View Channel, Send Messages, Embed Links and Read Message History')
                    # Poll today every time; rotate older days to recover late writes and restarts.
                    days = [0, 1 + self.cursor % 30]
                    self.cursor += 1
                    for age in days:
                        day = (datetime.now(timezone.utc) - timedelta(days=age)).strftime('%Y-%m-%d')
                        for event in await self.fetch(session, day):
                            await self.deliver(channel, event)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception('Game audit mirror will retry; game rewards are unaffected')
                await asyncio.sleep(30)
