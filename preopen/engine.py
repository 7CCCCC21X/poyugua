"""The controller: find each window the moment it is listed, quote it post-only on both sides, withdraw before the start.

Loops (all in one asyncio process):
    discovery   every coin's next listing by the direct path (fast around the expected moment), a full pass a minute
    workers     place the queued windows: the freshest listings first (armed until the CLOB opens), then the soonest
    scan        a full pass over the range's unlisted windows a minute (its own loop: a slow pass never delays the next)
    cancel      every second: the windows at their cancel time (and any closing record) withdrawn by id, an order of
                unknown state by its hash; failed cancels sprint every 2 s to the expiry
    reconcile   orders off the book get their final record read; unknown placements are looked for by their hash
    account     the open orders and the balance: fills, orders gone from the book, the budget
    settle      the fills of a closed window valued by the official result; the winning side redeemed

A window's level is a record (a "quote", ledger.py) with an order per side. The orders are BUY, post-only, GTD:
they expire on their own `expiry_s` before the start (the backstop of the cancel), so a stopped process leaves nothing
on the book past the start; the next process takes the resting orders over.

Every order is written down twice before it is sent: the record (state "placing"), then, once signed, its hash (the
CLOB's order id). An order whose answer was lost, or whose process stopped mid-send, is therefore never guessed at: it is
looked for by its hash, cancelled by it, and given up only on the CLOB's word (no such order) or, past its signed
expiry, with its fills read from the account's trades. Only the orders the bot itself signed are ever cancelled, unless
PREOPEN_KEY_EXCLUSIVE=on says the API key is the bot's alone (then a window's market is also swept at its cancel time).
"""
from __future__ import annotations

import asyncio
import bisect
import collections
import contextlib
import copy
import heapq
import json
import logging
import re
import sqlite3
import statistics
import time
from dataclasses import dataclass
from decimal import Decimal as D
from typing import Any, Callable, Iterator

from . import config
from . import markets as mk
from . import refusals
from .config import GTD_THRESHOLD_S, Settings
from .exchange import (MATCHED_STATES, MAX_ALLOWANCE, PAUSE_CODES, STANDARD_EXCHANGE, V2_EXCHANGE, WINDOW_CODES, Cancelled,
                       Exchange, OrderSpec, Placed, Row, Throttled, partial_allowances, refusal_code, retryable, unrecognised)
from .gamma import PublicThrottled, depth_at
from .redact import clip, redact
from .ledger import (ENDED, MAY_REST, NEVER_PLACED, Ledger, balance_basis_note, balance_change, quote_key,
                     unclaimed)

LOG = logging.getLogger(__name__)

FULL_SCAN_S = 60          # a full pass over the range's unlisted windows this often (between them: each coin's next one)
SHUT_AFTER_S = 900        # a window of a market with trading hours still not listed this long after its listing was
                          # due: its market is shut then (Polymarket lists no window for the hours it is closed)...
SHUT_SCAN_S = 600         # ...and such windows are looked for this often only (12-16: a US stock's 15-minute market has
                          # 25 windows a weekday of the 96 on a day's grid; asked every minute, 71 a market for nothing)
DAY_S = 86400
SKIP_RETRY_S = 60         # a listed window that is no candidate is read again this often
FAST_BEFORE_S = 15        # poll fast from this long before a listing's expected moment...
FAST_AFTER_S = 180        # ...to this long after (a listing can come minutes late: 11-13 02:52)
FRESH_LISTING_S = 120     # a listing this young with fields still missing is asked again at the next fast poll
GAMMA_BUDGET_10S = 240    # the direct-path reads of 10 s the polls keep within: Gamma takes 300 on /markets from an IP
                          # (more are throttled: queued, every read of the bot's later); the rest for the other reads
LEADS_KEPT = 5            # a coin's listings are expected by the median lead of its latest this many: a V2 market is
                          # created 23 h 59 min before its start, a CTF one 23 h 53 min. One median over every coin, as
                          # it was, had the other kind's listings found by the slow poll: 7 s after their creation, when
                          # a V2 market opens after 9.4 (11-25, on a paper run beside a probe)
HOLD_RETRY_S = 5          # a window held back (pause, cooldown, stale snapshot) is tried again this long on
BUDGET_RETRY_S = 30       # ...held back by the budget
NOT_REQUOTED = {"设置不同（周末不挂）": "周末不挂", "设置不同（不再挂这个市场）": "不再挂这个市场",   # a settings change's
                "设置不同（档位减少）": "档位减少", "设置不同（超出提前范围）": "离开场太远，进了范围再挂",   # withdrawals
                "设置不同（深档超出范围）": "深档离开场太远，进了范围再挂"}
                                                                                             # not quoted again now
ARM_RETRY_S = 0.2         # a fresh listing the CLOB does not accept yet is asked again this often from the moment it is
ARM_FAST_UNTIL_S = 120    # found, to this age. Measured 11-25 over seven listings: V2 markets are opened in batches ten
                          # seconds apart, a market by the first batch 9.4 s or more after its creation: 9.4-10.2 s for
                          # most, the coins of a round together; 19.5 s for one created a moment late (07:01: DOGE and
                          # HYPE, ten seconds after SOL, XRP and BNB). Polymarket's new_market push comes 2.7 s after
                          # the opening and the first resting order of anyone 6-7 s after it. A CTF market opens after
                          # 70-94 s (11-13, 11-25), the push 0.35 s later. (Once a second until +55 s, as it was for
                          # the CTF markets, found a V2 opening half a second late; on a paper run beside a probe the
                          # five coins' opening is now seen 0.15-0.5 s after it, the round trip included.)
ARM_SLOW_S = 1.0          # ...past that age once a second,
ARM_FRESH_S = 300         # ...and from this age every HOLD_RETRY_S
ARM_IDLE_S = 900          # still not accepting this long after its creation (V2 markets may be created a day before their
ARM_IDLE_RETRY_S = 30     # trading starts, docs 11-22): asked every 30 s, and ARM_IDLE_RATE a second over all such
ARM_IDLE_RATE = 2.0       # listings, so hundreds of them never flood the CLOB (a 429 there would stall every opening)
ERROR_RETRY_S = 30        # a placement that raised
FREE_REQUOTE_S = 3        # a withdrawn level is quoted again this long after its close (not its own failure)...
COUNTED_REQUOTE_S = 60    # ...or after its own failure
SPRINT_S = 2              # past the cancel time an open order is asked to be cancelled this often
CANCEL_TICK_S = 1.0       # the cancel pass runs at least this often, and this long after the next cancel time (or a
CANCEL_HAIR_S = 0.005     # failed cancel's retry) when that comes sooner: on the dot, not up to a second late (12-05)
CANCEL_LATE_WARN_S = 5.0  # a cancel confirmed this long after its time (or an order still open so long after it) is said
RETRY_S, RETRY_MAX_S = 15, 120   # before it: a failed cancel or read retried after this, doubling to the cap
FINAL_DELAY_S = 5         # an order off the book has its final record read this long after it left
GIVE_UP_S = 120           # an unknown placement the CLOB says it has no order for (its id being the hash) this long
                          # after the send never rested
LOOKUP_EVERY_S = 5        # an unknown placement is looked for by its hash this often
UNKNOWN_GRACE_S = 30      # a resting record with an order still unknown this long after it became so is withdrawn
EXPIRED_MARGIN_S = 5      # past its stated expiration (and this) an order rests nowhere: its fills are final
OWN_END_SLACK_S = 2       # an order seen gone this little before its own end (own_end) ended on its own: the clocks' slack
TRADES_TTL_S = 10         # the account's trades of a market, read once for every order that needs them this often
UNVERIFIED_AFTER_S = 1800 # past the expiration, the trades unreadable this long: recorded unverified (and said so)
SEEN_KEPT = 12   # fills of an order kept with the time a snapshot first saw each (the rest added to the last)
FILLS_TOLERANCE = D("0.0001")   # the trades and an order's own record differing by more: one of them is corrected
WRITE_RETRY_S = 30.0       # a failing ledger is tried again this often (retry_writes)
BALANCE_LOG_KEPT = 1100    # the daily balance records kept (three years)
CLAIMS_EVERY_S = 600       # the account's claimable winnings (its resolved positions still held, the data API) read this
CLAIMS_READ_S = 5.0        # often, each read given this long; the day's record reads them with the cash, at one moment,
CLAIMS_FRESH_S = 60        # and takes a read this recent (else the records' own count, and it says so)
CLAIM_SEEN_S = 300         # a win left to be claimed elsewhere, settled this long ago and not claimable on the account: claimed
CLAIMS_APART_S = CLAIMS_EVERY_S // 2   # ...once a read this long after the first one that left it out leaves it out again
CLAIM_LATE_S = 900         # ...still claimable this long after it settled: said once (the auto-claim takes ~40 s)
CLAIMED_ELSEWHERE = "已领取（账户里这一场已经没有可领的：Polymarket 自动领取，或网页上领了）"
# the 领取 column of a win this bot leaves to Polymarket's own claim, until it is late (Engine.claim_shown)
CLAIM_WAIT_NOTE = "Polymarket 一般在结束后约 40 秒自动领到现金；核对账户后（约 15～25 分钟）这里记为已领取"
RESULT_LATE_S = 6 * 3600   # a window still without its result this long after its end is said (and again as long after)
SEEN_MARGIN_S = 3         # an order accepted this long before a snapshot began should be in it
LEDGER_FREE_WARN = 500 * 2**20   # the check warns when the ledger's disk has less than this left (and Telegram, daily)
# blocked (main.run) from the moment the console and Telegram take commands until run() has checked the account: no
# record is closed nor any order cancelled under a key not known yet to be the ledger's account's (audit f5e3843)
STARTING = "程序正在启动，还没核对账户"
CLOCK_EVERY_S = 3600      # the clock checked against the CLOB's this often
CLOCK_BELIEVED_S = 6 * 3600   # a difference larger than this is a bad reading, not a clock
CLOCK_JUMP_S = 10         # while running, a difference that moves more than this at once is taken only when the next check,
CLOCK_CONFIRM_S = 60      # made this long after, finds it again (within CLOCK_AGREE_S): one odd answer of /time moves nothing
CLOCK_AGREE_S = 2.0       # (12-17 audit 8d4d4fb: it moved every cancel time, and the day of the daily loss, at once)
CLOCK_READINGS = 8        # the CLOB's time read up to this many times a check, CLOCK_SPACING_S apart (its answer is in
CLOCK_SPACING_S = 0.13    # whole seconds: readings at other points of the second narrow down where in it the CLOB is)...
CLOCK_NARROW_S = 0.5      # ...until the difference is known to within this
EXTERNAL_STATES = ("CANCELED", "CANCELLED")   # an order's end that somebody's cancel made (the website, the key elsewhere)
OFF_BOOK_WORDS = ("already", "not found", "can't be found", "cannot be found", "does not exist", "doesn't exist",
                  "no such order", "expired")   # a cancel refused in these words: the order is off the book (filled,
                                                # cancelled, gone); in any other words it may still rest
SWEEP_EVERY_S = 5         # a hash not answered for (an unknown order, a send judged refused) is cancelled again this often
GHOST_CANCEL_MAX = 50     # hashes of sends judged refused, cancelled at most this many a pass, the soonest windows first
                          # (12-16: after an exchange pause of 52 min, 606 went in one call of the cancel loop: 8.5 s at
                          # the bucket's 60 a second, and a window due meanwhile was cancelled 7 s late)
UNSURE_SENDS = {"timed_out"}   # sends judged refused whose order may have reached the book all the same ("order timed
                               # out", a 500 after the request was taken): its level waits for the hash's answer
GHOST_READS_AT_ONCE = 4   # the answered ghosts read side by side, this many at once...
GHOST_READ_S = 5          # ...each cut off after this (a failed read is tried again later, doubling)
GHOST_READ_KEEP_S = 86400 # an answered ghost waits for its read this long past its window's start (unanswered: dropped at
                          # the start, said; audit 96203d7: one being read at the start was dropped, its fills with it)
READ_CUTOFF_S = 8         # one read of an order's record or of a market's trades is cut off after this, a failure like any
                          # other (audit 96203d7: a read cut off by the pass's budget was not counted, and the same hung
                          # reads took every slot again at the next pass)
GONE_AFRESH = ("retry", "read_at", "read_tries", "trade_tries", "short_reads", "short_at", "off_list", "reading")   # off the
                          # book again reads afresh: an earlier episode's backoff and counts are dropped (and its last
                          # read's mark: audit f5e3843)
WITHDRAW_PAUSE_S = 1.0    # a withdrawal (the exit, a switch to paper) asks again this often (or after the server's wait)
PLACING_DRAIN_S = 10      # at the exit a placement in flight is given this long for its answer before the workers stop
BALANCE_EVERY_S = 30      # the balance is read this often...
BALANCE_STALE_S = 3 * BALANCE_EVERY_S + 15   # ...and no new order is placed on a balance older than this
SETTLE_AFTER_S = 60       # a window's result is looked for this long after its end
RESULT_RETRY_S = 30
REDEEM_RETRY_S = 600
FILL_LOG_TRIES = 3        # a window's trades read for the fills' exact times this many passes, then settled without them
FAILED_GRACE_S = 1800     # shares of trades the chain FAILED are taken out this long after the window's end, not before:
                          # on NEX a FAILED trade can still be CONFIRMED (docs: nex/trading-reference). Counted meanwhile
FAILED_RETRY_S = 300      # ...and the trades read again this often till then
REDEEM_TRIES = 6
SETTINGS_KEPT = 200       # settings changes kept (when, how, what from and to), for the review's 参数 sheet
V2_HOLD_S = 600           # a V2 market refused for the balance or allowance with ExchangeV3's not known granted: V2 waits
V2_REFRESH_S = 300        # ...and the CLOB is asked to read the allowances afresh this often meanwhile
V2_NOTE_S = 1800          # V2 markets left unquoted for the approval: told on Telegram this often
V2_HELP = ("账户的 pUSD 还没授权给 Polymarket Protocol V2 的交易所（ExchangeV3），V2 市场的单会被拒。到 Polymarket 网页或 App "
           "打开一个 V2 市场（比如 SOL 的 5 分钟涨跌场），按提示完成授权；授权后几分钟内"
           "机器人自己开始挂 V2 市场。旧的（CTF）市场照常挂，不受影响")
STALE_EXTRA_S = 15
BALANCE_HOLD_S = 60       # the CLOB refused or cancelled an order for the balance: no new order this long
BALANCE_RECHECK_S = 2     # an order gone for want of balance, maybe: the balance read again unless read this recently
FUNDS_SHARED_S = 86400    # the exchange seen checking the account's open BUYs together (learn_funds): funds shared this
                          # long, then each market on its own again till the next such refusal (re-checked daily)
FUNDS_SAY_S = 7 * 86400   # ...said on Telegram when first seen, and again only this long after
ORDER_LIMIT_KEEP_S = 6 * 3600   # the exchange's open-order limit, learnt from its refusal: kept this long, then tried anew
ORDER_LIMIT_MARGIN = 2          # ...the account's open orders kept this many under it
BALANCE_NUMBERS = re.compile(r"balance:\s*([0-9][0-9,_]*(?:\.[0-9]+)?).*?required amount:\s*([0-9][0-9,_]*(?:\.[0-9]+)?)",
                             re.IGNORECASE | re.DOTALL)
RECONCILE_BUDGET_S = 20   # a reconcile pass is cut off after this (its reads are retried next pass)
ERRORS_KEPT = 30
UNSURE = ("unknown", "placing", "prepared")   # sent (or maybe sent) and not answered for: looked for by the hash
REFUSE_HOLD_S = 30        # the CLOB refused orders for a reason not the window's own: no new order this long, doubling
REFUSE_HOLD_MAX_S = 600   # to this while it keeps refusing (an accepted order resets it); no window is struck off for it
ACCOUNT_REFUSALS = {"invalid_expiration", "banned", "closed_only", "batch_too_large", "invalid_payload", "auth",
                    "account_frozen", "account_not_registered"}
ALLOWANCE_HELP = ("到 Polymarket 网页或 App 重新授权 pUSD，选最大（无限）额度：12-29 23:00（北京时间）起交易所只认最大额度的授权，"
                  "额度不是最大的钱包所有买单都会被拒，哪怕额度够这一张单。授权后几分钟内机器人自己恢复")
ALLOWANCE_NOTE_S = 86400  # a partial allowance found in the balance reads: said once a day (kept across restarts)
ALLOWANCE_WATCH_S = 3600  # after an allowance refusal, the CLOB is asked to read the allowances afresh (every
                          # V2_REFRESH_S) this long, so that an approval made on the website shows
REFUSAL_HELP = {          # what an account-wide refusal means for the operator, said with it
    "auth": "签名私钥和 API Key 不是同一个账户：Railway 里的 POLY_PRIVATE_KEY 和 POLY_API_KEY / POLY_API_SECRET / "
            "POLY_API_PASSPHRASE 要属于同一个账户（最简单是删掉 POLY_API_ 这三项，程序会用私钥自己生成）",
    "banned": "这个地址被 Polymarket 禁止交易",
    "closed_only": "这个地址只能平仓、不能新挂单",
    "invalid_expiration": "交易所说到期时间无效（检查撤单/到期秒数的设置）",
    "invalid_payload": "交易所说订单格式不对",
    "batch_too_large": "一次发的单超过了交易所的上限",
    "account_frozen": "交易所说这个账户被冻结或暂停了，不能下单：到 Polymarket 网页看账户状态，或联系 Polymarket",
    "account_not_registered": "新交易所 NEX 还没有这个钱包的余额记录（刚切换到 NEX，或刚充值、NEX 还没读到那个区块）："
                              "过一会儿自动再试，一直这样就联系 Polymarket",
    "not_enough_allowance": "pUSD 授权不够（缺授权，或不是最大额度）：" + ALLOWANCE_HELP,
}
RUSH_WORKERS = 4          # a fresh window queued while every worker places another: this many more workers at most
DEEP_AFTER_OPEN_S = 30    # a market just opened: only its nearest level goes at once (the race for the queue is at the
                          # best price); the deeper ones this long after the opening, so the opening burst stays small
                          # (11-17: seven coins x three levels x two sides = 42 orders in one instant, then 429s)
TOKEN_RETRY_S = 0.5       # a market whose tokens the matching engine does not know yet ("invalid token id", common in
TOKEN_FAST_TRIES = 40     # the seconds after a market opens): its window alone is tried again this often, this many times (20 s);
TOKEN_SLOW_RETRY_S = 10   # then this often, and the listing is read again from Gamma once (its tokens may have changed)
OPEN_SETTLE_S = 0.6       # a market just seen accepting: its first order goes this long after (a CTF market),
OPEN_SETTLE_V2_S = 3.0    # ...or this long (a V2 one; a market's PREOPEN_OPEN_DELAY_SECONDS, when set, instead: open_delay).
                          # An order sent before the matching engine knows the token is not
TOKEN_RETRY_V2_S = 2.0    # just refused ("invalid token id"): what follows is refused too, for seconds. Live 11-25:
TOKEN_FAST_TRIES_V2 = 10  #  15:26  V2, asked every 0.2 s and sent at once: SOL, BNB, HYPE refused 40 times in a row, 20 s
                          #         and more (a try every half second);
                          #  16:07  CTF, sent at once: BTC "invalid token id", then 429 after 429 (Retry-After 1-2 s each)
                          #         until 8.2 s after its opening; ETH, opened 4 s after BTC, refused with it until the
                          #         same moment: the refusals are the account's, not the market's;
                          #  16:06, 16:11  V2, sent 2.5 s after the opening: 429 (1 s) for three of four, resting at once
                          #         for one; sent 3.5 s after: resting, seven of seven.
                          # The engine knows a token about when Polymarket pushes new_market: 0.35 s after a CTF market's
                          # opening, 2.7 s after a V2 one's (11-25, a listener beside a probe); on a CTF book the first
                          # order of anyone rested 0.38 s after the opening and the crowd's from 1.25 s, on a V2 book
                          # 6-7 s after. So the first order waits out the push with a margin, and a V2 token refused all
                          # the same is tried again after two seconds, ten times, then the slow way (a CTF one: half a
                          # second, forty times, as before).
TOKEN_RETRY_PUSHED_S = 0.5  # a V2 token refused although Polymarket has announced its market (the feed's new_market:
                          # others' orders rest from that moment, 12-15): the tail of the engine learning the token,
                          # so once more this soon (at once when the announcement came while the request was out);
                          # refused again, as above. One quick try only: a try sooner than two seconds after a refusal
                          # was what went on being refused on 11-25
PUSH_KEPT_S = 3600        # an announcement is remembered until its window started this long ago
PUSH_AHEAD_S = 2 * 86400  # an announcement of a window starting further ahead than this is not taken (12-16: any start
                          # was, however far, and kept as long: the feed's far end could fill the memory)
LOOKUPS_10S = 60          # announced windows no scan has found, read at once (look_up_announced) at most this many in 10 s:
                          # Gamma's other reads beside GAMMA_BUDGET_10S. A round of openings announces one window a market
                          # (59 at most); the rest are left to the scans, the announcement kept (12-17 audit 8d4d4fb: a frame
                          # of a thousand started a thousand reads, past Gamma's 300 in 10 s, and its 429 held every read)
HEAVY_AT_ONCE = 2         # reports worked out in threads at once (Engine.heavy)
FEED_DOWN_S = 600         # the public feed down, or connected and announcing nothing, this long: said once, and its return
PUSH_EARLY_S = 60         # an announcement heard longer than this before the window's opening was seen does not send its
                          # first order at the opening (it comes 0.9-4 s after the CLOB opens; 12-16: one heard an hour
                          # before cut the fixed wait all the same, and the requests went before the token was known)
PAUSE_SAID_S = 60         # the exchange's own pause, refused for at least this long: said once it takes orders again,
PAUSE_GAP_S = 900         # and its length shown while it lasts; a refusal this long after the last one is a new pause
BOOK_READS_AT_ONCE = 6    # the watched books read this many at a time (the public pool is shared with the opening checks)
BOOK_WATCH_S = 1.0        # a window still refused "invalid token id" after its fast tries: its two public books are read
BOOK_WATCH_MAX_S = 900    # this often, for at most this long, and it is tried at once when one of them, empty until then,
                          # holds orders (someone's order rested: the matching engine knows the token now). 12-06 15:46
                          # the engine refused everyone's orders on BTC and ETH 12-07 15:45 for 5 min 20 s, while SOL,
                          # opened 9 s before, and the next batch were fine; the others' orders came back over a minute
                          # (15:51:37 the first, a few hundred shares by 15:52:30), and a try every 10 s was up to 10 s
                          # behind them. Nothing more is sent meanwhile (the 10 s tries go on): a request with a token the
                          # engine does not know is refused whole, and the other windows' orders with it go again
OPENINGS_KEPT = 120       # the latest fresh windows' openings kept: when each order request went and what it was answered
                          # (a few hours of them: the waits before the first order compared, openings_summary)
LAG_TICK_S = 0.05         # the event loop's lateness: sampled this often (lag_loop)...
LAG_KEPT_S = 600          # ...kept by the second this long (🩺: the longest in the last ten minutes)
LAG_SLOW_MS = 20          # ...a sample later than this counted as a stall (a placement waited that long behind it)
LAG_WARN_MS = 100         # ...🩺 marks the event loop ⚠️ from this longest lateness on
LAG_MARKS = 1200          # ...and each sample of a millisecond or more kept (a minute of them at most): an opening's
                          # own stalls told from the rest of its second (timing)
OPENING_WATCH_S = 90      # ...for this long after the opening was seen
OPENING_RUSH_S = 15       # a 429 this soon after a market was seen opening is the exchange's opening rush, not the bot's
                          # doing. 12-06, public market WebSocket beside a probe (BTC, ETH, three openings): the CLOB's
                          # `ao` shows 1.7-2.8 s before the exchange announces the market (new_market); within half a
                          # second of that announcement 70-220 orders of other bots land on a BTC book, then come again in
                          # waves about a second apart (50-200 a quarter second: those refused retrying after their
                          # Retry-After of 1 s) for about 3 s. The bot's first order, 3 s after it saw `ao`, lands in
                          # it: answered 429 (Retry-After 1-2 s) at nearly every opening, it rests on the retry. Waited
                          # out as told and counted (🩺, 🧾, the page), not sent to Telegram: a 429 of the bot's own pace,
                          # of another program on the signer, or away from the openings still is (set_cooldown)
OPENING_LATE_S = 60       # a fresh window's nearest level not resting this long after its opening: said once (what the
                          # exchange answered meanwhile), and again when it rests
WAIT_MARGIN_S = 0.05      # a window refused with a wait (a 429's Retry-After) is tried again this long after it ends
TWINS_ALERT = 6           # this many of the bot's own kind of orders on the account, not the bot's: another copy runs
REFUSALS_KEPT = 300       # the latest refusals kept for /rejects (also across restarts)
REFUSALS_SAVE_S = 10      # ...written to the ledger at most this often
EXTERNAL_MASS = 3         # the bot's orders cancelled elsewhere (plain CANCELED: the website's 取消所有, another program
EXTERNAL_WINDOW_S = 60    # with the key) in this many windows within this long: taken as "stop", and the bot pauses
PAUSE_LOOKBACK_S = 120    # a pause kept without its reason (an older version): the records closed this long before it
EXTERNAL_WHY = "本程序的挂单在别处被成批撤掉"   # the guard's pause, as 📊, 🩺 and the page word it
PAIR_DUST = D("0.01")     # of an order's shares: what an order eaten whole may end short of its size (the CLOB takes each
                          # fill off it rounded up to 0.01 share: 30 shares in seven fills ended at 29.98). The other
                          # side's whole order still pairs it.
SHORT_DUST = D("0.1")     # ...and at least this many shares (a small order in many fills)
FINAL_TRIES = 6           # an order off the book whose final record cannot be read this many times, past its expiry:
                          # its fills are read from the trades
SHORT_READS, SHORT_READ_S = 3, 20   # an order off the book with no record, short of its size by the trades: they are
                                    # read again this often, this far apart, before its window is withdrawn for it


SPENDER = re.compile(r"spender:\s*(0x[0-9a-fA-F]{40})")


def allowance_spender(message: str) -> str:
    """The exchange an allowance refusal names ("… -> spender: 0x…, missing approvals: …"), in lower case; "" if none."""
    m = SPENDER.search(message or "")
    return m.group(1).lower() if m else ""


def dnum(value: Any) -> D:
    return D(str(value or 0))


def off_book(said: str) -> bool:
    """Whether the CLOB's reason for not cancelling an order says the order is off the book (already matched,
    already cancelled, not found): then there is nothing to cancel. In other words it may still rest."""
    text = str(said or "").lower()
    return any(w in text for w in OFF_BOOK_WORDS)


@dataclass
class Hold:
    reason: str
    retry: float | None   # None: not parked; the sweep (every poll) queues the window again when it fits
    firm: bool = False    # a wait the exchange named for the window, or an error's: an announcement does not cut it short


def longer(a: Hold | None, b: Hold) -> Hold:
    """Of two holds on a window, the one that waits longer (None: until the sweep finds it fits, the longest). Audit
    96203d7: the first one found was kept, and a level's half-second token retry cut another's 20 s backoff short."""
    if a is None or (b.retry is None and a.retry is not None) or (a.retry is not None and b.retry is not None and b.retry > a.retry):
        return b
    return a


MS_PARTS = (("deliver", "广播送到 ", "广播 "), ("heard", "收到→开始下单 ", "下单 "), ("wait", "开始下单→发出 ", "发出 "),
            ("rtt", "发出→答复 ", "答复 "), ("lag", "主循环卡 ", "卡 "))   # (key, in the summary, on an opening's line)


def ms_text(ms: dict | None) -> str:
    """An opening's first request in milliseconds (Engine.timing), for its 🩺 line, short (the summary line above says
    each in full; the 🩺 text has to fit in one Telegram message): "" without."""
    if not ms:
        return ""
    return "；毫秒：" + "，".join(f"{short}{ms[key]}" for key, _, short in MS_PARTS if key in ms)


class Engine:
    def __init__(self, settings: Settings, exchange: Exchange, public: Any, ledger: Ledger,
                 notify: Callable[[str, str], None] | None = None, clock: Callable[[], float] = time.time):
        self.s = settings
        self.x = exchange
        self.pub = public
        self.ledger = ledger
        self.notify_cb = notify
        self.clock = clock
        if hasattr(exchange, "now") and exchange.now is None:   # the live adapter's late check (_post) by this clock
            exchange.now = self.now
        if hasattr(exchange, "wanted") and exchange.wanted is None:   # and whether a record is still quoted (_post)
            exchange.wanted = self.still_quoted
        self.skew = 0.0
        self.skew_taken = False               # a clock check's difference taken (the first is taken as it is)...
        self.skew_pending: float | None = None   # ...and one that jumped from it, till the next check finds it again
        self.listings: dict[str, mk.Listing] = {}
        self.skipped: dict[str, tuple[float, str]] = {}
        self.queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self.queued: set[str] = set()
        self.busy = 0                         # workers placing a window now
        self.rushers: set[asyncio.Task] = set()   # one-window workers for a fresh window (rush)
        self.placing: set[str] = set()
        self.timers: dict[str, asyncio.TimerHandle] = {}
        self.by_slug: dict[str, set[str]] = collections.defaultdict(set)
        self.by_id: dict[str, tuple[str, str]] = {}
        self.open_keys: set[str] = set()     # records not settled yet (the loops walk these, not the whole ledger)
        self.paused = ledger.get("paused") == "1"
        self.pause_note: dict[str, Any] = self.read_pause_note() if self.paused else {}   # when, why, which windows
        self.id_is_hash: bool | None = {"1": True, "0": False}.get(ledger.get("id_is_hash"))
        self.cooldown_until = 0.0
        self.cooldown_reason = ""
        self.cooldown_code = ""               # the code of the refusal the cooldown is for (PAUSE_CODES: the exchange's own pause)
        self.pause_since = 0.0                # when the exchange's own pause now on was first answered (0: none)
        self.pause_last = 0.0                 # ...and last answered
        self.feed: Any = None                 # the public feed of new markets (main.py gives it; None: the fixed wait alone)
        # the reports worked out in threads (the page's review, cards, exports and order lists; Telegram's /review,
        # /days, /export): HEAVY_AT_ONCE at a time, the rest wait their turn (12-16: any number ran side by side, and
        # the event loop waited behind them for the interpreter, a third of a second with 64 at once)
        self.heavy = asyncio.Semaphore(HEAVY_AT_ONCE)
        self.feed_down_at: float | None = None   # since when it has not been healthy (feed_watch)
        self.feed_said = False                # ...and that was said
        self.pushed: dict[str, float] = {}    # slug -> when Polymarket's announcement of its market was heard (on_new_market)
        self.heard: dict[str, tuple[float, float | None]] = {}   # slug -> (time.monotonic() it was heard, how long the
                                                                 # announcement took to come: its own time to heard, s)
        self.lags: collections.deque = collections.deque(maxlen=LAG_KEPT_S)   # [second, the longest lateness in it (ms),
                                                                              # samples later than LAG_SLOW_MS]
        self.lag_marks: collections.deque = collections.deque(maxlen=LAG_MARKS)   # (time.monotonic() a late sample
                                                                                  # woke, how late: ms)
        self.push_spent: set[str] = set()     # ...and a request that went after it was refused as not ready: used up
        self.firm_until: dict[str, float] = {}   # slug -> the end of a firm wait it is parked for (Hold.firm)
        self.push_lags: collections.deque = collections.deque(maxlen=50)   # the announcement - the opening seen
        self.lookups: set[asyncio.Task] = set()   # announced windows of ours not found yet, being read (read_announced)
        self.lookup_times: collections.deque = collections.deque()   # ...when each of the last 10 s was begun (LOOKUPS_10S)
        self.lookups_capped_at = float("-inf")    # ...and when one was last left to the scans for that (said once in 10 s)
        self.snapshot: dict[str, Row] = {}
        self.snapshot_at = 0.0
        self.snapshot_took = 0.0
        self.snapshot_began = 0.0   # when the last list of open orders began to be read (two absences in a row: off the book)
        self.unmanaged: list[Row] = []
        self.balance: D | None = None
        self.balance_at = 0.0
        self.full_scan_at = 0.0
        self.shut_scan_at = 0.0   # the last full pass that also asked the windows of shut hours (SHUT_SCAN_S)
        self.sweep_at = 0.0
        self.front_all_at = 0.0   # the last poll that asked every coin's next window (the ones due are asked at each)
        self.coming: dict[str, float] = {}   # slug -> when seen listed with fields still missing (asked again at once)
        self.front_asked: dict[str, float] = {}   # slug -> when the direct path last asked it (the ones due, in turn)
        self.swept: dict[str, float] = {}
        self.lead = float(settings.publish_lead_s)   # the coins' leads' median: for the reports, and a coin never seen
        self.leads: dict[str, collections.deque] = {}   # coin -> start - createdAt of its latest listings
        self.listing_lags: collections.deque = collections.deque(maxlen=50)   # seen - createdAt of fresh listings
        self.place_lags: collections.deque = collections.deque(maxlen=50)     # placed - createdAt
        self.open_lags: collections.deque = collections.deque(maxlen=50)      # placed - when the CLOB was first seen accepting
        self.cancel_lags: collections.deque = collections.deque(maxlen=50)    # seconds before the start the cancel was confirmed
        self.cancel_lates: collections.deque = collections.deque(maxlen=50)   # ...and after its cancel time
        self.next_cancel_at = float("inf")    # the next cancel time (or failed cancel's retry) the cancel pass saw
        self.errors: collections.deque = collections.deque(maxlen=ERRORS_KEPT)
        self.fills_pending: list[str] = []
        self.hold_note = ""
        self.scan_note = ""
        self.full_note = ""
        self.stop = asyncio.Event()
        self.started_at = 0.0
        self.notified: dict[str, float] = {}
        self.redeem_at = 0.0
        self.counters = collections.Counter()
        self.version = 0                      # bumped on every record change: reserved() is cached by it
        self._reserved: tuple[int, D] = (-1, D(0))
        self._memo: dict[str, tuple[Any, Any]] = {}   # per_version(): name -> ((version, extra), value)
        self.budget_note = ""
        self.balance_hold_until = 0.0         # the CLOB said the balance was short: no new order until then
        self.refused_until = 0.0              # the CLOB refused orders for the account's sake, not the window's: no new
        self.refused_reason = ""              # order until then (doubling while it keeps refusing)
        self.refused_code = ""
        self.refused_streak = 0
        self.refused_at: dict[str, float] = {}  # slug -> when its orders were last refused that way
        self.accepted_at = 0.0                # when the CLOB last accepted an order (ends a refusal streak)
        self.last_refusal: tuple[float, str, str] | None = None   # (when, code, words) of the latest order refused
        self.token_refusals: dict[str, int] = {}  # slug -> "invalid token id" answers in a row
        self.stuck: dict[str, dict] = {}      # slug -> a window still refused so after its fast tries: its books watched
                                              # (stuck_pass): {"since": when, "empty": token -> book empty at the last read}
        self.refusal_log: collections.deque = collections.deque(maxlen=REFUSALS_KEPT)  # every refusal, for /rejects
        try:
            self.refusal_log.extend(json.loads(ledger.get("refusals") or "[]"))
        except ValueError:
            pass
        self.refusals_saved_at = 0.0
        self.recent_refusals: collections.deque = collections.deque(maxlen=500)  # (when, slug, code) of those refusals
        self.external: collections.deque = collections.deque(maxlen=200)         # (when, slug) of cancels made elsewhere
        self.restart = False                  # set by the console (a LIVE switch): main() starts the process again
        self.attempted: dict[str, tuple[str, int]] = {}  # condition id -> (slug, start) of every market an order was sent to
        self.strays: set[str] = set()         # order ids that came back after their record was judged: cancelled
        self.stray_at = 0.0                   # until the CLOB says cancelled or off the book (asked again this often)
        self.stray_until: dict[str, float] = {}   # ...or its signed expiry (with the margin) passes: it rests nowhere
        self.canceling: set[str] = set()      # ids and hashes whose cancel is in flight: not sent again meanwhile (the
                                              # cancel loop and a withdrawal run passes of their own; audit 12-07)
        self.by_hash: dict[str, tuple[str, str]] = {}    # order hash -> (record key, side)
        self.ghosts: dict[str, dict] = self.read_ghosts()   # hash -> {start, slug, side} of an order judged refused
                                              # before processing: cancelled by its hash all the same (a misread refusal
                                              # never leaves an order unmanaged); kept in the ledger across a restart
        self.ghost_at = 0.0
        self.ghost_reader: asyncio.Task | None = None   # the answered ghosts' reads, off the cancel loop (audit 12-09)
        self.hedges_kept = 0                  # half-filled records new settings left resting (their other side pairs)
        self.withdrawn = {"requote": set(), "dropped": set(), "reasons": collections.Counter()}   # the last settings
                                              # change's windows: quoted again under the new settings, or no more
        self.unsaved: dict[str, dict] = {}    # records a failed write did not keep: written with the next write
        self.unsaved_kv: dict[str, str] = {}  # the same for the key-value notes (ghosts, the settings log, the pause)
        self.undeleted: set[str] = set()      # records forgotten while the ledger could not be written: deleted then
        self.write_retry_at = 0.0             # when a write is tried again while they fail (retry_writes)
        self.write_error = ""                 # why the last write failed ("" while writes work): no new order meanwhile
        if getattr(ledger, "read_only", ""):  # opened for reading only (a full disk): held from the start, the write
            self.write_error = clip(ledger.read_only, 200)   # probed at the first hold() (12-17)
        self.clock_at = 0.0                   # when the clock was last checked against the CLOB's
        self.trades: dict[str, tuple[float, dict[str, D]]] = {}   # condition id -> (read at, order id -> shares bought)
        self.trades_failed: dict[str, dict[str, D]] = {}   # condition id -> (order id -> shares of FAILED trades), the same read
        self.blocked = ""                     # the ledger belongs to another account: nothing is taken over or placed
        self.stopping = ""                    # a withdrawal began (the exit, a switch to paper): nothing new is placed
        self.ops = asyncio.Lock()             # the operator's 🛑 and resumes one at a time: a resume never lands in the
                                              # middle of an emergency stop (audit 12-08)
        self.v2_hold_until = 0.0              # V2 markets wait (their approval seems missing) until then
        self.funds = self.read_funds()        # {"since", "until", "said"}: the exchange checks the account's BUYs together
        self.order_limit = self.read_kept("order_limit")   # {"limit", "until", "at"}: the exchange's open-order limit
        self.v2_allowance_until = 0.0         # ...or (refused for ExchangeV3's allowance) until then or its maximum read
        self.allowance_refused_at = float("-inf")   # an order last refused for an allowance (allowance_refused)
        self.idle_ask_at = 0.0                # the next CLOB "accepting?" read of a long-idle listing not before then
        self.openings: dict[str, dict] = {}   # slug -> a fresh window's opening: its order requests and their answers
        self.last_opened = 0.0                # when a market was last seen opening (its 429s are the rush: OPENING_RUSH_S)
        self.late_openings: dict[str, bool] = {}   # slug -> its first level was late (OPENING_LATE_S): said on Telegram?
        self.side_tasks: set[asyncio.Task] = set()  # short reads off the order path (read_queue), kept till they end
        self.v2_refreshed = 0.0               # when the CLOB was last asked to read the allowances afresh
        self.cancel_wait_until = 0.0          # a cancel refused before processing (429, a restart): asked again after this
        self._risk: tuple[Any, str] = (None, "")
        self.risk_note = ""
        self.settings_log: collections.deque = collections.deque(maxlen=SETTINGS_KEPT)
        try:
            self.settings_log.extend(json.loads(ledger.get("settings_log") or "[]"))
        except ValueError:
            pass
        self.note_settings(settings, "重启后（Railway 变量或网页设置）")
        self.version_log: list[dict[str, Any]] = self.read_versions()
        self.balance_log: list[dict[str, Any]] = self.read_balance_log()   # 每天自动记余额 (note_balance)
        self.claims: dict[str, Any] | None = None   # the account's claimable winnings as last read (read_claims)
        self.claims_at = 0.0                        # when they were last asked for
        self.claims_missing: dict[str, float] = {}  # the markets owed that the reads leave out: since which read (reconcile_claims)
        for q in ledger.rows.values():
            self._index(q)

    # ------------------------------------------------------------------ basics
    def now(self) -> float:
        return self.clock() + self.skew

    def notify(self, text: str, key: str = "", every_s: float = 600) -> bool:
        """Sent to Telegram, at most once in `every_s` for one `key`. Returns whether it went (not held back by that)."""
        LOG.info("通知：%s", text)
        if key:
            last = self.notified.get(key, 0.0)
            if self.now() - last < every_s:
                return False
            self.notified[key] = self.now()
        if self.notify_cb:
            try:
                self.notify_cb(text, key)
            except Exception as error:  # a notification never stops the bot
                LOG.warning("通知发送失败：%s", error)
        return True

    def problem(self, text: str, key: str = "") -> bool:
        """Logged and kept for /check's 最近的问题; with a key also sent (notify). Returns whether it was sent. A secret
        an error quotes is blotted out first: the page and /check show these (audit 12-08)."""
        text = redact(text)
        LOG.warning(text)
        self.errors.append((self.now(), text))
        return self.notify(f"⚠️ {text}", key) if key else False

    def _index(self, q: dict) -> None:
        self.by_slug[q["slug"]].add(q["key"])
        for side, o in (q.get("orders") or {}).items():
            if o.get("id"):
                self.by_id[o["id"]] = (q["key"], side)
            if o.get("hash"):
                self.by_hash[o["hash"]] = (q["key"], side)
        if q.get("phase") != "settled":
            self.open_keys.add(q["key"])
        else:
            self.open_keys.discard(q["key"])

    def save(self, *quotes: dict, strict: bool = False) -> None:
        """Records to the ledger. A write that fails (a full disk, a broken file) does not stop the loops, which go on
        from the records in memory: kept there all the same (audit 11-28: a new record was indexed but not kept, so no
        cancel, withdrawal or money held saw its orders), written with the next write that works; until then nothing
        new is placed (hold): an order the ledger cannot keep would be lost to a restart (audit 11-27). `strict`: the
        write must have happened — an order about to be signed or sent — and its failure is raised (audit 11-28: the
        failure was swallowed and the orders went out all the same, LiveExchange.place sending unless on_signed raises)."""
        batch = {q["key"]: q for q in (*self.unsaved.values(), *quotes)}
        try:
            self.ledger.save_many(list(batch.values()))
        except (sqlite3.Error, OSError) as error:
            self.unsaved.update(batch)
            for q in batch.values():
                self.ledger.rows[q["key"]] = q
            self.write_failed(error)
            if strict:
                raise
        else:
            self.write_worked()
        self.version += 1
        for q in quotes:
            self._index(q)

    def write_failed(self, error: BaseException) -> None:
        if not self.write_error:
            LOG.error("账本写不进去：%s", error)
        self.write_error = clip(error, 200) or type(error).__name__
        self.problem(f"账本写不进去（{self.write_error}）：暂停新挂，撤单照常；磁盘满了就清理或扩容 /data", key="ledger-write")

    def write_worked(self) -> None:
        """A write went through: what earlier failures left (records, notes, deletions) written now."""
        self.unsaved.clear()
        try:
            for k, v in list(self.unsaved_kv.items()):
                self.ledger.put(k, v)
                del self.unsaved_kv[k]
            for key in list(self.undeleted):
                if key not in self.ledger.rows:
                    self.ledger.delete(key)
                self.undeleted.discard(key)
        except (sqlite3.Error, OSError) as error:
            self.write_failed(error)
            return
        if self.write_error:
            self.notify("✅ 账本又能写了，恢复新挂")
        self.write_error = ""

    def retry_writes(self) -> None:
        """While the ledger cannot be written, a write is tried every WRITE_RETRY_S (a probe, then what waits): the hold
        lifts once the disk has room, not only when something else happens to be written (a send refused for want of
        its write leaves nothing waiting)."""
        now = self.now()
        if not self.write_error or now < self.write_retry_at:
            return
        self.write_retry_at = now + WRITE_RETRY_S
        try:
            self.ledger.put("write_probe", str(round(now)))
        except (sqlite3.Error, OSError) as error:
            self.write_failed(error)
            return
        self.save()

    def put(self, k: str, v: str) -> None:
        """A key-value note to the ledger; a failed write is kept, written with the next write that works (as save)."""
        try:
            self.ledger.put(k, v)
        except (sqlite3.Error, OSError) as error:
            self.unsaved_kv[k] = v
            self.write_failed(error)
        else:
            self.unsaved_kv.pop(k, None)

    def forget(self, q: dict) -> None:
        """Drop a record that never placed anything (from memory at once; from the file when it can be written)."""
        self.unsaved.pop(q["key"], None)
        try:
            self.ledger.delete(q["key"])
        except (sqlite3.Error, OSError) as error:
            self.ledger.rows.pop(q["key"], None)
            self.undeleted.add(q["key"])
            self.write_failed(error)
        self.version += 1
        self.by_slug[q["slug"]].discard(q["key"])
        self.open_keys.discard(q["key"])
        for o in q["orders"].values():
            if self.by_hash.get(o.get("hash") or "", ("",))[0] == q["key"]:
                del self.by_hash[o["hash"]]

    def read_ghosts(self) -> dict[str, dict]:
        try:
            kept = json.loads(self.ledger.get("ghosts") or "{}")
        except ValueError:
            kept = {}
        return {h: g for h, g in kept.items() if isinstance(g, dict) and g.get("start")} if isinstance(kept, dict) else {}

    def keep_ghosts(self) -> None:
        self.put("ghosts", json.dumps(self.ghosts, separators=(",", ":")))

    def ref_of(self, oid: str) -> tuple[str, str] | None:
        """The record and side of an order id (or of the hash of an order whose id is not known)."""
        return self.by_id.get(oid) or self.by_hash.get(oid)

    def learn_id_is_hash(self, same: bool) -> None:
        if self.id_is_hash is None or self.id_is_hash != same:
            self.id_is_hash = same
            self.put("id_is_hash", "1" if same else "0")
            LOG.info("订单号%s订单哈希", "等于" if same else "不等于")

    def quotes_of(self, slug: str) -> list[dict]:
        return [self.ledger.rows[k] for k in self.by_slug.get(slug, ()) if k in self.ledger.rows]

    def open_quotes(self) -> list[dict]:
        return [self.ledger.rows[k] for k in list(self.open_keys) if k in self.ledger.rows]

    def current(self, slug: str, level: int, any_account: bool = False) -> dict | None:
        """A window level's latest record of this account (`any_account`: of any, for the next attempt's number). The
        records of the account before a 改绑 (foreign) do not steer this one: its fill, failures or manual withdrawal
        kept the new account off the window (audit 96203d7)."""
        qs = [q for q in self.quotes_of(slug) if int(q["level"]) == level and (any_account or not q.get("foreign"))]
        return max(qs, key=lambda q: int(q["attempt"])) if qs else None

    def failures(self, slug: str, level: int) -> int:
        return sum(1 for q in self.quotes_of(slug) if int(q["level"]) == level and q.get("counted") and not q.get("foreign"))

    def ms(self, key: str) -> Settings:
        """The settings a market trades by: its own strategy where it has one (PREOPEN_MARKET_SETTINGS), else the global."""
        return self.s.for_market(key)

    def expiration(self, start: int, key: str = "") -> int:
        """The stated GTD expiration: the order lives until 60 s before it, i.e. until expiry_s before the start."""
        return int(start - self.ms(key).expiry_s + GTD_THRESHOLD_S)

    @staticmethod
    def own_end(q: dict) -> float:
        """When a record's orders end on their own: by the expiry they were signed with (the CLOB ends a GTD order
        GTD_THRESHOLD_S before its stated expiration). Not the settings' expiry_s: since 12-17 a cancel-time change keeps
        the resting orders with theirs, which can come before the new cancel time (audit 8d4d4fb: such an order gone
        with no record on NEX read as cancelled elsewhere, three of them paused the bot and cancelled everything)."""
        return float(q["expiration"]) - GTD_THRESHOLD_S

    # ------------------------------------------------------------------ gates
    def hold(self) -> str:
        """Why no new order may be placed now ("" when one may). The open orders and the balance are each checked for
        freshness: neither an old list of orders nor an old balance is placed against."""
        now = self.now()
        if self.blocked:
            return self.blocked
        if self.stopping:
            return f"正在撤单停止（{self.stopping}）"
        if self.write_error:
            self.retry_writes()
        if self.write_error:
            return f"账本写不进去（{self.write_error}），暂停新挂"
        if self.paused:
            return f"已暂停（{self.pause_text()}；/resume 恢复）"
        if risk := self.risk_hold():
            return risk
        if now < self.cooldown_until:
            if self.cooldown_code in PAUSE_CODES:   # not a rate limit: the exchange itself takes no new orders
                return f"交易所暂停收新单（{self.cooldown_reason}），{self.pause_lasted(now)}{self.cooldown_until - now:.0f} 秒后自动再试"
            return f"接口冷却中（{self.cooldown_reason}，还有 {self.cooldown_until - now:.0f} 秒）"
        if now < self.balance_hold_until:
            return f"交易所说余额不够，{self.balance_hold_until - now:.0f} 秒后再试"
        if now < self.refused_until:
            help_ = REFUSAL_HELP.get(self.refused_code, "")
            return (f"交易所拒单：{help_}，{self.refused_until - now:.0f} 秒后再试（交易所原话见下）" if help_
                    else f"交易所拒单（{self.refused_reason}），{self.refused_until - now:.0f} 秒后再试")
        if not self.snapshot_at:
            return "账户快照还没读到"
        if now - self.snapshot_at > self.stale_after():
            return f"账户快照过期（{now - self.snapshot_at:.0f} 秒前）"
        if self.balance is None or not self.balance_at:
            return "余额还没读到"
        if now - self.balance_at > BALANCE_STALE_S:
            return f"余额过期（{now - self.balance_at:.0f} 秒前读到的，读余额一直失败）"
        return ""

    def per_version(self, name: str, work: Callable[[], Any], extra: Any = None) -> Any:
        """work()'s value, worked out once per version of the records (every change of a record bumps it, as reserved()
        relies on) and per `extra` (whatever else it depends on: the day). The page, 📊 and 🩺 ask for the same
        summaries every few seconds; worked out anew each time, a page's refresh held the event loop 52 ms at 2000
        windows x 3 levels (11-25). The value is shared: the callers only read it."""
        key = (self.version, extra)
        hit = self._memo.get(name)
        if hit is None or hit[0] != key:
            hit = self._memo[name] = (key, work())
        return hit[1]

    def day(self) -> Any:
        return mk.dt.datetime.fromtimestamp(self.now(), mk.BEIJING).date()

    # ------------------------------------------------------------------ risk
    def exposure(self) -> D:
        """The worst case of the positions not settled yet: per window (its levels together), what its fills cost less
        the smaller side's shares, since a pair of opposite shares pays $1 whichever side wins. One-sided fills are the
        whole of it; a window filled evenly on both sides adds nothing."""
        return self.per_version("exposure", self._exposure)

    def _exposure(self) -> D:
        windows: dict[str, list[D]] = {}
        for q in self.open_quotes():
            if q.get("foreign"):  # another account's (改绑): its positions are not this account's risk
                continue
            f = {side: dnum(o.get("filled")) for side, o in q["orders"].items()}
            if not any(f.values()):
                continue
            w = windows.setdefault(q["slug"], [D(0), D(0), D(0)])
            w[0] += sum(f.values(), D(0)) * dnum(q["price"])
            w[1] += f.get("up", D(0))
            w[2] += f.get("down", D(0))
        return sum((max(D(0), cost - min(up, down)) for cost, up, down in windows.values()), D(0))

    def day_pnl(self) -> D:
        """Today's (Beijing time) settled profit and loss, by the windows' start."""
        return self.per_version("day_pnl", self._day_pnl, self.day())

    def _day_pnl(self) -> D:
        day = self.day()
        total = D(0)
        for q in self.ledger.rows.values():
            if q.get("phase") == "settled" and q.get("pnl") is not None and not q.get("foreign") and \
                    mk.dt.datetime.fromtimestamp(q["start"], mk.BEIJING).date() == day:
                total += D(str(q["pnl"]))
        return total

    def risk_hold(self) -> str:
        """The risk limits: today's loss (PREOPEN_MAX_DAILY_LOSS_USD, lifted at Beijing midnight) and the worst case of
        the unsettled positions (PREOPEN_MAX_EXPOSURE_USD, lifted as they settle). Cached by the records' version."""
        if not (self.s.max_daily_loss_usd > 0 or self.s.max_exposure_usd > 0):
            return ""
        key = (self.version, mk.dt.datetime.fromtimestamp(self.now(), mk.BEIJING).date(), self.s.max_daily_loss_usd,
               self.s.max_exposure_usd)
        if self._risk[0] == key:
            return self._risk[1]
        text = ""
        if self.s.max_daily_loss_usd > 0:
            pnl = self.day_pnl()
            if pnl <= -self.s.max_daily_loss_usd:
                text = (f"今天已亏 ${-pnl:.2f}，到了日亏损上限 PREOPEN_MAX_DAILY_LOSS_USD={self.s.max_daily_loss_usd}："
                        "今天不再新挂（北京时间零点后自动恢复）")
        if not text and self.s.max_exposure_usd > 0:
            worst = self.exposure()
            if worst >= self.s.max_exposure_usd:
                text = (f"未结算持仓的最坏亏损 ${worst:.2f}，到了上限 PREOPEN_MAX_EXPOSURE_USD={self.s.max_exposure_usd}："
                        "不再新挂，结算后自动恢复")
        self._risk = (key, text)
        return text

    def risk_pass(self) -> int:
        """A risk limit reached: no resting order may add to the worst case. The records risk_withdrawals names are
        withdrawn (both sides: an order cannot be made smaller). Returns how many."""
        why = self.risk_hold()
        if why != self.risk_note:
            if why:
                self.problem(f"风控：{why}", key="risk")
            elif self.risk_note:
                self.notify("✅ 风控解除，恢复挂单")
            self.risk_note = why
        if not why:
            return 0
        closed = []
        for slug in {q["slug"] for q in self.open_quotes() if q["phase"] == "active"}:
            for q in self.risk_withdrawals(slug):
                self.close(q, "风控：" + why.split("：")[0], free=True, save=False)
                closed.append(q)
        if closed:
            self.save(*closed)
        return len(closed)

    def risk_withdrawals(self, slug: str) -> list[dict]:
        """The active records of a window that could add to its worst case, its levels together (the fills of records
        already closed count too). Nothing filled, or both sides alike: every one (any fill would be one-sided). One
        side ahead: a record still resting on that side (its remainder could only add one-sided shares); and on the
        side behind, nearest level first, a resting order once the remainders kept would exceed the gap: each share
        bought within it pairs one already bought, one more would be one-sided the other way. 11-19 review: a record
        with a fill used to keep both sides, its filled side's remainder free to fill on."""
        records = [q for q in self.quotes_of(slug) if q["phase"] != "settled" and not q.get("foreign")]   # another
        # account's fills (改绑) are not this one's position (audit 12-07: they made a window look one-sided, or hid it)
        got = {side: sum((dnum(q["orders"][side].get("filled")) for q in records), D(0)) for side in mk.SIDES}
        active = sorted((q for q in records if q["phase"] == "active"), key=lambda q: (int(q["level"]), int(q["attempt"])))
        if got["up"] == got["down"]:
            return active
        ahead = "up" if got["up"] > got["down"] else "down"
        behind = "down" if ahead == "up" else "up"
        room = abs(got["up"] - got["down"])
        out = []
        for q in active:
            mine, other = q["orders"][ahead], q["orders"][behind]
            # one ahead still resting with no more than a hair of its size left counts as eaten whole, as its other side
            # does below: withdrawn, the record's other side would leave what it bought one-sided for a hair of risk
            # (audit f5e3843: 29.8 of 30 bought, still resting, and a risk stop withdrew the side that paired it)
            if mine["state"] in MAY_REST and dnum(q["shares"]) - dnum(mine.get("filled")) > dnum(q["shares"]) * PAIR_DUST:
                out.append(q)
            elif other["state"] in MAY_REST:
                left = dnum(q["shares"]) - dnum(other.get("filled"))
                if left <= room + dnum(q["shares"]) * PAIR_DUST:  # the side ahead, eaten whole, is a hair short of it
                    room = max(D(0), room - left)
                else:
                    out.append(q)
        return out

    def v2_blocked(self) -> str:
        """Why a Polymarket Protocol V2 market is not quoted now ("" when it may be): ExchangeV3 known not to be allowed
        any pUSD, or a V2 refusal for the balance or allowance that the allowance did not explain. Granted, it is quoted
        at once (the balance read every 30 s brings the allowance)."""
        allowance = getattr(self.x, "v2_allowance", None)
        need = max([self.ms(k).window_usd for k in self.s.coins] or [self.s.window_usd])
        if self.now() < self.v2_allowance_until:   # refused for ExchangeV3's allowance (12-29 on: not the maximum, even
            raw = (getattr(self.x, "allowances", None) or {}).get(V2_EXCHANGE.lower())   # one that covers an order)
            if raw is not None and raw >= MAX_ALLOWANCE:   # approved in full since: quoted at once
                self.v2_allowance_until = 0.0
            else:
                return "交易所拒了 V2 市场的单，pUSD 授权给 V2 交易所（ExchangeV3）的额度不够或不是最大：" + ALLOWANCE_HELP
        if allowance is not None and allowance >= need:
            self.v2_hold_until = 0.0
            return ""
        if allowance is not None and allowance > 0:  # a limited approval used up (audit 11-27: any amount above 0 was
            # taken as granted, and the refusals that followed held every market, V1 too)
            return f"V2 市场的授权额度只剩 ${allowance:.2f}，不够一场的 ${need:.2f}：" + V2_HELP
        if allowance is not None or self.now() < self.v2_hold_until:
            return "V2 市场还没授权：" + V2_HELP
        return ""

    def v2_warn(self, text: str) -> None:
        """V2 markets left unquoted for the approval: said now and then (Telegram, the errors), not at every retry."""
        if self.now() - self.notified.get("v2-approval", float("-inf")) >= V2_NOTE_S:
            self.problem(text, key="v2-approval")

    def allowance_refused(self, listing: mk.Listing, message: str) -> "Hold":
        """An order refused for the pUSD allowance ("not enough balance / allowance: the allowance is not enough ->
        spender: {exchange}, missing approvals: …"): an approval missing, or from 12-29 one not the maximum (changelog
        12-09: refused even if it covers the order). ExchangeV3's (named; or none named, on a V2 market): the V2 markets
        wait as for a V2 approval missing, the others go on (their windows sent apart: the request is refused whole).
        Any other exchange's: every placement waits, 30 s doubling to 10 min (refuse). Meanwhile the CLOB is asked to
        read the allowances afresh now and then (account_once), so that an approval made on the website shows."""
        spender = allowance_spender(message)
        self.allowance_refused_at = self.now()
        if spender == V2_EXCHANGE.lower() or (not spender and listing.version == "v2"):
            self.v2_allowance_until = self.now() + V2_HOLD_S
            self.v2_warn("交易所拒了 V2 市场的单：pUSD 授权给 V2 交易所（ExchangeV3）的额度不够或不是最大。" + ALLOWANCE_HELP)
            return Hold("V2 市场的 pUSD 授权不够：" + ALLOWANCE_HELP, V2_HOLD_S)
        self.refuse("not_enough_allowance", message)
        return Hold("pUSD 授权不够（交易所拒单）", None)

    def allowance_short(self) -> tuple[bool, list[tuple[str, D]]]:
        """Whether the pUSD allowances of the exchanges the bot quotes on (the old markets' and the V2 markets', as the
        listings in range hold them) are known, and those of them not the maximum: (name, dollars)."""
        versions = {listing.version for listing in self.listings.values()}
        v1, v2 = any(v != "v2" for v in versions), "v2" in versions
        allowances = getattr(self.x, "allowances", None) or {}
        known = bool(versions) and all(a.lower() in allowances for a, wanted in ((STANDARD_EXCHANGE, v1), (V2_EXCHANGE, v2))
                                       if wanted)
        return known, partial_allowances(allowances, v1, v2)

    def allowance_problem(self) -> str:
        """Said when an exchange the bot quotes on is allowed less than the maximum ("" when none is known so)."""
        _, short = self.allowance_short()
        if not short:
            return ""
        what = "；".join(f"{name} " + (f"${amount:,.2f}" if amount < 10 ** 12 else "很大但不是最大值") for name, amount in short)
        return f"pUSD 授权额度不是最大（{what}）。" + ALLOWANCE_HELP

    def warn_allowance(self) -> None:
        """A partial allowance in the balance read: said once a day, the day kept across restarts (a deploy restarts)."""
        text = self.allowance_problem()
        if not text:
            return
        try:
            said = float(self.ledger.get("allowance_said") or 0)
        except (TypeError, ValueError):
            said = 0.0
        if self.now() - said < ALLOWANCE_NOTE_S:
            return
        self.put("allowance_said", str(round(self.now())))
        self.problem(text, key="max-allowance")

    def stale_after(self) -> float:
        return 3 * max(self.s.snapshot_s, self.snapshot_took) + STALE_EXTRA_S

    def hold_balance(self, text: str) -> None:
        """The CLOB refused or cancelled an order for the balance: every placement waits a minute and the balance is
        read again (the local budget does not see orders placed elsewhere, e.g. on the website, nor the allowance)."""
        self.balance_hold_until = self.now() + BALANCE_HOLD_S
        self.balance_at = 0.0
        self.problem(text, key="balance")

    def log_refusal(self, listing: mk.Listing, q: dict, r: Placed, at: float, rush: bool = False) -> None:
        """A window's orders refused: kept with the exchange's words and the circumstances (how long after the listing
        and the opening, how many orders the request held), for /rejects to tell the real cause. A refusal of the whole
        request before processing (429, a restart) is one entry however many windows it caught. `rush`: a 429 of a
        market's opening rush (opening_rush), grouped apart in /rejects. The exchange's own pause (PAUSE_CODES) is one
        entry for as long as it lasts, with how many requests it refused (`times`) and until when (`until`): asked
        again every few seconds, the 41 minutes of 12-15 would have been 85 of the log's 200 entries."""
        last = self.refusal_log[-1] if self.refusal_log else None
        same = r.wait > 0 and last is not None and last.get("code") == r.code
        if same and r.code in PAUSE_CODES:
            gap = at - float(last.get("until") or last["at"])
            if gap <= 0.5:   # another window of the same refused request (the first request's are counted)
                if not last.get("times"):
                    last["windows"] = int(last.get("windows") or 1) + 1
                return
            if gap <= PAUSE_GAP_S:
                last["times"], last["until"] = int(last.get("times") or 1) + 1, round(at, 2)
                if at - self.refusals_saved_at >= REFUSALS_SAVE_S:
                    self.save_refusals()
                return
        elif same and at - float(last["at"]) <= 2:
            last["windows"] = int(last.get("windows") or 1) + 1
            return
        entry = {
            "at": round(at, 2), "slug": q["slug"], "coin": q["coin"], "start": q["start"], "level": int(q["level"]),
            "code": r.code, "words": clip(r.message or "", 300), "status": r.status, "http": r.http, "batch": r.batch,
            "whole": r.whole, "listed_ago": round(at - listing.created, 1) if listing.created else None,
            "opened_ago": round(at - listing.opened, 2) if listing.opened else None,
            "up": listing.up, "down": listing.down, "cid": listing.condition_id}
        if rush:
            entry["rush"] = True
        self.refusal_log.append(entry)
        if at - self.refusals_saved_at >= REFUSALS_SAVE_S:
            self.save_refusals()

    def save_refusals(self) -> None:
        self.refusals_saved_at = self.now()
        try:
            self.put("refusals", json.dumps(list(self.refusal_log)[-200:], ensure_ascii=False))
        except Exception as error:  # the log is a convenience
            LOG.debug("拒单记录保存失败：%s", error)

    def refuse(self, code: str, message: str) -> None:
        """The CLOB refused orders for a reason that is not the window's own (an exchange rule, the account, words not
        recognised): every new placement waits, 30 s doubling to 10 min while it keeps refusing. No window is struck off
        for it: each is placed again once the refusals stop. Counted once per refusal: the answers to orders sent before
        the hold began (the other levels and windows of the same request) are that same refusal (audit 11-27: one
        request of five levels doubled the wait four times over, to 8 minutes)."""
        if self.now() >= self.refused_until:
            self.refused_streak += 1
        wait = min(REFUSE_HOLD_MAX_S, REFUSE_HOLD_S * 2 ** min(self.refused_streak - 1, 6))
        self.refused_until = max(self.refused_until, self.now() + wait)
        self.refused_reason = f"{code}：{clip(message, 120)}" if message else code
        self.refused_code = code
        help_ = REFUSAL_HELP.get(code, "")
        self.problem(f"交易所拒单（{self.refused_reason}）" + (f"。{help_}" if help_ else "")
                     + f"。所有新挂暂停 {wait:.0f} 秒后再试（连续第 {self.refused_streak} 次），场次不作废", key=f"refused-{code}")

    def hold_retry(self) -> float | None:
        """When a window held back is tried again: as the cooldown ends when that is what holds it (the exchange said
        how long: a 429's Retry-After is a second or two), else HOLD_RETRY_S on; not at all while paused (the sweep
        queues it on resume). Live 11-25: the first order request of every opening is answered 429 with Retry-After
        1-2 s; tried again five seconds on, the orders rested 8-10 s after the opening."""
        if self.paused:
            return None
        left = self.cooldown_until - self.now()
        return min(HOLD_RETRY_S, left + WAIT_MARGIN_S) if left > 0 else HOLD_RETRY_S

    def note_opening(self, listing: mk.Listing, sent: float, done: float, outcome: str, ms: dict | None = None) -> None:
        """A fresh window's order request, for /check's 最近开盘: sent and answered this long after its opening was
        seen, and what the answer was; `ms`: the request in milliseconds (timing). Only until its first level rests, or
        OPENING_WATCH_S on."""
        o = self.openings.get(listing.slug)
        opened = float(o["opened"]) if o else listing.opened   # the first opening seen (a listing read afresh opens again)
        if not opened or done - opened > OPENING_WATCH_S:
            return
        if o is None:
            while len(self.openings) >= OPENINGS_KEPT:
                self.openings.pop(next(iter(self.openings)))
            o = self.openings[listing.slug] = {"coin": listing.coin, "start": listing.start, "version": listing.version,
                                               "opened": listing.opened, "tries": [], "rested": None,
                                               "delay": self.open_delay(listing)}
            pushed = self.pushed.get(listing.slug)
            if pushed is not None and pushed >= listing.opened - PUSH_EARLY_S:   # announced before its first request:
                o["push"] = round(pushed - listing.opened, 1)                    # how long after the opening seen
        if o["rested"] is None and len(o["tries"]) < 30:
            o["tries"].append((round(sent - opened, 1), round(done - opened, 1), outcome))
            if ms and "ms" not in o:   # the first request's: the race for the queue
                o["ms"] = ms
            if outcome == "挂上":
                o["rested"] = round(done - opened, 1)

    def timing(self, slug: str, asked: float, answers: list[Placed]) -> dict[str, int]:
        """A first level's request in milliseconds, for 🩺 最近开盘 (12-17 queue review): how long the announcement of its
        market took to come (its own time to heard, by the machine's clock: "deliver"), heard to the placement asked
        ("heard", when it was asked within 10 s of it), asked to its request sent (signing, the line of requests, the
        bucket: "wait"), sent to answered ("rtt"), and the event loop's longest lateness meanwhile ("lag"). Empty for a
        paper order not announced: no request, nothing heard."""
        sent = min((r.sent_at for r in answers if r.sent_at), default=0.0)
        answered = max((r.answered_at for r in answers if r.answered_at), default=0.0)
        out: dict[str, int] = {}
        heard = self.heard.get(slug)
        since = asked
        if heard is not None and 0 <= asked - heard[0] < 10:
            since = heard[0]
            out["heard"] = round((asked - heard[0]) * 1000)
            if heard[1] is not None:
                out["deliver"] = round(heard[1] * 1000)
        if sent:
            out["wait"] = round((sent - asked) * 1000)
            if answered:
                out["rtt"] = round((answered - sent) * 1000)
        if out:   # a paper order has no request: nothing to time
            out["lag"] = self.lag_max(since, answered or time.monotonic())
        return out

    async def lag_loop(self) -> None:
        """The event loop's lateness, sampled every LAG_TICK_S: how long one step of the bot held every other up (a
        reconcile pass, a report, an export), a market's first order among them. Kept by the second (lags)."""
        while not self.stop.is_set():
            began = time.monotonic()
            await asyncio.sleep(LAG_TICK_S)
            now = time.monotonic()
            self.note_lag(now, (now - began - LAG_TICK_S) * 1000)

    def note_lag(self, at: float, ms: float) -> None:
        second, ms = int(at), max(0.0, ms)
        if self.lags and self.lags[-1][0] == second:
            last = self.lags[-1]
            last[1] = max(last[1], ms)
            last[2] += ms > LAG_SLOW_MS
        else:
            self.lags.append([second, ms, int(ms > LAG_SLOW_MS)])
        if ms >= 1:
            self.lag_marks.append((at, ms))

    def lag_max(self, since: float, until: float) -> int:
        """The longest stall (ms) of the event loop that overlapped `since` to `until` (time.monotonic()): a sample
        `ms` late that woke `at` held the loop from at - ms to at."""
        return round(max((ms for at, ms in self.lag_marks if at > since and at - ms / 1000 < until), default=0.0))

    def lag_top(self) -> tuple[float, int] | None:
        """The event loop's longest lateness (ms) in the last ten minutes, and how many samples were later than
        LAG_SLOW_MS; None before any sample."""
        since = int(time.monotonic()) - LAG_KEPT_S
        kept = [(ms, slow) for second, ms, slow in self.lags if second >= since]
        return (max(ms for ms, _ in kept), sum(slow for _, slow in kept)) if kept else None

    def lag_text(self) -> str:
        """For 🩺: lag_top in words ("" before any sample)."""
        if (got := self.lag_top()) is None:
            return ""
        top, slow = got
        return (f"最近 10 分钟最长卡 {top:.0f} 毫秒" + (f"，超过 {LAG_SLOW_MS} 毫秒 {slow} 次" if slow else "")
                + "（卡着的时候新开盘的第一张单要等它）")

    def opening_watch(self, listing: mk.Listing, rested: bool, at: float) -> None:
        """A fresh window's nearest level after a request for it: said when it has not rested OPENING_LATE_S after the
        opening (once, with what the exchange answered meanwhile; on Telegram at most once in 10 minutes), and again when
        it rests after that, if the first was sent. Until then its 429s and "invalid token id" are not said one by one."""
        o = self.openings.get(listing.slug)
        if o is None:
            return
        opened = float(o["opened"])
        if rested:
            if o["rested"] is None:   # rested after the timeline's watch
                o["rested"] = round(at - opened, 1)
            if self.late_openings.pop(listing.slug, False):
                self.notify(f"✅ {mk.window_name(listing.coin, listing.start)} 第一档挂上了（开放后 {at - opened:.0f} 秒）")
            return
        if o["rested"] is not None or at - opened < OPENING_LATE_S or listing.slug in self.late_openings:
            return
        answers = collections.Counter(what.split(" 等")[0] for _, _, what in o["tries"])
        self.late_openings[listing.slug] = self.problem(
            f"{mk.window_name(listing.coin, listing.start)} 开放 {at - opened:.0f} 秒了第一档还没挂上"
            + ("：交易所回 " + "、".join(f"{what} ×{n}" for what, n in answers.most_common()) if answers else "")
            + "；程序继续自动重试" + ("（每秒看一次盘口，别人的单一挂上就马上挂）" if listing.slug in self.stuck else "")
            + "，挂上了再说一声", key="opening-late")

    def openings_summary(self) -> list[str]:
        """The kept openings, a line for each wait before the first order (open_delay; one line when all waited alike):
        how many rested at the first request, after the opening rush's 429s alone, after "invalid token id", after other
        refusals; how many not yet; the median seconds from the opening seen to resting, and the median shares ahead
        at the price when it rested (read_queue). The way to tell whether an earlier first order gets nearer the front."""
        groups: dict[Any, list[dict]] = collections.defaultdict(list)
        for o in self.openings.values():
            groups[o.get("delay")].append(o)
        lines = []
        for delay, kept in sorted(groups.items(), key=lambda kv: -1.0 if kv[0] is None else float(kv[0])):
            first = rush = token = other = 0
            for o in kept:
                if o["rested"] is None:
                    continue
                refused = [what for _, _, what in o["tries"] if what != "挂上"]
                if not refused:
                    first += 1
                elif all(what.startswith("429") for what in refused):
                    rush += 1
                elif any(what.startswith("不认代币") for what in refused):
                    token += 1
                else:
                    other += 1
            waiting = len(kept) - first - rush - token - other
            times = [float(o["rested"]) for o in kept if o["rested"] is not None]
            ahead = [n for o in kept for n in (o.get("ahead") or ()) if n is not None]
            parts = [f"{n} 场{what}" for n, what in ((first, "第一次就挂上"), (rush, "先被开盘限流（429）、等 1～2 秒重发挂上"),
                                                     (token, "先被拒成不认代币（invalid token id）后挂上"),
                                                     (other, "被别的原因拒过后挂上"), (waiting, "还没挂上")) if n]
            wait = "?" if delay is None else f"{float(delay):g}"
            head = (f"最近 {len(kept)} 场开放（开放后 {wait} 秒发第一张单）" if len(groups) == 1
                    else f"开放后 {wait} 秒发的 {len(kept)} 场")
            tail = f"；开放到挂上中位 {statistics.median(times):.1f} 秒" if times else ""
            if ahead:
                tail += f"，挂上时同价排在前面中位 {statistics.median(ahead):.0f} 份（{len(ahead)} 边读到）"
            lines.append(head + "：" + "，".join(parts) + tail)
        if text := self.ms_summary():
            lines.append(text)
        return lines

    def ms_summary(self) -> str:
        """The kept openings' first requests in milliseconds, medians (timing): "" before any."""
        kept = [o["ms"] for o in self.openings.values() if o.get("ms")]
        if not kept:
            return ""
        parts = []
        for key, label, _ in MS_PARTS:
            got = [m[key] for m in kept if key in m]
            if got:
                parts.append(f"{label}{statistics.median(got):.0f}")
        slow = sum(1 for m in kept if m.get("lag", 0) > LAG_SLOW_MS)
        return (f"首单毫秒中位（{len(kept)} 场）：" + "，".join(parts)
                + (f"；{slow} 场发单时主循环卡了 {LAG_SLOW_MS} 毫秒以上" if slow else ""))

    def feed_watch(self) -> None:
        """The public feed down, or connected and announcing nothing, for FEED_DOWN_S: said once (12-16: 🩺 alone
        showed it, and a connection that only answered PINGs read as healthy), and once again when it is back. The
        first orders meanwhile go at the fixed wait."""
        if self.feed is None or not self.s.open_push:
            self.feed_down_at, self.feed_said = None, False
            return
        now = self.now()
        if self.feed.healthy():
            if self.feed_said:
                self.notify("✅ 新市场推送恢复了：第一张单又在交易所广播新市场时就发")
            self.feed_down_at, self.feed_said = None, False
            return
        if self.feed_down_at is None:
            self.feed_down_at = now
        elif not self.feed_said and now - self.feed_down_at >= FEED_DOWN_S:
            self.feed_said = True
            self.notify(f"⚠️ 新市场推送已经 {mk.span(now - self.feed_down_at)}用不上：{self.feed.state_text()}。"
                        "排队可能靠后，恢复了再说一声")

    def feed_text(self) -> str:
        """For 🩺 and the page: the public feed's state and how long after the opening seen its announcements came
        (the latest openings' median and span); "" without a feed."""
        if self.feed is None:
            return ""
        lags = sorted(self.push_lags)
        tail = (f"；推送比看到开放晚 {lags[0]:.1f}～{lags[-1]:.1f} 秒（中位 {statistics.median(lags):.1f}，最近 {len(lags)} 场）"
                if lags and self.s.open_push else "")
        return self.feed.state_text() + tail

    def openings_text(self, limit: int = 10) -> list[str]:
        """The latest openings, newest first: "SOL 11-26 16:00 V2（16:00:03 开放，等 3 秒发）：3.1→429 等2秒；5.2→挂上(5.3)；
        挂上时同价排在前面 涨 900 / 跌 640 份" (seconds after the opening was seen: sent→answer; a resting one with when
        it was answered; then what rested ahead of it at its price, read_queue)."""
        lines = []
        for o in sorted(self.openings.values(), key=lambda o: -o["opened"])[:limit]:
            tries = "；".join(f"{sent:g}→{what}" + (f"({done:g})" if what == "挂上" else "") for sent, done, what in o["tries"])
            wait = f"，等 {float(o['delay']):g} 秒发" if o.get("delay") is not None else ""
            if o.get("push") is not None:
                wait = f"，{float(o['push']):g} 秒收到推送" + ("，最多" + wait[1:] if wait else "")
            ahead = o.get("ahead")
            lines.append(f"  {mk.window_name(o['coin'], o['start'])} {'V2' if o['version'] == 'v2' else '旧'}"
                         f"（{mk.hms(o['opened'])} 开放{wait}）：{tries or '还没发单'}"
                         + (f"；挂上时同价排在前面 涨 {self.shares_text(ahead[0])} / 跌 {self.shares_text(ahead[1])} 份"
                            if ahead else "") + ms_text(o.get("ms")))
        return lines

    @staticmethod
    def shares_text(n: Any) -> str:
        return "?" if n is None else f"{n:g}"

    def open_delay(self, listing: mk.Listing) -> float:
        """How long after a market is seen open its first order goes: its own PREOPEN_OPEN_DELAY_SECONDS (or the global
        one), else by its version (OPEN_SETTLE_V2_S, OPEN_SETTLE_S)."""
        delay = self.ms(listing.coin).open_delay_s
        return float(delay) if delay is not None else OPEN_SETTLE_V2_S if listing.version == "v2" else OPEN_SETTLE_S

    def read_queue(self, listing: mk.Listing, q: dict, at: float) -> None:
        """Right after a fresh window's nearest level rests, once: what rests at its price on each side's book, less its
        own (live; a paper order is on no book) — at most this many shares are ahead of it in the queue (what came in
        between its resting and the read counts too; a side whose own order the read does not show yet is unknown).
        Read off the order path (a public book read each side), for 🩺 最近开盘: whether an earlier first order
        (PREOPEN_OPEN_DELAY_SECONDS) gets nearer the front."""
        o = self.openings.get(listing.slug)
        if o is None or "ahead" in o or at - float(o["opened"]) > OPENING_WATCH_S or not (listing.up and listing.down):
            return
        o["ahead"] = None   # asked: once
        price, own = float(q["price"]), float(q["shares"]) if self.x.live else 0.0

        async def read() -> None:
            try:
                books = await asyncio.gather(self.pub.book(listing.up), self.pub.book(listing.down))
            except Exception as error:   # throttled or failed: the timeline goes without it
                LOG.debug("排队位置 %s：%s", listing.slug, error)
                return
            if all(isinstance(b, dict) for b in books):
                sizes = [depth_at(b, "bids", price) for b in books]
                o["ahead"] = tuple(None if size < own - 1e-9 else round(size - own, 2) for size in sizes)

        task = asyncio.get_running_loop().create_task(read(), name=f"queue {listing.slug}")
        self.side_tasks.add(task)
        task.add_done_callback(self.side_tasks.discard)

    def set_cooldown(self, reason: str, seconds: float, say: bool = True, code: str = "", echo: bool = False) -> None:
        """A refusal before processing (429, a restart, a timeout): every placement waits. Said once per cooldown: one
        refused request answers for every window in it, and each would say it again; not at all (`say` false) for a
        market's opening rush (OPENING_RUSH_S): waited out as the exchange asks and counted in 🩺 and 🧾 (12-06: said at
        nearly every opening, on Telegram every ten minutes all day). `code`: the refusal's; the exchange's own pause
        (PAUSE_CODES) is said as that, not as a cooldown of the interface (12-15: read as a rate limit), and once, when
        it begins: it is asked again every few seconds for as long as it lasts (41 minutes on 12-15: a line each half
        minute filled 最近的问题), and its end is said (orders_taken). `echo`: the answer of an order kept back after
        the refusal; it keeps the wait and does not replace the refusal's words (it did: the page said "前一批被拒，没发"
        and not what the exchange had said)."""
        now = self.now()
        fresh = now >= self.cooldown_until
        until = now + max(1.0, min(float(seconds), 600.0))
        if until > self.cooldown_until:
            self.cooldown_until = until
            if fresh or not echo:
                self.cooldown_reason, self.cooldown_code = redact(reason), code
        if code in PAUSE_CODES:
            began = not self.pause_since or now - self.pause_last > PAUSE_GAP_S
            if began:
                self.pause_since = now
            self.pause_last = now
            if began:
                self.problem(f"交易所暂停收新单（不是限流，也不是这个账户的问题），先隔 {seconds:.0f} 秒自动再试，还被拒就越隔越久"
                             f"（最长 30 秒）：{reason}。已挂的单留在盘口，撤单照常按时发；恢复后再说一声", key="pause")
            elif fresh:
                LOG.info("交易所仍暂停收新单（已 %s），%.0f 秒后再试：%s", mk.span(now - self.pause_since), seconds, reason)
        elif fresh and say:
            self.problem(f"接口冷却 {seconds:.0f} 秒：{reason}", key="cooldown")
        elif fresh:
            LOG.info("开盘限流，等 %.0f 秒再发：%s", seconds, reason)

    def cooldown_text(self, r: Placed) -> str:
        """What a refusal before processing is said as: the exchange's own pause by its meaning, its HTTP status and
        its own words (how many in a row is in the adapter's message); any other as its code and message."""
        if r.code in PAUSE_CODES:
            words = r.message.partition("没发：")[2] or r.message   # an order kept back carries the refusal's message
            said = words.partition("）：")[2] or words               # ...past the adapter's "下单被拒（503 code）："
            return f"{refusals.explain(r.code)[0]}，原话：{clip(said, 120)}"
        return f"{r.code}：{clip(r.message, 120)}"

    def pause_lasted(self, now: float) -> str:
        """ "已停 12 分，" while the exchange's own pause has gone on for PAUSE_SAID_S; "" before that."""
        lasted = now - self.pause_since if self.pause_since else 0.0
        return f"已停 {mk.span(lasted)}，" if lasted >= PAUSE_SAID_S else ""

    def orders_taken(self, at: float) -> None:
        """An order was accepted: a pause of the exchange that was on is over. Said when its refusals went on for
        PAUSE_SAID_S (a refusal or two is not worth a message), with when they began and ended: the pause is known
        only by the bot's own refused requests, and the order now accepted may be the first it had to send for a
        while."""
        since, last, self.pause_since, self.pause_last = self.pause_since, self.pause_last, 0.0, 0.0
        if since and last - since >= PAUSE_SAID_S:
            self.notify(f"✅ 交易所恢复收新单了：{mk.hms(since)} 到 {mk.hms(last)} 一直被拒（{mk.span(last - since)}），"
                        f"{mk.hms(at)} 挂上了第一张单，机器人已继续挂单", key="resumed", every_s=60)

    def opening_rush(self) -> bool:
        """Whether the 429 just answered came in a market's opening rush: within OPENING_RUSH_S of one seen opening, and
        not of the bot's own pace nor of another program spending the signer's tokens (the adapter's kinds "own" and
        "signer": those are said). Marked on the adapter's record of that 429 (the other windows of the same request read
        it there), for 🩺, 🧾 and the page to count apart."""
        last = self.x.last_limited() if hasattr(self.x, "last_limited") else None
        if last is not None and "rush" in last:
            return bool(last["rush"])
        rush = self.now() - self.last_opened <= OPENING_RUSH_S and (last is None or last.get("kind") not in ("own", "signer"))
        if last is not None:
            last["rush"] = rush
        return rush

    def limited_why(self) -> str:
        """Why a 429 of an order request is said, not taken for an opening's rush (opening_rush): how long after the
        latest opening seen it came, and whose doing it was by the adapter's count (note_limited's kind)."""
        last = (self.x.last_limited() if hasattr(self.x, "last_limited") else None) or {}
        kind, left, remaining = last.get("kind"), last.get("own_left"), last.get("remaining")
        parts = [f"离最近一场开放 {self.now() - self.last_opened:.0f} 秒" if self.last_opened else "这次启动后还没见过新市场开放"]
        if kind == "own":
            parts.append("本程序自己发得太密，已自动减速")
        elif kind == "signer":
            parts.append("交易所说这个私钥的额度" + (f"只剩 {float(remaining):.0f} 张" if remaining is not None else "不够")
                         + (f"，按本程序自己发的量应该还有 {float(left):.0f} 张" if left is not None else "")
                         + "：可能有别的程序在用同一把私钥下单")
        elif kind == "elsewhere":
            parts.append("私钥额度" + (f"还剩 {float(remaining):.0f} 张、" if remaining is not None else "") + "够用，是交易所另一道限流")
        elif kind == "unreported":
            parts.append("交易所没说是哪道限流")
        return "（" + "；".join(parts) + "）"

    def cancel_throttled(self, reason: str, seconds: float) -> None:
        """A cancel refused before processing (429, a restart): the cooldown, and a withdrawal asks again only after it."""
        self.set_cooldown(reason, seconds)
        self.cancel_wait_until = max(self.cancel_wait_until, self.now() + max(0.0, float(seconds)))

    def reserved(self) -> D:
        """The bot's own resting money: every order that may rest, at its price, for what is not filled."""
        if self._reserved[0] == self.version:
            return self._reserved[1]
        total = D(0)
        for q in self.open_quotes():
            for o in q["orders"].values():
                if o["state"] in MAY_REST:
                    total += dnum(q["price"]) * max(D(0), dnum(q["shares"]) - dnum(o.get("filled")))
        self._reserved = (self.version, total)
        return total

    def withdrawing_usd(self) -> D:
        """Of reserved(): the orders being withdrawn (their record closing), still on the book till the cancel is confirmed."""
        return sum((dnum(q["price"]) * max(D(0), dnum(q["shares"]) - dnum(o.get("filled")))
                    for q in self.open_quotes() if q["phase"] == "closing"
                    for o in q["orders"].values() if o["state"] in MAY_REST), D(0))

    def unmanaged_usd(self, market: str | None = None) -> D:
        """The open BUYs on the account that are not the bot's (the website, another strategy): one market's, or all."""
        return sum((r.price * max(D(0), r.size - r.matched) for r in self.unmanaged
                    if r.side == "BUY" and (market is None or r.market == market)), D(0))

    def market_rests(self, slug: str) -> D:
        """The bot's own resting money in one market (a window): its levels, and orders of an earlier attempt that are
        not confirmed gone yet."""
        return sum((dnum(q["price"]) * max(D(0), dnum(q["shares"]) - dnum(o.get("filled")))
                    for q in self.quotes_of(slug) for o in q["orders"].values() if o["state"] in MAY_REST), D(0))

    def market_withdrawing(self, slug: str) -> D:
        """Of market_rests(): the orders of this window's records being withdrawn (a settings change's old orders, a
        pause), on the book till their cancel is confirmed."""
        return sum((dnum(q["price"]) * max(D(0), dnum(q["shares"]) - dnum(o.get("filled")))
                    for q in self.quotes_of(slug) if q["phase"] == "closing"
                    for o in q["orders"].values() if o["state"] in MAY_REST), D(0))

    def market_room(self, listing: mk.Listing) -> D:
        """What more one market (window) may take. Polymarket checks each market's BUY orders against the balance on its
        own: a market's open BUYs, the new one included, may add up to the balance, and other markets' orders do not
        count (11-13: three $49 orders in three markets rest together on a $75.10 balance). The same balance backs every
        window (the windows' orders in all can be many times it): a window is quoted in full with the balance one
        window needs."""
        if self.balance is None:
            return D(0)
        return self.balance - self.market_rests(listing.slug) - self.unmanaged_usd(listing.condition_id)

    def why_short(self, listing: mk.Listing, levels: list[int]) -> str:
        """Why the first of these levels does not fit in its window's room (short_of said "balance"), the first that
        holds: "swap", the window's own orders being withdrawn are in the way (a settings change: the old orders go
        within seconds, the new ones follow; 12-10, BTC from 8 levels to 9: the 9th wanted at once, the old $968.80 still
        resting, the window read "余额不够" on a $1178.80 balance); "others", orders in that market that are not the
        bot's; "partial", the window's own resting levels and this one add up to more than the balance (the deeper
        levels wait for money, a fill's or a claim's); "balance", the balance alone is less than this level."""
        need = 2 * self.ms(listing.coin).levels[levels[0]].usd
        balance = self.balance or D(0)
        going = self.market_withdrawing(listing.slug)
        resting = self.market_rests(listing.slug) - going
        others = self.unmanaged_usd(listing.condition_id)
        if going > 0 and balance - resting - others >= need:
            return "swap"
        if others > 0 and balance - resting >= need:
            return "others"
        return "partial" if resting > 0 else "balance"

    def cap_room(self) -> D:
        """PREOPEN_MAX_OPEN_USD: the bot's own resting orders in all at most this (the exchange does not limit the sum,
        which can be many times the balance); unlimited when 0. With the funds shared (funds_shared), also what the
        balance leaves."""
        cap = self.s.max_open_usd - self.reserved() if self.s.max_open_usd > 0 else D("Infinity")
        return min(cap, self.shared_room())

    def read_funds(self) -> dict:
        return self.read_kept("funds_shared")

    def read_kept(self, key: str) -> dict:
        try:
            kept = json.loads(self.ledger.get(key) or "{}")
        except (TypeError, ValueError):
            kept = {}
        return kept if isinstance(kept, dict) else {}

    def open_count(self) -> int:
        """The account's open orders as the exchange counts them: the bot's that may rest, and every other one on it."""
        return sum(1 for q in self.open_quotes() for o in q["orders"].values() if o["state"] in MAY_REST) + len(self.unmanaged)

    def slots(self) -> int | None:
        """How many more orders the account may rest under the exchange's open-order limit (learnt from its refusal:
        learn_order_limit); None while no limit is known."""
        try:
            if self.now() >= float(self.order_limit.get("until") or 0):
                return None
            return int(self.order_limit["limit"]) - ORDER_LIMIT_MARGIN - self.open_count()
        except (KeyError, TypeError, ValueError):
            return None

    def learn_order_limit(self, message: str) -> None:
        """NEX refused an order for the account's open orders ("open order limit reached", docs: nex/trading-reference):
        the account's open orders then (the request's accepted ones counted) are taken for its limit, kept
        ORDER_LIMIT_KEEP_S. Within it the sweep places the soonest windows first; the others wait till earlier windows'
        cancels make room. A limit still kept and refused again is lowered."""
        now, n = self.now(), self.open_count()
        old = self.slots()
        limit = min(n, int(self.order_limit["limit"])) if old is not None else n
        # never so low that a level (two orders) has no room above the margin with nothing resting (audit f5e3843: a
        # refusal while the bot counted three orders or fewer on the account, NEX counting what it does not see, set 2
        # or 3; less the margin, no room for a level, and nothing was placed anywhere for ORDER_LIMIT_KEEP_S)
        self.order_limit = {"limit": max(limit, ORDER_LIMIT_MARGIN + 2), "until": now + ORDER_LIMIT_KEEP_S, "at": now}
        self.put("order_limit", json.dumps(self.order_limit))
        self.problem(f"交易所说挂单数到了上限（{clip(message, 120)}）：当时账户上有 {n} 张挂单，上限记为 "
                     f"{self.order_limit['limit']} 张。之后挂单数不超过它，"
                     "开场最近的场次先挂，前面的撤单后再挂后面的；6 小时后再试一次。想多挂：减少市场、档位或提前挂单的时间",
                     key="order-limit")

    def within_slots(self, levels: list[int], slots: int | None) -> list[int]:
        """The levels (two orders each) that fit in the open-order limit's room (all of them while no limit is known)."""
        return levels if slots is None else levels[:max(0, slots // 2)]

    def funds_shared(self) -> bool:
        """The exchange checks the account's open BUYs together against the balance (seen in a refusal, learn_funds)."""
        try:
            return self.now() < float(self.funds.get("until") or 0)
        except (TypeError, ValueError):
            return False

    def shared_room(self) -> D:
        """With the funds shared: the balance less every open BUY on the account, the bot's and any other's (unlimited
        while each market is checked on its own)."""
        if not self.funds_shared():
            return D("Infinity")
        if self.balance is None:
            return D(0)
        return self.balance - self.reserved() - self.unmanaged_usd()

    def learn_funds(self, q: dict, message: str) -> bool:
        """A balance refusal of NEX's says what the order needed: "balance: X, required amount: Y", Y counting the
        account's open orders (docs: nex/trading-reference; the CLOB before it said "order amount", the order alone).
        Against the balance, Y tells which orders it counts: this market's own (each market's BUYs checked against the
        balance on their own, as since 11-13) or every market's (the account's together, the documented rule). Seen to
        be the account's, the funds are shared from then on (cap_room): every open BUY together within the balance, the
        soonest windows first. Re-checked after FUNDS_SHARED_S. Returns whether it is taken as the account's."""
        m = BALANCE_NUMBERS.search(message or "")
        if not m or not self.balance or self.balance <= 0:
            return False
        try:
            have, need = (D(g.replace(",", "").replace("_", "")) for g in m.groups())
        except (ArithmeticError, ValueError):
            return False
        if have <= 0 or need <= 0:
            return False
        order = dnum(q["price"]) * dnum(q["shares"])
        # the request's answers applied so far (apply_placed) are not saved yet: reserved() worked out afresh, as
        # market_rests() is (audit f5e3843: as kept from before them, it counted this order, refused, as being placed and
        # again as `order`, and the request's refused orders before it: a window alone on the account, its second side
        # refused, read as twice this market's, as if the exchange had other markets' orders to count; with the
        # exchange's balance below the bot's, the funds were taken for shared on one market's refusal, for a day)
        self.version += 1
        top = self.reserved() + self.unmanaged_usd() + order   # every open BUY of the account known, this order with them
        # against the exchange's own balance, in dollars. 12-17 review: divided by the bot's, read every 30 s, a burst
        # of fills since left it far above the exchange's, and this market's own check read as the account's: the funds
        # were taken for shared for a day. Its figures are pUSD, or millionths of it: a figure with a fraction is pUSD
        # (millionths are whole); whole ones are told by this order, which `need` counts: in millionths at least its
        # dollars a million times over, in pUSD no more than every open BUY the bot knows of, ten times over. Only where
        # both fit (a tiny order beside a vast book), by the bot's balance (12-17 audit 8d4d4fb: told by it alone, an
        # exchange balance under a thousandth of it, $0.50 in millionths after a drained account's $1000, read as
        # $500,000, and this market's own check was taken for the account's)
        if have != have.to_integral_value() or need != need.to_integral_value():
            millionths = False
        else:
            millionths = need * 2 >= order * 1_000_000
            if millionths and need <= top * 10:
                millionths = have > self.balance * 1000
        balance = have / (D(1_000_000) if millionths else D(1))
        market = (self.market_rests(q["slug"]) + self.unmanaged_usd(q["condition_id"]) + order) / balance
        account = top / balance
        seen = need / have   # in the exchange's own units on both sides: what it counted, in balances
        if account < 2 * market or seen * seen < market * account:   # not told apart, or nearer this market's own
            return False
        now = self.now()
        said = float(self.funds.get("said") or 0)
        self.funds = {"since": float(self.funds.get("since") or now), "until": now + FUNDS_SHARED_S, "said": said}
        LOG.info("交易所按整个账户核对余额：需要的是余额的 %.2f 倍（这一场 %.2f 倍、全部挂单 %.2f 倍）", seen, market, account)
        if now - said >= FUNDS_SAY_S:
            self.funds["said"] = now
            self.problem(f"交易所现在按整个账户核对余额（新交易所 NEX）：所有挂单加起来不能超过余额。这次拒单时它算的需要是余额的 "
                         f"{seen:.1f} 倍（本程序挂单合计 ${self.reserved():.2f}，交易所说余额 ${balance:.2f}）。机器人改成各场分着用余额："
                         "所有挂单合计不超过余额，开场最近的先挂，挂不下的等前面的场次撤单后再挂。想多挂场次：充值，或在网页「参数」里减少市场、档位或"
                         "提前挂单的时间", key="funds-shared")
        self.put("funds_shared", json.dumps(self.funds))
        return True

    def fit(self, levels: list[int], room: D, key: str = "") -> list[int]:
        """The levels (of market `key`) that fit in `room`, the nearest first (a level's two sides together); a deeper
        one that does not fit waits for money."""
        out: list[int] = []
        for i in levels:
            need = 2 * self.ms(key).levels[i].usd
            if need > room:
                break
            out.append(i)
            room -= need
        return out

    def need_of(self, levels: list[int], key: str = "") -> D:
        return sum((2 * self.ms(key).levels[i].usd for i in levels), D(0))

    def short_of(self, listing: mk.Listing, levels: list[int], cap: D) -> str:
        """Why not even the first of these levels fits: "cap" (PREOPEN_MAX_OPEN_USD reached), "shared" (the funds
        shared, the balance taken by the open orders), "balance" (this market's room), or "" when it fits."""
        if not levels or self.fit(levels, min(self.market_room(listing), cap), listing.coin):
            return ""
        if cap >= 2 * self.ms(listing.coin).levels[levels[0]].usd:
            return "balance"
        own_cap = self.s.max_open_usd - self.reserved() if self.s.max_open_usd > 0 else D("Infinity")
        return "shared" if self.funds_shared() and self.shared_room() <= own_cap else "cap"

    def budget_problem(self, listing: mk.Listing, levels: list[int]) -> str:
        """Why not even the first of these levels fits ("" when it does)."""
        if self.balance is None:
            return "还没读到余额"
        why = self.short_of(listing, levels, self.cap_room())
        if not why:
            return ""
        need = 2 * self.ms(listing.coin).levels[levels[0]].usd
        if why == "cap":
            return f"本程序挂单合计到了上限 PREOPEN_MAX_OPEN_USD=${self.s.max_open_usd}（已挂 ${self.reserved():.2f}，再挂一场要 ${need:.2f}）"
        if why == "shared":
            others = self.unmanaged_usd()
            return (f"余额都被挂单占了：交易所按整个账户核对余额（余额 ${self.balance:.2f}，本程序已挂 ${self.reserved():.2f}"
                    + (f"，别的挂单 ${others:.2f}" if others else "") + f"，再挂一场要 ${need:.2f}）；前面的场次撤单后再挂")
        going = self.market_withdrawing(listing.slug)
        mine, others = self.market_rests(listing.slug) - going, self.unmanaged_usd(listing.condition_id)
        head = {"swap": "在换单，这一场的旧单撤完就挂新单", "others": "这一场里别的挂单占了余额",
                "partial": "余额只够这一场的前几档", "balance": "余额不够这一场的一档"}[self.why_short(listing, levels)]
        return (f"{head}：余额 ${self.balance:.2f}" + (f"，这一场挂着 ${mine:.2f}" if mine else "")
                + (f"，正在撤 ${going:.2f}" if going else "") + (f"，别的挂单 ${others:.2f}" if others else "")
                + f"，再挂一档要 ${need:.2f}（同一笔余额每场都能用，只是同一场的挂单合计不能超过余额）")

    # ------------------------------------------------------------------ discovery
    def windows_in_range(self, now: float) -> list[tuple[int, str]]:
        """Every market's windows to quote, (start, market), the soonest first: each on its own length's grid, by its
        own range, new-order cutoff and weekend rule."""
        out = [(t, key) for key in self.s.coins for t in mk.window_starts(now, self.ms(key), key)]
        out.sort(key=lambda w: w[0])   # stable: the markets' order within a start
        return out

    def frontier(self, now: float) -> dict[str, int]:
        """Each market's soonest window in range that is not listed yet (what Polymarket lists next). A market with
        trading hours (a commodity, an index, a stock) is watched for a window only where it had one the day before at
        the same time: those come as the coins' do, found within a second; its shut hours cost no request and no fast
        poll (they held its watch on a window never listed). The first windows after a weekend or a holiday are found
        on Polymarket's announcement (on_new_market) or by the full pass."""
        out = {}
        for key in self.s.coins:
            hours = mk.has_hours(key)
            for t in mk.window_starts(now, self.ms(key), key):
                slug = mk.slug_of(key, t)
                if slug in self.listings or slug in self.skipped:
                    continue
                if hours and mk.slug_of(key, t - DAY_S) not in self.listings:
                    continue
                out[key] = t
                break
        return out

    def shut(self, key: str, start: int, now: float) -> bool:
        """A window (not listed) of a market with trading hours whose listing was due long ago: its market is shut
        then, and Polymarket lists none."""
        return mk.has_hours(key) and now > start - self.lead_of(key) + SHUT_AFTER_S

    def lead_of(self, coin: str) -> float:
        """How long before its start this coin's windows are listed: the median over its own latest listings."""
        leads = self.leads.get(coin)
        return sorted(leads)[len(leads) // 2] if leads else self.lead

    def next_listing(self, front: dict[str, int]) -> tuple[int, float] | None:
        """The listing expected next among each coin's next window: (its start, when its coin's listings come)."""
        if not front:
            return None
        when, start = min((t - self.lead_of(coin), t) for coin, t in front.items())
        return start, when

    def lead_text(self) -> str:
        """23.98 小时, or the span when the coins differ (V2 and CTF markets are listed six minutes apart)."""
        hours = sorted(self.lead_of(coin) / 3600 for coin in self.leads) or [self.lead / 3600]
        return f"{hours[0]:.2f} 小时" if hours[-1] - hours[0] < 0.01 else f"{hours[0]:.2f}～{hours[-1]:.2f} 小时，各币不同"

    def coming_text(self, front: dict[str, int]) -> str:
        coming = self.next_listing(front)
        return f"下一场 {mk.hm(coming[0])} 预计 {mk.hms(coming[1])} 发布" if coming else "范围内都已发布"

    def fast_due(self, coin: str, t: int, now: float) -> bool:
        """Whether the coin's next window (starting at t) is about to be listed: polled fast, FAST_BEFORE_S before its
        coin's listings come to FAST_AFTER_S after."""
        expected = t - self.lead_of(coin)
        if expected - FAST_BEFORE_S <= now <= expected + FAST_AFTER_S:
            return True
        seen = self.coming.get(mk.slug_of(coin, t))   # seen listed, not all its fields there yet: being listed now
        return seen is not None and now - seen < FRESH_LISTING_S

    def fast_cap(self, watched: int) -> int:
        """How many windows due one fast poll asks at most: GAMMA_BUDGET_10S less every watched coin's at the normal
        pace, over the fast polls of 10 s (59 markets: 6 a poll, each due window asked every ~2 s when 30 are due)."""
        normal = watched * 10 / max(self.s.poll_s, 0.1)
        return max(1, int((GAMMA_BUDGET_10S - normal) * max(self.s.fast_poll_s, 0.05) / 10))

    def poll_wait(self) -> float:
        now = self.now()
        if any(self.fast_due(coin, t, now) for coin, t in self.frontier(now).items()):
            return self.s.fast_poll_s
        return self.s.poll_s

    async def discover(self) -> None:
        """Both scans in turn (the loops run them apart: scan_loop and discovery_loop)."""
        await self.scan_full()
        await self.scan_front()

    async def scan_full(self) -> None:
        """A full pass over the range's unlisted windows a minute: the batched GET /markets?slug= query, fine for
        windows listed long ago (it lags a new listing by ~88 s). Its own loop: a slow pass never holds the next up."""
        now = self.now()
        if now - self.full_scan_at < FULL_SCAN_S:
            return
        self.full_scan_at = now
        self.prune(now)
        shut_too = now - self.shut_scan_at >= SHUT_SCAN_S   # the windows of shut hours: now and then (a late listing)
        if shut_too:
            self.shut_scan_at = now
        ask = [mk.slug_of(c, t) for t, c in self.windows_in_range(now)
               if self.unlisted(mk.slug_of(c, t), now) and (shut_too or not self.shut(c, t, now))]
        if ask:
            got = await self.pub.listings(ask)
            found = self.take(ask, got)
            self.full_note = f"{mk.hms(now)} 全量扫描 {len(ask)} 场，新发现 {found} 场"

    async def scan_front(self) -> None:
        """Each coin's next window by the direct path GET /markets/slug/<slug>, which answers within a second of the
        listing (the batched query lags ~88 s, and the crowd with it): the ones about to be listed (fast_due) at every
        poll, every coin's at the normal pace (poll_s), the ones due first; then the sweep. 12-17: every coin's was
        asked at every poll, half a second apart while any one coin's was due, nearly always with many markets: 59
        markets were ~1180 requests in 10 s, where Gamma takes 300 on /markets (more are throttled: queued, every read
        of the bot's later, the listings' and the settlements')."""
        now = self.now()
        frontier = self.frontier(now)
        front = [mk.slug_of(c, t) for c, t in frontier.items() if self.fast_due(c, t, now)]
        cap = self.fast_cap(len(frontier))
        if len(front) > cap:   # many listed at once (the hour's): in turn, the longest unasked first
            front = sorted(front, key=lambda slug: self.front_asked.get(slug, 0.0))[:cap]
        if now - self.front_all_at >= self.s.poll_s:
            self.front_all_at = now
            front += [mk.slug_of(c, t) for c, t in frontier.items() if mk.slug_of(c, t) not in front]
        for slug in front:
            self.front_asked[slug] = now
        if front:
            got = await self.pub.markets(front)
            found = self.take(front, got)
            self.scan_note = f"{mk.hms(now)} 问了下一场 {len(front)} 个，新发现 {found} 场"
        if self.leads:
            ordered = sorted(self.lead_of(coin) for coin in self.leads)
            self.lead = ordered[len(ordered) // 2]
        if now - self.sweep_at >= self.s.poll_s:
            self.sweep_at = now
            self.sweep()

    def unlisted(self, slug: str, now: float) -> bool:
        return slug not in self.listings and not (slug in self.skipped and now - self.skipped[slug][0] < SKIP_RETRY_S)

    def take(self, asked: list[str], found: dict[str, dict]) -> int:
        """The listings just read: checked, kept and queued (the fresh ones first). A fresh listing whose fields are not
        all there yet is asked again at the next poll, not set aside for a minute."""
        seen = self.now()
        new = 0
        for slug in asked:
            m = found.get(slug)
            if m is None or slug in self.listings:
                continue
            coin, start = mk.parse_slug(slug)
            listing, why = mk.parse_listing(m, coin, start, seen)
            if listing is None:
                created = mk.iso_ts(m.get("createdAt"))
                if not (created and seen - created < FRESH_LISTING_S and ("缺" in why)):
                    self.skipped[slug] = (seen, why)
                else:
                    self.coming[slug] = seen   # asked again at the next fast poll (fast_due)
                continue
            new += 1
            self.skipped.pop(slug, None)
            self.listings[slug] = listing  # kept (the coin's next window moves on); wanted() refuses a maker-fee market
            if listing.created:
                self.leads.setdefault(coin, collections.deque(maxlen=LEADS_KEPT)).append(start - listing.created)
                if seen - listing.created < 120:
                    self.listing_lags.append(seen - listing.created)
            if listing.maker_fee:
                self.problem(f"{mk.window_name(coin, start)} 挂单方也收手续费（feeSchedule.takerOnly=false）：不挂", key="maker-fee")
                continue
            if listing.fee_unknown:
                self.problem(f"{mk.window_name(coin, start)} 的手续费设置没写挂单收不收费（feeSchedule.takerOnly 缺失）："
                             "先不挂，交易所写清楚了自动恢复", key="fee-unknown")
                continue
            self.enqueue(slug)
        return new

    def prune(self, now: float) -> None:
        """Forget the listings and skips of windows that left the range (their records stay in the ledger)."""
        first = int(now)
        for slug in [s for s, l in self.listings.items() if l.start < first - 3600]:
            del self.listings[slug]
        for slug in [s for s in self.skipped if (mk.parse_slug(s) or ("", 0))[1] < first]:
            del self.skipped[slug]
        for slug in [s for s, seen in self.coming.items() if now - seen >= FRESH_LISTING_S or s in self.listings]:
            del self.coming[slug]
        for slug in [s for s, at in self.front_asked.items() if now - at >= 3600 or s in self.listings]:
            del self.front_asked[slug]

    def prune_memory(self) -> None:
        """What the bot remembers per market or window, for windows long gone (audit 11-27: these only ever grew, a
        couple of thousand entries a day): markets swept, windows refused, "invalid token id" counts."""
        now = self.now()
        self.swept = {cid: at for cid, at in self.swept.items() if now - at < 86400}
        self.refused_at = {slug: at for slug, at in self.refused_at.items() if now - at < 86400}
        self.token_refusals = {slug: n for slug, n in self.token_refusals.items()
                               if (mk.parse_slug(slug) or ("", 0))[1] > now - 3600}
        self.stuck = {slug: st for slug, st in self.stuck.items() if slug in self.token_refusals}
        self.late_openings = {slug: said for slug, said in self.late_openings.items()
                              if (mk.parse_slug(slug) or ("", 0))[1] > now - 3600}
        self.pushed = {slug: at for slug, at in self.pushed.items() if (mk.parse_slug(slug) or ("", 0))[1] > now - PUSH_KEPT_S}
        self.push_spent &= self.pushed.keys()
        self.heard = {slug: v for slug, v in self.heard.items() if slug in self.pushed}
        self.firm_until = {slug: until for slug, until in self.firm_until.items() if until > now}

    def sweep(self) -> None:
        """Every listed window in range with a level to quote and not queued is queued (a hold that cleared, a level
        withdrawn, a deeper level now near, money back), the soonest first. Each market is checked against the balance
        on its own (the same balance backs every window) unless the exchange is seen checking the account's orders
        together (funds_shared: the orders in all within the balance, the soonest windows taking it first);
        PREOPEN_MAX_OPEN_USD, when set, caps the bot's orders in all, the soonest windows taking it first. The windows
        short of their room are told by why (why_short): a window changing its orders is not short of money."""
        if self.hold():
            self.budget_note = ""  # a hold is reported on its own
            return
        cap = self.cap_room()
        slots = self.slots()
        for slug in self.queued | self.placing:  # windows on their way: their share of the cap is spoken for
            if slug in self.listings:
                listing = self.listings[slug]
                levels = self.fit(self.wanted(listing), min(self.market_room(listing), cap), listing.coin)
                cap -= self.need_of(levels, listing.coin)
                if slots is not None and slug not in self.placing:   # a placing window's orders are counted already
                    slots -= 2 * len(levels)
        short: collections.Counter = collections.Counter()
        least: D | None = None   # of the windows short of money: the least the level they want first needs, both sides
        full = D(0)              # of the windows quoted in part: the most a window of their markets needs in full
        for t, coin in self.windows_in_range(self.now()):
            slug = mk.slug_of(coin, t)
            if slug not in self.listings or slug in self.queued or slug in self.placing or slug in self.timers:
                continue
            listing = self.listings[slug]
            wanted = self.wanted(listing)
            if not wanted:  # every level rests (nearly every window, nearly every sweep): its room is not worked
                continue    # out (11-25: more than half of a sweep's 37 ms at 2000 windows x 3 levels)
            levels = self.fit(wanted, min(self.market_room(listing), cap), coin)
            if levels and not self.within_slots(levels, slots):
                short["slots"] += 1
                continue
            levels = self.within_slots(levels, slots)
            if not levels:
                why = self.short_of(listing, wanted, cap) or "balance"
                if why == "balance":
                    why = self.why_short(listing, wanted)
                    if why == "balance":
                        need = 2 * self.ms(coin).levels[wanted[0]].usd
                        least = need if least is None else min(least, need)
                    elif why == "partial":
                        full = max(full, self.ms(coin).window_usd)
                short[why] += 1
                continue
            cap -= self.need_of(levels, coin)
            if slots is not None:
                slots -= 2 * len(levels)
            self.enqueue(slug)
        parts = []
        if short["slots"]:
            parts.append(f"{short['slots']} 场等挂单数（交易所的挂单数上限 {self.order_limit.get('limit')} 张，开场最近的先挂）")
        if short["cap"]:
            parts.append(f"{short['cap']} 场等挂单合计上限 PREOPEN_MAX_OPEN_USD=${self.s.max_open_usd}（开场最近的先挂）")
        if short["shared"]:
            parts.append(f"{short['shared']} 场等余额（交易所按整个账户核对余额：所有挂单合计不超过余额 ${self.balance or 0:.2f}，"
                         "开场最近的先挂）")
        balance = self.balance or D(0)
        if short["swap"]:   # not short of money: changing its orders (the old ones go, then the new ones rest)
            parts.append(f"{short['swap']} 场在换单：这一场的旧单撤完就挂新单（同一场新旧单加起来会超过余额，所以先撤后挂）")
        if short["others"]:
            parts.append(f"{short['others']} 场被同一场里别的挂单占了余额（账户里不是本程序挂的买单共 ${self.unmanaged_usd():.2f}，"
                         f"同一场的挂单合计不能超过余额 ${balance:.2f}）")
        if short["partial"]:
            parts.append(f"{short['partial']} 场只挂了前几档（一场挂满要 ${full:.2f}，余额 ${balance:.2f} 不够）：余额够了自动补挂深档，"
                         "想一直挂满就充值或减少深档份数")
        if short["balance"]:
            parts.append(f"{short['balance']} 场一档也挂不上：余额 ${balance:.2f}，一档就要 ${least or 0:.2f}")
        self.budget_note = "；".join(parts)

    def priority(self, slug: str) -> tuple[int, int, int]:
        """Windows in their opening's race first (the queue's front: racing, 12-17; a fresh listing alone before), then
        the soonest; a window refused since the CLOB last accepted an order goes after the others, so that another window
        tries first (a refusal that is the window's own is then told apart from the account's)."""
        listing = self.listings[slug]
        fresh = self.racing(listing)
        refused = self.refused_at.get(slug)
        later = 1 if refused is not None and refused >= self.accepted_at else 0
        return (later, 0 if fresh else 1, listing.start)

    def enqueue(self, slug: str) -> None:
        timer = self.timers.pop(slug, None)
        if timer is not None:   # queued now: the retry it was parked for would queue it again later (12-06: a window
            timer.cancel()      # read afresh after ten "invalid token id" went on with two 10 s retries, one every 5 s)
        if slug in self.queued or slug in self.placing or slug not in self.listings:
            return
        self.queued.add(slug)
        rank = self.priority(slug)
        self.queue.put_nowait((*rank, slug))
        if rank[:2] == (0, 0) and self.busy >= self.s.workers:
            self.rush()

    def rush(self) -> None:
        """A fresh window queued while every worker places another window (a settings change's re-placing, a restart, a
        crowd of markets opening): one more worker takes the queue's front (fresh windows first), at most RUSH_WORKERS
        at a time, so that a market's first order is signed and in the line at once instead of waiting for another
        window's requests to be answered (12-17 queue review). Nothing without a running loop, or while stopping."""
        if len(self.rushers) >= RUSH_WORKERS or self.stop.is_set() or self.stopping:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.rush_one(), name="worker-rush")
        self.rushers.add(task)
        task.add_done_callback(self.rushers.discard)

    async def rush_one(self) -> None:
        try:
            item = self.queue.get_nowait()
        except asyncio.QueueEmpty:   # a worker took it meanwhile
            return
        if tuple(item[:2]) != (0, 0):   # ...and the front is another window now: it waits for a worker
            self.queue.put_nowait(item)
            return
        slug = item[-1]
        self.queued.discard(slug)
        await self.process(slug)

    def park(self, slug: str, delay: float | None) -> None:
        if slug in self.timers or delay is None:
            return
        loop = asyncio.get_running_loop()
        self.timers[slug] = loop.call_later(max(0.05, delay), self.enqueue, slug)

    def stuck_text(self) -> str:
        """For 🩺: the windows the matching engine still does not know, watched (stuck_pass); "" without one."""
        now, names = self.now(), []
        for slug, st in self.stuck.items():
            if not (parsed := mk.parse_slug(slug)):
                continue
            opened = (self.openings.get(slug) or {}).get("opened")
            age = f"开放 {now - float(opened):.0f} 秒" if opened else f"盯了 {now - st['since']:.0f} 秒"
            names.append(f"{mk.window_name(*parsed)}（{age}，被拒 {self.token_refusals.get(slug, 0)} 次）")
        return ("⏳ 交易所还不认代币，每秒看一次盘口、别人的单一挂上就马上挂：" + "、".join(names)) if names else ""

    async def stuck_pass(self) -> float:
        """The windows still refused "invalid token id" after their fast tries (self.stuck): the two public books of
        each read; one whose book, empty at the last read (or this the first), holds orders now (someone's order
        rested: the matching engine knows the token) is queued at once, its 10 s retry dropped (enqueue). A window
        resting, or watched BOOK_WATCH_MAX_S, is watched no more. Returns the seconds to the next pass."""
        now = self.now()
        for slug in [s for s, st in self.stuck.items() if s not in self.token_refusals or now - st["since"] > BOOK_WATCH_MAX_S]:
            del self.stuck[slug]
        watched = [self.listings[slug] for slug in self.stuck if slug in self.listings]   # not one being read afresh
        if not watched:
            return BOOK_WATCH_S
        # the token the matching engine already knows (the side that rested) is not watched: its book empties when
        # that order is withdrawn and fills again, which said nothing of the other (audit 96203d7)
        tokens = [(listing, asset) for listing in watched for asset in (listing.up, listing.down)
                  if asset not in (self.stuck[listing.slug].get("known") or ())]
        gate = asyncio.Semaphore(BOOK_READS_AT_ONCE)

        async def book(asset: str) -> Any:
            async with gate:
                return await self.pub.book(asset)
        books = await asyncio.gather(*(book(asset) for _, asset in tokens), return_exceptions=True)
        wait = BOOK_WATCH_S
        empty: dict[str, dict[str, bool]] = collections.defaultdict(dict)
        for (listing, asset), book in zip(tokens, books):
            if isinstance(book, PublicThrottled):
                wait = max(wait, book.seconds)
            elif isinstance(book, BaseException):
                LOG.debug("盯盘口 %s：%s", listing.slug, book)
            else:
                empty[listing.slug][asset] = not (book and (book.get("bids") or book.get("asks")))
        for listing in watched:
            st, read = self.stuck.get(listing.slug), empty.get(listing.slug)
            if st is None or not read:
                continue
            before, st["empty"] = st["empty"] or {}, {**(st["empty"] or {}), **read}
            if any(not now_empty and before.get(asset, True) for asset, now_empty in read.items()):
                LOG.info("%s 盘口有人挂上了（交易所认这场的代币了）：马上挂", mk.window_name(listing.coin, listing.start))
                self.enqueue(listing.slug)
        return wait

    def wanted(self, listing: mk.Listing) -> list[int]:
        """The levels of a window to quote now: none past the new-order cutoff; not one already live or being
        withdrawn, one at its failures cap, or one refused for good; the deeper ones only near the start."""
        now, ms = self.now(), self.ms(listing.coin)
        if now > listing.start - ms.entry_s or listing.start > now + ms.ahead_s:
            return []
        if listing.coin not in self.s.coins or (not ms.quotes_weekend(listing.coin) and mk.on_weekend(listing.start)):
            return []
        if listing.maker_fee or listing.fee_unknown:  # makers would pay a fee on every fill (or might: not said), the
            return []                                  # pair's 2¢ margin gone; not quoted
        out = []
        for i, lv in enumerate(ms.levels):
            if i and ms.deep_ahead_s and listing.start - now > ms.deep_ahead_s:
                break
            if mk.level_problem(listing, lv.price, lv.shares):
                continue
            cur = self.current(listing.slug, i)
            if cur is not None and not self.requotable(cur):
                continue
            if self.failures(listing.slug, i) >= self.s.max_attempts:
                continue
            if self.unsure_ghost(listing.slug, i):
                continue
            out.append(i)
        return out

    def unsure_ghost(self, slug: str, level: int) -> bool:
        """Whether a send of this level that timed out (UNSURE_SENDS: judged refused, yet it may rest) is not settled
        yet: its hash is cancelled till the exchange says what became of it (ghost_pass, every SWEEP_EVERY_S), then what
        it bought is read (read_answered_ghosts). The level is not placed again meanwhile (12-17 review: placed again
        after the hold, a second order could rest beside the first till its cancel was answered; 12-17 audit 8d4d4fb:
        placed again once the cancel was answered, before the read, a first one that had filled was bought again in
        full). Read, the ghost is gone: nothing bought, the level is placed again at once; bought, its record is back,
        filled (restore_ghost), and the level is not quoted again. A read that fails is asked again (backing off), the
        level held till then, or till the window's new-order cutoff. The refusals said before any processing (a 429,
        the market not open yet) hold nothing: placed again as soon as they may."""
        for g in self.ghosts.values():
            if g.get("slug") != slug:
                continue
            rec = g.get("record") or {}
            if int(rec.get("level", -1)) == level and ((rec.get("orders") or {}).get(g.get("side")) or {}).get("code") in UNSURE_SENDS:
                return True
        return False

    def requotable(self, q: dict) -> bool:
        if q["phase"] in ("active", "closing"):
            return False
        if any(dnum(o.get("filled")) > 0 for o in q["orders"].values()):
            return False  # a window with a fill keeps its record: not quoted again
        if q.get("permanent"):
            return False
        wait = COUNTED_REQUOTE_S if q.get("counted") else FREE_REQUOTE_S
        return self.now() >= float(q.get("closed_at") or 0) + wait

    # ------------------------------------------------------------------ placement
    def on_new_market(self, slug: str, at: float = 0.0) -> None:
        """Polymarket announced a market on its public feed (feed.py). Others' orders rest on its book from that moment
        (12-15: the first 4-7 ms after it, at nearly every opening watched; the announcement itself 0.9-4 s after the
        CLOB's `ao`), so a window of ours waiting out its fixed wait after the opening goes now: queued at once, its
        timer dropped, unless it waits out what the exchange said or an error (Hold.firm). The feed announces every
        market on Polymarket: only a window of one of this bot's markets, spelt as the exchange spells it, starting
        within PUSH_AHEAD_S and not started, is taken; each once (12-16: other spellings of one window, and starts
        years ahead, were each kept, as long as they were ahead)."""
        parsed = mk.parse_slug(slug)
        if not parsed or parsed[0] not in self.s.coins or slug in self.pushed or slug != mk.slug_of(*parsed):
            return
        now = self.now()
        if not now < parsed[1] <= now + PUSH_AHEAD_S:
            return
        self.pushed[slug] = now
        delay = time.time() - at if at > 0 else None   # as the feed measures it (its own time, the machine's clock)
        self.heard[slug] = (time.monotonic(), delay if delay is not None and -5 < delay < 60 else None)
        listing = self.listings.get(slug)
        if listing is None:
            self.look_up_announced(slug, now)
        if listing is not None and listing.opened:
            self.push_lags.append(now - listing.opened)
        o = self.openings.get(slug)
        if o is not None and "push" not in o:
            o["push"] = round(now - float(o["opened"]), 1)
        first = self.current(slug, 0)
        if first is not None and first.get("opened") and first.get("placed") and not first.get("pushed") \
                and now - float(first["placed"]) < PUSH_EARLY_S:
            first["pushed"] = now   # its first level rested shortly before the announcement: on record, for the journal
            self.save(first)
        if self.s.open_push and self.firm_until.get(slug, 0.0) <= now:
            self.enqueue(slug)

    def look_up_announced(self, slug: str, now: float) -> None:
        """An announced window of ours that no scan has found (a market with trading hours after a weekend or a
        holiday, the first day after a restart; a listing late past the scans' watch): read at once by the direct path,
        then taken as any fresh listing, its first order without the fixed wait (the announcement is heard). Only a
        window in its market's range and not set aside; nothing while stopping. At most LOOKUPS_10S in 10 s: the rest
        are found by the scans, their first order without the fixed wait all the same (on_new_market kept them)."""
        key, start = mk.parse_slug(slug)
        if self.stop.is_set() or self.stopping or slug in self.skipped \
                or not mk.in_range(start, now, self.ms(key), key):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:   # no loop (a test calling this by hand): the scans find it
            return
        while self.lookup_times and now - self.lookup_times[0] >= 10:
            self.lookup_times.popleft()
        if len(self.lookup_times) >= LOOKUPS_10S:
            if now - self.lookups_capped_at >= 10:
                self.lookups_capped_at = now
                LOG.warning("交易所 10 秒内广播了 %d 个以上扫描还没找到的新市场：先读这 %d 个，其余等扫描找到", LOOKUPS_10S, LOOKUPS_10S)
            return
        self.lookup_times.append(now)
        task = loop.create_task(self.read_announced(slug))
        self.lookups.add(task)
        task.add_done_callback(self.lookups.discard)

    async def read_announced(self, slug: str) -> None:
        try:
            got = await self.pub.markets([slug])
        except PublicThrottled as t:
            self.problem(f"公共接口限流：{t}", key="public-429")
            return
        except Exception as error:   # the scans find it
            LOG.debug("广播的新市场 %s 没读到：%s", slug, error)
            return
        if not (self.stop.is_set() or self.stopping) and self.take([slug], got):
            LOG.info("交易所广播的 %s 扫描还没找到，读到后挂单", slug)

    def announced(self, listing: mk.Listing) -> bool:
        """Whether Polymarket's announcement of the window's market sends its first order without the fixed wait: the
        feed on, the announcement heard, not used up by a request that went after it and was refused as not ready,
        and heard no earlier than PUSH_EARLY_S before the opening was seen."""
        at = self.pushed.get(listing.slug)
        return (self.s.open_push and at is not None and listing.slug not in self.push_spent
                and (not listing.opened or at >= listing.opened - PUSH_EARLY_S))

    async def worker(self) -> None:
        while not self.stop.is_set():
            *_, slug = await self.queue.get()
            self.queued.discard(slug)
            self.busy += 1
            try:
                await self.process(slug)
            finally:
                self.busy -= 1

    def racing(self, listing: mk.Listing) -> bool:
        """Whether a window is in its opening's race for the queue: its market listed, seen open or announced less than
        ARM_FRESH_S ago. Its first level then goes before every other request waiting (OrderSpec.fresh)."""
        now = self.now()
        return any(t and now - float(t) < ARM_FRESH_S for t in (listing.created, listing.opened, self.pushed.get(listing.slug)))

    def on_clob(self, slug: str) -> bool:
        """Whether the matching engine has taken an order of this window (any level, any attempt): its tokens known."""
        return any(o.get("id") for q in self.quotes_of(slug) for o in q["orders"].values())

    async def process(self, slug: str) -> Hold | None:
        """One queued window: placed, or held (parked for a retry, or left to the sweep)."""
        if slug in self.placing:
            return None
        self.placing.add(slug)
        try:
            hold = await self.place_window(slug)
        except Exception as error:
            LOG.exception("挂单出错 %s", slug)
            self.problem(f"挂单出错 {slug}：{error}", key="place-error")
            hold = Hold(str(error), ERROR_RETRY_S, firm=True)
        finally:
            self.placing.discard(slug)
        if hold is not None:
            self.hold_note = hold.reason
            self.park(slug, hold.retry)
            if hold.firm and hold.retry is not None:   # an announcement meanwhile does not send it before (12-16: one
                self.firm_until[slug] = self.now() + hold.retry   # did, inside a backoff the exchange had named)
        return hold

    async def place_window(self, slug: str) -> Hold | None:
        listing = self.listings.get(slug)
        if listing is None:
            return None
        levels = self.wanted(listing)
        if not levels:
            return None
        if why := self.hold():
            return Hold(why, self.hold_retry())
        if listing.version == "v2" and (why := self.v2_blocked()):  # V2 alone waits; the CTF markets go on
            self.v2_warn(f"{mk.window_name(listing.coin, listing.start)} 是 V2 市场，没挂：{V2_HELP}")
            return Hold(why, HOLD_RETRY_S * 12)
        if not listing.accepting:
            age = self.now() - (listing.created or listing.seen)
            if age >= ARM_IDLE_S:  # long listed and still shut: read within one rate over all such listings
                if self.now() < self.idle_ask_at:
                    return Hold("市场还没开放下单", ARM_IDLE_RETRY_S)
                self.idle_ask_at = self.now() + 1 / ARM_IDLE_RATE
            try:
                accepting = await self.pub.accepting(listing.condition_id)
            except PublicThrottled as t:
                return Hold(f"公共接口限流（{t}）", t.seconds)
            except Exception as error:
                LOG.debug("accepting %s: %s", slug, error)
                accepting = None
            if not accepting:
                retry = (ARM_IDLE_RETRY_S if age >= ARM_IDLE_S else HOLD_RETRY_S if age >= ARM_FRESH_S
                         else ARM_RETRY_S if age < ARM_FAST_UNTIL_S else ARM_SLOW_S)
                return Hold("市场还没开放下单", retry)
            listing.accepting = True
            listing.opened = self.last_opened = self.now()
            levels = self.wanted(listing)  # judged again after the await
            if not levels:
                return None
            if why := self.hold():
                return Hold(why, self.hold_retry())
        settle = listing.opened + self.open_delay(listing) - self.now()
        if listing.opened and settle > 0 and not self.announced(listing):
            # Polymarket has not announced the market yet (on_new_market sends it then), or the feed is off or down:
            # the fixed wait
            return Hold("市场刚开放：等交易所广播新市场（或等满固定秒数）再发第一张单", settle)
        opened_ago = self.now() - listing.opened if listing.opened else None
        if opened_ago is not None and opened_ago < DEEP_AFTER_OPEN_S and len(self.ms(listing.coin).levels) > 1:
            if levels[0] != 0:  # the nearest level rests: the deeper ones once the opening's rush is over
                return Hold(f"深档在市场开放 {DEEP_AFTER_OPEN_S} 秒后再挂（开放那一刻只抢第一档）", DEEP_AFTER_OPEN_S - opened_ago)
            levels = levels[:1]
        # from here to the records' save nothing awaits: the budget check and the reservation are one step (the seven
        # coins' fresh listings open together and must not all pass against the same reservation)
        fitting = self.fit(levels, min(self.market_room(listing), self.cap_room()), listing.coin)
        if not fitting:
            return Hold(self.budget_problem(listing, levels), None)
        room = self.within_slots(fitting, self.slots())
        if not room:
            return Hold(f"挂单数到了交易所的上限（{self.order_limit.get('limit')} 张）：前面的场次撤单后再挂", None)
        fitting = room
        if len(fitting) < len(levels):
            LOG.info("%s 余额只放得下前 %d 档（共要挂 %d 档）", slug, len(fitting), len(levels))
        levels = fitting
        now, ms = self.now(), self.ms(listing.coin)
        if now > listing.start - ms.entry_s:
            return None
        quotes, specs = [], []
        fresh = self.racing(listing)   # its first level ahead of the other requests waiting; and, when the market may not
        unsure = fresh and not self.announced(listing) and not self.on_clob(slug)   # be known yet, in a request alone
        for i in levels:
            lv = ms.levels[i]
            prev = self.current(slug, i, any_account=True)   # numbered past the other account's records: keys stay unique
            attempt = int(prev["attempt"]) + 1 if prev else 0
            q = {
                "key": quote_key(slug, i, attempt), "slug": slug, "coin": listing.coin, "start": listing.start, "level": i,
                "attempt": attempt, "price": str(lv.price), "shares": str(lv.shares), "expiration": self.expiration(listing.start, listing.coin),
                "condition_id": listing.condition_id, "market_id": listing.market_id, "neg_risk": listing.neg_risk,
                "version": listing.version, "listed": listing.created, "seen": listing.seen, "created": now, "phase": "active", "reason": "",
                "orders": {side: {"asset": listing.asset(side), "state": "placing", "id": "", "hash": "", "salt": 0,
                                  "filled": "0", "error": "", "sent": now} for side in mk.SIDES},
            }
            quotes.append(q)
            for side in mk.SIDES:
                specs.append(OrderSpec(ref=f"{q['key']}/{side}", asset=listing.asset(side), price=lv.price, size=lv.shares,
                                       expiration=q["expiration"], neg_risk=listing.neg_risk, market=listing.condition_id,
                                       level=i, fresh=fresh and i == 0, unsure=unsure))
        try:
            self.save(*quotes, strict=True)  # durable before anything is signed: not written, nothing is sent
        except (sqlite3.Error, OSError):
            for q in quotes:  # never signed: dropped from memory too (kept, its "placing" orders would look sent)
                self.unsaved.pop(q["key"], None)
                self.ledger.rows.pop(q["key"], None)
                self.by_slug[q["slug"]].discard(q["key"])
                self.open_keys.discard(q["key"])
            return Hold(f"账本写不进去（{self.write_error}），暂停新挂", HOLD_RETRY_S)
        self.attempted[listing.condition_id] = (slug, listing.start)
        self.x.prime(listing)
        refs = {f"{q['key']}/{side}": (q, side) for q in quotes for side in mk.SIDES}
        written = False

        def on_signed(hashes: list[tuple[str, str, int]]) -> None:
            """Signed, not sent yet: the hashes (the orders' ids to be) are durable before the first byte goes out."""
            nonlocal written
            touched: dict[str, dict] = {}
            for ref, h, salt in hashes:
                if ref in refs:
                    q, side = refs[ref]
                    q["orders"][side].update(hash=h, salt=int(salt))
                    touched[q["key"]] = q
            self.save(*touched.values(), strict=True)  # raised when not written: place() then sends nothing
            written = True
        asked = time.monotonic()
        try:
            results = await self.x.place(specs, on_signed=on_signed)
        except Exception as error:  # the adapter raised: sent or not is known by whether the hashes were written
            LOG.exception("下单请求异常 %s", slug)
            status = "unknown" if written else "not_sent"   # not written: not a byte sent, nothing to cancel by hash
            results = [Placed(spec.ref, status, code="exception", message=str(error), sent=written) for spec in specs]
            # (audit 96203d7: taken for sent, each order was cancelled and read by its hash as a ghost)
        by_ref = {r.ref: r for r in results}
        done = self.now()
        hold: Hold | None = None
        # a 429 in a market's opening rush: waited out and counted, not said (OPENING_RUSH_S)
        rush = any(r.code == "rate_limited" and r.wait > 0 for r in results) and self.opening_rush()
        first = [by_ref.get(f"{q['key']}/{side}") for q in quotes if int(q["level"]) == 0 for side in mk.SIDES]
        if first and all(first):  # the nearest level's request, for the opening's timeline
            bad = next((r for r in first if r.status != "open"), None)
            self.note_opening(listing, now, done, "挂上" if bad is None else
                              f"429 等{bad.wait:g}秒" if bad.code == "rate_limited" else
                              {"token_not_ready": "不认代币", "market_not_ready": "没开放", "not_enough_balance": "余额不足"}.get(
                                  bad.code, bad.code or bad.status) + (f" 等{bad.wait:g}秒" if bad.wait > 0 else ""),
                              self.timing(slug, asked, first))
            self.opening_watch(listing, bad is None, done)
            if bad is None:
                self.read_queue(listing, next(q for q in quotes if int(q["level"]) == 0), done)
        waits = [r.wait for r in results if r.wait > 0]
        token_counted = False   # "invalid token id": once a request, however many levels were in it
        limit_hit: str | None = None   # "open order limit reached": learnt once the request's answers are all applied
        for q in quotes:
            answers = {side: by_ref.get(f"{q['key']}/{side}") for side in mk.SIDES}
            # one side rested and the other's token is unknown yet: the count of refusals is not reset by the rest
            # (it was, and the window was placed, half rested and withdrawn every 2 s, never reaching the slow retry or
            # the book watch; audit 12-07): the slow retry and the watch at once, its known token's book left out
            half = [side for side, r in answers.items() if r is not None and r.status == "open"] \
                if any(r is not None and r.code == "token_not_ready" for r in answers.values()) else []
            for side in mk.SIDES:
                r = answers[side] or Placed("", "unknown", code="missing", message="没有应答")
                self.apply_placed(q, side, r, done)
                if r.status == "open":
                    self.accepted_at, self.refused_streak = done, 0
                    if self.pause_since:
                        self.orders_taken(done)
                elif r.status in ("rejected", "not_sent") and r.code:
                    self.last_refusal = (done, r.code, r.message)
                if r.wait > 0 and not r.alone:   # one order's own "timed out" holds its window alone (below)
                    said = not (rush and r.code == "rate_limited")
                    self.set_cooldown(self.cooldown_text(r) + (self.limited_why() if said and r.code == "rate_limited" else ""),
                                      r.wait, say=said, code=r.code, echo=not r.sent)
                if r.code == "market_not_ready":
                    listing.accepting = False
                    if (at := self.pushed.get(slug)) is not None and at <= now:
                        # announced, and a request sent after it still not ready: the announcement is used up, its
                        # fixed wait again, not a try every 0.2 s. Kept, not forgotten (12-16: forgotten, the same
                        # announcement said again was taken again, a request each time; and one heard while the
                        # request was out was lost)
                        self.push_spent.add(slug)
                    hold = longer(hold, Hold("市场还没开放下单", ARM_RETRY_S))
                if r.code == "token_not_ready" and not token_counted:  # once a request: its orders were sent together
                    token_counted = True
                    again, fast = ((TOKEN_RETRY_V2_S, TOKEN_FAST_TRIES_V2) if listing.version == "v2"
                                   else (TOKEN_RETRY_S, TOKEN_FAST_TRIES))
                    before = self.token_refusals.get(slug, 0)
                    tries = self.token_refusals[slug] = max(before + 1, fast) if half else before + 1
                    slow = tries >= fast
                    pushed = self.pushed.get(slug) if listing.version == "v2" and self.announced(listing) else None
                    if pushed is not None and tries == 1 and not slow:   # announced: once more soon (TOKEN_RETRY_PUSHED_S)
                        again = WAIT_MARGIN_S if pushed > now else TOKEN_RETRY_PUSHED_S
                    hold = longer(hold, Hold(("交易所撮合引擎只认这一场的一个代币（另一边 invalid token id），这一场 " if half else
                                 "交易所撮合引擎还不认这个代币（刚开放的市场常见），这一场 ")
                                + (f"{TOKEN_SLOW_RETRY_S:g} 秒后再挂" if slow else f"{again:g} 秒后再挂")
                                + ("，盘口一有别人的单就马上挂" if before < fast <= tries or slug in self.stuck else ""),
                                TOKEN_SLOW_RETRY_S if slow else again))
                    if before < fast <= tries:  # its tokens may have changed: the listing read afresh. Kept for /check,
                        # not sent: a window still not resting a minute on is (opening_watch). Its books watched from now
                        # (stuck_pass); the token already known (the side that rested) is not what is waited for
                        self.stuck[slug] = {"since": done, "empty": {listing.asset(h): False for h in half} or None,
                                            "known": [listing.asset(h) for h in half]}
                        self.listings.pop(slug, None)
                        self.problem(f"{mk.window_name(listing.coin, listing.start)} " +
                                     (f"只挂上了{'、'.join(mk.SIDES_CN[h] for h in half)}方，另一边 invalid token id：" if half
                                      else f"连续 {tries} 次 invalid token id：") + "重新读一遍这一场的市场信息再挂")
                if r.code == "not_enough_balance" and listing.version == "v2" and \
                        not (getattr(self.x, "v2_allowance", None) or 0) >= self.ms(listing.coin).window_usd and \
                        not BALANCE_NUMBERS.search(r.message or ""):
                    # a V2 market refused while ExchangeV3's allowance is not known granted: the V2 approval, most likely
                    # (11-22: the CTF approvals do not cover V2). Only the V2 markets wait; the others go on. Not when
                    # the words give the balance and what was needed (NEX's balance refusal): that is the balance, held
                    # and learnt from as below (audit f5e3843: taken for the approval, the V2 markets waited ten
                    # minutes said unapproved, and the account checked as one was never learnt from them)
                    self.v2_hold_until = max(self.v2_hold_until, self.now() + V2_HOLD_S)  # the allowances read afresh
                    # at the next account pass (account_once); the balance's age untouched, or every placement waits
                    hold = longer(hold, Hold("V2 市场还没授权：" + V2_HELP, V2_HOLD_S))
                    self.v2_warn(f"交易所拒了 V2 市场 {mk.window_name(listing.coin, listing.start)} 的单（余额或授权不足）："
                                 + V2_HELP)
                elif r.code == "not_enough_balance":
                    hold = longer(hold, Hold("余额或授权不足（交易所拒单）", None))
                    self.learn_funds(q, r.message)
                    self.hold_balance("交易所拒单：余额或授权不足（到 Polymarket 核对 pUSD 余额和交易授权）")
                elif r.code == "not_enough_allowance":
                    hold = longer(hold, self.allowance_refused(listing, r.message))
                elif r.code == "open_order_limit":
                    limit_hit = r.message
                    hold = longer(hold, Hold("挂单数到了交易所的上限", None))
            if q["phase"] != "active" and all(o["state"] == "not_sent" and o.get("code") == "withdrawn"
                                              for o in q["orders"].values()):
                # withdrawn while its orders waited, and not one of them sent (still_quoted): no refusal, nothing to
                # cancel. Withdrawn by hand it stays, closing, so the window is not quoted again (its mark); the next
                # reconcile pass closes it. Withdrawn for any other reason it is dropped as one never placed: the window
                # is placed afresh if still wanted (new settings: at the new price)
                if q.get("manual"):
                    self.save(q)
                else:
                    self.forget(q)
                continue
            states = {o["state"] for o in q["orders"].values()}
            codes = [o.get("code", "") for o in q["orders"].values() if o["state"] != "open"]
            account = [c for c in codes if c in ACCOUNT_REFUSALS or unrecognised(c)]
            refused = next((by_ref.get(f"{q['key']}/{side}") for side in mk.SIDES
                            if (by_ref.get(f"{q['key']}/{side}") or Placed("", "")).status in ("rejected", "not_sent")
                            and (by_ref.get(f"{q['key']}/{side}") or Placed("", "")).code), None)
            if refused is not None and refused.code != "withdrawn":   # kept back by the bot itself (still_quoted, on a
                # record still active: paused, stopping or blocked as it was to go), not refused: not in /rejects
                self.log_refusal(listing, q, refused, done, rush=rush and refused.code == "rate_limited")
            if states <= {"not_sent", "rejected"} and all(retryable(c) for c in codes):
                prev = self.refused_at.get(slug)
                words = next((c for c in codes if unrecognised(c)), "")
                if words and prev is not None and self.accepted_at > prev and not any(
                        when > prev and other != slug and code == words for when, other, code in self.recent_refusals):
                    # refused again in words not recognised, while other windows' orders were accepted since its last
                    # refusal and none of them was refused so: the window's own (counted, as a refusal about its order).
                    # A side judged refused before processing is cancelled by its hash as below (audit 12-08: closed
                    # first, it was not)
                    if self.ghost_sent(q):
                        self.keep_ghosts()
                    self.refused_at.pop(slug, None)
                    self.close(q, "交易所只拒这一场：" + "；".join(f"{mk.SIDES_CN[s]} {o.get('code', '')} {clip(o['error'], 80)}".strip()
                                                         for s, o in q["orders"].items()), free=False, save=False)
                    self.save(q)
                    self.problem(f"{mk.window_name(q['coin'], q['start'])} 被交易所单独拒单（{codes[0]}），这一场计一次失败",
                                 key="refused-window")
                    continue
                # nothing rests and nothing was the window's own doing (not ready yet, the balance, a rate limit, an
                # exchange rule, words not recognised): no record, no attempt used; the window is placed afresh
                # (re-armed at once when the market was not ready). A send judged refused before processing is
                # cancelled by its hash all the same, should the refusal have been misread: nothing the bot signed is
                # ever left on the book unmanaged.
                if self.ghost_sent(q):
                    self.keep_ghosts()
                if q.get("manual"):
                    # withdrawn by hand while its request was out (the answer a 429, say): the record stays, closing,
                    # with its mark, as when its orders were never sent (above); forgotten, the window was quoted again
                    self.save(q)
                else:
                    self.forget(q)
                if account:  # the account's refusal: everything waits (escalating), nothing is struck off
                    self.refused_at[slug] = done
                    self.recent_refusals.append((done, slug, account[0]))
                    self.refuse(account[0], next((o["error"] for o in q["orders"].values() if o.get("code") == account[0]), ""))
                    hold = longer(hold, Hold(f"交易所拒单（{account[0]}）", None))
                fallback = Hold(next((o["error"] for o in q["orders"].values() if o["error"]), "没发出"),
                                max(waits) + WAIT_MARGIN_S if waits else HOLD_RETRY_S, firm=bool(waits))  # the exchange
                                                                                                          # said how long
                # a wait the exchange named is kept whole; the plain retry does not lengthen a sooner one said above for
                # this very reason (the market not open yet: again in 0.2 s; a V2 token not known yet: in 2 s)
                hold = longer(hold, fallback) if waits else (hold or fallback)
                continue
            if states == {"open"}:
                self.rested(q, listing, done)
                self.token_refusals.pop(slug, None)   # both its tokens known: the count of refusals starts again
                self.stuck.pop(slug, None)
            elif states <= {"open", "unknown"}:
                pass  # the lost answers are looked for by their hashes; withdrawn if not found within UNKNOWN_GRACE_S
            else:
                # a side judged refused before processing, the other resting: cancelled by its hash all the same, as
                # when both are (it was left alone: a misread refusal's order rested unwatched; audit 12-07)
                if self.ghost_sent(q):
                    self.keep_ghosts()
                alone = [a for a in answers.values() if a is not None and a.alone and a.wait > 0]
                if alone:   # its order "timed out" alone: the window (not the account) waits the backoff out
                    hold = longer(hold, Hold(alone[0].message, max(a.wait for a in alone) + WAIT_MARGIN_S, firm=True))
                codes = [o.get("code", "") for o in q["orders"].values() if o["state"] != "open"]
                self.close(q, "单边没挂上：" + "；".join(f"{mk.SIDES_CN[s]} {o['state']} {o.get('code', '')} {clip(o['error'], 80)}".strip()
                                                    for s, o in q["orders"].items() if o["state"] != "open"),
                           free=all(retryable(c) for c in codes), save=False)
                if account:
                    self.refused_at[slug] = done
                    self.recent_refusals.append((done, slug, account[0]))
                    self.refuse(account[0], next((o["error"] for o in q["orders"].values() if o.get("code") == account[0]), ""))
            self.save(q)
            for side, o in q["orders"].items():
                if o["state"] in ("rejected", "unknown") and not retryable(str(o.get("code") or "")):
                    self.problem(f"{mk.window_name(q['coin'], q['start'])} {mk.SIDES_CN[side]} {o['state']}：{o.get('code')} {clip(o['error'], 120)}",
                                 key=f"reject-{o.get('code')}")
        if limit_hit is not None:
            self.learn_order_limit(limit_hit)
        return hold

    def still_quoted(self, ref: str) -> bool:
        """Whether an order waiting to be sent (`ref`: its record's key / side) is still wanted: its record active. One
        withdrawn meanwhile (by hand, new settings, the risk limits, its cancel time), or gone, is not sent. Nor one
        whose cancel time has come, or that a risk limit reached withdraws, before the cancel pass got to it (it runs a
        second apart at most, and a slow one later still: 12-17, such an order went out and rested until the pass):
        its record is closed here as the pass would close it (at its cancel time: cancel_due), and the answer handled
        as for any record withdrawn while its orders waited. Nothing goes while stopping, paused or blocked (12-17
        audit 8d4d4fb: those drop what waits as they begin, drop_unsent; this too, should one ever come first)."""
        if self.stopping or self.paused or self.blocked:
            return False
        q = self.ledger.rows.get(ref.rpartition("/")[0])
        if q is None or q["phase"] != "active":
            return False
        cancel_at = q["start"] - self.ms(q["coin"]).cancel_s
        if self.now() >= cancel_at:
            q["cancel_due"] = cancel_at
            self.close(q, "到点撤单", free=True, save=False)
            return False
        why = self.risk_hold()
        if why and any(r is q for r in self.risk_withdrawals(q["slug"])):
            self.close(q, "风控：" + why.split("：")[0], free=True, save=False)
            return False
        return True

    def ghost_sent(self, q: dict) -> bool:
        """Every side of a record judged refused before processing and sent (not a byte of an order a stop or an earlier
        batch's refusal kept back went out: nothing of it can rest; audit 12-08) is ghosted. True if any was."""
        sides = [side for side, o in q["orders"].items() if o["state"] == "not_sent" and o.get("hash") and not o.get("unsent")]
        for side in sides:
            self.ghost(q, side)
        return bool(sides)

    def ghost(self, q: dict, side: str) -> None:
        """A send judged refused before processing: its hash cancelled all the same until answered (ghost_pass), the
        record kept with it, restored if it filled after all. The record's other side is left out of the copy unless
        it too was not sent: a side that rested is the record's own (restored twice, it would be counted twice)."""
        rec = json.loads(json.dumps(q))
        for other, o in rec["orders"].items():
            if other != side and o.get("state") not in ("not_sent", "rejected"):
                rec["orders"][other] = {"asset": o.get("asset", ""), "state": "not_sent", "id": "", "hash": "", "salt": 0,
                                        "filled": "0", "error": "", "note": "这一边在原记录里"}
        self.ghosts[q["orders"][side]["hash"]] = {"start": int(q["start"]), "slug": q["slug"], "side": side,
                                                  "price": str(q["price"]), "shares": str(q["shares"]), "record": rec}

    def rested(self, q: dict, listing: mk.Listing | None, at: float) -> None:
        """Both sides of a record are on the book: when, and how long after the listing and the opening."""
        if q.get("placed"):
            return
        q["placed"] = at
        if q.get("listed") and at - float(q["listed"]) < ARM_FRESH_S:  # a fresh listing (not a backlog's)
            self.place_lags.append(at - float(q["listed"]))
        if listing is not None and listing.opened and at - listing.opened < 60:
            q["opened"] = listing.opened
            self.open_lags.append(at - listing.opened)
            pushed = self.pushed.get(q["slug"])   # Polymarket's announcement of the market was heard: the journal tells
            if pushed is not None and pushed >= listing.opened - PUSH_EARLY_S:   # how long after it the order rested
                q["pushed"] = pushed                                             # (one heard later: on_new_market)

    def apply_placed(self, q: dict, side: str, r: Placed, at: float) -> None:
        o = q["orders"][side]
        if o["state"] != "placing":  # judged meanwhile (cannot happen while its window is in `placing`): never revived
            if r.status == "open" and r.order_id and not (o["state"] == "gone" and o.get("id") == r.order_id):
                self.strays.add(r.order_id)
                self.stray_until[r.order_id] = float(q["expiration"]) + EXPIRED_MARGIN_S
                self.problem(f"{q['key']} {side} 的应答来得太晚，已撤掉它挂上的单 {r.order_id}", key="stray")
            return
        o.update(hash=r.hash or o.get("hash") or "", salt=r.salt or o.get("salt") or 0, code=r.code, error=clip(r.message or "", 300), sent=at)
        if r.sent:
            o.pop("unsent", None)
        else:
            o["unsent"] = True
        if o["hash"]:
            self.by_hash[o["hash"]] = (q["key"], side)
        if r.status == "open":
            o.update(state="open", id=r.order_id, filled=str(r.matched))
            self.by_id[r.order_id] = (q["key"], side)
            if r.hash and self.x.live:
                self.learn_id_is_hash(r.order_id.lower() == r.hash.lower())
        elif r.status in ("rejected", "not_sent"):
            o["state"] = r.status
            if r.status == "not_sent" and r.code in UNSURE_SENDS and r.sent and not o["hash"]:
                # judged refused yet it may rest, and no hash to cancel and read it by (order_hash failed): kept on its
                # record, unknown, looked for in the open orders by its look, its level held (12-17 audit 8d4d4fb:
                # ghost_sent passed it over, the record was dropped and the level quoted again beside it)
                o.update(state="unknown", unknown_at=at)
        else:  # unknown (or an answer this code does not know): looked for by its hash
            o.update(state="unknown", unknown_at=at)

    # ------------------------------------------------------------------ withdrawal
    def close(self, q: dict, reason: str, free: bool, save: bool = True) -> None:
        if q["phase"] not in ("active",) or self.blocked:  # another account's records are left as they are
            return
        q["phase"] = "closing"
        q["reason"] = reason
        q["closing_at"] = self.now()
        q["counted"] = not free
        if save:
            self.save(q)

    def close_all(self, reason: str) -> int:
        if self.blocked:
            return 0
        closed = []
        for q in self.open_quotes():
            if q["phase"] == "active":
                self.close(q, reason, free=True, save=False)
                closed.append(q)
        if closed:
            self.save(*closed)   # one write for all (one a record: a pause's cancels waited for each; audit 12-07)
        return len(closed)

    async def cancel_pass(self, sweep_all: bool = False) -> None:
        """Withdraw what is due: each record at its cancel time (or paused) closes; its open orders are cancelled by id
        and an order of unknown state by its hash (an order the bot lost track of is still its own, and cannot outlive
        the start), the soonest windows first. Only orders the bot signed are touched; with PREOPEN_KEY_EXCLUSIVE=on
        each window's market is also swept once at its cancel time (cancel-market-orders: every order of the key).
        The orders due go out first, before the stray and ghost cancels and their reads (12-05: those went first, so a
        slow read could hold the due cancels back). A record closed at its cancel time keeps that time (cancel_due), so
        how late its cancel was confirmed is known; the next cancel time (or failed cancel's retry) is noted for the
        loop to wake at (next_cancel_at)."""
        self.next_cancel_at = nxt = float("inf")
        if self.blocked:
            return
        now = self.now()
        self.risk_pass()
        due: list[tuple[dict, str]] = []
        sweep: dict[str, dict] = {}
        exclusive = self.s.key_exclusive
        closed: list[dict] = []
        for q in self.open_quotes():
            cancel_at = q["start"] - self.ms(q["coin"]).cancel_s
            at_cancel = now >= cancel_at
            if q["phase"] == "active":
                if at_cancel:
                    q["cancel_due"] = cancel_at
                    self.close(q, "到点撤单", free=True, save=False)
                elif self.paused:
                    self.close(q, "暂停", free=True, save=False)
                else:
                    nxt = min(nxt, cancel_at)
                    continue
                closed.append(q)
            if q["phase"] not in ("closing", "closed"):
                continue
            if q["phase"] == "closing":
                for side, o in q["orders"].items():
                    if o["state"] == "gone" and o.get("off_list") and at_cancel and o.get("id") \
                            and not o.get("gone_cancel") and now < float(q["expiration"]) + EXPIRED_MARGIN_S:
                        # judged off the book by the lists (two without it), its final record not read yet: cancelled
                        # at its cancel time all the same. Lists read page by page while orders come and go can
                        # leave one out that rests (audit 96203d7: its reads failing past the cancel time, it rested on).
                        # Asked every SPRINT_S till the CLOB answers for it (mark_cancelled: gone_cancel), whatever its
                        # reads' backoff (retry). Audit f5e3843: marked done before it was sent, one 429 or 502 on
                        # that request and it was never asked again
                        if now >= float(o.get("gone_asked") or 0) + SPRINT_S and o["id"] not in self.canceling:
                            o["gone_asked"] = now
                            due.append((q, side))
                        continue
                    if now < float(o.get("retry") or 0):
                        nxt = min(nxt, float(o["retry"]))
                        continue
                    if (o.get("id") or o.get("hash")) in self.canceling:   # its cancel in flight (another pass's)
                        continue
                    if o["state"] == "open":
                        if now >= float(q["expiration"]) + EXPIRED_MARGIN_S:
                            # past its signed expiry it rests nowhere: still asked, an answer saying it is off the book
                            # (paper: the cancel is what takes it off), but once in RETRY_MAX_S (audit f5e3843: refused
                            # in other words, it was asked every SPRINT_S till the lists left it out)
                            if now < float(o.get("expired_ask") or 0) + RETRY_MAX_S:
                                continue
                            o["expired_ask"] = now
                        due.append((q, side))
                    elif o["state"] in UNSURE and q["slug"] not in self.placing and now < float(q["expiration"]) + EXPIRED_MARGIN_S:
                        if o.get("hash") and self.id_is_hash is not False:
                            due.append((q, side))
                        elif exclusive and (at_cancel or sweep_all) and now < q["start"]:
                            sweep[q["condition_id"]] = q
            if exclusive and at_cancel and now < q["start"] and not q.get("swept"):
                sweep.setdefault(q["condition_id"], q)
        if exclusive:
            for cid, (slug, start) in list(self.attempted.items()):  # a market an order was sent to, record or not
                if now >= start:
                    del self.attempted[cid]
                elif now >= start - self.ms((mk.parse_slug(slug) or ("", 0))[0]).cancel_s \
                        and not any(p.get("swept") and not p.get("foreign") for p in self.quotes_of(slug)):
                    sweep.setdefault(cid, {"slug": slug, "condition_id": cid})
        else:
            self.attempted.clear()
        if closed:   # one write for the records closed now (one each held the due cancels back; audit 12-07)
            self.save(*closed)
        if due:
            # the soonest windows first, and in a window the first level first: many levels due at one instant leave
            # the cancel bucket in several chunks a second or more apart, the nearest price (the likeliest to be taken)
            # in the first (12-08: up to 19 deeper levels)
            due.sort(key=lambda d: (d[0]["start"], int(d[0]["level"])))
            # the orders at their cancel time alone and first; the ones withdrawn early (a settings change, a risk stop,
            # a pause) a second of the cancel bucket a pass, the rest at the next pass a second later. Audit 96203d7:
            # all in one call, 4,900 orders (the 12-05 weekend switch) held every cancel back for about 80 s, a window
            # falling due meanwhile cancelled a minute late, and none of them marked cancelled till the end. A
            # withdrawal's too (sweep_all: the exit, a switch to paper, 🛑): its passes come a second apart, and it
            # stops at its deadline (audit f5e3843: in one call, some 14,600 orders at the exit took four minutes,
            # past the deadline and Railway's SIGKILL 60 s after the SIGTERM, none of them marked cancelled by then)
            urgent = [d for d in due if now >= d[0]["start"] - self.ms(d[0]["coin"]).cancel_s]
            early = [d for d in due if now < d[0]["start"] - self.ms(d[0]["coin"]).cancel_s]
            room = max(1, int(self.s.cancel_rate))
            await self.cancel_orders(urgent)
            await self.cancel_orders(early[:room])
            if len(early) > room:
                nxt = min(nxt, now + CANCEL_TICK_S)
            for q, side in due:   # a cancel that failed is asked again at its retry: the loop wakes for it
                o = q["orders"][side]
                if o["state"] in ("open", *UNSURE) and float(o.get("retry") or 0) > now:
                    nxt = min(nxt, float(o["retry"]))
        self.next_cancel_at = nxt
        for i in [i for i in self.strays if now >= self.stray_until.get(i, float("inf"))]:
            self.stray_done(i)   # past its signed expiry: it rests nowhere
        if self.strays and now >= self.stray_at:
            # kept in the set while asked: a withdrawal or the exit meanwhile still counts them (audit 12-08: taken out
            # for the request, an exit that stopped this pass dropped them, and a switch to paper saw none)
            ids = list(self.strays)
            self.stray_at = now + SWEEP_EVERY_S
            try:
                r = await self.x.cancel(ids)
                # done when cancelled, refused as off the book (filled, cancelled, gone) or left out of an answered
                # chunk (no such order, as for the ghosts); refused in other words it may rest, and is asked again
                # (audit 12-07: any refusal dropped it, the order left resting unwatched)
                for i in ids:
                    said = r.not_canceled.get(i)
                    if i not in r.unanswered and (i in r.canceled or said is None or off_book(said)):
                        self.stray_done(i)
                if r.throttle:
                    self.cancel_throttled(*r.throttle)
            except Throttled as t:
                self.cancel_throttled(t.reason, t.seconds)
            except Exception as error:
                LOG.warning("撤迟到的单失败：%s", error)
            if self.strays:
                self.stray_at = now + SWEEP_EVERY_S
        await self.ghost_pass(now, wait=False, sweep_all=sweep_all)   # its reads in a task of their own (audit 12-09)
        for cid, q in sweep.items():
            if now - self.swept.get(cid, 0.0) < SWEEP_EVERY_S:
                continue
            self.swept[cid] = now
            try:
                r = await self.x.cancel_market(cid)
            except Throttled as t:
                self.cancel_throttled(t.reason, t.seconds)
                continue
            except Exception as error:
                self.problem(f"按市场撤单失败 {q['slug']}：{error}", key="sweep-error")
                continue
            same = [p for p in self.quotes_of(q["slug"]) if p["phase"] != "settled"]
            for p in same:
                p["swept"] = True
            if same:
                self.save(*same)
            else:
                self.attempted.pop(cid, None)  # no record left to carry the flag: swept once is enough
            if r.canceled:
                LOG.info("%s 按市场撤单：撤掉 %d 张", q["slug"], len(r.canceled))
            self.mark_cancelled(r)

    async def ghost_pass(self, now: float, wait: bool = True, sweep_all: bool = False) -> None:
        """The hashes of sends judged refused before processing, cancelled all the same until one answer says what became
        of them (cancelled: the refusal was misread and the order rested; not cancelled: it never did). One that rested
        is read for fills: its record was dropped, so a fill of it is in no record, and that is said (audit 11-27).
        The reads run in a task of their own (wait=False: the cancel loop's), GHOST_READS_AT_ONCE at a time, each cut
        off after GHOST_READ_S, a failed one read again later and later (audit 12-09: read one by one inside the cancel
        pass and again every 5 s while they failed, they held the next window's cancels back for seconds). A
        withdrawal's passes (sweep_all, a second apart) each ask GHOST_CANCEL_MAX, not one pass in SWEEP_EVERY_S (audit
        f5e3843: 606 of them took a minute, twice a switch to paper's 30 s)."""
        # one not answered for is dropped at its window's start; an answered one is kept for its read, which may be in
        # flight (audit 96203d7: dropped at the start, a read that came back with fills found nothing to restore)
        expired = [h for h, g in self.ghosts.items()
                   if now >= float(g.get("start") or 0) + (GHOST_READ_KEEP_S if g.get("answered") else 0)]
        unread = sum(1 for h in expired if self.ghosts[h].get("answered"))
        for h in expired:
            del self.ghosts[h]
        if expired:
            self.keep_ghosts()
            said = (f"有 {len(expired) - unread} 张判为没发出的单到开场还没确认（撤单一直没得到交易所答复）" if len(expired) > unread
                    else "") + ("；" if unread and len(expired) > unread else "") + (
                    f"有 {unread} 张判为没发出的单开场一天后还读不到最终记录和成交" if unread else "")
            self.problem(f"{said}，请到 Polymarket 核对这几场有没有挂上或成交", key="ghost")
        if not self.ghosts or (now < self.ghost_at and not sweep_all):
            return
        self.ghost_at = now + SWEEP_EVERY_S
        # the soonest windows first; one refused in other words behind those not refused, the longest refused first
        # (audit f5e3843: the 50 soonest refused pass after pass took every place, and the ghosts behind them were
        # never asked till their windows opened). Not one in flight (a withdrawal's passes and the cancel loop's)
        ids = sorted((h for h, g in self.ghosts.items() if not g.get("answered") and h not in self.canceling),
                     key=lambda h: (float(self.ghosts[h].get("refused") or 0),
                                    float(self.ghosts[h].get("start") or 0)))[:GHOST_CANCEL_MAX]
        r = Cancelled(canceled=set(), not_canceled={})
        if ids:
            self.canceling.update(ids)
            try:
                r = await self.x.cancel(ids)
            except Throttled as t:
                self.cancel_throttled(t.reason, t.seconds)
                return
            except Exception as error:
                LOG.warning("按哈希撤被拒的单失败：%s", error)
                return
            finally:
                self.canceling.difference_update(ids)
            if r.throttle:
                self.cancel_throttled(*r.throttle)
        for h in ids:  # answered (cancelled, not cancelled as off the book, or left out of an answered chunk: the CLOB
            if h in r.unanswered or h not in self.ghosts:   # has no such order); a chunk refused or failed is asked
                continue                                     # again (11-19)
            said = r.not_canceled.get(h)
            if h in r.canceled:
                self.ghosts[h].update(answered="canceled", answered_at=now)
            elif said is None or off_book(said):
                self.ghosts[h].update(answered="not_canceled", answered_at=now)
            else:   # refused in other words: it may rest, asked again (audit 12-07: any refusal was taken for an answer)
                self.ghosts[h]["refused"] = now
        self.keep_ghosts()
        reader = self.ghost_reader
        if reader is None or reader.done():
            todo = [h for h, g in self.ghosts.items() if g.get("answered") and now >= float(g.get("read_at") or 0)]
            reader = self.ghost_reader = asyncio.create_task(self.read_answered_ghosts(todo), name="ghost-reads") if todo else None
        if wait and reader is not None:
            await reader

    async def read_answered_ghosts(self, todo: list[str]) -> None:
        """Every answered ghost read (audit 11-28: one eaten whole before its cancel was answered "not cancelled",
        dropped unread, and its fill was in no record): on the book all the same, cancelled again; else what it bought,
        said and kept. With no record of it at the CLOB, what it bought is read from its market's trades (audit 96203d7:
        one cancelled, so it did rest, was dropped unread); none there and not cancelled, it never rested."""
        gate = asyncio.Semaphore(GHOST_READS_AT_ONCE)

        async def read(h: str) -> tuple[str, Row | None, D | None, D, BaseException | None]:
            async with gate:
                try:
                    row = await asyncio.wait_for(self.x.order(h), GHOST_READ_S)
                    if row is not None:
                        return h, row, row.matched, D(0), None
                    g = self.ghosts.get(h) or {}
                    cid = str((g.get("record") or {}).get("condition_id") or "")
                    if not cid:   # kept by an older version without its record: nothing to read the trades of
                        return h, None, D(0), D(0), None
                    fills = await asyncio.wait_for(self.trades_of(cid, since=float(g.get("answered_at") or self.now())),
                                                   GHOST_READ_S)
                    # its shares of trades the chain FAILED for now count as bought, as in read_final (audit f5e3843:
                    # left out, one eaten whole while NEX still retried its trade read as one that never rested, and
                    # the ghost was dropped: the fill in no record, and no settlement's check of the trades to find it)
                    failed = self.trades_failed.get(cid, {}).get(h, D(0))
                    return h, None, fills.get(h, D(0)) + failed, failed, None
                except Exception as error:
                    return h, None, None, D(0), error
        told = []
        for h, row, bought, failed, error in await asyncio.gather(*(read(h) for h in todo)):
            g = self.ghosts.get(h)
            if g is None:   # another pass took it while this read
                continue
            if error is not None or bought is None:   # read again later, not at every pass
                g["read_tries"] = int(g.get("read_tries") or 0) + 1
                g["read_at"] = self.now() + min(RETRY_MAX_S, RETRY_S * 2 ** (g["read_tries"] - 1))
                LOG.debug("读被拒单 %s 失败：%s", h, error)
                continue
            if row is not None and row.resting:   # on the book all the same: cancelled again, read again after
                g.pop("answered", None)            # (audit 12-07: dropped once read, it rested unwatched)
                continue
            del self.ghosts[h]
            if row is None and bought <= 0 and g.get("answered") != "canceled":   # no record, no trade: never rested
                continue
            coin, start = mk.parse_slug(str(g.get("slug") or "")) or ("", 0)
            name = f"{mk.window_name(coin, start)} {mk.SIDES_CN.get(str(g.get('side')), '')}方" if coin else h[:12]
            if bought > 0:
                kept = self.restore_ghost(h, g, (row.id if row is not None else "") or h, bought,
                                          by_trades=row is None, failed=failed)
                told.append(f"{name}（成交 {mk.fmt(bought)} 份，"
                            + (f"其中 {mk.fmt(failed)} 份链上暂时失败（FAILED），先按成交算；" if failed > 0 else "")
                            + ("已补进账本，照常结算和领取）" if kept else "这部分没记进账本，请到 Polymarket 核对）"))
            else:
                told.append(f"{name}（没有成交）")
        self.keep_ghosts()
        if told:
            self.problem(f"有 {len(told)} 张判为没发出的单其实挂上了，已按哈希撤掉：" + "；".join(told), key="ghost")

    def restore_ghost(self, h: str, g: dict, oid: str, bought: D, by_trades: bool = False, failed: D = D(0)) -> bool:
        """A send judged refused whose order rested and filled after all: its record (kept with the ghost) back in the
        ledger, under a key of its own (the window may have been placed again since), with what it bought: settled,
        reviewed and claimed like any other. Both sides of one send ghosted and restored go back into one record, as
        they were placed (audit 96203d7: keyed by each side's hash, they were two records, neither a pair). False for
        a ghost an older version kept without its record."""
        rec = g.get("record")
        side = str(g.get("side") or "")
        if not isinstance(rec, dict) or side not in (rec.get("orders") or {}):
            return False
        pair = min((str(o.get("hash") or "") for o in rec["orders"].values() if o.get("hash")), default=h)
        key = f"{rec['key']}~{pair[2:10]}"
        q = self.ledger.rows.get(key) or {**json.loads(json.dumps(rec)), "key": key}   # its other side may be back already
        now = self.now()
        o = q["orders"][side]
        settled = q.get("phase") == "settled"
        if settled and abs(bought - dnum(o.get("filled"))) > FILLS_TOLERANCE:
            # the window settled with its other side, back first, and without this fill (its trades could not be read
            # then, or the settlement's check of them would have found it): settled again with it, so that its cost and
            # what it was paid are in the P&L, its fills' times are read and its win is claimed. It stayed settled as it
            # was: a loss on record for a window that won, the win never claimed. What was owed or claimed then
            # stands (settle_pass); a result not readable now is said RESULT_LATE_S from now, not at once
            settled = False
            q["resettle"] = q.get("redeem") or "none"
            q["late_said"] = now
            for k in ("fills_logged", "fill_log_tries", "result_retry"):
                q.pop(k, None)
        q.update(phase="settled" if settled else "closed", closed_at=q.get("closed_at") or now,
                 reason="判为没发出的单其实挂上了（按订单哈希找回）", placed=q.get("placed") or float(q.get("created") or now))
        # the moment of its first fill as the settlement's trades told it, when they did: not replaced by this read's
        o.update(state="final", id=oid, hash=h, filled=str(bought), first_fill=o.get("first_fill") or now, gone=now, final_at=now,
                 seen=[[round(now, 3), str(bought)]], by_trades=by_trades,
                 note="判为没发出的单其实挂上了：按" + ("成交记录" if by_trades else "订单哈希") + "找回成交"
                 + (f"；{mk.fmt(failed)} 份成交链上暂时失败（FAILED），先按成交算" if failed > 0 else ""))
        self.by_id[o["id"]] = (key, side)
        self.save(q)
        return True

    async def cancel_orders(self, due: list[tuple[dict, str]]) -> None:
        """Cancel by id (an order of unknown state by its hash); while the request is in flight its ids are not sent
        again by another pass (the cancel loop's and a withdrawal's)."""
        due = [(q, side) for q, side in due if (q["orders"][side]["id"] or q["orders"][side]["hash"]) not in self.canceling]
        if not due:
            return
        ids = [q["orders"][side]["id"] or q["orders"][side]["hash"] for q, side in due]
        now = self.now()
        self.canceling.update(ids)
        try:
            r = await self.x.cancel(ids)
        except Throttled as t:
            self.cancel_throttled(t.reason, t.seconds)
            self.retry_later(due, now, t.seconds)
            return
        except Exception as error:
            self.problem(f"撤单失败（{len(ids)} 张）：{error}", key="cancel-error")
            self.retry_later(due, now)
            return
        finally:
            self.canceling.difference_update(ids)
        if r.throttle:
            self.cancel_throttled(*r.throttle)
        touched = self.mark_cancelled(r)
        missing = [(q, side) for (q, side), oid in zip(due, ids) if oid not in r.canceled and oid not in r.not_canceled]
        if missing:
            self.retry_later(missing, now, r.throttle[1] if r.throttle else 0.0)
            if r.error:
                self.problem(f"撤单只完成一部分：{len(missing)} 张没收到答复（{clip(r.error, 120)}），稍后重撤", key="cancel-error")
        rest = {q["key"]: q for q, _ in due if q["key"] not in touched}
        if rest:
            self.save(*rest.values())

    def mark_cancelled(self, r: Cancelled) -> set[str]:
        """Orders the CLOB cancelled, or would not cancel (already matched, already gone): off the book, their final
        record read soon (sooner past the cancel time: one that is somehow still live is cancelled again). An order of
        unknown state cancelled by its hash did rest: from now on it is an order like the others. One the CLOB would
        not cancel stays unknown: never there, or already filled or cancelled, its lookup by hash tells which."""
        now = self.now()
        touched: dict[str, dict] = {}
        for oid in list(r.canceled) + list(r.not_canceled):
            ref = self.ref_of(oid)
            if not ref or ref[0] not in self.ledger.rows:
                continue
            q = self.ledger.rows[ref[0]]
            o = q["orders"][ref[1]]
            late = now >= q["start"] - self.ms(q["coin"]).cancel_s
            said = r.not_canceled.get(oid)
            if o["state"] == "open" and said is not None and not off_book(said):
                # not cancelled, and not said to be off the book: it may well rest. It stays open: cancelled again soon,
                # waited for by a withdrawal, its money still counted (audit 11-27: such an answer was read as gone, so
                # the cancels stopped, and a switch to paper trading or an exit left the order resting unwatched)
                o.update(retry=now + (SPRINT_S if late else SWEEP_EVERY_S), cancel_note=clip(said, 200))
                self.problem(f"{mk.window_name(q['coin'], q['start'])} {mk.SIDES_CN[ref[1]]}方撤单没成功（交易所：{clip(said, 100)}），继续撤",
                             key="not-canceled")
            elif o["state"] == "open":
                for k in GONE_AFRESH:   # an earlier episode's reads (audit 96203d7)
                    o.pop(k, None)
                o.update(state="gone", gone=now, read_at=now + (1 if late and said is not None else FINAL_DELAY_S),
                         note=clip(said, 200) if said is not None else "已撤")   # as cancel_note (12-17 audit 8d4d4fb)
                if q["phase"] == "closing" and q["reason"] == "到点撤单" and oid in r.canceled:
                    self.cancel_lags.append(q["start"] - now)
                    q["cancel_lead"] = round(q["start"] - now, 2)
                    if q.get("cancel_due") is not None:
                        self.cancel_lates.append(max(0.0, now - float(q["cancel_due"])))
            elif o["state"] in UNSURE:
                if oid in r.canceled:
                    o.update(state="gone", id=oid, gone=now, read_at=now + FINAL_DELAY_S, note="状态不明的单按订单哈希撤掉（它挂上了）")
                    self.by_id[oid] = (q["key"], ref[1])
                    self.learn_id_is_hash(oid == o.get("hash"))
                else:  # asked again (past the cancel time every SWEEP_EVERY_S; before it backing off to the cancel time)
                    tries = int(o.get("hash_tries") or 0) + 1
                    cancel_at = q["start"] - self.ms(q["coin"]).cancel_s
                    wait = SWEEP_EVERY_S if late else min(RETRY_MAX_S, SWEEP_EVERY_S * 2 ** (tries - 1))
                    o.update(hash_tries=tries, retry=now + wait if late else min(now + wait, max(cancel_at, now + SWEEP_EVERY_S)),
                             lookup_at=0, cancel_note=clip(said, 200))
                    if off_book(said):   # an answer for it: not there, or already off the book. Refused in other words
                        o["hash_answered"] = now   # (busy, paused) it may rest: a withdrawal keeps asking (audit 96203d7)
            elif o["state"] == "gone" and o.get("off_list") and not o.get("gone_cancel"):
                # its cancel at the cancel time (cancel_pass: the lists left it out, it may rest all the same). Answered
                # (cancelled, or off the book) it is not asked again; refused in other words it may rest, and is asked
                # again as an open one is (audit f5e3843: marked done before it was sent, and its answer not looked at)
                if said is not None and not off_book(said):
                    o["cancel_note"] = clip(said, 200)
                    self.problem(f"{mk.window_name(q['coin'], q['start'])} {mk.SIDES_CN[ref[1]]}方撤单没成功（交易所：{clip(said, 100)}），继续撤",
                                 key="not-canceled")
                else:
                    o["gone_cancel"] = now
            else:
                continue
            touched[q["key"]] = q
        if touched:
            self.save(*touched.values())
            if r.canceled:  # money freed: the next windows are placed now, not at the next sweep (with a short cancel
                self.sweep()  # time the window after can be within the new-order cutoff a few seconds later)
        return set(touched)

    def retry_later(self, due: list[tuple[dict, str]], now: float, wait: float = 0.0) -> None:
        """A failed cancel is tried again: past the cancel time every SPRINT_S (or the server's wait, at most 10 s);
        before it with a doubling backoff that never reaches past the cancel time."""
        for q, side in due:
            o = q["orders"][side]
            cancel_at = q["start"] - self.ms(q["coin"]).cancel_s
            if now >= cancel_at:
                o["retry"] = now + max(SPRINT_S, min(wait, 10.0))
            else:
                o["tries"] = int(o.get("tries") or 0) + 1
                o["retry"] = min(now + max(wait, min(RETRY_MAX_S, RETRY_S * 2 ** (o["tries"] - 1))), cancel_at)
        self.save(*{q["key"]: q for q, _ in due}.values())

    # ------------------------------------------------------------------ reconciliation
    async def reconcile_pass(self) -> None:
        """Orders off the book get their final record read; unknown placements are looked for by their hash; a resting
        record with an order still unknown after UNKNOWN_GRACE_S is withdrawn; a record whose orders all ended closes."""
        now = self.now()
        reads: list[tuple[dict, str]] = []
        lookups: list[tuple[dict, str]] = []
        for q in self.open_quotes():
            if q["slug"] in self.placing:
                continue  # its POST is in flight: its orders are judged by the answer, not looked for
            for side, o in q["orders"].items():
                read_at = float(o.get("read_at") or float(o.get("gone") or 0) + FINAL_DELAY_S)
                if o["state"] == "gone" and now >= read_at and now >= float(o.get("retry") or 0) \
                        and now >= float(o.get("reading") or 0):
                    reads.append((q, side))
                elif o["state"] in UNSURE and now >= float(o.get("sent") or 0) + SEEN_MARGIN_S:
                    if not self.claim(q, side) and now >= float(o.get("lookup_at") or 0):
                        lookups.append((q, side))
        gate = asyncio.Semaphore(4)

        async def one(q: dict, side: str) -> None:
            async with gate:
                await self.read_final(q, side)

        async def look(q: dict, side: str) -> None:
            async with gate:
                await self.look_up(q, side)
        if reads or lookups:
            reads.sort(key=lambda d: d[0]["start"])
            try:
                await asyncio.wait_for(asyncio.gather(*(one(q, side) for q, side in reads[:60]),
                                                      *(look(q, side) for q, side in lookups[:20])), RECONCILE_BUDGET_S)
            except asyncio.TimeoutError:
                LOG.warning("核对超过 %d 秒，余下的下一轮再读", RECONCILE_BUDGET_S)
        now = self.now()
        for q in self.open_quotes():
            if q["phase"] == "active" and q["slug"] not in self.placing and any(
                    o["state"] in UNSURE and now >= float(o.get("unknown_at") or o.get("sent") or 0) + UNKNOWN_GRACE_S
                    for o in q["orders"].values()):
                # not found on the book in time: withdrawn (its other side with it); the unknown one is cancelled by its
                # hash and the level quoted again only once it is known to rest nowhere
                self.close(q, "有一边状态不明（找不到），撤掉", free=True)
            if q["phase"] in ("closing", "active") and all(o["state"] in ENDED for o in q["orders"].values()):
                if not q.get("reason"):
                    q["reason"] = "挂单都已结束"
                q["phase"] = "closed"
                q["closed_at"] = now
                self.save(q)

    def claim(self, q: dict, side: str) -> bool:
        """An unknown placement found in the open orders. By its hash, exactly, whenever it has one and the CLOB's id
        is (or may be) the hash. Only an order without a hash, or one whose id is known not to be its hash, is matched
        by its look (its token, BUY, its price and size, sent since it was: no record's order) — and then only when a
        single order fits: two or more may be another strategy's, and none is claimed."""
        o = q["orders"][side]
        h = o.get("hash") or ""
        if h and self.id_is_hash is not False:
            row = self.snapshot.get(h)
            if row is not None:
                self.adopt(q, side, row, "按订单哈希在挂单列表里认领", resting=True)  # in the open orders: resting
                return True
            return False
        sent = float(o.get("sent") or 0)
        fits = [row for row in self.snapshot.values()
                if self.ref_of(row.id) in (None, (q["key"], side))   # not another record's order
                and row.asset == o["asset"] and row.side == "BUY" and row.price == dnum(q["price"])
                and row.size == dnum(q["shares"]) and (row.created is None or row.created >= sent - 30)]
        if len(fits) == 1:
            self.adopt(q, side, fits[0], "按挂单列表认领（唯一一张同规格的单）", resting=True)
            return True
        if len(fits) > 1:
            o["claim_note"] = f"挂单列表里有 {len(fits)} 张同规格的单，不自动认领"
        return False

    def adopt(self, q: dict, side: str, row: Row, note: str, resting: bool | None = None) -> None:
        o = q["orders"][side]
        live = row.resting if resting is None else resting
        o.update(state="open" if live else "gone", id=row.id, note=note, gone=self.now(), read_at=self.now(), retry=0)
        self.by_id[row.id] = (q["key"], side)
        if o.get("hash"):
            self.learn_id_is_hash(row.id.lower() == o["hash"].lower())
        self.note_fill(q, side, row.matched)
        if q["phase"] == "active" and all(p["state"] == "open" for p in q["orders"].values()):
            self.rested(q, self.listings.get(q["slug"]), self.now())
        LOG.info("认领状态未知的单 %s %s -> %s（%s）", q["key"], side, row.id, note)
        self.save(q)

    async def look_up(self, q: dict, side: str) -> None:
        """An order of unknown state (its answer lost, its process stopped mid-send) looked for by its hash, the CLOB's
        order id: found, it is adopted (resting or not, with its fills). It is given up as never placed only on the
        CLOB's word: its hash answered "no such order" GIVE_UP_S after the send, the id being known to be the hash.
        Short of that it stays unknown — cancelled by its hash, its level not quoted again — until its signed expiry
        has passed; then it rests nowhere, and what it bought is read from the account's trades."""
        o = q["orders"][side]
        now = self.now()
        early = now < float(o.get("sent") or 0) + GIVE_UP_S
        o["lookup_at"] = now + (LOOKUP_EVERY_S if early else 60)  # past the first minutes, a minute apart (to the expiry)
        h = o.get("hash") or ""
        if h and self.id_is_hash is not False:
            try:
                row = await asyncio.wait_for(self.x.order(h), READ_CUTOFF_S)
            except Exception as error:  # no answer is no evidence: nothing concluded, asked again. Past its signed
                LOG.debug("按哈希查单失败 %s：%s", h, error)   # expiry it rests nowhere all the same (below; audit 12-08:
            else:                                            # a GET that kept failing kept it unknown for ever)
                if o["state"] not in UNSURE:  # moved on while the answer came (cancelled by its hash meanwhile): what
                    return                    # was asked is answered by that; a stale "no such order" or LIVE row must not undo it
                if row is not None:
                    self.adopt(q, side, row, "按订单哈希找到")
                    return
                o["absent"] = int(o.get("absent") or 0) + 1
                if self.id_is_hash and o["absent"] >= 2 and now >= float(o.get("sent") or 0) + GIVE_UP_S:
                    # No record is no order resting. On NEX it is not "never placed": its order reads answer for open
                    # orders only (docs: nex/start-trading), and one placed and eaten since has no record either. What
                    # it bought is in the trades, under its hash: read before it is given up
                    try:
                        fills = await self.trades_of(q["condition_id"], since=now)
                    except Exception as error:   # not concluded without them: asked again
                        LOG.debug("按哈希读成交失败 %s：%s", h, error)
                        self.save(q)
                        return
                    if o["state"] not in UNSURE:   # moved on while the trades were read
                        return
                    # its shares of trades the chain FAILED for now count as bought, as in read_final (audit f5e3843:
                    # left out, one eaten whole while NEX still retried its trade was given up as never placed, its
                    # level quoted again 3 s later and its fill out of the exposure)
                    failed = self.trades_failed.get(q["condition_id"], {}).get(h, D(0))
                    got = fills.get(h, D(0)) + failed
                    if got > 0:
                        self.gone_with_fills(q, side, h, got, failed)
                        return
                    self.never_placed(q, side, "交易所查无此订单哈希（订单号就是哈希），成交记录里也没有，确认没挂上")
                    o["by_trades"] = True   # its trades read again at settlement: a fill listed late is added then
                    self.save(q)
                    return
        if o["state"] not in UNSURE:
            return
        if now < float(q["expiration"]) + EXPIRED_MARGIN_S:
            self.save(q)
            return
        await self.unknown_expired(q, side)

    def gone_with_fills(self, q: dict, side: str, h: str, got: D, failed: D = D(0)) -> None:
        """An order of unknown state with no record (NEX: none rests) that the trades show bought `got` under its hash
        (`failed` of it in trades FAILED for now): placed after all, and off the book now. Its fills recorded (its
        window withdrawn long before: UNKNOWN_GRACE_S)."""
        o, now = q["orders"][side], self.now()
        o.update(id=h)
        self.by_id[h] = (q["key"], side)
        self.learn_id_is_hash(True)
        self.note_fill(q, side, got, at=now)
        o.update(state="final", final_at=now, by_trades=True, note="交易所查不到这张单（已不在盘口），按成交记录：有成交"
                 + (f"；{mk.fmt(failed)} 份成交链上暂时失败（FAILED），先按成交算" if failed > 0 else ""))
        self.save(q)

    def never_placed(self, q: dict, side: str, note: str) -> None:
        o = q["orders"][side]
        o.update(state="not_found", note=note)
        if q["phase"] == "active":  # the other side rests alone: withdrawn, the level quoted afresh
            self.close(q, f"{mk.SIDES_CN[side]}方没挂上", free=True, save=False)
        self.save(q)

    async def trades_of(self, condition_id: str, since: float = 0.0) -> dict[str, D]:
        """The account's fills on a market (order id -> shares bought), read once for every order that asks soon; read
        afresh when the copy kept was read before `since` (the moment the asking order left the book: a fill of it came
        before then, and a copy older than that may not have it — audit 11-27, a fill missed so)."""
        at, fills = self.trades.get(condition_id, (0.0, {}))
        if self.now() - at < TRADES_TTL_S and at >= since:
            return fills
        began = self.now()   # the copy is as of when it was asked for: a fill of an order that left the book while it
        fills = await asyncio.wait_for(self.x.fills(condition_id), READ_CUTOFF_S)   # was in flight may not be in it
        self.trades[condition_id] = (began, fills)        # (audit 96203d7: stamped on arrival, it was taken as fresh)
        self.trades_failed[condition_id] = self.x.failed_of(condition_id) if hasattr(self.x, "failed_of") else {}
        for cid in [c for c, (t, _) in self.trades.items() if self.now() - t > 600]:
            del self.trades[cid]
            self.trades_failed.pop(cid, None)
        return fills

    async def unknown_expired(self, q: dict, side: str) -> None:
        """An unknown order past its signed expiry: it rests nowhere. Its fills are read from the account's trades by
        its hash (its id); without a usable hash they cannot be told from another strategy's, so it is recorded as
        unverified and said so. Trades that cannot be read are asked again, for UNVERIFIED_AFTER_S at most."""
        o = q["orders"][side]
        now = self.now()
        h = o.get("hash") or ""
        if not h or self.id_is_hash is False:
            o.update(state="not_found", unverified=True, note="没有可用的订单号：成交无法核实，请到 Polymarket 核对这一场")
            self.problem(f"{mk.window_name(q['coin'], q['start'])} {mk.SIDES_CN[side]}方的单状态不明、成交无法核实，请到 Polymarket 核对",
                         key="unverified")
            self.save(q)
            return
        try:
            fills = await self.trades_of(q["condition_id"], since=float(q["expiration"]))
        except Exception as error:
            if now >= float(q["expiration"]) + UNVERIFIED_AFTER_S:
                o.update(state="not_found", unverified=True, note=f"成交记录一直读不到（{clip(error, 200)}）：按没有成交记下，请到 Polymarket 核对")
                self.problem(f"{mk.window_name(q['coin'], q['start'])} {mk.SIDES_CN[side]}方的成交读不到，请到 Polymarket 核对",
                             key="unverified")
            else:
                LOG.debug("读成交失败 %s：%s", q["condition_id"], error)
            self.save(q)
            return
        if o["state"] not in UNSURE:  # moved on while the trades were read
            return
        failed = self.trades_failed.get(q["condition_id"], {}).get(h, D(0))   # FAILED for now: counted as bought, as
        got = fills.get(h, D(0)) + failed                                    # in read_final (audit f5e3843)
        if got > 0:
            o.update(id=h)
            self.by_id[h] = (q["key"], side)
            self.learn_id_is_hash(True)
            self.note_fill(q, side, got, at=self.own_end(q))  # at the latest: when it expired (its own expiry)
            o.update(state="final", final_at=now, by_trades=True, note="状态不明，到期后按成交记录核实：有成交"
                     + (f"；{mk.fmt(failed)} 份成交链上暂时失败（FAILED），先按成交算" if failed > 0 else ""))
        elif self.id_is_hash:
            o.update(state="not_found", by_trades=True, note="状态不明，到期后按成交记录核实：没有成交")
        else:  # whether the CLOB's id is the hash was never confirmed on this account: no trade under it proves little
            o.update(state="not_found", unverified=True, note="到期后按订单哈希没找到成交（订单号是否等于哈希还没确认），请核对")
            self.problem(f"{mk.window_name(q['coin'], q['start'])} {mk.SIDES_CN[side]}方的单状态不明，按哈希没找到成交，请到 Polymarket 核对",
                         key="unverified")
        self.save(q)

    def read_retry(self, q: dict, tries: int) -> float:
        """When a failed final read is asked again: backing off, but no later than the cancel time while the record
        rests (audit 96203d7: a read backing off two minutes ran past it)."""
        now = self.now()
        at = now + min(RETRY_MAX_S, RETRY_S * 2 ** (tries - 1))
        cancel_at = q["start"] - self.ms(q["coin"]).cancel_s
        return min(at, max(cancel_at, now + 1)) if q["phase"] == "active" and now < cancel_at else at

    async def read_final(self, q: dict, side: str) -> None:
        o = q["orders"][side]
        unread = ""
        o["reading"] = self.now() + RETRY_S   # cut off by the pass's budget, it is not asked again at once (audit
        try:                                  # 96203d7: the same hung reads took every slot again at the next pass)
            row = await asyncio.wait_for(self.x.order(o["id"]), READ_CUTOFF_S)
        except Exception as error:  # a count of its own: a cancel's failures before it (tries) do not lengthen this wait
            o["read_tries"] = int(o.get("read_tries") or 0) + 1
            LOG.debug("读单失败 %s：%s", o["id"], error)
            if o["read_tries"] < FINAL_TRIES or self.now() < float(q["expiration"]) + EXPIRED_MARGIN_S:
                o["retry"] = self.read_retry(q, o["read_tries"])
                o.pop("reading", None)   # its retry says when (audit f5e3843: the mark, 15 s on, ran past the cancel time)
                self.save(q)
                return
            # its record unreadable this long and past its signed expiry, where it rests nowhere: what it bought is
            # read from the trades (audit 12-08: a GET refused in words of its own was asked for ever, the record
            # never closed nor settled, its cost held in the exposure for good)
            row, unread = None, clip(error, 200) or type(error).__name__   # kept: blotted out (12-17 audit 8d4d4fb)
        if o["state"] != "gone":  # moved on while the answer came
            return
        if row is None:  # the CLOB has no record of it now: what it bought is in the trades
            try:
                fills = await self.trades_of(q["condition_id"], since=max(float(o.get("gone") or 0),
                                                                         float(o.get("short_at") or 0)))
            except Exception as error:
                # a count of its own (audit 96203d7: the record's failures before it left this read no second try).
                # Given up only past its signed expiry, the record closed by then: before it, what it bought is not
                # known, so its other side keeps resting to pair it, as for any order off the book, till it is read
                o["trade_tries"] = int(o.get("trade_tries") or 0) + 1
                if o["trade_tries"] < FINAL_TRIES or self.now() < float(q["expiration"]) + EXPIRED_MARGIN_S:
                    o["retry"] = self.read_retry(q, o["trade_tries"])
                    o.pop("reading", None)
                    self.save(q)
                    return
                o.update(state="final", final_at=self.now(), unverified=True,
                         note=(o.get("note") or "") + f"；最终记录和成交记录都读不到（{clip(error, 200)}），按已知成交")
                self.problem(f"{mk.window_name(q['coin'], q['start'])} {mk.SIDES_CN[side]}方的最终成交读不到，按已知的记，请核对", key="unverified")
                self.save(q)
                return
            if o["state"] != "gone":  # moved on while the trades were read
                return
            # shares of its trades the chain FAILED: on NEX a FAILED trade is tried again and can still be CONFIRMED, so
            # they are counted as bought, and taken out at the settlement if they stay FAILED (settle: FAILED_GRACE_S).
            # 12-16: left out, an order eaten whole read as one that vanished having bought nothing, the window was
            # quoted again, and its fill was out of PREOPEN_MAX_EXPOSURE_USD till the settlement
            failed = self.trades_failed.get(q["condition_id"], {}).get(o["id"], D(0))
            if failed > 0 and "FAILED" not in str(o.get("note") or ""):
                o["note"] = (o.get("note") or "") + f"；{mk.fmt(failed)} 份成交链上暂时失败（FAILED），先按成交算"
            self.note_fill(q, side, fills.get(o["id"], D(0)) + failed, at=float(o.get("gone") or self.now()))
            got = dnum(o.get("filled"))   # the trades or a snapshot before, whichever saw more
            size = dnum(q["shares"])
            withdraw = q["phase"] == "active" and got < size - max(size * PAIR_DUST, SHORT_DUST) \
                and self.now() < q["start"] - self.ms(q["coin"]).cancel_s
            if withdraw and int(o.get("short_reads") or 0) < SHORT_READS:
                # Short of its size by the trades: they may not list its last fills yet (they come late at times). Read
                # again before the pair is broken (audit 12-08: an order eaten whole, no record of it and the trades
                # behind, closed the window and left what it bought unpaired)
                o["short_reads"] = int(o.get("short_reads") or 0) + 1
                o["short_at"] = self.now()
                o["retry"] = self.now() + SHORT_READ_S
                self.save(q)
                return
            o.update(state="final", final_at=self.now(), by_trades=True, note=(o.get("note") or "") + (
                f"；最终记录一直读不到（{unread}），到期后按成交记录" if unread else "；最终记录读不到，按成交记录"))
            ended = float(o.get("gone") or self.now()) >= self.own_end(q) - OWN_END_SLACK_S   # at its own expiry
            if withdraw:
                # off the book short of its size and no record to say why (cancelled, expired, gone with the market):
                # the window is withdrawn as for a cancel the record shows. It stayed open, the other side resting on
                # its own with nothing to pair what it bought (audit 12-07). On NEX, whose order reads answer for open
                # orders only, a cancel made elsewhere ends here: one that bought nothing is counted towards the guard
                # like one the record shows (the website's 取消所有 is a stop), and the window is charged an attempt
                # as for a CANCELED one (12-16: not charged, a window cancelled on the website again and again was
                # quoted again without end). Unless the balance explains it (balance_short): the exchange removing the
                # orders a fill left the balance short of, as the old CLOB's CANCELED_NOT_ENOUGH_BALANCE. One that
                # bought some is not: more likely eaten, its last fills not listed yet, than cancelled
                reason = f"{mk.SIDES_CN[side]}方挂单离开盘口、交易所查不到记录（成交 {mk.fmt(got)} 份）"
                if got > 0:
                    self.close(q, reason, free=True, save=False)
                elif ended:   # its own expiry, before the cancel time (a cancel-time change kept it): nobody's cancel
                    self.close(q, self.own_end_reason(q, side), free=True, save=False)
                elif short := await self.balance_short(q, since=float(o.get("gone") or self.now())):
                    if q["phase"] == "active":   # not closed nor paused while the balance was read
                        await self.balance_removed(q, side, f"查不到记录；余额 {short}")
                elif q["phase"] == "active":
                    self.cancelled_elsewhere(q, side, "查不到记录", reason, charge=True)
            self.save(q)
            return
        self.note_fill(q, side, row.matched, at=float(o.get("gone") or self.now()))
        if row.resting:  # still on the book: the cancel did not take (or the order never left)
            o.update(state="open", retry=0)
            self.save(q)
            return
        o.update(state="final", final_at=self.now(), status=row.status)
        if row.matched_out:
            # Eaten whole, a hair under its size or not (Row.matched_out): a fill like any other. The record stays as it
            # is, its other side resting to pair it. Until 11-25 one short of its size was taken for an order cancelled
            # elsewhere: the other side was withdrawn, and three such windows in a minute paused the bot (11-25 16:31:
            # BTC, ETH and SOL bought 29.99, 29.98 and 29.98 of 30 within 52 seconds).
            pass
        elif q["phase"] == "active" and row.matched < row.size and self.now() < q["start"] - self.ms(q["coin"]).cancel_s:
            state = row.state
            if state == "CANCELED_NOT_ENOUGH_BALANCE":  # fills elsewhere took the balance below this market's orders
                await self.balance_removed(q, side, "")
            elif state not in EXTERNAL_STATES:  # the exchange's own doing (the market resolved or vanished, the order
                # timed out, expired, was rejected or invalidated): not the window's failure, nor anybody's cancel. Only a
                # plain CANCELED is somebody's (audit 11-27: EXPIRED and REJECTED were counted, three of them paused)
                ended = float(o.get("gone") or self.now()) >= self.own_end(q) - OWN_END_SLACK_S
                self.close(q, self.own_end_reason(q, side) if state == "EXPIRED" and ended
                           else f"{mk.SIDES_CN[side]}方挂单被交易所撤掉（{row.status}）", free=True, save=False)
                if state == "EXPIRED" and not ended:  # before the cancel time and its own end: this clock is behind the CLOB's
                    self.clock_at = 0.0  # checked again at once (the settle loop)
                    self.problem(f"{mk.window_name(q['coin'], q['start'])} 的单在撤单时间之前就到期了：本机时钟可能比交易所慢，"
                                 "马上重新对时", key="early-expiry")
            else:  # cancelled by someone else (the website, another program with the key): one window counted,
                # quoted again up to the cap
                self.cancelled_elsewhere(q, side, row.status, f"{mk.SIDES_CN[side]}方挂单被撤（{row.status}）", charge=True)
        self.save(q)

    async def balance_short(self, q: dict, since: float | None = None) -> str:
        """NEX: an active window's order gone with no record and no fills, before its cancel time, more likely removed by
        the exchange for want of balance than cancelled elsewhere (the old CLOB says so, CANCELED_NOT_ENOUGH_BALANCE; on
        NEX no record does). The balance, read again (one read for the orders of one pass), below what the window's
        orders take with the rest of its market's open BUYs (each market checked on its own), or, the account checked as
        one (funds_shared), below what all the bot's windows and the account's other BUYs take: how short, in words. ""
        when it is not, or the balance cannot be read (a cancel made elsewhere, as before). 12-16: a fill took the
        balance below the other windows' orders and the exchange removed them; three windows in a minute read as the
        website's 取消所有, the bot paused and withdrew everything, the filled window's other side with it. `since`:
        when this order was seen off the book (the orders that left with it are weighed with it, below)."""
        if self.balance is None or self.now() - self.balance_at > BALANCE_RECHECK_S:
            try:
                self.balance, self.balance_at = await self.x.balance(), self.now()
            except Exception as error:
                LOG.debug("读余额：%s", error)
                return ""
        shared = self.funds_shared()
        # What rested when this order left the book (audit f5e3843). The orders that left with it are weighed with it:
        # a record closed here for the balance (balance_removed) still counts when its order was seen off the book no
        # earlier than a list's staleness bound (stale_after) before this one (a list read across their removal sees
        # some of them and not the others). Weighed one by one, the need fell below the balance part way through the
        # batch, and the rest (a window's deeper levels; the other windows, the funds shared) read as cancelled
        # elsewhere: three windows paused the bot and withdrew everything, the filled window's other side too. And an
        # order sent since does not count: placed in the room the gone orders left (deeper levels, windows waiting for
        # room), it made the website's 取消所有 read as the balance. Nor one that never rested (refused, not sent, not
        # found: 12-17 audit 8d4d4fb, a record taken over unsigned after a restart counted as resting)
        after = None if since is None else since - self.stale_after()
        need = sum((dnum(r["price"]) * max(D(0), dnum(r["shares"]) - dnum(o.get("filled")))
                    for r in (self.open_quotes() if shared else self.quotes_of(q["slug"]))
                    if r["phase"] == "active" or (after is not None and float(r.get("balance_gone") or "-inf") >= after)
                    for o in r["orders"].values() if o["state"] not in NEVER_PLACED
                    and (since is None or float(o.get("sent") or 0) <= since)), D(0)) \
            + self.unmanaged_usd(None if shared else q["condition_id"])
        if self.balance is None or self.balance >= need:
            return ""
        return f"${self.balance:.2f}，不够{'账户上所有挂单' if shared else '这一场的挂单'}的 ${need:.2f}"

    async def balance_removed(self, q: dict, side: str, how: str) -> None:
        """An active window's order the exchange removed for want of balance (fills elsewhere took the balance below this
        market's orders): the window withdrawn, not charged, not a cancel made elsewhere; the balance as it is now
        (each window then waits for its own market's room, nothing else waits); said, once in ten minutes."""
        active = q["phase"] == "active"
        self.close(q, f"{mk.SIDES_CN[side]}方挂单因余额不足被交易所撤掉" + (f"（{how}）" if how else ""), free=True, save=False)
        if active and q["phase"] == "closing":   # when its order was seen off the book: the orders that left with it are
            q["balance_gone"] = float(q["orders"][side].get("gone") or self.now())   # weighed with it (balance_short)
        if self.now() - self.balance_at > BALANCE_RECHECK_S:
            try:
                self.balance, self.balance_at = await self.x.balance(), self.now()
            except Exception:
                self.balance_at = 0.0  # unreadable: nothing is placed until it is read again
        self.problem("余额降到了一场的挂单合计以下，交易所撤掉了这些场次的挂单"
                     + ("（交易所查不到这些单的记录，按余额不够算）" if how else "") + "；余额回来后（结算、领取）自动重挂",
                     key="balance-cancel")

    def own_end_reason(self, q: dict, side: str) -> str:
        return (f"{mk.SIDES_CN[side]}方挂单到了下单时定的到期时间（开场前 {q['start'] - self.own_end(q):.0f} 秒），"
                "比现在的撤单时间早（改撤单时间以前挂的单不重挂，按原来的到期时间失效）")

    def cancelled_elsewhere(self, q: dict, side: str, how: str, alone: str, charge: bool) -> None:
        """An order of an active window gone from the book before its cancel time, short of its size, by no doing of the
        bot: cancelled elsewhere (`how`: the exchange's status for it), or gone with no record left to say why (NEX
        answers for open orders only: no record, and no fills to explain it). Several windows within EXTERNAL_WINDOW_S
        are a stop (the website's 取消所有, another program with the key, the exchange clearing the books): paused, said,
        no window charged for it. One alone: closed with `alone` for its reason (`charge`: counted as an attempt), and
        quoted again."""
        now = self.now()
        self.external.append((now, q["slug"]))
        recent = {s for t, s in self.external if t > now - EXTERNAL_WINDOW_S}
        if len(recent) < EXTERNAL_MASS:
            self.close(q, alone, free=not charge, save=False)
            return
        self.close(q, f"{mk.SIDES_CN[side]}方挂单被别处成批撤掉（{how}）", free=True, save=False)
        for other in recent - {q["slug"]}:
            for r in self.quotes_of(other):  # the first ones of the batch were closed (charged) before it was one
                reason = str(r.get("reason") or "")
                if float(r.get("closing_at") or 0) <= now - EXTERNAL_WINDOW_S:
                    continue
                if r.get("counted") and "挂单被撤（" in reason:
                    r["counted"] = False
                    r["reason"] = reason.replace("挂单被撤（", "挂单被别处成批撤掉（")
                    self.save(r)
                elif "挂单离开盘口、交易所查不到记录（" in reason:   # one gone so (no fills to explain it, on NEX): not
                    r["counted"] = False                                  # charged once it is one of a batch
                    r["reason"] = re.sub(r"挂单离开盘口、交易所查不到记录（[^）]*）", "挂单被别处成批撤掉（查不到记录）", reason)
                    self.save(r)
        if not self.paused:
            batch = [r for s in recent for r in self.quotes_of(s) if "被别处成批撤掉" in str(r.get("reason") or "")]
            detail = self.external_detail(batch)
            self.pause(EXTERNAL_WHY, detail)
            self.problem(f"{EXTERNAL_WHY}（{detail}）：网页上的「取消所有」、用同一个 Key 的别的程序，"
                         "或者交易所撤的。已暂停新挂并撤掉其余挂单；要继续请在控制台点「恢复挂单」或发 /resume",
                         key="external-cancel")

    def note_fill(self, q: dict, side: str, matched: D, at: float | None = None) -> None:
        """A fill seen (`at`: when it was first seen; an order gone from the book was filled by that snapshot)."""
        o = q["orders"][side]
        before = dnum(o.get("filled"))
        if matched > before:
            o["filled"] = str(matched)
            seen_at = at if at is not None else self.now()
            if before <= 0:
                o["first_fill"] = seen_at
            seen = o.setdefault("seen", [])   # each fill as first seen: the replay's times when the trades are unread
            if len(seen) < SEEN_KEPT:
                seen.append([round(seen_at, 3), str(matched - before)])
            else:
                seen[-1] = [round(seen_at, 3), str(dnum(seen[-1][1]) + matched - before)]
            # the lead to the second, from when the fill was seen (12-17: 开场前 3 分 read as anything from 3 to 4
            # minutes; it was taken when the notice was written, and after the start read 开场前 -5 秒)
            self.fills_pending.append(f"{mk.window_name(q['coin'], q['start'])} {mk.SIDES_CN[side]} +{mk.fmt(matched - before)} 份"
                                      f" @{mk.fmt(dnum(q['price']) * 100)}¢（{mk.lead_text(q['start'] - seen_at)}）")
            self.counters["fills"] += 1

    # ------------------------------------------------------------------ account
    async def account_once(self) -> None:
        """The open orders, then the balance (every BALANCE_EVERY_S). Each keeps its own time: hold() refuses to place
        on either one grown old, so a balance that keeps failing to read stops the placing on its own."""
        began = self.now()
        rows = await self.x.open_orders()
        self.snapshot_took = self.now() - began
        self.apply_snapshot(rows, began)
        held_v2 = (bool(self.v2_blocked()) or self.now() - self.allowance_refused_at < ALLOWANCE_WATCH_S) and \
            self.now() - self.v2_refreshed >= V2_REFRESH_S
        if held_v2 and hasattr(self.x, "refresh_allowance"):  # an approval made on the website: the CLOB reads it afresh
            self.v2_refreshed = self.now()
            await self.x.refresh_allowance()
        due = self.balance_due()
        claims = due and self.x.live   # the day's record: the cash and what can be claimed read at one moment (12-06)
        if self.now() - self.balance_at >= BALANCE_EVERY_S or self.balance is None or held_v2 or (due and self.now() - self.balance_at > 2):
            if claims:
                self.balance, _ = await asyncio.gather(self.x.balance(), self.read_claims())
                claims = False
            else:
                self.balance = await self.x.balance()
            self.balance_at = self.now()
            self.warn_allowance()
        if claims:
            await self.read_claims()
        if due:
            self.note_balance()

    # ------------------------------------------------------------------ 每天自动记余额
    def read_balance_log(self) -> list[dict[str, Any]]:
        try:
            kept = json.loads(self.ledger.get("balance_log") or "[]")
        except ValueError:
            kept = []
        return [b for b in kept if isinstance(b, dict) and b.get("day")] if isinstance(kept, list) else []

    def balance_due(self) -> bool:
        """The day's record not taken yet (the first account pass of each Beijing day; at the very first start too)."""
        return not self.blocked and (not self.balance_log or self.balance_log[-1]["day"] != self.day().isoformat())

    def restate_due(self) -> bool:
        """Today's record taken by an older version, which counted every win left for the website as owed though
        Polymarket had claimed it (12-06: 待领取 $35,766.95), and so said a total that was not there: taken again, once,
        from the account (claims_pass)."""
        if self.blocked or not self.x.live or not self.balance_log:
            return False
        last = self.balance_log[-1]
        return last["day"] == self.day().isoformat() and "unclaimed_basis" not in last and float(last.get("unclaimed") or 0) > 0

    def holdings(self) -> dict[str, Any]:
        """What the account holds besides its cash: the fills still waiting for their result, by this bot's records (at
        what they cost), and the winnings it can claim. Those are the account's own (read_claims, CLAIMS_FRESH_S at
        most before: what its resolved positions still held pay, whoever's they are) — "unclaimed_basis": "account";
        when the account was not read, this bot's records ("records": the wins settled and not claimed by it, archived
        ones too, less those found claimed elsewhere; "paper" on paper). A record whose market the account holds
        resolved is counted there, not at its cost as well."""
        claims = self.claims if self.x.live and self.claims and "markets" in self.claims \
            and self.now() - float(self.claims["at"]) <= CLAIMS_FRESH_S else None
        resolved = set(claims["markets"]) if claims else set()
        unsettled = unclaimed = D(0)
        working = self.ledger.rows
        for q in [*working.values(), *(q for q in self.ledger.unclaimed_records() if q["key"] not in working)]:
            if q.get("foreign"):
                continue
            f = {side: dnum(o.get("filled")) for side, o in (q.get("orders") or {}).items()}
            if not any(f.values()):
                continue
            if q.get("phase") != "settled":
                if str(q.get("condition_id") or "").lower() not in resolved:
                    unsettled += sum(f.values(), D(0)) * dnum(q["price"])
            elif claims is None and q.get("redeem") in ("pending", "retry", "failed", "manual"):
                unclaimed += sum((v * mk.paid(q.get("result"), side) for side, v in f.items()), D(0))
        if claims:
            unclaimed = sum(claims["markets"].values(), D(0))
        return {"unsettled": float(round(unsettled, 6)), "unclaimed": float(round(unclaimed, 6)),
                "unclaimed_basis": "account" if claims else "records" if self.x.live else "paper"}

    def note_balance(self, restate: bool = False) -> None:
        """每天自动记余额: at the first account pass of each Beijing day (00:00, or the first after it when the bot was
        down; at the very first start too), the account as it stands: the cash (pUSD, read moments ago), the open
        orders' money (part of the cash) and their count, the fills still waiting for their result at cost, the
        winnings the account can claim (read with the cash: holdings), their total (the cash, what waits, what is
        owed), and the day before's settled P&L as known then. Kept in the ledger (BALANCE_LOG_KEPT days), said on
        Telegram, in the check, and exported (the workbook's 余额 sheet, the raw export's notes): the start and the end
        of any span, for an audit. `restate`: today's record by an older version (restate_due) taken again in its
        place, what it said kept beside ("restated"). Beside a record of an older version the change leaves out what
        is owed (that one counted the winnings claimed elsewhere)."""
        if self.balance is None:
            return
        now, day = self.now(), self.day()
        held = self.holdings()
        cash = float(self.balance)
        total = round(cash + held["unsettled"] + held["unclaimed"], 6)
        before = day - mk.dt.timedelta(days=1)
        pnl = float(sum((D(str(q["pnl"])) for q in self.ledger.rows.values()
                         if q.get("phase") == "settled" and q.get("pnl") is not None and not q.get("foreign")
                         and mk.dt.datetime.fromtimestamp(q["start"], mk.BEIJING).date() == before), D(0)))
        old = self.balance_log.pop() if restate and self.balance_log and self.balance_log[-1]["day"] == day.isoformat() else None
        prev = self.balance_log[-1] if self.balance_log else None
        entry = {"day": day.isoformat(), "at": round(now, 1), "mode": self.s.mode(), "cash": round(cash, 6),
                 "reserved": float(round(D(str(self.reserved())), 6)), "open_orders": int(self.counts().get("resting") or 0),
                 **held, "total": total, "pnl_day_before": round(pnl, 6)}
        if old:
            entry["restated"] = {k: old.get(k) for k in ("at", "cash", "unsettled", "unclaimed", "total")}
        self.balance_log.append(entry)
        del self.balance_log[:-BALANCE_LOG_KEPT]
        self.put("balance_log", json.dumps(self.balance_log, ensure_ascii=False, separators=(",", ":")))
        owed = f"待领取 ${held['unclaimed']:.2f}" + ("（账户持仓没读到，按本程序记录）" if held["unclaimed_basis"] == "records" else "")
        change = ""
        if prev:
            apart = balance_change(prev, entry)
            change = (f"；比上次（{prev['day'][5:]}{'，不算待领取：那条的待领取多算了' if apart[1] else ''}）{apart[0]:+.2f}，"
                      f"{before:%m-%d} 已结算盈亏 {pnl:+.2f}")
        head = f"📒 {day:%m-%d} 记账{'更正' if old else ''}（{mk.hm(now)}）"
        tail = (f"。{mk.hm(float(old['at']))[6:]} 那条的待领取 ${float(old.get('unclaimed') or 0):.2f} 把已经被自动领取（或网页上领了）"
                "的奖金也算进去了，以这条为准" if old else "。每天北京时间 0 点自动记一次，导出时一起带上")
        self.notify(f"{head}：现金 ${cash:.2f}，未结算持仓 ${held['unsettled']:.2f}（按成本），{owed}，合计 ${total:.2f}"
                    + change + tail, key="balance-log" if not old else "balance-restate")

    # ------------------------------------------------------------------ 领取：账户里实际能领的
    def claims_text(self) -> str:
        """The account's claimable winnings as last read, for the check ("" before the first read, and on paper)."""
        c = self.claims
        if not c or not self.x.live:
            return ""
        ago = mk.span(self.now() - float(c["at"]))
        if "markets" not in c:
            return f"；账户里能领多少没读到（{ago}前：{c['error']}）"
        if not c["markets"]:
            return f"；账户里没有待领的（{ago}前读的）"
        return f"；账户里现在能领 ${sum(c['markets'].values(), D(0)):.2f}（{len(c['markets'])} 场，{ago}前读的）"

    def claim_shown(self, q: dict, now: float) -> tuple[str, str]:
        """A record's claim as the overview's 领取 column shows it, (state, note): its own (redeem, redeem_error), but
        "wait" (等自动领取) for a win this bot leaves to be claimed elsewhere (no Relayer key, or its claims turned off)
        while Polymarket's own claim takes it: Polymarket claims the winnings of most wallets by itself about 40 seconds
        after a window ends (12-16, public wallets: 36-48 s, 42 s the median, after NEX as before), and such a win read
        需手动领取 with the note that the bot cannot claim, for the 15-25 minutes until the account reads marked it
        claimed (reconcile_claims), as if the operator had to act. 需手动领取 once it is late: CLAIM_LATE_S after it
        settled, the account still held it at a read that could show it (CLAIM_SEEN_S or more after it settled: what
        late_claims says), or no such read was had. Paper and the other states: as they are."""
        redeem, note = str(q.get("redeem") or ""), str(q.get("redeem_error") or "")
        if redeem != "manual" or not self.x.live or q.get("phase") != "settled" or q.get("foreign"):
            return redeem, note
        settled, cond = float(q.get("settled_at") or 0), str(q.get("condition_id") or "").lower()
        claims = self.claims or {}
        held = claims.get("markets") if float(claims.get("at") or 0) >= settled + CLAIM_SEEN_S else None
        if now - settled < CLAIM_LATE_S or (held is not None and cond not in held):
            return "wait", CLAIM_WAIT_NOTE   # not held at such a read: claimed, marked so at the next one
        late = (f"结算 {CLAIM_LATE_S // 60} 分钟后账户里还能领，没被自动领取：到 Polymarket 网页上领" if held is not None
                else "结算后一直没读到账户里能领多少：到 Polymarket 网页上看这一场领了没有")
        return redeem, late + ("。" + note if note else "")

    def late_claims(self) -> list[dict]:
        """The wins this bot cannot claim (no Relayer key) that the account still held, at the last read, CLAIM_LATE_S
        or more after they settled: Polymarket did not claim them by itself."""
        held, now = set((self.claims or {}).get("markets") or {}), self.now()
        return [q for q in self.ledger.rows.values()
                if q.get("redeem") == "manual" and q.get("redeem_error") and q.get("phase") == "settled" and not q.get("foreign")
                and str(q.get("condition_id") or "").lower() in held and now - float(q.get("settled_at") or 0) >= CLAIM_LATE_S]

    async def read_claims(self) -> bool:
        """The account's claimable winnings, read now (CLAIMS_READ_S at most; never raises): kept in self.claims, and
        the wins left to be claimed elsewhere matched against them (reconcile_claims). False when not read."""
        self.claims_at = now = self.now()
        try:
            markets = await asyncio.wait_for(self.x.claimable(), CLAIMS_READ_S)
        except Exception as error:   # the timeout too
            self.claims = {"at": now, "error": clip(str(error) or type(error).__name__, 200)}
            LOG.warning("读账户可领取的持仓失败：%s", self.claims["error"])
            return False
        if markets is None:   # on paper: the records' own count stands
            self.claims = None
            return False
        self.claims = {"at": now, "markets": {str(c).lower(): D(str(v)) for c, v in markets.items()}}
        self.reconcile_claims(now)
        return True

    async def claims_pass(self) -> None:
        """Every CLAIMS_EVERY_S, live: the account's claimable winnings read (read_claims). Today's record taken by an
        older version (restate_due) is taken again then, the cash read with them."""
        if not self.x.live or self.now() - self.claims_at < CLAIMS_EVERY_S:
            return
        if not self.restate_due():
            await self.read_claims()
            return
        try:
            balance, ok = await asyncio.gather(self.x.balance(), self.read_claims())
        except Exception as error:
            LOG.warning("更正今天的记账：读余额失败：%s", error)
            return
        self.balance, self.balance_at = balance, self.now()
        if ok:
            self.note_balance(restate=True)

    def reconcile_claims(self, now: float) -> None:
        """The wins this bot left to be claimed elsewhere ("manual": no Relayer key, or its claims turned off) or gave up
        on ("failed") that the account no longer holds were claimed there — by Polymarket itself, about half a minute
        after their window ended, or on the website: marked so (redeem "done"), in the working set and in the archive's
        unclaimed list alike, and no longer counted as owed, said, or claimed again (12-06: every win of a smart wallet
        without the key stayed owed for ever, $35,766.95 in the day's record). One still claimable CLAIM_LATE_S after
        it settled is said, once."""
        held = set((self.claims or {}).get("markets") or {})
        # a market missing from two reads in a row (ten minutes apart) was claimed: one read that left it out (an empty
        # answer of the data API) is not taken for that (audit 96203d7: every win owed was marked claimed on one). Nor
        # two reads seconds apart, both inside one empty spell: the day's first account pass reads on its own, whenever
        # the last read was, and two reads can be under way at once (audit f5e3843): the one that confirms a market
        # missing began CLAIMS_APART_S or more after the earliest read that left it out
        missing: dict[str, float] = {}
        before = self.claims_missing

        def confirmed(cond: str) -> bool:
            first = missing[cond] = min(missing.get(cond, now), before.get(cond, now))
            return now - first >= CLAIMS_APART_S
        done, late = [], []
        for q in self.ledger.rows.values():
            cond = str(q.get("condition_id") or "").lower()
            if q.get("foreign") or q.get("phase") != "settled" or q.get("redeem") not in ("manual", "failed") or not cond:
                continue
            age = now - float(q.get("settled_at") or 0)
            if cond in held:
                if age >= CLAIM_LATE_S and q.get("redeem") == "manual" and q.get("redeem_error") and not q.get("claim_late_said"):
                    late.append(q)
            elif age >= CLAIM_SEEN_S:   # just settled: the account's positions may not show it resolved yet
                if confirmed(cond):
                    q.update(redeem="done", redeem_tx=CLAIMED_ELSEWHERE, redeemed_at=now, redeem_error="")
                    done.append(q)
        gone = []
        for q in self.ledger.unclaimed_records():
            cond = str(q.get("condition_id") or "").lower()
            if cond not in held and confirmed(cond):
                gone.append(q["key"])
        self.claims_missing = missing
        if gone:
            try:   # not written (a full disk): marked at a later read; read_claims never raises (12-17 audit 8d4d4fb: it
                self.ledger.mark_claimed(gone, CLAIMED_ELSEWHERE, now)   # did, and the day's record and balance read failed)
            except (sqlite3.Error, OSError) as error:
                gone = []
                self.write_failed(error)
        for q in late:
            q["claim_late_said"] = now
        if done or late:
            self.save(*done, *late)
        if done or gone:
            LOG.info("别处已领取：%d 条（归档的 %d 条）", len(done) + len(gone), len(gone))
        if late:
            usd = sum((self.claims["markets"][c] for c in {str(q["condition_id"]).lower() for q in late}), D(0))
            windows = sorted({(q["start"], q["coin"]) for q in late})
            names = "、".join(mk.window_name(coin, start) for start, coin in windows[:3]) \
                + (f" 等 {len(windows)} 场" if len(windows) > 3 else "")
            self.problem(f"{names} 赢了，结算 {CLAIM_LATE_S // 60} 分钟后还没被自动领取（账户里这几场能领 ${usd:.2f}）："
                         + (self.x.redeem_problem() or "到网页上手动领取"), key="redeem-late")

    def apply_snapshot(self, rows: list[Row], began: float) -> None:
        self.snapshot = {r.id: r for r in rows}
        before, self.snapshot_began = self.snapshot_began, began
        mine = set()
        changed: dict[str, dict] = {}
        for q in self.open_quotes():
            for side, o in q["orders"].items():
                if o["state"] != "open" or not o.get("id"):
                    continue
                row = self.snapshot.get(o["id"])
                if row is not None:
                    mine.add(row.id)
                    if o.pop("missing", None) is not None:
                        changed[q["key"]] = q
                    if row.matched > dnum(o.get("filled")):
                        self.note_fill(q, side, row.matched)
                        changed[q["key"]] = q
                elif float(o.get("sent") or 0) < began - SEEN_MARGIN_S:
                    # Off the book only when two lists in a row leave it out: one list can miss a resting order (read
                    # page by page while orders come and go, or from a copy behind). Audit 12-09: one absence made it
                    # "gone" at once, and until its record was read (5 s, longer while that read failed) it was not
                    # cancelled at its cancel time, nor by 🛑, a switch to paper or the exit, nor counted as resting.
                    first = o.get("missing")
                    if first is None or float(first) < before:   # not left out by the list just before this one
                        o["missing"] = began
                    else:
                        o.pop("missing", None)
                        for k in GONE_AFRESH:   # an earlier episode's reads (audit 96203d7: its read_tries made the
                            o.pop(k, None)      # first failed read of this one wait the 120 s cap)
                        o.update(state="gone", gone=float(first), off_list=True, note="挂单列表里没有了（成交、被撤或到期）")
                    changed[q["key"]] = q
        self.unmanaged = [r for r in rows if r.id not in self.by_id and r.id not in self.by_hash]
        self.snapshot_at = self.now()
        twins = self.twins()
        if twins >= TWINS_ALERT:
            self.problem(f"账户里有 {twins} 张和本程序一模一样、但不是本程序下的挂单：同一个账户很可能还有另一个机器人在跑"
                         "（Railway 上的另一个服务、电脑上本地运行的）。两个一起跑会重复挂单、互相抢下单限速，请只留一个", key="twins")
        if changed:
            self.save(*changed.values())

    # ------------------------------------------------------------------ results
    async def log_fill_times(self, q: dict, cache: dict[str, Any]) -> bool:
        """Each filled side's fills with the moment they matched (the account's trades): the cancel-time review replays
        the window from them. Seen-at times from the snapshots stand in when the trades cannot be read. The trades also
        check what the record holds (check_fills)."""
        cid = q["condition_id"]
        if cid not in cache:
            try:
                log = await self.x.trade_log(cid)
                cache[cid] = (log, self.x.failed_fills(cid) if hasattr(self.x, "failed_fills") else {})
            except Exception as error:
                LOG.debug("成交时刻 %s：%s", q["slug"], error)
                cache[cid] = None
        got = cache[cid]
        if got is None:
            q["fill_log_tries"] = int(q.get("fill_log_tries") or 0) + 1
            if q["fill_log_tries"] < FILL_LOG_TRIES:   # read again after a wait that doubles (30 s, 60 s), not at the
                # settle loop's next pass (audit f5e3843: 10 s apart, the tries were spent in 20 s of a failing trades API)
                q["result_retry"] = self.now() + RESULT_RETRY_S * 2 ** (q["fill_log_tries"] - 1)
            return False
        log, failed = got
        wait = False
        for side in q["orders"]:
            wait = self.check_fills(q, side, log, failed) or wait
        if wait:   # a fill the chain FAILED, not given up on yet: settled later, its shares counted till then
            q["result_retry"] = min(self.now() + FAILED_RETRY_S, q["start"] + mk.period_of(q["coin"]) + FAILED_GRACE_S)
            return False
        for side, o in q["orders"].items():
            if dnum(o.get("filled")) > 0 and o.get("id") in log:
                o["fills_at"] = [[round(ts, 3), str(shares)] for ts, shares in sorted(log[o["id"]]) if ts > 0]
        q["fills_logged"] = True
        return True

    def checkable(self, o: dict) -> bool:
        """An order the account's trades are read for at settlement although nothing of it was recorded filled: one whose
        fills could not be verified, or one whose fills were read from the trades alone (its own record gone): the trades
        may have lagged then (audit 11-28: an empty trade list ended such an order at 0, and the 100 shares listed later
        were never read). It needs an id the trades know (its id, or its hash while the id may be the hash)."""
        return bool(o.get("unverified") or o.get("by_trades")) and bool(o.get("id") or (o.get("hash") and self.id_is_hash is not False))

    def check_fills(self, q: dict, side: str, log: dict[str, list[tuple[float, D]]], failed: dict[str, D]) -> bool:
        """An order's fills against the account's trades, read at settlement anyway (audit 11-28: what the record held was
        never checked). A fill the reads missed is added; shares the chain failed (FAILED trades: none came) are taken
        out when the failed trades account for the difference, FAILED_GRACE_S after the window's end (True till then:
        the window waits); an order whose fills could not be verified is verified by them, when they can tell (its id is
        known, or its hash is in them). Each change is said."""
        o = q["orders"][side]
        oid = o.get("id") or (o.get("hash") if o.get("hash") and self.id_is_hash is not False else "")
        if not oid:
            return False
        held = dnum(o.get("filled"))
        mine = log.get(oid) or []
        confirmed = sum((sh for _, sh in mine), D(0))
        name = f"{mk.window_name(q['coin'], q['start'])} {mk.SIDES_CN[side]}方"
        if mine and not o.get("id"):  # found under its hash: the hash is its id
            o["id"] = oid
            self.by_id[oid] = (q["key"], side)
            self.learn_id_is_hash(True)
        if confirmed - held > FILLS_TOLERANCE:
            o["filled"] = str(confirmed)
            if held <= 0:
                o["first_fill"] = min((ts for ts, _ in mine if ts > 0), default=float(q["start"]))
            o["note"] = (o.get("note") or "") + f"；结算时在成交记录里找到 {mk.fmt(confirmed)} 份（之前记的 {mk.fmt(held)} 份）"
            self.problem(f"{name}结算时在成交记录里找到 {mk.fmt(confirmed)} 份成交，之前记的是 {mk.fmt(held)} 份：已按成交记录改正",
                         key="fills-fixed")
        elif held - confirmed > FILLS_TOLERANCE and failed.get(oid, D(0)) > 0 \
                and confirmed + failed[oid] + FILLS_TOLERANCE >= held:
            if self.now() < q["start"] + mk.period_of(q["coin"]) + FAILED_GRACE_S:
                return True   # NEX retries a FAILED trade, which can still be CONFIRMED: not taken out yet
            o["filled"] = str(confirmed)
            o["note"] = (o.get("note") or "") + f"；{mk.fmt(held - confirmed)} 份成交在链上失败（FAILED），不算"
            self.problem(f"{name}有 {mk.fmt(held - confirmed)} 份成交在链上失败了（FAILED，结束 {FAILED_GRACE_S // 60} 分钟后"
                         f"仍没成功，没拿到份额）：已从成交里去掉，按 {mk.fmt(confirmed)} 份算", key="fills-fixed")
        if failed.get(oid, D(0)) > 0 and self.now() < q["start"] + mk.period_of(q["coin"]) + FAILED_GRACE_S:
            # shares FAILED for now that the record does not hold (its fills read before that trade was listed) can be
            # CONFIRMED all the same: the window waits for them as for those it holds (audit f5e3843: only a record
            # holding more than the trades confirmed waited; one holding none was settled at 0 for good, without them)
            return True
        if o.get("unverified") and o.get("id"):   # its id known (or its hash found as one): the trades are its whole story
            if abs(dnum(o.get("filled")) - confirmed) <= FILLS_TOLERANCE:
                o["unverified"] = False
                o["verified"] = f"结算时按成交记录核实：{mk.fmt(dnum(o.get('filled')))} 份"
            elif not o.get("gap_said"):   # more recorded than the trades show, no failed trade to explain it: still
                o["gap_said"] = True      # not verified (audit 96203d7: it was marked verified all the same)
                o["note"] = (o.get("note") or "") + f"；结算时成交记录里只有 {mk.fmt(confirmed)} 份，和记的对不上"
                self.problem(f"{name}记的成交是 {mk.fmt(dnum(o.get('filled')))} 份，成交记录里只有 {mk.fmt(confirmed)} 份，"
                             "差额说不清：按记的算，请到 Polymarket 核对", key="unverified")
        return False

    def unchecked(self, q: dict) -> list[str]:
        """A window settled without its trades (unread FILL_LOG_TRIES times): an order only they tell the fills of
        (checkable: ended by its trades, or not verified) is recorded unverified, and that is said. Audit f5e3843: such
        a window holding nothing was settled at 0 without a word, a fill its trades listed late dropped for good. The
        sides so recorded now."""
        sides = [side for side, o in q["orders"].items() if self.checkable(o) and not o.get("unverified")]
        if not sides:
            return sides
        for side in sides:
            o = q["orders"][side]
            o.update(unverified=True, note=(o.get("note") or "") + "；结算时成交记录一直读不到，没能核对，按已知的记")
        self.problem(f"{mk.window_name(q['coin'], q['start'])} {'、'.join(mk.SIDES_CN[s] for s in sides)}方：结算时成交记录读了 "
                     f"{FILL_LOG_TRIES} 次都没读到，没能核对有没有漏记的成交，按已知的记（"
                     + "、".join(f"{mk.SIDES_CN[s]} {mk.fmt(dnum(q['orders'][s].get('filled')))} 份" for s in sides)
                     + "）；请到 Polymarket 核对这一场", key="unverified")
        return sides

    async def settle_pass(self) -> None:
        now = self.now()
        results: dict[str, str | None] = {}
        prices: dict[str, str] = {}
        logs: dict[str, Any] = {}
        told: dict[str, list[tuple[dict, dict]]] = {}
        redone: set[str] = set()
        for q in self.open_quotes():
            if q["phase"] != "closed":
                continue
            filled = {side: dnum(o.get("filled")) for side, o in q["orders"].items()}
            if not any(filled.values()) and not any(self.checkable(o) for o in q["orders"].values()):
                q["phase"] = "settled"
                q["pnl"] = 0.0
                self.save(q)
                continue
            if now < q["start"] + mk.period_of(q["coin"]) + SETTLE_AFTER_S or now < float(q.get("result_retry") or 0):
                continue
            if not q.get("fills_logged") and int(q.get("fill_log_tries") or 0) < FILL_LOG_TRIES:
                if not await self.log_fill_times(q, logs):
                    self.save(q)
                    continue
            # settled without its trades: not quietly (audit f5e3843), recorded unverified and said
            marked = [] if q.get("fills_logged") else self.unchecked(q)
            filled = {side: dnum(o.get("filled")) for side, o in q["orders"].items()}   # as the trades checked them
            if not any(filled.values()) and all(side in marked or not o.get("unverified") for side, o in q["orders"].items()):
                # nothing bought, the trades read again to be sure: settled at 0 without a result read or a notice, as
                # the old CLOB's unfilled windows are at once (12-16: on NEX, where every order off the book is ended
                # by its trades, each unfilled window read its result and said "成交 涨 0 / 跌 0，盈亏 +0.00"). So too
                # when its trades could not be read, nothing known bought: unchecked() just recorded it unverified (the
                # review lists it) and said so, once in ten minutes for all of them; a result read and that notice for
                # each would be a message a window for as long as the trades stay unreadable
                q.pop("resettle", None)
                q.update(phase="settled", pnl=0.0)
                self.save(q)
                continue
            slug = q["slug"]
            if slug not in results:
                try:
                    m = await self.pub.market(slug)
                    results[slug] = (mk.winner(m) or (mk.SPLIT if mk.split(m) else None)) if m else None
                    prices[slug] = str((m or {}).get("outcomePrices") or "")
                except Exception as error:
                    LOG.debug("结果 %s：%s", slug, error)
                    results[slug] = None
            win = results[slug]
            if win is None:
                q["result_retry"] = now + RESULT_RETRY_S
                if now >= q["start"] + mk.period_of(q["coin"]) + RESULT_LATE_S and now >= float(q.get("late_said") or 0) + RESULT_LATE_S:
                    # a result is only a 1/0 or a 50/50 resolution: anything else (the last trades' prices while the
                    # resolution is pending) is waited out, and a wait this long is said (audit 11-28), not settled on
                    q["late_said"] = now
                    self.problem(f"{mk.window_name(q['coin'], q['start'])} 结束 {mk.span(now - q['start'] - mk.period_of(q['coin']))}了还没有结算结果"
                                 f"（Gamma 的价格 {prices.get(slug) or '读不到'}），它的持仓还算在风控里；请到 Polymarket 核对这一场",
                                 key="result-late")
                self.save(q)
                continue
            price = dnum(q["price"])
            cost = sum((v * price for v in filled.values()), D(0))
            payout = sum((v * mk.paid(win, side) for side, v in filled.items()), D(0))
            foreign = bool(q.get("foreign"))   # another account's (改绑): its result for the record; not claimed from here
            auto = self.s.auto_redeem and self.x.live and not foreign
            why = self.x.redeem_problem() if auto and payout > 0 else ""
            redeem = "none" if foreign or payout <= 0 else "pending" if auto and not why else "manual"
            again = str(q.pop("resettle", None) or "")   # settled before, without a fill found since (restore_ghost)
            if again:
                redone.add(slug)
                if again != "none":   # owed or claimed then: that claim is the market's whole position, this fill's too.
                    # Where it stands now: one made since the restore (the claim loop takes the record, phase or not)
                    # stays made (12-16: put back to "pending", the market was claimed a second time)
                    redeem, why = str(q.get("redeem") or again), ""
            q.update(phase="settled", result=win, pnl=float(payout - cost), settled_at=now, redeem=redeem)
            if why:  # claimed after a restart that brings the key. Not said now: Polymarket claims most wallets' wins
                q["redeem_error"] = why   # itself half a minute after the end; one the account still holds CLAIM_LATE_S
                                          # on is said then (reconcile_claims; 12-06: said for every win, needlessly)
            self.save(q)
            if foreign:
                continue
            if win == mk.SPLIT:
                self.problem(f"{mk.window_name(q['coin'], q['start'])} 按 50/50 结算（没有输赢），两边每份都按 50¢ 算", key="split")
            told.setdefault(slug, []).append((q, filled))
        for slug, done in told.items():
            q, win = done[0][0], done[0][0]["result"]
            up = sum((f.get("up", D(0)) for _, f in done), D(0))
            down = sum((f.get("down", D(0)) for _, f in done), D(0))
            levels = f"{len(done)} 档" if len(done) > 1 else ""
            again = slug in redone   # settled before without a fill found since: said as that, or it reads as a second window
            self.notify(f"{'重新结算' if again else '结算'} {mk.window_name(q['coin'], q['start'])}：结果{mk.RESULT_CN[win]}，"
                        f"{levels}成交 涨 {mk.fmt(up)} / 跌 {mk.fmt(down)}，盈亏 {sum(p['pnl'] for p, _ in done):+.2f} 美元"
                        + ("（补上了后来找回的成交，这一场以这次为准）" if again else ""))

    def redeem_again(self) -> int:
        """At start: a claim given up on (six failures), or left for the website for want of a Relayer key, is tried
        again when this process can claim (a restart is when a new key comes in)."""
        if not (self.s.auto_redeem and self.x.live) or self.x.redeem_problem():
            return 0
        try:   # a ledger that cannot be written (a full disk) leaves them archived, tried again at the next start: the
            back = self.ledger.restore_unclaimed()   # start goes on, held, its cancel loop running (audit f5e3843: the
        except (sqlite3.Error, OSError) as error:    # error ended run() before it, and each restart ended so)
            self.write_failed(error)
            back = []
        for q in back:  # archived after two days, still this bot's to claim (audit 11-27)
            self._index(q)
        again = [q for q in self.ledger.rows.values() if unclaimed(q)]
        for q in again:
            q.update(redeem="retry", redeem_tries=0, redeem_retry=0, redeem_error="")
        if again:
            self.save(*again)
            LOG.info("重新领取 %d 条", len(again))
        return len(again)

    async def redeem_pass(self) -> None:
        if not (self.s.auto_redeem and self.x.live):
            return
        now = self.now()
        if now - self.redeem_at < 20:
            return
        for q in list(self.ledger.rows.values()):
            if q.get("redeem") not in ("pending", "retry") or now < float(q.get("redeem_retry") or 0) or q.get("foreign"):
                continue
            self.redeem_at = now
            same = [p for p in self.quotes_of(q["slug"]) if p.get("redeem") in ("pending", "retry")]
            # a V2 market's claims by its positions (audit 96203d7), the paying ones: the winning side's (both on a 50/50
            # market); the losing side's would be a transaction of its own that pays nothing
            positions = sorted({str(o.get("asset") or "") for p in same for side, o in p["orders"].items()
                                if o.get("asset") and (p.get("result") is None or mk.paid(p.get("result"), side) > 0)}) \
                if str(q.get("version") or "").lower() == "v2" else None
            try:
                tx = await self.x.redeem(q["condition_id"], positions=positions)
            except Exception as error:
                tries = int(q.get("redeem_tries") or 0) + 1
                for p in same:
                    p.update(redeem="retry" if tries < REDEEM_TRIES else "failed", redeem_tries=tries,
                             redeem_retry=now + REDEEM_RETRY_S, redeem_error=clip(error, 200))
                self.save(*same)
                self.problem(f"领取 {q['slug']} 失败（第 {tries} 次）：{error}", key="redeem")
                return
            for p in same:
                p.update(redeem="done", redeem_tx=tx, redeemed_at=now)
            self.save(*same)
            LOG.info("已领取 %s：%s", q["slug"], tx)
            return

    # ------------------------------------------------------------------ takeover
    def matches_settings(self, q: dict) -> str:
        """Why a resting record no longer fits the settings ("" when it does). The orders' own expiry is not compared
        (12-17): a cancel-time change (the review's one tap moves the expiry with it) withdrew every resting window
        without a fill and quoted it again at the back of the queue, a day of windows' queue places lost. The cancel goes
        by the settings of now (cancel_pass); a resting order keeps the expiry it was signed with, the backstop of a
        cancel that fails, and an order placed from now on is signed with the new one."""
        level, ms = int(q["level"]), self.ms(q["coin"])
        if q["coin"] not in self.s.coins:
            return "设置不同（不再挂这个市场）"
        if level >= len(ms.levels):
            return "设置不同（档位减少）"
        lv = ms.levels[level]
        if dnum(q["price"]) != lv.price or dnum(q["shares"]) != lv.shares:
            return "设置不同（价格或份数）"
        if q["start"] > self.now() + ms.ahead_s:
            return "设置不同（超出提前范围）"
        if level and ms.deep_ahead_s and q["start"] > self.now() + ms.deep_ahead_s:   # (audit 96203d7: lowering it left
            return "设置不同（深档超出范围）"                                          # the deep levels resting)
        if not ms.quotes_weekend(q["coin"]) and mk.on_weekend(q["start"]):
            return "设置不同（周末不挂）"
        return ""

    def settings_withdraw(self, q: dict) -> str:
        """Why new settings withdraw a resting record ("" when it stays): one that no longer fits them, unless it has a
        fill and nothing of it could add one-sided shares (risk_withdrawals: what rests of it can only pair what was
        bought). A record with a fill is never quoted again, so withdrawing its other side would leave the fill
        one-sided for good (audit 11-27: a tap on the review's 改成开场前 X 秒撤单 did that to every half-filled
        window). Such a record keeps resting as it is, until the cancel time."""
        why = self.matches_settings(q)
        if why and self.pairs_only(q):
            q["note"] = f"{why}，但这一档有成交，另一边留着配对，到撤单时间照常撤"
            self.hedges_kept += 1
            return ""
        return why

    def pairs_only(self, q: dict) -> bool:
        """A record with a fill of which nothing could add one-sided shares (risk_withdrawals leaves it): new settings
        leave it resting (settings_withdraw, and its dry run settings_preview)."""
        return any(dnum(o.get("filled")) > 0 for o in q["orders"].values()) \
            and q["key"] not in {r["key"] for r in self.risk_withdrawals(q["slug"])}

    def settings_preview(self, new: Settings) -> dict[str, Any]:
        """What apply_settings(new) would withdraw now, nothing done (12-17: the page asks before a change in live
        trading): the windows it would quote again under `new` (their queue place lost), those it would not quote again
        now (NOT_REQUOTED, with why: levels by reason), and the levels in all, by settings_withdraw's rule without its
        notes and counts. Read through a shallow copy of the engine that trades by `new`: self.s itself is never
        swapped, so an export reading it in a thread meanwhile (export.from_engine) sees the settings in force. What is
        called on the copy only reads (matches_settings, expiration, for_market, risk_withdrawals)."""
        view = copy.copy(self)
        view.s = new
        requote, dropped, reasons, levels = set(), set(), collections.Counter(), 0
        for q in self.open_quotes():
            if q["phase"] != "active" or not (why := view.matches_settings(q)) or view.pairs_only(q):
                continue
            levels += 1
            gone = NOT_REQUOTED.get(why)
            (dropped if gone else requote).add(q["slug"])
            if gone:
                reasons[gone] += 1
        return {"requote": sorted(requote), "dropped": sorted(dropped), "reasons": dict(reasons), "levels": levels}

    def take_over(self) -> tuple[int, int]:
        """The records left open by the last process, taken over: written in one go (audit 12-09: one write each, 1.7 s
        at 40000 records, the event loop waiting)."""
        kept = changed = 0
        now = self.now()
        self.revive()
        taken = self.open_quotes()
        for q in taken:
            for o in q["orders"].values():
                if o["state"] in ("placing", "prepared") and not o.get("hash") and not o.get("id"):
                    # stopped before it was signed: its hash is written before the first byte of it goes (on_signed), so
                    # not a byte was sent and it rests nowhere (audit f5e3843: taken for unknown, it held a switch to
                    # paper trading and its level until its signed expiry, up to a day, and was said unverifiable then)
                    o.update(state="not_sent", note="上次进程在签名前停止，没发出")
                elif o["state"] in ("placing", "prepared"):
                    # the previous process stopped mid-send: it may rest; looked for by its hash (written before the send)
                    o.update(state="unknown", unknown_at=now, note="上次进程在发送中停止")
                elif o["state"] == "unknown":
                    o["unknown_at"] = now   # a fresh grace to be found in
            if q["phase"] == "active":
                why = self.settings_withdraw(q)
                if why:
                    self.close(q, why, free=True, save=False)
                    changed += 1
                else:
                    kept += 1
        if taken:
            self.save(*taken)
        return kept, changed

    def note_settings(self, new: Settings, via: str) -> None:
        """A settings change kept with when and how it came (the page, Telegram's button, a restart on new variables):
        the review sets results before and after it side by side. Only the values the page shows (no key, no token)."""
        values = config.current_values(new)
        try:
            before = json.loads(self.ledger.get("settings_now") or "null")
        except ValueError:
            before = None
        if isinstance(before, dict):
            # the same setting however written (12-08: the levels read back as 48-40x20 where they were listed one by one)
            changes = [[k, str(before.get(k, "")), v] for k, v in values.items() if not config.same_value(k, str(before.get(k, "")), v)]
            if changes:
                self.settings_log.append({"at": round(self.now(), 1), "via": via, "changes": changes})
                self.put("settings_log", json.dumps(list(self.settings_log), ensure_ascii=False))
        if before != values:
            self.put("settings_now", json.dumps(values, ensure_ascii=False))

    def read_versions(self) -> list[dict[str, Any]]:
        """The versions of the trading code (config.TRADING_VERSIONS) this ledger has run under, each with when it began
        here, kept the first time it is seen: that moment for a new one; for the ones already out when the log began,
        the time the list names (when they went out: nobody wrote down when they first ran here)."""
        try:
            log = json.loads(self.ledger.get("version_log") or "[]")
        except ValueError:
            log = []
        log = [e for e in log if isinstance(e, dict) and e.get("id") and e.get("at")] if isinstance(log, list) else []
        known = {e["id"] for e in log}
        fresh = [(when, note) for when, note in config.TRADING_VERSIONS if when not in known]
        if not fresh:
            return log
        newest, begun = config.TRADING_VERSIONS[-1][0], bool(log)
        for when, note in fresh:
            went_out = mk.dt.datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=mk.BEIJING).timestamp()
            first_seen = self.now() if begun and when == newest else went_out   # a new one, seen starting right now
            log.append({"id": when, "at": float(int(max(first_seen, went_out))), "note": note})
        log.sort(key=lambda e: float(e["at"]))
        self.put("version_log", json.dumps(log, ensure_ascii=False))
        return log

    def update_points(self, limit: int = 12) -> list[dict[str, Any]]:
        """The moments the bot was changed, the latest first: a settings change (how, and which settings) or a new version
        of the trading code (what changed). The review's 上次更新起 starts at the first one; the page lists the others to
        start from instead."""
        labels = {k: label for k, label, _ in config.CONTROL_KEYS}
        # copies (made at once, under the interpreter's lock): read from an export's thread while the event loop logs a
        # change, the deque itself raised "mutated during iteration" (audit 96203d7)
        points = [{"at": float(e["at"]), "kind": "版本更新", "text": str(e.get("note") or "")} for e in tuple(self.version_log)]
        for e in tuple(self.settings_log):
            if e.get("changes"):
                names = "、".join(dict.fromkeys(labels.get(c[0], c[0]) for c in e["changes"]))
                points.append({"at": float(e["at"]), "kind": "改参数", "text": f"{e.get('via') or ''}：{names}".lstrip("：")})
        now = self.now()
        points = sorted((p for p in points if p["at"] <= now), key=lambda p: -p["at"])[:limit]
        return [{**p, "when": mk.hm(p["at"])} for p in points]

    def apply_settings(self, new: Settings, via: str = "网页") -> int:
        """New settings in force at once (the web console): a resting record that no longer fits them is withdrawn and
        quoted again under the new ones; one that fits keeps its place in the queue. Returns the withdrawn count."""
        self.note_settings(new, via)
        self.s = new
        if hasattr(self.x, "settings"):
            self.x.settings = new
        for name, rate, burst in (("orders", new.order_rate, new.order_burst), ("cancels", new.cancel_rate, new.cancel_burst)):
            bucket = getattr(self.x, name, None)
            if name == "orders" and hasattr(self.x, "set_order_limits"):
                self.x.set_order_limits(rate, burst)  # kept under the account's tier
            elif bucket is not None and hasattr(bucket, "rate"):
                bucket.rate, bucket.burst = rate, burst
        if not self.x.live and hasattr(self.x, "cash"):
            self.x.cash = new.paper_balance
            self.balance = new.paper_balance
        changed = 0
        self.hedges_kept = 0
        self.withdrawn = {"requote": set(), "dropped": set(), "reasons": collections.Counter()}
        closed = []
        for q in self.open_quotes():
            if q["phase"] == "active" and (why := self.settings_withdraw(q)):
                self.close(q, why, free=True, save=False)
                closed.append(q)
                changed += 1
                gone = NOT_REQUOTED.get(why)   # said by the window, quoted again or not (the count is of levels)
                self.withdrawn["dropped" if gone else "requote"].add(q["slug"])
                if gone:
                    self.withdrawn["reasons"][gone] += 1
        if closed:
            self.save(*closed)
        self.full_scan_at = self.sweep_at = self.shut_scan_at = self.front_all_at = 0.0  # new coins, a wider range: looked
                                                                                          # for at the next poll
        self.version += 1
        return changed

    def withdraw(self, key: str) -> str:
        """One window level withdrawn by hand (the console's 撤): not quoted again."""
        if self.blocked == STARTING:   # nothing withdrawn before the account is checked; marked, the level would rest on
            return "程序正在启动，还没核对账户：这一档没撤，过几秒再撤"   # unwithdrawn (audit f5e3843)
        q = self.ledger.rows.get(key)
        if q is None:
            return "没有这条记录"
        if q["phase"] != "active":
            return f"这一场已经是 {q['phase']}，不用撤"
        self.close(q, "网页手动撤单", free=True, save=False)
        q["permanent"] = q["manual"] = True
        self.save(q)
        return f"{mk.window_name(q['coin'], q['start'])} 第 {int(q['level']) + 1} 档在撤单，不再重挂"

    async def emergency(self) -> str:
        """Pause, and cancel at once every order the bot signed (by id, an unknown one by its hash); with
        PREOPEN_KEY_EXCLUSIVE=on also every open order of the API key. The cancel loop keeps at whatever is left. A
        resume asked meanwhile waits for it (self.ops)."""
        async with self.ops:
            return await self._emergency()

    async def _emergency(self) -> str:
        n = self.pause("网页上点了 🛑 紧急停止")
        extra = ""
        if self.s.key_exclusive and not self.blocked:   # blocked: the key is another account's (audit 96203d7)
            try:
                r = await self.x.cancel_all()
                self.mark_cancelled(r)
                extra = f"，按 API Key 一次撤掉 {len(r.canceled)} 张"
            except Exception as error:
                self.problem(f"紧急停止：按 API Key 一次撤光失败（{error}），按记录逐张撤", key="emergency")
                extra = f"，按 API Key 一次撤光失败（{error}）"
        try:
            await self.cancel_pass(sweep_all=True)
        except Exception as error:
            self.problem(f"紧急停止：撤单出错（{error}），撤单循环继续撤", key="emergency")
        left = self.may_rest()   # the late answers' and the sends judged refused too (audit 12-08: "all cancelled"
                                 # was said while those rested)
        text = f"已暂停，{n} 场在撤单{extra}" + (f"；还有 {left} 张在撤/核对中，撤单循环继续{self.withdraw_eta(left)}" if left
                                              else "；本程序的挂单都已撤掉")
        self.notify(f"🛑 紧急停止：{text}")
        return text

    def withdraw_eta(self, left: int) -> str:
        """How long `left` orders take to cancel at the cancel bucket's rate, said when it is more than a moment (a
        withdrawal cancels a second of the bucket a pass, the passes a second apart: audit f5e3843)."""
        rate = max(1.0, float(self.s.cancel_rate))
        return f"（每秒撤约 {rate:g} 张，大约 {mk.span(left / rate)}撤完）" if left > 2 * rate else ""

    # ------------------------------------------------------------------ operator
    def drop_unsent(self, why: str) -> int:
        """Orders signed and waiting for the sender, not one byte sent: answered not sent (a stop or a pause is not
        followed by new orders reaching the book; audit 11-27)."""
        drop = getattr(self.x, "drop_unsent", None)
        return drop(why) if callable(drop) else 0

    def pause(self, why: str = "手动暂停", detail: str = "", close: bool = True) -> int:
        """Stop placing and withdraw everything; when and why kept (across a restart too) for 📊, 🩺 and the page.
        close=False: the pause on record only, the caller withdraws (switching to paper trading: its own reason)."""
        self.drop_unsent("已暂停")
        self.paused = True
        self.put("paused", "1")
        # an error's words in it blotted out as kept (12-17 audit 8d4d4fb: kept whole, a key changed since came out of
        # the ledger and its exports; so the notes of mark_cancelled, unknown_expired and read_final)
        self.pause_note = {"at": self.now(), "why": why, "detail": redact(detail)}
        self.put("pause_note", json.dumps(self.pause_note, ensure_ascii=False))
        LOG.warning("暂停：%s %s", why, detail)
        return self.close_all("暂停") if close else 0

    def pause_mark(self) -> str:
        """Which pause this is ("-": none): a resume confirmation offered under one is not taken under another (a tap
        held back does not undo a pause made after it was offered; audit 12-08)."""
        return f"{float(self.pause_note.get('at') or 0):.3f}" if self.paused else "-"

    def restore_pause(self, paused: bool, note: dict[str, Any]) -> None:
        """The pause as it was before a pause on record for a while (switch_live), nothing else done."""
        self.paused, self.pause_note = paused, dict(note) if paused else {}
        self.put("paused", "1" if paused else "0")
        self.put("pause_note", json.dumps(self.pause_note, ensure_ascii=False) if self.pause_note else "")

    def pause_text(self) -> str:
        """Since when and why: "11-23 03:12 起：本程序的挂单在别处被成批撤掉"."""
        at = float(self.pause_note.get("at") or 0)
        return (f"{mk.hm(at)} 起：" if at else "") + str(self.pause_note.get("why") or "原因没有记下")

    def pause_detail(self) -> str:
        """Which windows and the exchange's word for it, as the pause kept them. A pause made by the versions up to
        11-25 for orders the exchange had ended as MATCHED says so: those were fills, nothing was cancelled elsewhere."""
        detail = str(self.pause_note.get("detail") or "")
        said = re.search(r"交易所状态 ([A-Za-z_/]+)", detail)
        words = {w.upper().removeprefix("ORDER_STATUS_") for w in said.group(1).split("/")} if said else set()
        if words and words <= set(MATCHED_STATES) and self.pause_note.get("why") == EXTERNAL_WHY:
            detail += "。这次是误报：MATCHED 是成交，不是撤单（旧版本把吃满的单当成了被别处撤掉，已修复），点 ▶️ 恢复即可"
        return detail

    def read_pause_note(self) -> dict[str, Any]:
        """The pause kept by pause(); one kept by an older version, which kept no reason, read from its records."""
        try:
            note = json.loads(self.ledger.get("pause_note") or "{}")
        except ValueError:
            note = {}
        return note if isinstance(note, dict) and note.get("why") else self.pause_from_records()

    def pause_from_records(self) -> dict[str, Any]:
        """When and why from the records a pause closed: it closes every active record as 暂停 at once, and the guard's
        pause follows a batch closed as 被别处成批撤掉 (the website's 取消所有, another program, the exchange)."""
        rows = list(self.ledger.rows.values())
        paused = [float(q.get("closing_at") or 0) for q in rows if q.get("reason") == "暂停"]
        if not paused:
            return {"at": 0.0, "why": "原因没有记下（升级前暂停的，暂停时没有挂着的单）", "detail": ""}
        at = max(paused)
        batch = [q for q in rows if "被别处成批撤掉" in str(q.get("reason") or "")
                 and at - PAUSE_LOOKBACK_S <= float(q.get("closing_at") or 0) <= at + 1]
        if batch:
            return {"at": at, "why": EXTERNAL_WHY, "detail": self.external_detail(batch)}
        return {"at": at, "why": "手动暂停（Telegram 或网页上的 ⏸ 暂停，或网页上的 🛑 紧急停止）", "detail": ""}

    @staticmethod
    def external_detail(records: list[dict]) -> str:
        """Which windows' orders went and the exchange's word for it: "SOL 11-24 03:10、XRP 11-24 03:10，共 2 场；
        交易所状态 CANCELED；V2 市场"."""
        windows = sorted({(int(q["start"]), str(q["coin"])) for q in records})
        statuses = sorted({m.group(1) for q in records if (m := re.search(r"成批撤掉（([^）]*)）", str(q.get("reason") or "")))})
        versions = sorted({str(q["version"]).upper() for q in records if q.get("version")})
        names = "、".join(mk.window_name(c, t) for t, c in windows[:4])
        return (names + (f" 等 {len(windows)} 场" if len(windows) > 4 else f"，共 {len(windows)} 场")
                + (f"；交易所状态 {'/'.join(statuses)}" if statuses else "") + (f"；{'/'.join(versions)} 市场" if versions else ""))

    def resume(self) -> None:
        self.paused = False
        self.put("paused", "0")
        self.pause_note = {}
        self.put("pause_note", "")
        for slug in list(self.timers):
            self.timers.pop(slug).cancel()
            self.enqueue(slug)
        self.sweep()

    async def withdraw_all(self, reason: str, deadline_s: float = 60.0) -> int:
        """Stop placing, close every active record and keep cancelling until the CLOB has answered for everything that
        may rest (withdraw_waits), or the deadline: a cancel that failed or was refused is asked again, after the wait
        the server asked for. Returns how many orders may still rest."""
        if self.blocked:
            return 0
        self.stopping = self.stopping or reason
        self.drop_unsent(reason)
        self.close_all(reason)
        begun = self.now()
        end = time.monotonic() + deadline_s
        while True:
            for q in self.open_quotes():
                for o in q["orders"].values():
                    o.pop("retry", None)
            try:
                await self.cancel_pass(sweep_all=True)
            except Exception as error:  # one failed pass does not end the withdrawal
                LOG.warning("撤单出错（%s），继续撤", error)
            left = time.monotonic() < end and self.withdraw_waits(begun)
            if not left:
                break
            pause = max(WITHDRAW_PAUSE_S, min(self.cancel_wait_until - self.now(), 10.0))
            await asyncio.sleep(max(0.0, min(pause, end - time.monotonic())))
        reader = self.ghost_reader   # the answered ghosts' reads under way: what they bought is in the ledger before a
        if reader is not None and not reader.done():   # switch to paper (the live ledger is not read then) or the exit
            await asyncio.wait({reader}, timeout=max(0.0, end - time.monotonic()))   # (audit 96203d7)
        return self.may_rest()

    def stray_done(self, order_id: str) -> None:
        self.strays.discard(order_id)
        self.stray_until.pop(order_id, None)

    def strays_left(self, now: float) -> int:
        """The late answers' orders that may still rest: each until the CLOB answers for it or its signed expiry passes
        (audit 12-08: one the CLOB left out of its answer was asked for ever, and every switch to paper refused)."""
        return sum(1 for i in self.strays if now < self.stray_until.get(i, float("inf")))

    def may_rest(self) -> int:
        """Orders that may still rest: the records' (MAY_REST), the late answers' (strays) and the sends judged
        refused not answered for yet (ghosts): a switch to paper trading or the exit counts them all (audit 12-07)."""
        now = self.now()
        return (sum(1 for q in self.open_quotes() if now < float(q["expiration"]) + EXPIRED_MARGIN_S   # past its
                    for o in q["orders"].values() if o["state"] in MAY_REST)   # signed expiry an order rests nowhere
                + self.strays_left(now) + sum(1 for g in self.ghosts.values() if not g.get("answered") and now < float(g.get("start") or 0)))

    def withdraw_waits(self, begun: float) -> int:
        """The orders a withdrawal begun at `begun` still waits for: an open one (its cancel not answered); one whose
        placement is in flight (its answer says what rests); one of unknown state the CLOB has not answered for since
        `begun` (by its hash; with PREOPEN_KEY_EXCLUSIVE=on, without a usable hash, until its market is swept). An
        order past its expiration rests nowhere. 11-19 review: only open orders were waited for, so an unknown one
        whose first cancel failed or was refused was not asked again."""
        now = self.now()
        n = 0
        for q in self.open_quotes():
            if now >= float(q["expiration"]) + EXPIRED_MARGIN_S:
                continue
            for o in q["orders"].values():
                if o["state"] == "open":
                    n += 1
                elif o["state"] in UNSURE:
                    if q["slug"] in self.placing:
                        n += 1
                    elif o.get("hash") and self.id_is_hash is not False:
                        n += float(o.get("hash_answered") or 0) < begun
                    elif self.s.key_exclusive and now < q["start"]:
                        n += not q.get("swept")
        # an order that answered after its record was judged, a send judged refused: cancelled until the CLOB answers
        # (audit 12-07: not waited for, the exit or a switch to paper trading left them resting)
        n += self.strays_left(now) + sum(1 for g in self.ghosts.values() if not g.get("answered") and now < float(g.get("start") or 0))
        return n

    async def wind_down(self, tasks: list[asyncio.Task]) -> int:
        """The exit, in order: nothing new is placed (hold() says stopping) nor sent (what is signed and waits is
        answered not sent); the loops stop; a placement in flight gets its answer before the workers stop (cut off
        mid-send, its orders could rest with no answer read); then, with PREOPEN_CANCEL_ON_EXIT=on, everything is
        withdrawn. Returns how many orders may still rest."""
        self.stopping = self.stopping or "程序退出"
        # signed and not sent: not sent now, before anything is waited for (audit 12-07: the sender went on after the
        # workers; audit 96203d7: the queue was sent while the exit waited for the requests in flight; 12-17 audit
        # 8d4d4fb: and while it waited for the loops to stop, the feed's close up to a second). A request in flight
        # still finishes, its answer read by its worker (let_placements_finish); cancels are not stopped
        self.drop_unsent("程序退出")
        stop = getattr(self.x, "stop_sending", None)
        if callable(stop):
            stop()
        for h in self.timers.values():
            h.cancel()
        workers = [t for t in tasks if t.get_name().startswith("worker")]
        loops = [t for t in tasks if t not in workers]
        workers += list(self.rushers)   # a fresh window's one-window worker: as the workers (its answer read first)
        for t in loops:
            t.cancel()
        await asyncio.gather(*loops, return_exceptions=True)
        lookups = list(self.lookups)   # announced windows being read: not taken now
        for t in lookups:
            t.cancel()
        await asyncio.gather(*lookups, return_exceptions=True)
        await self.let_placements_finish(PLACING_DRAIN_S)
        for t in workers:
            t.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        for h in self.timers.values():
            h.cancel()
        resting = self.may_rest()
        if self.s.cancel_on_exit:
            resting = await self.withdraw_all("程序退出", deadline_s=30)
            LOG.info("退出撤单完成，可能还挂着 %d 张", resting)
        if self.ghost_reader is not None and not self.ghost_reader.done():   # the ghosts stay kept: read after the
            self.ghost_reader.cancel()                                         # restart
            await asyncio.gather(self.ghost_reader, return_exceptions=True)
        return resting

    async def let_placements_finish(self, seconds: float) -> None:
        """The exit: a placement in flight gets its answer (what rests, under which id) before the workers stop; cut off
        mid-send, its orders could rest with no answer read. Nothing new starts meanwhile (hold() says stopping)."""
        end = time.monotonic() + seconds
        while self.placing and time.monotonic() < end:
            await asyncio.sleep(0.05)
        if self.placing:
            LOG.warning("退出：%d 场的下单还没回应，不再等", len(self.placing))

    # ------------------------------------------------------------------ loops
    async def sleep(self, seconds: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.stop.wait(), timeout=max(0.0, seconds))

    async def discovery_loop(self) -> None:
        """Each coin's next window by the direct path (fast around the expected listing), and the sweep."""
        while not self.stop.is_set():
            try:
                await self.scan_front()
            except PublicThrottled as t:
                self.problem(f"公共接口限流：{t}", key="public-429")
                await self.sleep(t.seconds)
            except Exception as error:
                self.problem(f"扫描出错：{error}", key="scan-error")
                await self.sleep(5)
            await self.sleep(self.poll_wait())

    async def stuck_loop(self) -> None:
        """The books of the windows the matching engine does not know yet, a second (stuck_pass); idle without one."""
        while not self.stop.is_set():
            wait = BOOK_WATCH_S
            if self.stuck:
                try:
                    wait = await self.stuck_pass()
                except Exception as error:
                    LOG.warning("盯盘口出错：%s", error)
            await self.sleep(wait)

    async def scan_loop(self) -> None:
        """The full pass a minute, apart from the fast poll: a slow or failing pass never delays the next listing."""
        while not self.stop.is_set():
            try:
                await self.scan_full()
            except PublicThrottled as t:
                self.problem(f"公共接口限流：{t}", key="public-429")
                await self.sleep(t.seconds)
            except Exception as error:
                self.full_scan_at = self.now() - FULL_SCAN_S + 10  # tried again in 10 s
                self.problem(f"全量扫描出错：{error}", key="full-scan-error")
            await self.sleep(5)

    async def cancel_loop(self) -> None:
        """Alone in its task: a slow reconcile (its reads time out after 15 s) never holds a cancel back. A pass every
        second, and one right at the next cancel time when that comes sooner (12-05: a pass a second sent a cancel up
        to a second after its time, half a second on average)."""
        while not self.stop.is_set():
            wait = CANCEL_TICK_S
            try:
                await self.cancel_pass()
                wait = self.cancel_wait()
            except Exception as error:
                LOG.exception("撤单循环出错")
                self.problem(f"撤单循环出错：{error}", key="cancel-loop")
            await self.sleep(wait)

    def cancel_wait(self) -> float:
        """Seconds to the next cancel pass: CANCEL_TICK_S, or a hair past the next cancel time (or failed cancel's
        retry) the last pass saw, when that comes sooner."""
        return min(CANCEL_TICK_S, max(CANCEL_HAIR_S, self.next_cancel_at - self.now() + CANCEL_HAIR_S))

    async def reconcile_loop(self) -> None:
        while not self.stop.is_set():
            try:
                await self.reconcile_pass()
                if self.fills_pending:
                    lines, self.fills_pending = self.fills_pending, []
                    self.notify("成交：\n" + "\n".join(lines[:30]) + (f"\n……共 {len(lines)} 笔" if len(lines) > 30 else ""))
            except Exception as error:
                LOG.exception("核对循环出错")
                self.problem(f"核对循环出错：{error}", key="reconcile-loop")
            await self.sleep(1.0)

    async def account_loop(self) -> None:
        while not self.stop.is_set():
            began = self.now()
            try:
                await self.account_once()
                wait = max(self.s.snapshot_s, 2 * self.snapshot_took) - (self.now() - began)
            except Exception as error:
                self.problem(f"读账户失败：{error}", key="account-error")
                wait = 10
            await self.sleep(wait)

    async def settle_loop(self) -> None:
        archive_at = 0.0
        self.clock_at = self.now()   # checked at the start (run)
        while not self.stop.is_set():
            try:
                if self.now() - self.clock_at > (CLOCK_EVERY_S if self.skew_pending is None else CLOCK_CONFIRM_S):
                    self.clock_at = self.now()
                    await self.sync_clock()
                await self.settle_pass()
                await self.claims_pass()
                self.feed_watch()
                if self.now() - archive_at > 3600:
                    archive_at = self.now()
                    # the archive is kept for the review (about 15 MB a day at 6 markets, 9 levels): the disk running low
                    # is said once a day, not only in 🩺 when asked (audit f5e3843: full, new orders stop being placed)
                    size = self.ledger.size()
                    if size is not None and size[1] < LEDGER_FREE_WARN:
                        self.notify(f"⚠️ 账本所在的磁盘只剩 {size[1] / 2**20:.0f} MB（账本 {size[0] / 2**20:.0f} MB）："
                                    "满了以后新单记不下来，会暂停新挂；在 Railway 给 /data 扩容", key="disk-low", every_s=86400)
                    self.prune_memory()
                    try:   # one transaction: nothing moved if it fails, tried again in an hour (12-17 audit 8d4d4fb: a
                        n = self.ledger.archive_old(self.now())   # full disk was said as 结算循环出错, not as the ledger's)
                    except (sqlite3.Error, OSError) as error:
                        n = 0
                        self.write_failed(error)
                    if n:
                        self.version += 1  # records left the working set: what is worked out per version is again
                        for key in [k for k in self.open_keys if k not in self.ledger.rows]:
                            self.open_keys.discard(key)
                        self.rebuild_index()
                        LOG.info("归档 %d 条旧记录", n)
            except Exception as error:
                LOG.exception("结算循环出错")
                self.problem(f"结算循环出错：{error}", key="settle-loop")
            await self.sleep(10)

    async def redeem_loop(self) -> None:
        """The claims of wins, in a loop of their own: one waits up to three minutes for its transaction, and the
        settlement, the day's loss stop and the clock check are not held up meanwhile (audit 96203d7)."""
        while not self.stop.is_set():
            try:
                await self.redeem_pass()
            except Exception as error:
                LOG.exception("领取循环出错")
                self.problem(f"领取循环出错：{error}", key="redeem-loop")
            await self.sleep(10)

    def rebuild_index(self) -> None:
        self.by_slug.clear()
        self.by_id.clear()
        self.by_hash.clear()
        self.open_keys.clear()
        for q in self.ledger.rows.values():
            self._index(q)

    async def sync_clock(self) -> None:
        """This machine's clock against the CLOB's: at the start, every hour, and at once after an order expired before
        its cancel time (audit 11-27: checked at the start only). Each reading of the CLOB's /time (whole seconds) says
        the difference lies in [answer - after, answer + 1 - before] (`before`, `after`: this clock around the request,
        the CLOB having read its time somewhere in between); readings at other points of the second narrow it down, to
        CLOCK_NARROW_S or CLOCK_READINGS of them. The difference in use is kept when it lies in that range, else the
        middle of the range is used. Audit 96203d7: read after the answer, its second taken as exact and a second's
        difference let pass, the clock could be up to two seconds behind, more than a 1 s gap between the cancel and
        the expiry; one reading's second left up to a second. A reading hours off is not believed. Once a difference is
        taken, one that moves from it by more than CLOCK_JUMP_S is taken only when the next check (CLOCK_CONFIRM_S on)
        finds it again: a machine clock that was stepped is followed a minute late, one odd answer not at all."""
        lo, hi, n, last = float("-inf"), float("inf"), 0, None
        for i in range(CLOCK_READINGS):
            if i:
                await self.sleep(CLOCK_SPACING_S)
                if self.stop.is_set() or self.clock() == last:   # stopping; or no time passed: nothing new to read
                    break
            t0 = last = self.clock()
            try:
                server = await self.pub.server_time()
            except Exception:
                server = None
            t1 = self.clock()
            if not server:
                break
            n += 1
            server = float(server)
            lo = max(lo, server - t1)
            hi = min(hi, server + (1.0 if server.is_integer() else 0.0) - t0)
            if hi - lo <= CLOCK_NARROW_S:
                break
        if not n:
            return
        if lo > hi:   # readings that disagree (a clock stepped meanwhile): this check is passed over
            LOG.warning("交易所时间的几次读数对不上（%.2f > %.2f），这次不校对", lo, hi)
            return
        skew = self.skew if lo <= self.skew <= hi else (lo + hi) / 2
        if abs(skew) > CLOCK_BELIEVED_S:
            self.problem(f"交易所报的时间和本机差 {skew:+.0f} 秒，不像真的，没有采用", key="clock-odd")
            return
        if self.skew_taken and abs(skew - self.skew) > CLOCK_JUMP_S:
            pending, self.skew_pending = self.skew_pending, skew
            # not found so by the check before (within its own reading's width, the network slow): checked again
            if pending is None or abs(skew - pending) > max(CLOCK_AGREE_S, hi - lo):
                self.problem(f"交易所时间和本机的差突然从 {self.skew:+.1f} 秒变成 {skew:+.1f} 秒：先不改，"
                             f"{CLOCK_CONFIRM_S} 秒后再对一次，还是这样才按它算", key="clock-jump")
                return
        self.skew_taken, self.skew_pending = True, None
        if abs(skew - self.skew) > 1.0:
            self.problem(f"本机时钟和 Polymarket 差 {skew:+.1f} 秒，按交易所时间算", key="clock")
        self.skew = skew

    def check_identity(self) -> str:
        """The ledger is bound to the account its orders belong to (the wallet and the signer, whose API key alone can
        cancel them). Another account's records are not taken over: their orders could be neither cancelled nor read,
        and their windows would be quoted twice. Returns why the bot is blocked ("" when it is not)."""
        current = self.x.identity()
        saved = self.ledger.get("identity")
        if not saved:
            self.put("identity", current)
            return ""
        if saved == current:
            return ""

        def short(ident: str) -> str:
            wallet, _, signer = ident.partition("|")
            return f"钱包 {wallet[:8]}…{wallet[-4:]}" + (f"／签名 {signer[:8]}…{signer[-4:]}" if signer else "") if wallet else ident
        return (f"账本属于另一个账户（{short(saved)}），现在用的是 {short(current)}：没有接管旧记录，也不挂新单。"
                "换回原来的私钥/钱包；或者先到 Polymarket 撤掉旧账户的挂单，再在网页上点「改绑当前账户」")

    def rebind(self) -> str:
        """The console's 改绑当前账户: the other account's open records are closed as they stand (their orders left to
        the other account: they expire on their own), the ledger is bound to this account, and the process restarts."""
        if self.blocked == STARTING:   # not known yet whether the key is the ledger's account's (audit f5e3843)
            return "程序正在启动，还没核对账户：过几秒刷新页面，还显示账本属于另一个账户时再改绑"
        if self.stop.is_set():   # the process stopping (a deploy's SIGTERM): a rebind's restart would carry it on, the
            # stop already received lost (audit f5e3843); a second press after a rebind is answered so too
            return "程序正在退出，这一下没改绑：重启后页面还显示账本属于另一个账户时再点改绑"
        if not self.blocked:
            return "账本和当前账户一致，不用改绑"
        # one transaction (12-17 audit 8d4d4fb: six, and one failing after the first, a full disk, left the archive the
        # other account's in a ledger still its): written all or none, the records in memory put back when none
        now = self.now()
        old = self.open_quotes()
        everything = list(self.ledger.rows.values())
        before = copy.deepcopy(everything)
        try:
            # the other account's sends: not cancelled nor restored as this one's (audit 12-07)
            put = {"ghosts": "{}", "identity": self.x.identity()}
            if self.balance_log:
                # the other account's daily balances: kept aside (for an audit), not this one's: its first day is
                # recorded, and its next not compared with the other's total (audit 96203d7)
                try:
                    aside = json.loads(self.ledger.get("balance_log_other") or "[]")
                except ValueError:
                    aside = []
                aside = (aside if isinstance(aside, list) else []) + self.balance_log
                put["balance_log_other"] = json.dumps(aside[-BALANCE_LOG_KEPT:], ensure_ascii=False, separators=(",", ":"))
                put["balance_log"] = "[]"
            # the other account's too: the day its allowance was last said (the new account's not said for a day) and
            # its refusals (/rejects); the exchange's rules learnt from them (funds_shared, order_limit, id_is_hash) kept
            drop = ("allowance_said", "refusals")
            for q in old:
                for o in q["orders"].values():
                    if o["state"] not in ENDED:
                        o.update(state="final", final_at=now, unverified=True, note=(o.get("note") or "") + "；旧账户的单，没有接管")
                if q["phase"] in ("active", "closing"):
                    q.update(phase="closed", closed_at=now, reason=(q.get("reason") or "") + "（旧账户的记录）")
            # every record of the working set is the other account's, settled ones too: none counts in this account's
            # day, risk or claims (audit 11-27: the settled ones were not marked, and their loss held the new account)
            for q in everything:
                q["foreign"] = True
                if q.get("redeem") in ("pending", "retry", "failed", "manual"):
                    q["redeem"] = "none"   # its winnings are the other account's to claim
            archived = self.ledger.rebind(everything, put, drop)
        except (sqlite3.Error, OSError) as error:
            for q, was in zip(everything, before):
                q.clear()
                q.update(was)
            self.write_failed(error)
            return f"改绑没完成：账本写不进去（{self.write_error}），什么都没改；腾出 /data 的空间后再点一次"
        n = len(old)
        for k in (*put, *drop):
            self.unsaved_kv.pop(k, None)   # written now: not written again as they were
        self.ghosts, self.balance_log = {}, []
        self.refusal_log.clear()
        self.version += 1
        for q in everything:
            self._index(q)
        self.write_worked()   # every record was written: what earlier failures left of the rest, written now
        self.notify(f"🛠 账本已改绑当前账户：{n} 条旧账户的记录不再接管（归档的 {archived} 条也不再计入复盘、不再领取），程序正在重启")
        self.restart = True
        self.stop.set()
        return f"已改绑当前账户：{n} 条旧记录不再接管，归档的 {archived} 条不再计入，程序正在重启"

    async def run(self) -> None:
        await self.x.start()
        self.started_at = self.now()
        await self.sync_clock()
        self.blocked = self.check_identity()
        if self.blocked:  # nothing is taken over, read, cancelled or placed: the console and Telegram say why
            self.problem(self.blocked, key="identity")
            self.notify(f"⛔ {self.blocked}")
            await self.stop.wait()
            return
        kept, changed = self.take_over()
        self.redeem_again()
        if kept or changed:
            LOG.info("接管 %d 场，%d 场设置不同将撤掉重报", kept, changed)
        # the cancels due go out while the first read of the account pages through every open order (audit 12-09: the
        # cancel loop began only after it, tens of seconds with a day of deep levels resting)
        cancel = asyncio.create_task(self.cancel_loop(), name="cancel")
        try:
            await self.account_once()
        except asyncio.CancelledError:
            cancel.cancel()
            raise
        except Exception as error:
            self.problem(f"首次读账户失败：{error}")
        tasks = [asyncio.create_task(self.discovery_loop(), name="discovery"),
                 asyncio.create_task(self.scan_loop(), name="scan"),
                 asyncio.create_task(self.lag_loop(), name="lag"),
                 cancel,
                 asyncio.create_task(self.reconcile_loop(), name="reconcile"),
                 asyncio.create_task(self.account_loop(), name="account"),
                 asyncio.create_task(self.settle_loop(), name="settle"),
                 asyncio.create_task(self.redeem_loop(), name="redeem"),
                 asyncio.create_task(self.stuck_loop(), name="stuck")]
        if self.feed is not None:   # Polymarket's announcements of new markets (on_new_market); off or down: the fixed wait
            tasks.append(asyncio.create_task(self.feed.run(self.stop), name="feed"))
        tasks += [asyncio.create_task(self.worker(), name=f"worker{i}") for i in range(self.s.workers)]
        self.notify(f"预挂机器人启动：{self.s.mode()}，{len(self.s.coins)} 个市场，接管 {kept} 场" + (f"，{changed} 场设置不同将重报" if changed else ""))
        try:
            await self.stop.wait()
        finally:
            resting = await self.wind_down(tasks)
            self.notify(f"预挂机器人已停止：{resting} 张挂单留在簿上（各自按设置在开场前到期，重启后接管）"
                        if resting and not self.s.cancel_on_exit else f"预挂机器人已停止" + (f"，还可能挂着 {resting} 张" if resting else ""))

    # ------------------------------------------------------------------ reports
    def coverage(self) -> dict[str, Any]:
        """The windows in range now, each by what is happening to it: what the console shows as 范围内 (why a window is
        not quoted is never left to guess)."""
        now = self.now()
        held = self.hold()
        counts: collections.Counter = collections.Counter()
        stopped: collections.Counter = collections.Counter()
        for t, coin in self.windows_in_range(now):
            if True:  # (the body as it was, a market's windows within each start)
                slug = mk.slug_of(coin, t)
                listing = self.listings.get(slug)
                if listing is None:
                    counts["shut" if self.shut(coin, t, now) else "unlisted"] += 1
                    continue
                qs = self.quotes_of(slug)
                if any(q["phase"] == "active" and any(o["state"] == "open" for o in q["orders"].values()) for q in qs):
                    counts["resting"] += 1
                elif any(q["phase"] == "active" for q in qs):  # being sent, or its answer lost: not on the book yet
                    counts["queued"] += 1
                elif any(q["phase"] == "closing" for q in qs):
                    counts["closing"] += 1
                elif not self.wanted(listing):
                    counts["stopped"] += 1
                    stopped[self.why_not(listing)] += 1
                elif slug in self.queued or slug in self.placing:
                    counts["queued"] += 1
                elif slug in self.timers:
                    counts["waiting"] += 1
                else:
                    counts["held" if held else "budget"] += 1
        names = (("resting", "挂着"), ("closing", "撤单中"), ("queued", "排队/正在挂"), ("waiting", "等开放/重试"),
                 ("budget", "资金不够"), ("held", "暂停中"), ("unlisted", "还没发布"), ("stopped", "不挂"))
        shut = counts.pop("shut", 0)   # windows of a market's shut hours: none is listed, none is counted
        parts = [f"{label} {counts[k]}" for k, label in names if counts[k]]
        if stopped:
            parts[-1] += "（" + "，".join(f"{why} {n}" for why, n in stopped.most_common(4)) + "）"
        total = sum(counts.values())
        text = f"{total} 场：" + "，".join(parts) if total else "范围内没有场次"
        return {"total": total, "counts": dict(counts), "stopped": stopped.most_common(6), "shut": shut,
                "text": text + ("（商品、指数、美股休市的时段交易所不开场，不算在内）" if shut else "")}

    def why_not(self, listing: mk.Listing) -> str:
        """Why a listed window in range has no level to quote (wanted() said none)."""
        if listing.maker_fee:
            return "收挂单手续费"
        if listing.fee_unknown:
            return "没说挂单收不收手续费"
        reasons = []
        ms = self.ms(listing.coin)
        for i, lv in enumerate(ms.levels):
            if i and ms.deep_ahead_s and listing.start - self.now() > ms.deep_ahead_s:
                break
            if problem := mk.level_problem(listing, lv.price, lv.shares):
                reasons.append(problem)
                continue
            cur = self.current(listing.slug, i)
            if cur is not None and any(dnum(o.get("filled")) > 0 for o in cur["orders"].values()):
                reasons.append("有成交")
            elif cur is not None and cur.get("manual"):
                reasons.append("手动撤了")
            elif cur is not None and cur.get("permanent"):
                reasons.append("被拒停挂")
            elif self.failures(listing.slug, i) >= self.s.max_attempts:
                reasons.append(f"失败 {self.s.max_attempts} 次")
            elif cur is not None:
                reasons.append("刚撤，稍后重挂")
        return reasons[0] if reasons else "其他"

    def revive(self) -> int:
        """Windows given up on for something that was not their own doing (a refusal the earlier rules took as final:
        a 400 for the whole batch, words not recognised; an order the exchange invalidated; orders cancelled elsewhere,
        e.g. the website's 取消所有, three times): quoted again while their entry time is ahead. A manual withdrawal, a
        window with a fill and a refusal about the order itself stay as they are."""
        now = self.now()
        revived = []
        for q in self.ledger.rows.values():
            if q["phase"] not in ("closed", "settled") or q.get("manual") or q.get("reason") == "网页手动撤单":
                continue
            if not (q.get("permanent") or q.get("counted")) or now > q["start"] - self.ms(q["coin"]).entry_s:
                continue
            orders = q["orders"].values()
            if any(dnum(o.get("filled")) > 0 for o in orders):
                continue
            codes = [refusal_code(o.get("error") or "", str(o.get("code") or "")) for o in orders
                     if o["state"] in ("rejected", "not_sent")]
            invalidated = any(str(o.get("status") or "").upper() == "INVALID" for o in orders)
            elsewhere = "挂单被撤（" in str(q.get("reason") or "")  # cancelled elsewhere (e.g. the website's 取消所有)
            if not (codes or invalidated or elsewhere) or any(c in WINDOW_CODES for c in codes):
                continue
            q["permanent"] = q["counted"] = False
            q["revived"] = now
            revived.append(q)
        if revived:
            self.save(*revived)
            self.problem(f"恢复了 {len({q['slug'] for q in revived})} 场之前因交易所拒单（不是这一场自己的问题）被停挂的场次，会重新挂",
                         key="revived")
        return len(revived)

    def twins(self) -> int:
        """Open orders on the account the bot did not place yet quotes like it (its prices, sizes and markets): another
        copy of the bot on the same account, doubling the orders and the rate."""
        levels = [lv for key in {*self.s.coins, ""} for lv in self.ms(key).levels]
        prices = {lv.price for lv in levels}
        sizes = {lv.shares for lv in levels}
        tokens = {t for listing in self.listings.values() for t in (listing.up, listing.down)}
        return sum(1 for r in self.unmanaged if r.side == "BUY" and r.asset in tokens and r.price in prices and r.size in sizes)

    def counts(self) -> dict[str, Any]:
        """resting: orders the CLOB accepted and holds; sending: signed, the answer not back yet (not resting yet)."""
        return self.per_version("counts", self._counts)

    def _counts(self) -> dict[str, Any]:
        """resting_closing: of the resting orders, those being withdrawn (their record closing: on the book until the
        cancel is confirmed)."""
        active = [q for q in self.open_quotes() if q["phase"] == "active"]
        states = [o["state"] for q in self.open_quotes() for o in q["orders"].values()]
        windows = {q["slug"] for q in active if any(o["state"] == "open" for o in q["orders"].values())}
        return {"active": len(active), "windows": len(windows), "resting": states.count("open"),
                "resting_closing": sum(1 for q in self.open_quotes() if q["phase"] == "closing"
                                       for o in q["orders"].values() if o["state"] == "open"),
                "sending": states.count("placing") + states.count("prepared"), "unknown": states.count("unknown"),
                "closing": sum(1 for q in self.open_quotes() if q["phase"] == "closing")}

    def today(self) -> dict[str, Any]:
        """Today's (Beijing time) windows with a fill, by window (its levels and attempts together): how many, how many
        bought both sides, how many settled, and the settled windows' P&L."""
        return self.per_version("today", self._today, self.day())

    def _today(self) -> dict[str, Any]:
        """A window's P&L counts once every filled record of it is settled, as on the review's cards (11-28's rule,
        journal.whole_windows; audit f5e3843: one settled level by level showed its settled levels' P&L here and on 📌,
        and nothing on the review's 今天 card, while "已结算" here did not count it). The loss stop's day_pnl is not this:
        it counts each settled record at once."""
        day = self.day()
        windows: dict[str, dict[str, Any]] = {}
        for q in self.ledger.rows.values():
            if q.get("foreign") or mk.dt.datetime.fromtimestamp(q["start"], mk.BEIJING).date() != day:
                continue
            f = {s: dnum(o.get("filled")) for s, o in q["orders"].items()}
            if not any(f.values()):
                continue  # withdrawn with nothing filled: not a trade
            w = windows.setdefault(q["slug"], {"sides": set(), "settled": True, "pnl": 0.0})
            w["sides"] |= {s for s, v in f.items() if v > 0}
            if q.get("phase") == "settled":
                w["pnl"] += float(q.get("pnl") or 0)
            else:
                w["settled"] = False
        return {"fills": len(windows), "both": sum(1 for w in windows.values() if len(w["sides"]) == len(mk.SIDES)),
                "pnl": sum((w["pnl"] for w in windows.values() if w["settled"]), 0.0),
                "settled": sum(1 for w in windows.values() if w["settled"])}

    def review_reader(self) -> Callable[..., Iterator[dict]]:
        """For a review worked out in another thread. Here, on the event loop: the working records copied (a record and
        its orders: the loops change them in place). Returned: read(lo, hi, newest_first=False), the records of the
        windows starting from lo to hi in start order, the archived ones read from the database a batch at a time
        (11-21: a 60-day archive read whole took 0.7 GB and 3 s on the event loop; it is never held now)."""
        # the fill lists copied too: note_fill adds to them in place (audit 96203d7: a review read a side's fills and
        # its filled count at two moments)
        working = sorted(({**q, "orders": {side: {**o, **{k: list(o[k]) for k in ("seen", "fills_at") if isinstance(o.get(k), list)}}
                                           for side, o in (q.get("orders") or {}).items()}}
                          for q in self.ledger.rows.values()), key=lambda q: q["start"])
        keys = {q["key"] for q in working}
        starts = [q["start"] for q in working]
        ledger = self.ledger

        def read(lo: float = float("-inf"), hi: float = float("inf"), newest_first: bool = False) -> Iterator[dict]:
            part = working[bisect.bisect_left(starts, lo):bisect.bisect_left(starts, hi)]
            archived = (q for q in ledger.archived_between(lo, hi, newest_first) if q["key"] not in keys)
            return heapq.merge(archived, reversed(part) if newest_first else part, key=lambda q: q["start"], reverse=newest_first)
        return read

    def all_records(self) -> list[dict]:
        """The working records and the archived ones, all in memory (the tests; a review reads by review_reader)."""
        return list(self.ledger.rows.values()) + list(self.ledger.archived())

    def pending(self) -> list[dict[str, Any]]:
        """What wants a look (the console's 待处理): orders of unknown state, withdrawals running late."""
        now = self.now()
        out = []
        for q in self.open_quotes():
            for side, o in q["orders"].items():
                if o["state"] == "unknown":
                    out.append({"what": "状态不明的单", "window": mk.window_name(q["coin"], q["start"]), "side": mk.SIDES_CN[side],
                                "since": mk.span(now - float(o.get("sent") or now)), "note": o.get("note") or o.get("error") or ""})
            if q["phase"] != "closing":   # the market's settings looked up only for a record being withdrawn (12-15: for
                continue                   # every open record, half of the report's time with thousands resting)
            due, end = q["start"] - self.ms(q["coin"]).cancel_s, self.own_end(q)   # till the orders' own expiry, not the
            if now > due + min(60, CANCEL_LATE_WARN_S, max(0.5, (end - due) / 2)) \
                    and now < end and any(o["state"] in MAY_REST for o in q["orders"].values()):   # settings' (audit 8d4d4fb)
                out.append({"what": "撤单还没确认", "window": mk.window_name(q["coin"], q["start"]), "side": "",
                            "since": mk.span(now - float(q.get("closing_at") or now)), "note": q.get("reason") or ""})
        return out[:30]

    def report(self) -> dict[str, Any]:
        """Everything the web console shows, as plain JSON-able values (times also pre-formatted in Beijing time)."""
        now = self.now()
        c = self.counts()
        t = self.today()
        _, low, high, _ = self.window_needs()

        def median(values: collections.deque) -> float | None:
            ordered = sorted(values)
            return round(ordered[len(ordered) // 2], 2) if ordered else None

        def f(value: Any) -> float:
            return float(dnum(value))

        def cents(value: Any) -> float:   # exactly: the float 0.29 times 100 is 28.999999999999996, and the page printed that
            return float(dnum(value) * 100)
        front = self.frontier(now)
        listed_until = max((l.start for l in self.listings.values()), default=0)
        coming = self.next_listing(front)
        rate = self.x.rate_status() if hasattr(self.x, "rate_status") else None
        active = self.per_version("soonest", lambda: heapq.nsmallest(
            40, (q for q in self.open_quotes() if q["phase"] in ("active", "closing")),
            key=lambda q: (q["start"], q["coin"], q["level"])))
        upcoming = [{
            "coin": mk.name_of(q["coin"]), "start": q["start"], "when": mk.hm(q["start"]), "in": mk.span(q["start"] - now),
            "level": int(q["level"]), "price": cents(q["price"]), "shares": f(q["shares"]), "phase": q["phase"],
            "up": q["orders"]["up"]["state"], "down": q["orders"]["down"]["state"],
            "up_filled": f(q["orders"]["up"].get("filled")), "down_filled": f(q["orders"]["down"].get("filled")),
        } for q in active[:40]]
        filled = self.per_version("filled", lambda: heapq.nlargest(
            30, (q for q in self.ledger.rows.values()   # this account's (another one's records, after 改绑, are not)
                 if not q.get("foreign") and any(dnum(o.get("filled")) > 0 for o in q["orders"].values())),
            key=lambda q: q["start"]))
        fills = [{
            "coin": mk.name_of(q["coin"]), "start": q["start"], "when": mk.hm(q["start"]), "level": int(q["level"]),
            "price": cents(q["price"]), "up": f(q["orders"]["up"].get("filled")), "down": f(q["orders"]["down"].get("filled")),
            "phase": q["phase"], "result": mk.RESULT_CN.get(str(q.get("result") or ""), ""), "pnl": q.get("pnl"),
            "redeem": q.get("redeem") or "", "redeem_error": q.get("redeem_error") or "",
            **dict(zip(("claim", "claim_note"), self.claim_shown(q, now))),   # what the 领取 column shows
        } for q in filled[:30]]
        slots = self.slots()   # the exchange's open-order limit, while one is known: how many rest under it, the room
        limit = None if slots is None else {
            "limit": int(self.order_limit["limit"]), "open": self.open_count(), "room": slots, "margin": ORDER_LIMIT_MARGIN,
            "at": mk.hm(float(self.order_limit.get("at") or now)), "until": mk.hm(float(self.order_limit.get("until") or now))}
        # how long the new-market push has been of no use (None: fine, or not used): connected and quiet counts as down
        feed_down = round(now - (self.feed_down_at or now)) if self.feed is not None and self.s.open_push \
            and not self.feed.healthy() else None
        return {
            "now": now, "now_text": mk.hms(now), "mode": self.s.mode(), "live": bool(self.x.live), "paused": self.paused,
            "pause_mark": self.pause_mark(),   # which pause (the page's resume names it)
            "coins": [mk.name_of(x) for x in self.s.coins], "levels": self.s.levels_text(), "window_usd": float(self.s.window_usd),
            "window_low": float(low), "window_high": float(high),   # a window's need, the markets' least and most
            "own": [{"market": mk.name_of(k), "text": self.own_text(k)} for k in self.s.coins if k in self.s.per_market],
            "markets": [{"key": k, "name": mk.name_of(k)} for k in self.s.coins],
            "settings": {"ahead_min": self.s.ahead_s // 60, "cancel_s": self.s.cancel_s, "expiry_s": self.s.expiry_s,
                         "entry_s": self.s.entry_s, "weekend": self.s.weekend, "weekend_text": self.s.weekend_text(),
                         "max_open": float(self.s.max_open_usd)},
            "reserved": float(self.reserved()), "balance": float(self.balance) if self.balance is not None else None,
            # the funds checked account-wide (learn_funds): the overview says so, and the room left, in place of the
            # one-window texts (12-17: it said 同一笔余额每场都能用 under a note that all the orders shared the balance)
            "funds_shared": self.funds_shared(),
            "shared_room": float(self.shared_room()) if self.funds_shared() and self.balance is not None else None,
            "buffer": float(self.balance - high) if self.balance is not None else None,
            "refused": self.refused_reason if now < self.refused_until else "",
            "coverage": self.coverage(),
            "rate": rate, "rate_note": refusals.rate_note(rate), "twins": self.twins(),
            "refusals": [{k: g[k] for k in ("code", "title", "count", "last_text", "words", "evidence", "action")}
                         for g in refusals.summary(self.refusal_log, now, 24) if g["code"] != refusals.RUSH][:6],
            "unmanaged": len(self.unmanaged), "unmanaged_usd": float(self.unmanaged_usd()),
            "windows": c["windows"], "resting": c["resting"], "unknown": c["unknown"], "closing": c["closing"],
            "withdrawing": c["resting_closing"], "withdrawing_usd": float(self.withdrawing_usd()),   # of resting, reserved
            "listed_until": mk.hm(listed_until) if listed_until else "",
            "next_listing": {"start": mk.hm(coming[0]), "expected": mk.hms(coming[1])} if coming else None,
            "lags": {"open": median(self.open_lags), "place": median(self.place_lags), "cancel": median(self.cancel_lags),
                     "listing": median(self.listing_lags)},
            "cancel_timing": self.cancel_timing(now),
            "today": t, "hold": self.hold(), "budget_note": self.budget_note, "blocked": self.blocked,
            "starting": self.blocked == STARTING,   # the first seconds of a start: said as that, no 改绑 offered
            "pause_detail": self.pause_detail() if self.paused else "",
            "exposure": float(self.exposure()), "day_pnl": float(self.day_pnl()), "risk": self.risk_hold(),
            "limits": {"exposure": float(self.s.max_exposure_usd), "daily_loss": float(self.s.max_daily_loss_usd)},
            # live with none of the three risk limits set (12-17): the overview's health strip reminds, not forcing
            "no_limits": bool(self.x.live) and not (self.s.max_open_usd or self.s.max_exposure_usd or self.s.max_daily_loss_usd),
            "key_exclusive": self.s.key_exclusive,
            "balance_age": round(now - self.balance_at, 1) if self.balance_at else None,
            "cooldown": self.cooldown_reason if now < self.cooldown_until else "",
            "cooldown_pause": now < self.cooldown_until and self.cooldown_code in PAUSE_CODES,
            "feed": self.feed_text(),
            # the overview's health strip (12-17): what 🩺 says of these, for the page to show at a glance
            "v2": self.v2_blocked(),   # why the V2 markets are not quoted ("" when they may be)
            "order_limit": limit, "feed_down": feed_down,
            "refused_hour": sum(g["count"] for g in refusals.summary(self.refusal_log, now, 1) if g["code"] != refusals.RUSH),
            "balance_stale": bool(self.balance_at) and now - self.balance_at > BALANCE_STALE_S,
            "snapshot_stale": bool(self.snapshot_at) and now - self.snapshot_at > self.stale_after(),
            "snapshot_age": round(now - self.snapshot_at, 1) if self.snapshot_at else None,
            "queue": self.queue.qsize(), "waiting": len(self.timers), "placing": len(self.placing),
            "id_is_hash": self.id_is_hash, "tier": getattr(self.x, "tier", "") or "", "lead_h": round(self.lead / 3600, 2),
            "upcoming": upcoming, "fills": fills, "pending": self.pending(),
            "unmanaged_rows": [{"id": r.id[:10] + "…", "price": cents(r.price), "size": float(r.size), "matched": float(r.matched)}
                               for r in self.unmanaged[:10]],
            "errors": [{"when": mk.hms(ts), "text": text[:300]} for ts, text in list(self.errors)[-10:]][::-1],
        }

    def window_needs(self) -> tuple[dict[str, D], D, D, str]:
        """What a window of each market quoted needs (every level, both sides: its own strategy's where it has one),
        the least and the most of them, and the two said for the operator ("$9.80", or "$9.00～$27.00")."""
        needs = {k: self.ms(k).window_usd for k in self.s.coins} or {"": self.s.window_usd}
        low, high = min(needs.values()), max(needs.values())
        return needs, low, high, f"${high:.2f}" if low == high else f"${low:.2f}～${high:.2f}"

    def cancel_timing(self, now: float | None = None) -> dict[str, Any]:
        """How punctual the cancels are: the last ones confirmed, how long after their cancel time (median, slowest);
        and the orders past their cancel time whose cancel is not confirmed yet (refused, or no answer: asked again
        every 2 s), until they expire on their own (by the expiry they were signed with: own_end)."""
        now = self.now() if now is None else now
        lates = sorted(self.cancel_lates)
        stuck, leads = [], set()   # leads: when the stuck ones end on their own (kept ones: by their signed expiry)
        for q in self.open_quotes():
            if q["phase"] != "closing" or q.get("reason") != "到点撤单" or q.get("cancel_due") is None:
                continue
            due, end = float(q["cancel_due"]), self.own_end(q)
            if now - due < min(CANCEL_LATE_WARN_S, max(0.5, (end - due) / 2)) or now >= end:
                continue
            for o in q["orders"].values():
                if o["state"] == "open" or (o["state"] in UNSURE and o.get("hash")):
                    stuck.append(now - due)
                    leads.add(round(float(q["start"]) - end))
        expiries = leads or {self.ms(k).expiry_s for k in self.s.coins} or {self.s.expiry_s}
        return {"n": len(lates), "median": round(lates[len(lates) // 2], 2) if lates else None,
                "max": round(lates[-1], 2) if lates else None, "stuck": len(stuck), "stuck_max": round(max(stuck), 1) if stuck else None,
                "backstop": f"开场前 {expiries.pop()} 秒" if len(expiries) == 1 else "各市场自己的到期时间"}

    def cancel_timing_text(self, t: dict[str, Any]) -> str:
        """The cancel timing as a check line, marked ✅ / ⚠️ ("" before any cancel at its time)."""
        if t["stuck"]:
            return (f"⚠️ 到点没撤掉：{t['stuck']} 张单过了撤单时间还没确认撤掉（最久 {t['stuck_max']:.0f} 秒），每 2 秒再撤一次，"
                    f"撤不掉的到{t['backstop']}自己失效；看「最近的问题」里交易所怎么说")
        if not t["n"]:
            return ""
        return (("⚠️" if t["max"] >= CANCEL_LATE_WARN_S else "✅") + f" 撤单准时：最近 {t['n']} 次，确认比设定晚中位 {t['median']:.1f} 秒、"
                f"最慢 {t['max']:.1f} 秒；撤不掉的单到{t['backstop']}自己失效")

    def current_cancel(self, keys: Any = None) -> int | None:
        """The cancel time a review of these markets (all that are quoted, when none is named) replays against: theirs
        when they share one, None when they differ (no single setting to compare with, or to change)."""
        times = {self.ms(k).cancel_s for k in (keys or self.s.coins)}
        return times.pop() if len(times) == 1 else (self.s.cancel_s if not times else None)

    def cancel_times(self) -> dict[str, int]:
        """Each market's cancel time by its name (BTC, BTC 15分钟; "": any market without settings of its own, the
        global one): the review replays each market against its own (journal.Replay.by_market; audit 96203d7)."""
        return {**{mk.name_of(k): s.cancel_s for k, s in self.s.per_market.items()}, "": self.s.cancel_s}

    def own_text(self, key: str) -> str:
        """A market's own strategy, as the operator reads it (what differs from the global settings shown above)."""
        return self.s.own_text(key)

    def status_text(self) -> str:
        c = self.counts()
        going = self.withdrawing_usd() if c["resting_closing"] else D(0)
        t = self.today()
        now = self.now()
        front = self.frontier(now)
        listed_until = max((l.start for l in self.listings.values()), default=0)
        lines = [
            f"📌 Polymarket 涨跌预挂 · {self.s.mode()}" + (f" · ⏸ 已暂停（{self.pause_text()}）" if self.paused else ""),
            f"市场：{' '.join(mk.name_of(x) for x in self.s.coins) or '无'}",
            f"每边：{self.s.levels_text()}（post-only GTD）；每场占用 ${self.s.window_usd:.2f}"
            + ("（交易所按整个账户核对余额：所有挂单合计不超过余额，开场最近的先挂）" if self.funds_shared()
               else "（同一笔余额每场都能用，一场的挂单合计不超过余额就能挂）"),
            f"时间：开场前 {self.s.ahead_s // 60} 分钟内的场次；开场前 {self.s.cancel_s} 秒撤单，{self.s.expiry_s} 秒到期，"
            f"{self.s.entry_s} 秒内不新挂" + self.s.weekend_text(),
            *(f"单独设置：{mk.name_of(k)} {self.own_text(k)}" for k in self.s.coins if k in self.s.per_market),
            f"挂着：{c['windows']} 场 {c['resting'] - c['resting_closing']} 张单，合计 ${self.reserved() - going:.2f}"
            + (f"（上限 ${self.s.max_open_usd}）" if self.s.max_open_usd else "")
            + (f"；另有 {c['resting_closing']} 张正在撤（${going:.2f}，撤完就不算了）" if c["resting_closing"] else "")
            + (f"；余额 ${self.balance:.2f}" if self.balance is not None else "；余额未读到"),
        ]
        cov = self.coverage()
        if cov["total"]:
            lines.append(f"范围内：{cov['text']}")
        if self.unmanaged:
            lines.append(f"账户里另有 {len(self.unmanaged)} 张本程序没记录的挂单（${self.unmanaged_usd():.2f}）")
        worst = self.exposure()
        if worst > 0 or self.s.max_exposure_usd > 0 or self.s.max_daily_loss_usd > 0:
            lines.append(f"风控：未结算持仓最坏亏损 ${worst:.2f}" + (f"（上限 ${self.s.max_exposure_usd}）" if self.s.max_exposure_usd else "")
                         + f"；今天已结算 {self.day_pnl():+.2f}" + (f"（日亏损上限 ${self.s.max_daily_loss_usd}）" if self.s.max_daily_loss_usd else ""))
        if listed_until:
            lines.append(f"已发布到：{mk.hm(listed_until)}；" + self.coming_text(front))
        if self.open_lags:
            lags = sorted(self.open_lags)
            lines.append(f"开放接单→挂上：中位 {lags[len(lags) // 2]:.2f} 秒（最近 {len(lags)} 场，从看到开放算起；"
                         f"开放前每 {ARM_RETRY_S:g} 秒问一次；V2 市场约在创建后 10 秒开放，旧市场 70～90 秒）")
        elif self.place_lags:
            lags = sorted(self.place_lags)
            lines.append(f"创建→挂上：中位 {lags[len(lags) // 2]:.1f} 秒（最近 {len(lags)} 场）")
        timing = self.cancel_timing(now)
        if self.cancel_lags:
            lags = sorted(self.cancel_lags)
            lines.append(f"撤单确认：开场前中位 {lags[len(lags) // 2]:.1f} 秒" + (
                f"，比设定晚中位 {timing['median']:.1f} 秒、最慢 {timing['max']:.1f} 秒（最近 {timing['n']} 次）" if timing["n"] else ""))
        if timing["stuck"]:
            lines.append(self.cancel_timing_text(timing))
        lines.append(f"今天（北京时间）：成交 {t['fills']} 场（双边 {t['both']}），已结算 {t['settled']} 场，盈亏 {t['pnl']:+.2f} 美元")
        if c["closing"] or c["unknown"]:
            lines.append(f"撤单/核对中 {c['closing']} 场" + (f"，状态未知 {c['unknown']} 张" if c["unknown"] else ""))
        if why := self.hold():
            lines.append(f"暂不新挂：{why}")
        elif self.hold_note and self.queue.qsize() + len(self.timers):
            lines.append(f"等候：{len(self.timers)} 场（{self.hold_note}）")
        if self.budget_note:
            lines.append(f"资金：{self.budget_note}")
        if self.errors:
            ts, text = self.errors[-1]
            lines.append(f"最近问题（{mk.hms(ts)}）：{text[:200]}")
        return "\n".join(lines)

    def check_text(self) -> str:
        """/check (🩺 体检): the verdict first (is every window in range quoted, and if not, why), then each part marked
        ✅ fine / ⚠️ look at it / ⛔ stopped, then the last ten minutes' problems."""
        now = self.now()
        c = self.counts()
        cov = self.coverage()
        n = cov["counts"]
        hold = self.hold()
        resting, total = n.get("resting", 0), cov["total"]
        short = n.get("stopped", 0) + n.get("budget", 0)
        pending = n.get("queued", 0) + n.get("waiting", 0)
        if self.blocked == STARTING:
            verdict = f"⏳ {STARTING}，过几秒再看"
        elif self.blocked:
            verdict = f"⛔ 不工作：{self.blocked}"
        elif self.paused:
            verdict = f"⏸ 已暂停（{self.pause_text()}），不挂单（▶️ 恢复 或 /resume）" + (
                f"\n   暂停时：{self.pause_detail()}" if self.pause_note.get("detail") else "")
        elif hold:
            verdict = f"⛔ 暂不新挂：{hold}"
        elif not total:
            verdict = "ℹ️ 范围内没有要挂的场次" + ("（选的市场这段时间休市）" if cov.get("shut")
                                                  else "（周末不挂）" if not any(self.ms(k).quotes_weekend(k) for k in self.s.coins) else "")
        elif short:
            verdict = f"⚠️ 范围内 {total} 场，有 {short} 场没挂（原因见「挂单」）"
        elif pending:
            verdict = f"⏳ 正在挂：范围内 {total} 场，挂上 {resting} 场，{pending} 场在排队或等开放"
        else:
            verdict = f"✅ 正常：{cov['text']}"
        twins = self.twins()
        lines = [f"🩺 体检 {mk.hms(now)} · {self.s.mode()}", verdict]
        if twins >= TWINS_ALERT:
            lines.append(f"⛔ 账户里有 {twins} 张和本程序一模一样、但不是本程序下的挂单：很可能还有另一个机器人在用这个账户"
                         "（Railway 上另一个服务、电脑上本地跑的）。只留一个")
        lines += ["", "【挂单】",
                 f"{'⚠️' if short else '✅'} 范围内：{cov['text']}"]
        timeouts = int(getattr(self.x, "_timeouts", 0) or 0)
        if now < self.refused_until:
            lines.append(f"⚠️ 交易所拒单（原话）：{self.refused_reason}；连续第 {self.refused_streak} 次，所有新挂暂停，"
                         f"{self.refused_until - now:.0f} 秒后再试，场次不作废")
        elif now < self.cooldown_until and self.cooldown_code in PAUSE_CODES:
            lines.append(f"⚠️ 交易所暂停收新单（不是限流）：{self.cooldown_reason[:160]}（{self.pause_lasted(now)}"
                         f"{self.cooldown_until - now:.0f} 秒后自动再试；已挂的单留在盘口，撤单照常按时发）")
        elif now < self.cooldown_until:
            lines.append(f"⚠️ 冷却中：{self.cooldown_reason[:120]}（还有 {self.cooldown_until - now:.0f} 秒）")
        if timeouts:
            lines.append(f"⚠️ 下单超时（order timed out）连续 {timeouts} 次")
        v2 = sum(1 for listing in self.listings.values() if listing.version == "v2")
        allowance = getattr(self.x, "v2_allowance", None)
        blocked_v2 = self.v2_blocked()
        if blocked_v2 and self.now() < self.v2_allowance_until:   # refused for the allowance (not the maximum)
            lines.append(f"⛔ V2 市场：不挂（已发现 {v2} 场 V2 市场）。{blocked_v2}")
        elif blocked_v2:
            lines.append(f"⛔ V2 市场：没授权，不挂（已发现 {v2} 场 V2 市场）。{V2_HELP}")
        elif allowance is not None and allowance > 0:
            lines.append(f"✅ V2 市场：已授权（Polymarket Protocol V2）" + (f"，已发现 {v2} 场" if v2 else ""))
        elif v2:
            lines.append(f"ℹ️ V2 市场：已发现 {v2} 场，交易所还没报授权情况；被拒就会只停 V2 市场并提醒你授权")
        known, short = self.allowance_short()
        if short:
            lines.append(f"⚠️ {self.allowance_problem()}")
        elif known and self.x.live:
            lines.append("✅ pUSD 授权：最大额度（12-29 起交易所只认最大额度的授权）")
        if self.accepted_at:
            lines.append(f"✅ 下单：最近一次被交易所接受是 {mk.span(now - self.accepted_at)}前")
        elif self.last_refusal:
            lines.append("⛔ 下单：这次启动后交易所一张都没接受" + (f"（已启动 {mk.span(now - self.started_at)}）" if self.started_at else ""))
        else:
            lines.append("ℹ️ 下单：这次启动后还没有新下的单（挂着的是接管的）")
        if self.last_refusal and now >= self.refused_until and (not self.accepted_at or self.last_refusal[0] > self.accepted_at):
            when, code, words = self.last_refusal
            help_ = REFUSAL_HELP.get(code, "")
            lines.append(f"⚠️ 最近一次被拒（{mk.span(now - when)}前）：{code} {clip(words, 120)}" + (f"。{help_}" if help_ else ""))
        hour = [g for g in refusals.summary(self.refusal_log, now, 1) if g["code"] != refusals.RUSH]  # the opening
        if hour:                                                                                    # rush: 下单速度
            lines.append(f"⚠️ 最近 1 小时拒单 {sum(g['count'] for g in hour)} 次："
                         + "，".join(f"{g['title']} × {g['count']}" for g in hour[:3]) + "（点 🧾 拒单 看原因和证据）")
        unknown = [now - float(o.get("unknown_at") or now) for q in self.open_quotes() for o in q["orders"].values()
                   if o["state"] == "unknown"]
        lines.append(f"⚠️ 状态不明的单：{len(unknown)} 张，最久 {mk.span(max(unknown))}（按订单哈希核对中，约 2 分钟内有结论）"
                     if unknown else "✅ 状态不明的单：0")
        if line := self.cancel_timing_text(self.cancel_timing(now)):
            lines.append(line)
        if c["closing"]:
            lines.append(f"ℹ️ 撤单/核对中：{c['closing']} 场")
        lines.append("【资金】")
        needs, low, high, each = self.window_needs()
        if self.balance is None:
            lines.append("⛔ 余额：还没读到")
        elif now - self.balance_at > BALANCE_STALE_S:
            lines.append(f"⚠️ 余额：${self.balance:.2f}，但 {now - self.balance_at:.0f} 秒没读到新的（读余额一直失败）")
        elif self.balance < high:
            short = [mk.name_of(k) for k, need in needs.items() if self.balance < need]
            lines.append(f"⚠️ 余额：${self.balance:.2f}，" + ("不够挂满一场" if self.balance < low else
                         f"不够 {'、'.join(short[:3])}{f' 等 {len(short)} 个市场' if len(short) > 3 else ''} 挂满一场")
                         + f"（每场 {each}{'，看市场' if low != high else ''}）：每场放得下几档挂几档，其余的等余额够了再挂")
        elif self.funds_shared():   # every open order within the balance: the room left, not one window's buffer
            room = self.shared_room()
            lines.append(f"✅ 余额：${self.balance:.2f}（{now - self.balance_at:.0f} 秒前读到），每场 {each}"
                         f"{'（看市场）' if low != high else ''}，所有挂单合计不超过余额；"
                         + (f"还能再挂 ${room:.2f}" if room > 0 else "挂单已占满余额，开场最近的先挂，其余等前面的场次撤单"))
        else:
            lines.append(f"✅ 余额：${self.balance:.2f}（{now - self.balance_at:.0f} 秒前读到），每场 {each}"
                         f"{'（看市场）' if low != high else ''}，同一笔余额每场都能用；成交缓冲 ${self.balance - high:.2f}"
                         "（成交花掉的钱超过它，新挂的场次先挂前几档）")
        if self.balance_log:
            b = self.balance_log[-1]
            lines.append(f"ℹ️ 记账：{b['day'][5:]} {mk.hm(float(b['at']))[6:]} 记的合计 ${float(b['total']):.2f}（现金 ${float(b['cash']):.2f}"
                         f" + 未结算 ${float(b['unsettled']):.2f} + 待领取 ${float(b['unclaimed']):.2f}），每天北京时间 0 点自动记一次"
                         + balance_basis_note(b))
        going = self.withdrawing_usd()
        lines.append(f"ℹ️ 挂单合计：${self.reserved():.2f}" + (f"（上限 ${self.s.max_open_usd}）" if self.s.max_open_usd else "")
                     + (f"（其中 ${going:.2f} 正在撤）" if going else "")
                     + (f"；账户里另有 {len(self.unmanaged)} 张别的挂单 ${self.unmanaged_usd():.2f}" if self.unmanaged else ""))
        if self.funds_shared():
            lines.append(f"ℹ️ 资金：交易所按整个账户核对余额（{mk.hm(float(self.funds.get('since') or now))} 起看到），"
                         "各场分着用余额（所有挂单合计不超过余额），开场最近的先挂；每天重新确认一次")
        if self.slots() is not None:
            lines.append(f"ℹ️ 挂单数：交易所的上限按 {self.order_limit.get('limit')} 张算（{mk.hm(float(self.order_limit.get('at') or now))} "
                         f"被拒时记下），现在 {self.open_count()} 张，留 {ORDER_LIMIT_MARGIN} 张余量；"
                         f"{mk.hm(float(self.order_limit.get('until') or now))} 后再试更多")
        marks = collections.Counter(str(q.get("redeem") or "") for q in self.ledger.rows.values())
        queued, by_hand = marks["pending"] + marks["retry"], marks["failed"] + marks["manual"]
        held = self.claims_text()
        relayer = ("polymarket.com → Settings → API Keys → Relayer API Keys 建一个，填到 Railway 的 "
                   "POLY_RELAYER_API_KEY / POLY_RELAYER_API_KEY_ADDRESS")
        if not self.x.live:
            lines.append("ℹ️ 领取：模拟盘不领取")
        elif not self.s.auto_redeem:
            lines.append("ℹ️ 领取：自动领取关着" + (f"；{by_hand} 场要到网页上领" if by_hand else "") + held)
        elif self.x.redeem_problem() and self.claims and "markets" in self.claims:
            # the account read: what Polymarket claimed by itself is known (12-06), what it did not is said
            late, older = len({q["slug"] for q in self.late_claims()}), self.ledger.unclaimed_count()
            lines.append(("⚠️" if late or older else "✅") + " 领取：没配 Relayer Key，本程序不领；赢的由 Polymarket 自动领取"
                         "（结束后约 40 秒到账）或到网页上领" + held
                         + (f"；其中 {late} 场结算 {CLAIM_LATE_S // 60} 分钟后还没被领取，要到网页上领" if late else "")
                         + (f"；更早的 {older} 场已归档、账户里还能领，到网页上领" if older else "")
                         + (f"，或者配 Relayer Key 重启后自动补领：{relayer}" if late or older else ""))
        elif self.x.redeem_problem():
            older = self.ledger.unclaimed_count()
            lines.append("⚠️ 领取：没配 Relayer Key，赢的要到网页上手动领" + (f"（现在有 {by_hand} 场）" if by_hand else "")
                         + (f"；更早的 {older} 场已归档，配好后重启会自动补领（网页上领过的会跳过）" if older else "")
                         + held + "。" + relayer)
        else:  # the archived claims too (audit 11-28: with the key configured they were not said)
            older = self.ledger.unclaimed_count()
            lines.append(("⚠️" if by_hand or older else "✅") + " 领取：会自动领取" + (f"；{queued} 场排着" if queued else "")
                         + (f"；{by_hand} 场领取失败，要到网页上领" if by_hand else "")
                         + (f"；更早的 {older} 场领取失败已归档，重启会再领一次（网页上领过的会跳过）" if older else "") + held)
        worst, risk = self.exposure(), self.risk_hold()
        lines.append(("⛔" if risk else "✅") + f" 风控：未结算持仓最坏亏损 ${worst:.2f}"
                     + (f"（上限 ${self.s.max_exposure_usd}）" if self.s.max_exposure_usd else "（未设上限）")
                     + f"；今天已结算 {self.day_pnl():+.2f}" + (f"；{risk}" if risk else ""))
        lines.append("【账户与接口】")
        if self.x.live:
            wallet = str(getattr(self.x, "wallet", "") or "")
            signer = str(getattr(getattr(self.x, "client", None), "signer", "") or "")
            lines.append(f"ℹ️ 账户：钱包 {wallet}（{getattr(self.x, 'wallet_type', '') or '?'}），签名地址 {signer}；API Key："
                         + ("Railway 里填的 POLY_API_KEY" if self.s.clob_key else "用私钥生成") + "。钱包要和网页右上角个人资料里的地址一样")
        lines.append(f"⏳ 账本账户：{STARTING}" if self.blocked == STARTING else f"⛔ 账本账户：{self.blocked}" if self.blocked else
                     "✅ 账本账户：一致；撤单范围：" + ("整个 API Key" if self.s.key_exclusive else "只撤本程序签的单"))
        if not self.snapshot_at:
            lines.append("⛔ 账户快照：还没读到")
        else:
            age = now - self.snapshot_at
            lines.append(("⚠️" if age > self.stale_after() else "✅") + f" 账户快照：{age:.0f} 秒前（{len(self.snapshot)} 张挂单，"
                         f"读一次 {self.snapshot_took:.1f} 秒）")
        if self.write_error:
            lines.append(f"⛔ 账本：写不进去（{self.write_error}），暂停新挂；{len(self.unsaved)} 条记录等着写")
        doubt = sorted((q for q in self.ledger.rows.values()
                        if not q.get("foreign") and any(o.get("unverified") for o in q["orders"].values())), key=lambda q: q["start"])
        if doubt:  # audit 11-28: said once when it happened, then nowhere
            lines.append(f"⚠️ 成交未核实：最近两天 {len(doubt)} 场（" + "、".join(mk.window_name(q["coin"], q["start"]) for q in doubt[-3:])
                         + "），按已知的记；结算时读得到成交记录的会自动核实，核实不了的请到 Polymarket 核对（更早的在复盘里列着）")
        late = [q for q in self.ledger.rows.values() if q["phase"] == "closed" and not q.get("foreign")
                and now >= q["start"] + mk.period_of(q["coin"]) + RESULT_LATE_S]
        if late:
            lines.append(f"⚠️ 结算：{len(late)} 场结束 {RESULT_LATE_S // 3600} 小时以上还没有结算结果（最早 "
                         f"{mk.window_name(min(late, key=lambda q: q['start'])['coin'], min(q['start'] for q in late))}），"
                         "它们的持仓还算在风控里；请到 Polymarket 核对")
        size = self.ledger.size()
        if size is not None:  # audit 11-27: the ledger grows a few MB a day and nothing said when the disk ran low
            used, free = size
            low = free < LEDGER_FREE_WARN
            lines.append(("⚠️" if low else "✅") + f" 账本：{used / 2**20:.0f} MB，磁盘还剩 {free / 2**30:.1f} GB"
                         + ("：快满了，满了以后新单记不下来，会暂停新挂；在 Railway 给 /data 扩容" if low else ""))
        lines.append(f"ℹ️ 订单号=哈希：{'是' if self.id_is_hash else '否' if self.id_is_hash is False else '未知'}；"
                     f"限流档位：{getattr(self.x, 'tier', '') or '未知'}"
                     + ("；⚠️ 交易所发过限流警告" if getattr(self.x, "rate_warning", False) else ""))
        backend, ms = getattr(self.x, "signing", None) or ("", 0.0)
        if backend:  # live: which library signs the orders (the fast one is in the image; eth-keys falls back by itself)
            fast = "CoinCurve" in backend
            lines.append(("✅ 签名：coincurve" if fast else "⚠️ 签名：纯 Python（慢：coincurve 没装上或加载不了）")
                         + f"，每张单约 {ms:.1f} 毫秒")
        rs = self.x.rate_status() if hasattr(self.x, "rate_status") else None
        if rs:
            line = (f"{'⚠️' if rs['limited_hour'] else '✅'} 下单速度：现在 {rs['rate']:g} 单/秒（设置 {rs['configured']:g}"
                    + (f"，{rs['tier']} 档上限 {rs['tier_rate']}" if rs["tier_rate"] else "") + "）")
            if rs["configured"] > rs["cap"]:
                line += f"；设置超过档位上限，按 {rs['cap']:g} 跑"
            if rs["limited_hour"]:
                line += f"；最近 1 小时被限流（429）{rs['limited_hour']} 次：" + refusals.rate_note(rs)
            if rs.get("rush_hour"):
                line += (f"；最近 1 小时开盘限流 {rs['rush_hour']} 次（新市场开放那一刻别的机器人的单一起涌进来，交易所让晚到的"
                         "等 1～2 秒再发；本程序照它说的等一下重发就挂上，不是发太快，不推送）")
            lines.append(line)
        listed_until = max((l.start for l in self.listings.values()), default=0)
        front = self.frontier(now)
        lines.append(("✅" if listed_until else "⚠️") + " 发现市场："
                     + (f"已发布到 {mk.hm(listed_until)}；" if listed_until else "还没找到；")
                     + self.coming_text(front) + f"（发布提前量 {self.lead_text()}）")
        public = getattr(self.pub, "health", None)
        health = public() if callable(public) else ""
        lines.append(("⚠️" if "失败" in health or "限流" in health else "✅") + f" 公共接口：{health or '—'}")
        if text := self.feed_text():
            lines.append(("✅" if self.feed.healthy() or not self.s.open_push else "⚠️") + f" 新市场推送：{text}")
        if text := self.stuck_text():
            lines.append(text)
        if self.ghosts:
            lines.append(f"ℹ️ 按哈希待撤（判为没发出的）：{len(self.ghosts)}")
        if text := self.lag_text():
            lines.append(("⚠️" if (self.lag_top() or (0, 0))[0] >= LAG_WARN_MS else "✅") + f" 主循环：{text}")
        if self.openings:
            lines.append("【最近开盘】看到开放后几秒发单→结果（挂上的括号里是挂上的秒数）")
            lines += ["  " + line for line in self.openings_summary()]
            lines += self.openings_text()
        recent = [(ts, text) for ts, text in self.errors if now - ts < 600]
        lines.append("【最近 10 分钟的问题】" + ("" if recent else "无"))
        lines += [f"  {mk.hms(ts)} {text[:160]}" for ts, text in recent[-8:]]
        return "\n".join(lines)
