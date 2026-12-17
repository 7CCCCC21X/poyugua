"""12-17 (D): a level whose send timed out ("order timed out": judged refused, yet the order may have reached the book)
is not placed again till the exchange answered for its hash (ghost_pass). On 44801e9 it was placed again once its hold
was over, and a second order could rest beside the first till the first's cancel was answered. A refusal said before
any processing holds nothing."""
import unittest

from helpers import T0, drain, make_engine, settings, unpark

from preopen import engine as eng
from preopen import markets as mk


def quotes(e, slug):
    return [q for q in e.ledger.rows.values() if q["slug"] == slug]


class UnsureGhostTest(unittest.IsolatedAsyncioTestCase):
    async def refused(self, code: str):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"))
        m = pub.list_window("btc", T0 + 1800)
        for side in mk.SIDES:
            x.reject[f"{m['slug']}#0@0/{side}"] = ("not_sent", code)
        await e.account_once()
        await e.discover()
        await drain(e)
        self.assertEqual(quotes(e, m["slug"]), [])                         # nothing rests: forgotten...
        self.assertEqual(len(e.ghosts), 2)                                 # ...its hashes cancelled all the same
        self.assertFalse(any(g.get("answered") for g in e.ghosts.values()))
        return e, clock, x, m["slug"]

    async def again(self, e, clock, slug, seconds: float):
        clock.advance(seconds)
        await e.account_once()
        unpark(e)
        e.enqueue(slug)
        await drain(e)

    async def test_a_timed_out_level_waits_for_its_hashes_answer(self):
        e, clock, x, slug = await self.refused("timed_out")
        await self.again(e, clock, slug, eng.HOLD_RETRY_S + 1)            # its hold over, the hashes not answered yet
        self.assertEqual(quotes(e, slug), [])                              # was: placed again beside them
        self.assertTrue(e.unsure_ghost(slug, 0))
        await e.ghost_pass(clock(), wait=True)                             # the paper book has no such orders
        self.assertFalse(e.unsure_ghost(slug, 0))
        await self.again(e, clock, slug, 0)
        (q,) = quotes(e, slug)
        self.assertEqual((q["phase"], {o["state"] for o in q["orders"].values()}), ("active", {"open"}))

    async def test_a_refusal_said_before_processing_holds_nothing(self):
        e, clock, x, slug = await self.refused("transport")                # not sent: the connection never made
        self.assertFalse(e.unsure_ghost(slug, 0))
        await self.again(e, clock, slug, eng.HOLD_RETRY_S + 1)
        (q,) = quotes(e, slug)
        self.assertEqual(q["phase"], "active")

    async def test_another_level_and_another_window_are_not_held(self):
        e, clock, x, slug = await self.refused("timed_out")
        self.assertFalse(e.unsure_ghost(slug, 1))
        self.assertFalse(e.unsure_ghost(mk.slug_of("btc", T0 + 2100), 0))


if __name__ == "__main__":
    unittest.main()
