"""/deposits: the account's deposits and withdrawals as Polymarket's activity lists them (the data API's DEPOSIT and
WITHDRAWAL rows of the wallet), the totals and the latest ones, without the profile fields the rows carry."""
import datetime as dt
import types
import unittest
from decimal import Decimal as D

from helpers import T0, Clock, make_engine, settings
from test_exchange import live

import main
from preopen import journal
from preopen import markets as mk
from preopen.telegram import COMMANDS, HELP


def activity(kind: str, at: float, amount: str, tx: str) -> types.SimpleNamespace:
    """A row as the SDK gives it (DepositActivity, WithdrawalActivity, ...): the wallet's profile along."""
    return types.SimpleNamespace(type=types.SimpleNamespace(value=kind), timestamp=dt.datetime.fromtimestamp(at, dt.timezone.utc),
                                 amount=D(amount), transaction_hash=tx, wallet="0xMINE", name="Someone",
                                 pseudonym="Peppery-Capital", bio="what is your plan", profile_image="https://x/me.png")


class Activity:
    """client.list_activity: its pages, and what it was asked."""

    def __init__(self, items):
        self.items, self.asked = items, []

    def __call__(self, **kw):
        self.asked.append(kw)
        items = self.items

        async def pages():
            yield types.SimpleNamespace(items=items)
        return pages()


class ExchangeTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_wallets_transfers_without_its_profile(self):
        x, c = live()
        c.list_activity = Activity([activity("WITHDRAWAL", T0 + 600, "200", "0x" + "b" * 64),   # the newest first
                                    activity("REDEEM", T0 + 60, "10", "0x" + "c" * 64),        # a claim: no deposit
                                    activity("DEPOSIT", T0, "500.5", "0x" + "a" * 64)])
        rows = await x.account_transfers()
        self.assertEqual(c.list_activity.asked, [{"user": x.wallet, "activity_types": ["DEPOSIT", "WITHDRAWAL"],
                                                  "page_size": 500, "full_history": True}])   # the whole history
        self.assertEqual(rows, [{"type": "DEPOSIT", "at": float(T0), "amount": "500.5", "tx": "0x" + "a" * 64},
                                {"type": "WITHDRAWAL", "at": float(T0 + 600), "amount": "200", "tx": "0x" + "b" * 64}])
        for private in ("Someone", "Peppery", "your plan", "me.png", "0xMINE"):
            self.assertNotIn(private, repr(rows))
        bounded = await x.account_transfers(T0 + 100, T0 + 600.5)
        self.assertEqual({k: c.list_activity.asked[-1][k] for k in ("start", "end")}, {"start": T0 + 100, "end": T0 + 601})
        self.assertEqual([r["type"] for r in bounded], ["WITHDRAWAL"])                     # bounded here too


class TelegramTest(unittest.IsolatedAsyncioTestCase):
    def engine(self, rows=None, error=None):
        e, *_ = make_engine(clock=Clock(T0 + 3 * 86400))
        asked = []

        async def account_transfers(after, before):
            asked.append((after, before))
            if error:
                raise error
            return list(rows or [])
        e.x.live, e.x.account_transfers = True, account_transfers
        return e, asked

    async def test_the_totals_and_the_latest(self):
        rows = [{"type": "DEPOSIT", "at": T0 + i * 3600, "amount": "100", "tx": "0x" + f"{i:02x}" * 32} for i in range(23)]
        rows.append({"type": "WITHDRAWAL", "at": T0 + 30 * 3600, "amount": "250.5", "tx": "0x" + "ee" * 32})
        e, asked = self.engine(rows)
        handle = main.commander(settings(), e, None, None)
        lines = (await handle("/deposits", [])).text.splitlines()
        self.assertEqual(asked, [(None, None)])                                             # all of it
        self.assertEqual(lines[0], "💰 全部的充值和提现：充值 23 笔 $2,300.00，提现 1 笔 $250.50，净转入 +$2,049.50")
        self.assertEqual(lines[1], "最近 20 笔（北京时间）：")
        self.assertEqual(lines[2:6], [f"  {mk.hm(T0 + 30 * 3600)}  提现 -$250.50", "    0x" + "ee" * 32,   # the latest first,
                                      f"  {mk.hm(T0 + 22 * 3600)}  充值 +$100.00", "    0x" + "16" * 32])  # its hash in full
        self.assertEqual(sum(1 for line in lines if line.startswith("  ") and not line.startswith("    ")), 20)
        self.assertIn("只列了最近 20 笔，上面的合计按这段时间全部 24 笔算", lines[-2])
        self.assertIn("领取赢的钱（Claim）不算充值", lines[-1])
        await handle("/deposits", ["7"])
        lo, hi = journal.span_args(["7"], e.now(), [])[0]
        self.assertEqual(asked[-1], (lo, None if hi == float("inf") else hi))                # the last 7 days, to now
        await handle("/exp_transfers", [])                                                  # the button under 📤 导出
        self.assertEqual(asked[-1], (None, None))

    async def test_none_errors_and_paper(self):
        e, asked = self.engine([])
        handle = main.commander(settings(), e, None, None)
        self.assertIn("💰 昨天没有充值或提现记录", (await handle("/deposits", ["昨天"])).text)
        self.assertIn("看不懂：随便", (await handle("/deposits", ["随便"])).text)
        broken, _ = self.engine(error=RuntimeError("503 Service Unavailable"))
        reply = await main.commander(settings(), broken, None, None)("/deposits", [])
        self.assertIn("读充值记录失败：503 Service Unavailable", reply.text)
        paper, *_ = make_engine()
        reply = await main.commander(settings(), paper, None, None)("/deposits", [])
        self.assertIn("模拟盘没有真实账户", reply.text)

    def test_found_in_the_export_menu_and_the_commands(self):
        e, *_ = make_engine()
        buttons = [b for row in main.export(e, []).markup["inline_keyboard"] for b in row]
        self.assertIn({"text": "💰 充值提现记录", "callback_data": "exp_transfers"}, buttons)
        self.assertIn("deposits", [name for name, _ in COMMANDS])
        self.assertIn("/deposits", HELP)


if __name__ == "__main__":
    unittest.main()
