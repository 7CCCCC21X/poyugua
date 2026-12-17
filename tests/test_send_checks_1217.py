"""12-17 (A): an order waiting to be sent is not sent once its cancel time has come, or once a risk limit reached
withdraws its record, before the cancel pass got to it (the pass runs a second apart at most, a slow one later still:
such an order went out and rested until the pass). A record's two sides go, or stay, together."""
import asyncio
import unittest
from unittest import mock

from helpers import FakePublic, make_engine, settings

from preopen.exchange import Bucket

import test_audit_96203d7_switch as queued   # QueuedOrdersBase: a window's two orders signed, waiting for the bucket

FakeClob, adapter = queued.FakeClob, queued.adapter
RISK = "未结算持仓的最坏亏损 $6.00，到了上限 PREOPEN_MAX_EXPOSURE_USD=5.0：不再新挂，结算后自动恢复"


@unittest.skipIf(FakeClob is None, queued.NO_SDK)
class SendTimeChecksTest(queued.QueuedOrdersBase):
    async def placing(self, **env) -> tuple[asyncio.Task, dict]:
        """QueuedOrdersBase.placing, with settings of the test's own."""
        from helpers import T0, Clock
        self.clock = Clock()
        self.fake, self.pub = FakeClob(self.clock), FakePublic(self.clock)
        self.fake.know(self.pub.list_window("btc", T0 + 1800))
        s = settings(**env)
        self.x = adapter(self.fake, s)
        self.e, *_ = make_engine(s, clock=self.clock, exchange=self.x, public=self.pub)
        await self.e.account_once()
        await self.e.discover()
        self.x.orders = Bucket(10, 10)
        self.x.orders.tokens = 0.0                                        # the batch waits for its tokens
        *_, self.slug = self.e.queue.get_nowait()
        self.e.queued.discard(self.slug)
        task = asyncio.create_task(self.e.process(self.slug))
        await asyncio.sleep(0.05)                                         # signed, in the outbox, the sender waiting
        self.assertEqual(self.fake.posted, 0)
        (q,) = self.e.ledger.rows.values()
        self.assertEqual(q["phase"], "active")
        return task, q

    async def test_its_cancel_time_come_while_it_waits_it_is_not_sent(self):
        """Cancel 600 s before the start, expiry 30 s (the 3-minute rule of the expiry does not stop it first): the cancel
        time comes while the orders wait for the bucket, the cancel pass not run yet. On 44801e9 both were POSTed and
        rested until the pass cancelled them."""
        task, q = await self.placing(PREOPEN_CANCEL_SECONDS="600", PREOPEN_EXPIRY_SECONDS="30", PREOPEN_ENTRY_SECONDS="900")
        cancel_at = q["start"] - 600
        self.clock.advance(cancel_at - self.clock() + 0.01)
        await task
        self.assertEqual(self.fake.posted, 0)                             # was: 2
        self.assertEqual(self.e.ledger.rows, {})                          # dropped as one never placed
        self.assertEqual(self.e.refused_at, {})                           # no refusal taken from it
        await self.placed_again()                                         # past its cancel time: not placed again
        self.assertEqual(self.fake.posted, 0)
        self.assertEqual(self.e.ledger.rows, {})

    async def test_before_its_cancel_time_it_is_sent(self):
        task, q = await self.placing(PREOPEN_CANCEL_SECONDS="600", PREOPEN_EXPIRY_SECONDS="30", PREOPEN_ENTRY_SECONDS="900")
        self.clock.advance(q["start"] - 600 - self.clock() - 1)          # a second before it
        await task
        self.assertEqual(self.fake.posted, 2)
        self.assertEqual({o["state"] for o in q["orders"].values()}, {"open"})

    async def test_a_risk_limit_reached_while_it_waits_it_is_not_sent(self):
        """A risk limit reached (a fill elsewhere) while the orders wait: the record is one the risk pass would withdraw
        (nothing of its window filled: every record). On 44801e9 both went out, withdrawn at the next pass."""
        task, q = await self.placing(PREOPEN_MAX_EXPOSURE_USD="5")
        with mock.patch.object(self.e, "risk_hold", return_value=RISK):
            await task
        self.assertEqual(self.fake.posted, 0)                             # was: 2
        self.assertEqual(self.e.ledger.rows, {})
        self.assertEqual(self.e.refused_at, {})

    async def test_its_two_sides_go_or_stay_together(self):
        """Asked once for the record: an answer turning between its two sides (its cancel time coming in between) cannot
        send one side alone. On 44801e9 each side was asked: one sent, one kept back."""
        task, q = await self.placing()
        answers = iter([True, False])
        asked = []
        self.x.wanted = lambda ref: asked.append(ref) or next(answers)
        await task
        self.assertEqual(len(asked), 1)
        self.assertEqual(self.fake.posted, 2)                             # was: 1


if __name__ == "__main__":
    unittest.main()
