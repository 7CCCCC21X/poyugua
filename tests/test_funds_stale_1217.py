"""12-17 (C): whether the exchange checks a market's own orders or the account's (learn_funds) is judged against the
exchange's own balance in its refusal, not the bot's (read every 30 s). On 44801e9 a burst of fills since the last read
left the bot's balance far above the exchange's, and a market's own refusal read as the account's: the funds were taken
for shared for a day (every order of the account within the balance, the later windows waiting)."""
import unittest

from helpers import T0, make_engine, tick

from preopen import markets as mk

from test_nex import refuse_window


class FundsAgainstTheExchangesBalanceTest(unittest.IsolatedAsyncioTestCase):
    def setup(self, balance="40"):
        e, clock, pub, x = make_engine(balance=balance)
        starts = [T0 + 1800, T0 + 2100, T0 + 2400]
        pub.list_range(["btc", "eth"], starts)
        return e, clock, pub, x, mk.slug_of("eth", starts[-1])

    async def test_a_markets_own_refusal_after_a_burst_of_fills_is_not_the_accounts(self):
        """The bot's balance $40 (read before the fills), the exchange's $4: it asked $4.90, this order alone (its market's
        own check). Divided by $40, the account's $53.90 of orders looked like what was counted."""
        e, clock, pub, x, last = self.setup()
        refuse_window(x, last, "not_enough_balance",
                      "not enough balance / allowance: the balance is not enough -> balance: 4, required amount: 4.9")
        await tick(e)
        self.assertFalse(e.funds_shared())                                 # was: shared for a day
        self.assertFalse(any("按整个账户核对余额" in n for n in e.notes))

    async def test_the_accounts_refusal_is_still_learnt(self):
        e, clock, pub, x, last = self.setup()
        refuse_window(x, last, "not_enough_balance",
                      "not enough balance / allowance: the balance is not enough -> balance: 40, required amount: 53.9")
        await tick(e)
        self.assertTrue(e.funds_shared())
        self.assertTrue(any("交易所说余额 $40.00" in n for n in e.notes))

    async def test_the_accounts_refusal_with_the_bots_balance_stale_is_still_learnt(self):
        """The bot's balance $120 (before a withdrawal), the exchange's $40 counting the account's $53.90."""
        e, clock, pub, x, last = self.setup(balance="120")
        refuse_window(x, last, "not_enough_balance",
                      "not enough balance / allowance: the balance is not enough -> balance: 40, required amount: 53.9")
        await tick(e)
        self.assertTrue(e.funds_shared())

    async def test_figures_in_millionths_of_a_dollar(self):
        """The same two refusals in the exchange's millionths (6 decimals): told apart by the bot's balance."""
        e, clock, pub, x, last = self.setup()
        refuse_window(x, last, "not_enough_balance", "not enough balance / allowance: balance: 4000000, required amount: 4900000")
        await tick(e)
        self.assertFalse(e.funds_shared())
        e, clock, pub, x, last = self.setup()
        refuse_window(x, last, "not_enough_balance", "not enough balance / allowance: balance: 40000000, required amount: 53900000")
        await tick(e)
        self.assertTrue(e.funds_shared())
        self.assertTrue(any("交易所说余额 $40.00" in n for n in e.notes))


if __name__ == "__main__":
    unittest.main()
