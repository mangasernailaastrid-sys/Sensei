import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from code_posts import CODE_ROLE_ID, CodePublisher, active_codes, code_embed, sync_status

ENTRY = {'enabled': True, 'receiptId': 'custom:TEST', 'rerolls': 100, 'starcoins': 50}

class CodeTests(unittest.IsolatedAsyncioTestCase):
    def test_disabled_expired_and_reactivated_status(self):
        embed = code_embed('TEST', ENTRY)
        self.assertTrue(sync_status(embed, {'TEST': dict(ENTRY, enabled=False)}, 100))
        self.assertIn('DISABLED', embed.fields[0].name)
        self.assertFalse(sync_status(embed, {'TEST': dict(ENTRY, enabled=False)}, 100))
        self.assertTrue(sync_status(embed, {'TEST': dict(ENTRY, expiresAt=99)}, 100))
        self.assertIn('EXPIRED', embed.fields[0].name)
        self.assertTrue(sync_status(embed, {'TEST': ENTRY}, 100))
        self.assertEqual(embed.fields[0].name, '100 rerolls · 50 Starcoins')

    def test_active_only(self):
        registry = {'TEST': ENTRY, 'OFF': dict(ENTRY, enabled=False), 'OLD': dict(ENTRY, expiresAt=10),
                    'BAD': dict(ENTRY, rerolls=-1), 'GIVEMEREWARDS': ENTRY}
        self.assertEqual([c for c, _ in active_codes(registry, 20)], ['TEST'])

    def test_format(self):
        embed = code_embed('TEST', ENTRY)
        self.assertEqual(embed.author.name, 'ALERT ⚠️ ALERT ⚠️')
        self.assertEqual(embed.fields[0].value, '```\nTEST\n```')
        self.assertEqual(embed.fields[0].name, '100 rerolls · 50 Starcoins')

    async def test_existing_posts_and_repeated_polls_do_not_duplicate(self):
        with tempfile.TemporaryDirectory() as root:
            bot = SimpleNamespace(user=SimpleNamespace(id=7))
            publisher = CodePublisher(bot, Path(root))
            async def history(**kwargs):
                yield SimpleNamespace(author=bot.user, id=42, embeds=[code_embed('TEST', ENTRY)])
            channel = SimpleNamespace(history=history, send=AsyncMock(return_value=SimpleNamespace(id=43)))
            await publisher.publish(channel, {'TEST': ENTRY, 'NEW': ENTRY})
            await publisher.publish(channel, {'TEST': ENTRY, 'NEW': ENTRY})
            channel.send.assert_awaited_once()
            self.assertFalse(channel.send.call_args.kwargs['allowed_mentions'].everyone)
            self.assertEqual(channel.send.call_args.kwargs['content'], f'<@&{CODE_ROLE_ID}>')
            mentions = channel.send.call_args.kwargs['allowed_mentions']
            self.assertEqual([r.id for r in mentions.roles], [CODE_ROLE_ID])
            self.assertFalse(mentions.users)

    async def test_status_edits_never_ping(self):
        with tempfile.TemporaryDirectory() as root:
            bot = SimpleNamespace(user=SimpleNamespace(id=7))
            publisher = CodePublisher(bot, Path(root))
            message = SimpleNamespace(author=bot.user, id=42,
                                      embeds=[code_embed('TEST', ENTRY)], edit=AsyncMock())
            async def history(**kwargs):
                yield message
            channel = SimpleNamespace(history=history, send=AsyncMock())
            await publisher.publish(channel, {'TEST': dict(ENTRY, enabled=False)})
            await publisher.publish(channel, {'TEST': ENTRY})
            channel.send.assert_not_awaited()
            self.assertEqual(message.edit.await_count, 2)
            for call in message.edit.call_args_list:
                self.assertEqual(call.kwargs['allowed_mentions'].to_dict(), {'parse': []})

    async def test_history_failure_prevents_blind_send(self):
        with tempfile.TemporaryDirectory() as root:
            publisher = CodePublisher(SimpleNamespace(user=SimpleNamespace(id=7)), Path(root))
            async def history(**kwargs):
                raise RuntimeError('no access')
                yield
            channel = SimpleNamespace(history=history, send=AsyncMock())
            with self.assertRaises(RuntimeError):
                await publisher.publish(channel, {'TEST': ENTRY})
            channel.send.assert_not_awaited()
