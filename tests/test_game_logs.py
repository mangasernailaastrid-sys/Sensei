import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from game_logs import GameLogMirror, event_embed, validated_events, event_channel_id, LOG_CHANNELS


EVENT = {'id': 'test-transaction', 'actor': 123, 'target': 456, 'at': 1795737600,
         'action': 'Giveaway', 'reason': '@everyone test',
         'extra': {'rerolls': 2, 'starcoins': 100, 'status': 'Delivered', 'transactionId': 'tx-1'}}


class LogFormatTests(unittest.TestCase):
    def test_routes_actions_and_failures(self):
        for action, category in [('Giveaway reserved', 'giveaway'), ('Monthly allowance reset', 'allowance'), ('Warn', 'moderation'), ('Role', 'roles'), ('Unknown', 'system')]:
            self.assertEqual(event_channel_id(dict(EVENT, action=action)), LOG_CHANNELS[category])
        self.assertEqual(event_channel_id(dict(EVENT, extra={'status': 'Failed'})), LOG_CHANNELS['system'])

    def test_invalid_events_are_rejected(self):
        self.assertEqual(validated_events({'wrong': EVENT}), [])
        self.assertEqual(validated_events({'x': {'id': 'x', 'actor': True, 'target': 2, 'at': 1, 'action': 'Role'}}), [])
        self.assertEqual(validated_events({EVENT['id']: EVENT}), [EVENT])

    def test_embed_contains_auditable_amounts_and_ids(self):
        embed = event_embed(EVENT)
        fields = {f.name: f.value for f in embed.fields}
        self.assertEqual(fields['Rerolls'], '2')
        self.assertEqual(fields['Starcoins'], '100')
        self.assertEqual(fields['Transaction ID'], 'tx-1')
        self.assertEqual(embed.footer.text, 'Game event: test-transaction')

    def test_giveaway_contains_people_and_zero_remaining_budget(self):
        event = dict(EVENT, extra=dict(EVENT['extra'], actorName='StaffUser',
                     targetName='WinnerUser', remainingGiveRR=0,
                     remainingGiveCoins=24900, budgetMonth='2026-11'))
        fields = {f.name: f.value for f in event_embed(event).fields}
        self.assertIn('@StaffUser', fields['Staff / system'])
        self.assertIn('/123/profile', fields['Staff / system'])
        self.assertIn('@WinnerUser', fields['Recipient / target'])
        self.assertIn('/456/profile', fields['Recipient / target'])
        self.assertEqual(fields['Remaining giveaway rerolls'], '0')
        self.assertEqual(fields['Remaining giveaway Starcoins'], '24900')
        self.assertEqual(fields['Budget month (Singapore)'], '2026-11')


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.bot = SimpleNamespace(user=SimpleNamespace(id=99))
        with patch.dict('os.environ', {}, clear=True):
            self.mirror = GameLogMirror(self.bot, Path(self.temp.name))
        self.channel = SimpleNamespace(id=12345, send=AsyncMock(return_value=SimpleNamespace(id=987)))

        async def empty_history(**kwargs):
            if False: yield
        self.channel.history = empty_history

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def test_sent_event_is_not_posted_twice(self):
        await self.mirror.deliver(self.channel, EVENT)
        await self.mirror.deliver(self.channel, EVENT)
        self.channel.send.assert_awaited_once()
        mentions = self.channel.send.call_args.kwargs['allowed_mentions']
        self.assertFalse(mentions.everyone)
        self.assertFalse(mentions.roles)
        self.assertFalse(mentions.users)

    async def test_lost_send_response_is_reconciled_from_history(self):
        self.mirror.mark('12345:' + EVENT['id'], 'sending', EVENT['at'])
        async def history(**kwargs):
            yield SimpleNamespace(author=self.bot.user, id=321, embeds=[event_embed(EVENT)])
        self.channel.history = history
        await self.mirror.deliver(self.channel, EVENT)
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.mirror.state('12345:' + EVENT['id'])[0], 'sent')

    async def test_history_failure_does_not_blindly_resend(self):
        self.mirror.mark('12345:' + EVENT['id'], 'sending', EVENT['at'])
        async def history(**kwargs):
            raise RuntimeError('No permission')
            yield
        self.channel.history = history
        with self.assertRaises(RuntimeError):
            await self.mirror.deliver(self.channel, EVENT)
        self.channel.send.assert_not_awaited()

    async def test_send_failure_keeps_retry_state(self):
        self.channel.send.side_effect = RuntimeError('Connection lost')
        with self.assertRaises(RuntimeError):
            await self.mirror.deliver(self.channel, EVENT)
        self.assertEqual(self.mirror.state('12345:' + EVENT['id'])[0], 'sending')

    async def test_missing_configuration_does_not_start_network_task(self):
        self.mirror.start()
        self.assertIsNone(self.mirror.task)


if __name__ == '__main__':
    unittest.main()
