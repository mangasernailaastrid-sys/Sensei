"""Read live code registry and announce active codes without changing game data."""
import asyncio
import hashlib
import logging
import os
import re
import sqlite3
import time
from contextlib import closing

import aiohttp
import discord

from game_logs import UNIVERSE_ID

CHANNEL_ID = 1571477912757075968
CODE_ROLE_ID = 1575831225325588510
STORE = 'BeAFighter_GlobalRedeemCodes_v1'
log = logging.getLogger('fighter.code_posts')


def active_codes(registry, now):
    if not isinstance(registry, dict):
        raise ValueError('Invalid code registry')
    result = []
    for code, entry in registry.items():
        if not isinstance(code, str) or not re.fullmatch(r'[A-Z0-9_-]{1,64}', code):
            continue
        if code == 'GIVEMEREWARDS' or not isinstance(entry, dict) or entry.get('enabled') is not True:
            continue
        expires = entry.get('expiresAt')
        if expires is not None and (type(expires) not in (int, float) or not 0 < expires < 253402300800 or expires <= now):
            continue
        rr, coins = entry.get('rerolls', 0), entry.get('starcoins', 0)
        if any(type(n) is not int or not 0 <= n <= 10000 for n in (rr, coins)) or rr + coins == 0:
            continue
        if not isinstance(entry.get('receiptId'), str) or not entry['receiptId']:
            continue
        result.append((code, entry))
    return sorted(result)


def code_embed(code, entry):
    embed = discord.Embed(
        title='🎁 BE A FIGHTER — REDEEM CODES',
        description='**Rewards detected, fighter.**\nCopy a code below and redeem it in-game. Keep the capitalization exactly as shown.',
        color=0x39D9FF)
    embed.set_author(name='ALERT ⚠️ ALERT ⚠️')
    rewards = []
    if entry.get('rerolls'):
        rewards.append(f"{entry['rerolls']:,} rerolls")
    if entry.get('starcoins'):
        rewards.append(f"{entry['starcoins']:,} Starcoins")
    embed.add_field(name=' · '.join(rewards), value=f'```\n{code}\n```', inline=False)
    if entry.get('expiresAt'):
        embed.add_field(name='Expires', value=f"<t:{int(entry['expiresAt'])}:F>", inline=False)
    embed.set_footer(text='SENSEI • BE A FIGHTER')
    return embed


def sync_status(embed, registry, now):
    changed = False
    for index, field in enumerate(embed.fields):
        match = re.search(r'```\s*([A-Za-z0-9_-]{1,64})\s*```', field.value)
        if not match:
            continue
        entry = registry.get(match[1].upper())
        if not isinstance(entry, dict):
            continue
        status = None
        if entry.get('enabled') is False:
            status = 'DISABLED'
        elif type(entry.get('expiresAt')) in (int, float) and entry['expiresAt'] <= now:
            status = 'EXPIRED'
        name = re.sub(r'^⛔ (?:DISABLED|EXPIRED) — ', '', field.name)
        if status:
            name = f'⛔ {status} — {name}'
        if name != field.name:
            embed.set_field_at(index, name=name, value=field.value, inline=field.inline)
            changed = True
    return changed


class CodePublisher:
    def __init__(self, bot, root):
        self.bot = bot
        self.db_path = root / 'settings.db'
        self.key = os.getenv('ROBLOX_AUDIT_READ_KEY', '').strip()
        self.enabled = os.getenv('ROBLOX_GAME_LOGS_ENABLED', '').lower() == 'true'
        self.task = None
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS code_posts (code TEXT PRIMARY KEY, message INTEGER NOT NULL)')
            db.commit()

    def start(self):
        if self.enabled and self.key:
            self.task = asyncio.create_task(self.run(), name='sensei-code-posts')

    async def close(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

    async def fetch(self, session):
        url = f'https://apis.roblox.com/datastores/v1/universes/{UNIVERSE_ID}/standard-datastores/datastore/entries/entry'
        async with session.get(url, params={'datastoreName': STORE, 'scope': 'global', 'entryKey': 'Registry'},
                               headers={'x-api-key': self.key}, allow_redirects=False) as response:
            if response.status == 404:
                return {}
            if response.status != 200:
                raise RuntimeError(f'Code registry read returned HTTP {response.status}')
            return await response.json()

    async def publish(self, channel, registry):
        with closing(sqlite3.connect(self.db_path)) as db:
            known = {row[0] for row in db.execute('SELECT code FROM code_posts')}
        pending = [(code, entry) for code, entry in active_codes(registry, time.time()) if code not in known]
        # Reconcile Discord history even after a missing local database or lost response.
        existing = {}
        async for message in channel.history(limit=None):
            if message.author.id != self.bot.user.id:
                continue
            changed = False
            for embed in message.embeds:
                if embed.title != '🎁 BE A FIGHTER — REDEEM CODES':
                    continue
                changed = sync_status(embed, registry, time.time()) or changed
                for field in embed.fields:
                    for value in re.findall(r'```\s*([A-Za-z0-9_-]{1,64})\s*```', field.value):
                        existing[value.upper()] = message.id
            if changed:
                await message.edit(embeds=message.embeds, allowed_mentions=discord.AllowedMentions.none())
        count = 0
        for code, entry in pending:
            if entry.get('expiresAt') and entry['expiresAt'] <= time.time():
                continue
            message_id = existing.get(code)
            if message_id is None:
                nonce = int.from_bytes(hashlib.sha256(f'code:{CHANNEL_ID}:{code}'.encode()).digest()[:8], 'big')
                message = await channel.send(
                    content=f'<@&{CODE_ROLE_ID}>', embed=code_embed(code, entry),
                    allowed_mentions=discord.AllowedMentions(
                        everyone=False, users=False, roles=[discord.Object(id=CODE_ROLE_ID)], replied_user=False),
                    nonce=nonce)
                message_id = message.id
                count += 1
            with closing(sqlite3.connect(self.db_path)) as db:
                db.execute('INSERT OR REPLACE INTO code_posts VALUES (?,?)', (code, message_id))
                db.commit()
        return count

    async def run(self):
        await self.bot.wait_until_ready()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            while not self.bot.is_closed():
                try:
                    registry = await self.fetch(session)
                    channel = self.bot.get_channel(CHANNEL_ID) or await self.bot.fetch_channel(CHANNEL_ID)
                    if not isinstance(channel, discord.TextChannel) or channel.guild.id != self.bot.server_id:
                        raise RuntimeError('Invalid code announcement channel')
                    await self.publish(channel, registry)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception('Code announcement retry pending; game codes are unaffected')
                await asyncio.sleep(30)
