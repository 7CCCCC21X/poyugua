"""The exchange behind the engine: the live one over Polymarket's unified SDK (polymarket-client), the paper one for
LIVE=off and the tests. The engine sees only this module's types, so an SDK change touches this file alone.

Outcomes of a placement, per order:
    open       the CLOB accepted it (its id is known)
    rejected   the CLOB refused it outright (post-only would cross, an invalid field, the balance): nothing rests
    not_sent   nothing was processed: signing failed, the request never left, or the answer says in so many words that it
               was turned away before processing (429, 425 restarting, 503 cancel-only / post-only / trading disabled,
               401/403 at the gate)
    unknown    sent, and whether it was processed is not known (a timeout, a lost answer, any other 5xx): it may rest

Every order is signed before anything is sent and the caller is handed the orders' hashes (`on_signed`) before the first
POST: the caller writes them down first, so an order the process loses track of (a crash mid-send) is still found by its
hash, cancelled by it and its fills read from the trades.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import math
import time
from dataclasses import dataclass, field
from decimal import ROUND_UP, Decimal as D
from typing import Any, Callable, Protocol

from .config import GTD_MIN_AHEAD_S
from .redact import register

LOG = logging.getLogger(__name__)
BATCH = 15                      # POST /orders takes 1 to 15 orders
POSTS_IN_FLIGHT = 1             # the account's order POSTs at a time: the CLOB times out bursts of concurrent submissions
                                # from one account ("order timed out", docs); what waits meanwhile goes in the next batch
TIMED_OUT_WAIT_S, TIMED_OUT_MAX_S = 5.0, 60.0   # after "order timed out": no new order this long, doubling while it lasts
# The exchange itself not taking new orders (a 503 "trading is disabled" or cancel-only, a 425 while the matching engine
# restarts): asked again after PAUSE_WAITS, each refusal in a row the next one on, an accepted order starting it afresh;
# what the exchange says itself (Retry-After: a 425's 1 s, post-only mode's) goes first. Docs (resources/error-codes;
# nex/trading-reference): "pause new submissions"; for a restart "honour Retry-After, otherwise start at 1-2 seconds and
# back off". It was a flat 30 s without a Retry-After: 12-15 23:37 the page said "接口冷却中（trading_disabled：前一批被拒，
# 没发，还有 18 秒）" (read as a rate limit, the exchange's words lost), and once the exchange took orders again the next
# opening could wait out most of half a minute.
PAUSE_CODES = {"trading_disabled", "cancel_only", "post_only", "restarting"}
PAUSE_WAITS = (2.0, 4.0, 8.0, 16.0, 30.0)
PAUSE_FORGOTTEN_S = 900.0       # no such refusal for this long: the next one is the first of a new pause
# the per-signer order bucket of each tier (docs: api-reference/trading-rate-limits): tokens/s, burst
TIER_LIMITS = {"standard": (40, 60), "copper": (60, 90), "bronze": (80, 120), "silver": (200, 300), "gold": (400, 600),
               "platinum": (450, 675), "diamond": (525, 787), "elite": (600, 900)}
RATE_MARGIN = 0.9         # the local order bucket never above this share of the tier's rate (nor its burst less 5)
MIN_ORDER_RATE = 5.0      # a 429 halves the local order rate down to this...
RATE_RECOVER_S = 30       # ...and every this long without one it grows half again, back to the cap
LATE_MARGIN_S = 5          # an order is not sent this close to the CLOB's minimum time before its expiry (GTD_MIN_AHEAD_S)
CANCEL_CHUNK = 200              # DELETE /orders takes up to 1000 ids; a chunk is also kept within the local cancel bucket's burst
# The CLOB's refusal messages (docs: resources/error-codes, "Order Processing Errors"). They come per order in a 200, or
# for the whole request as a 400 (`not enough balance / allowance` among them): the words decide the code, not the status.
REFUSALS: tuple[tuple[str | tuple[str, ...], str], ...] = (
    ("allowance is not enough", "not_enough_allowance"),   # "not enough balance / allowance: the allowance is not enough
                                                          # -> spender: {exchange}, missing approvals: …" (a whole request,
                                                          # 400): an approval missing, or from 12-29 not the maximum
    ("not enough balance / allowance", "not_enough_balance"),
    # NEX (12-14) words of its own (docs: nex/trading-reference, Error Messages)
    ("account is frozen", "account_frozen"),
    ("account is paused", "account_frozen"),
    ("account is not registered", "account_not_registered"),   # NEX has no balance on record for the wallet
    ("open order limit", "open_order_limit"),
    ("matching work limit", "match_work_limit"),
    ("could not process order", "process_failed"),   # its internal error: the order's state to be checked (by its hash)
    ("while held", "held_failed"),                     # a held order (the taker delay) not placed when released:
    ("when released", "held_failed"),                  # "order expired while held …", "order failed risk checks when
    ("order was held", "held_failed"),                 # released", "market was cleared while the order was held"
    ("crosses book", "post_only_would_cross"),
    ("crosses the book", "post_only_would_cross"),
    ("minimum tick size", "invalid_tick"),
    ("lower than the minimum", "invalid_size"),
    ("duplicated", "duplicated"),
    ("invalid expiration", "invalid_expiration"),
    ("not yet ready to process", "market_not_ready"),
    ("match delayed", "delayed"),
    ("canceled in the ctf exchange", "canceled_onchain"),
    ("address banned", "banned"),
    ("closed only mode", "closed_only"),
    ("too many orders in payload", "batch_too_large"),
    ("invalid order payload", "invalid_payload"),
    ("owner of the api key", "auth"),
    ("address of the api key", "auth"),
    ("order timed out", "timed_out"),
    ("invalid token id", "token_not_ready"),       # the matching engine has not registered the market's tokens yet
    ("no orderbook exists", "token_not_ready"),
    (("orderbook", "does not exist"), "token_not_ready"),   # 12-06 16:31, BTC 12-07 16:30 just opened: "the orderbook
                                                          # <its Up token> does not exist" (once taken for words not
                                                          # recognised, it held every new order 30 s)
    ("could not insert order", "insert_failed"),
    ("cancel-only", "cancel_only"),
    ("post-only mode", "post_only_mode"),
)
# Refusals about this order on this market's book (its price crossing, its tick or size, the market's own state): counted
# against the window, which is quoted again up to PREOPEN_MAX_ATTEMPTS. Any other refusal is not the window's doing (the
# account's balance, an exchange rule, a restriction, a lost answer, words not recognised): it uses no attempt, and the
# engine holds all new placement for a while instead (Engine.refused), so one account-wide refusal never strikes off
# every window it meets.
WINDOW_CODES = {"post_only_would_cross", "invalid_tick", "invalid_size", "invalid", "canceled_onchain", "unmatched",
                "fok_not_filled", "fak_not_filled", "match_work_limit"}


NO_ORDER_WORDS = ("not found", "does not exist", "doesn't exist", "no order", "no such order", "invalid order", "unknown order")
TRANSIENT_WAIT = {"insert_failed": 5.0, "process_failed": 5.0}   # the exchange's own hiccup under load; sent again after this
NO_SPLIT = {"auth", "banned", "closed_only", "account_frozen", "account_not_registered"}   # a whole request refused
                                                            # for these: the account's, not one window's (an allowance is
                                                            # one exchange's: the other exchange's markets go on, apart)
MAYBE_PLACED = {"duplicated", "process_failed"}   # refused in these words, the order may rest all the same ("Duplicated":
                                                  # it does; NEX's "could not process order": its state is to be checked):
                                                  # answered unknown, looked for and cancelled by its hash
MAX_ALLOWANCE = 2 ** 255   # a pUSD allowance at least this is the maximum (2**256-1; an unlimited one is not spent down).
                           # From 12-29 15:00 UTC the CLOB accepts no other (changelog 12-09: a partial one is refused
                           # even if it covers the order): its refusal is what holds then, not the date


def refusal_code(message: str, fallback: str) -> str:
    """The code of a refusal's words (REFUSALS: a needle, or a tuple of needles all found), else `fallback`."""
    text = (message or "").lower()
    for needle, code in REFUSALS:
        if all(n in text for n in needle) if isinstance(needle, tuple) else needle in text:
            return code
    return fallback


def retryable(code: str) -> bool:
    """Not the window's own doing: the window is placed again without using an attempt."""
    return code not in WINDOW_CODES


def unrecognised(code: str) -> bool:
    """A refusal whose words were not recognised: the account's or the window's, told apart by what follows."""
    return code == "unknown" or (code.startswith("http_4") and code not in ("http_408", "http_409"))


OnSigned = Callable[[list[tuple[str, str, int]]], None]   # [(ref, hash, salt)] of the orders signed, before any is sent
TERMINAL = {"MATCHED", "INVALID", "EXPIRED", "FILLED", "REJECTED"}  # ...and every CANCELED* status
MATCHED_STATES = ("MATCHED", "FILLED")  # ended by matching (the CLOB's word is MATCHED), full to the last share or not
LOT = D("0.01")                         # the CLOB counts what is left of an order in hundredths of a share

STANDARD_EXCHANGE = "0xE111180000d2663C0091e4f400237545B87B996B"
NEG_RISK_EXCHANGE = "0xe2222d279d744050d28e00520010520000310F59"
V2_EXCHANGE = "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"


def batches(signed: list[tuple["OrderSpec", Any, str]]) -> list[list[tuple["OrderSpec", Any, str]]]:
    """Signed orders cut into requests of BATCH at most, a record's orders (a level's up and down, one quote key) never
    apart. Cut by the record, not by the position (audit 12-09: 14 to a request kept the pairs together only while
    every side was signed; one side that could not be signed shifted every pair after it across the cut)."""
    out: list[list[tuple[OrderSpec, Any, str]]] = []
    units: list[tuple[str, list[tuple[OrderSpec, Any, str]]]] = []
    for item in signed:
        key = item[0].ref.rpartition("/")[0] or item[0].ref
        if units and units[-1][0] == key:
            units[-1][1].append(item)
        else:
            units.append((key, [item]))
    batch: list[tuple[OrderSpec, Any, str]] = []
    for _, unit in units:
        for i in range(0, len(unit), BATCH):   # a record has two orders: more than a request takes is cut all the same
            part = unit[i:i + BATCH]
            if batch and len(batch) + len(part) > BATCH:
                out.append(batch)
                batch = []
            batch.extend(part)
    if batch:
        out.append(batch)
    return out


def lane(signed: list[tuple["OrderSpec", Any, str]]) -> int:
    """A waiting request's place in the line (_submit; 12-17 queue review): 0 a first level in its opening's race
    whose market the matching engine knows (announced, or an order of it taken), 1 one it may not know yet, 2 another
    first level (a settings change's re-placing, a restart's), 3 deeper levels only. First come, first sent within one."""
    specs = [spec for spec, _, _ in signed]
    if any(s.fresh and not s.unsure for s in specs):
        return 0
    if any(s.fresh for s in specs):
        return 1
    return 2 if any(s.level == 0 for s in specs) else 3


def unsure(signed: list[tuple["OrderSpec", Any, str]]) -> bool:
    return any(spec.unsure for spec, _, _ in signed)


@dataclass
class OrderSpec:
    ref: str            # the caller's handle: <quote key>/<side>
    asset: str          # the outcome's asset id
    price: D
    size: D
    expiration: int     # the stated GTD expiration; the order lives until 60 s before it
    neg_risk: bool = False
    market: str = ""    # the condition id (the paper book keeps it; the CLOB knows it from the token)
    level: int = 0      # the window's level (0: the first, nearest the money): a request with a first level goes ahead
                        # of the waiting requests of deeper levels only
    fresh: bool = False   # a first level of a window in its opening's race for the queue: ahead of every other (lane)
    unsure: bool = False  # its market may not be known to the matching engine yet (seen open, not announced, no order of
                          # it taken): never in one request with the orders of windows that are (12-17: one "invalid
                          # token id" refused the whole request, and each window was sent again, one after another)


@dataclass
class Placed:
    ref: str
    status: str                 # open | rejected | not_sent | unknown
    order_id: str = ""
    code: str = ""
    message: str = ""
    hash: str = ""              # the order's EIP-712 hash, computed here (the CLOB's order id, as far as is known)
    salt: int = 0
    matched: D = D(0)
    wait: float = 0.0           # > 0: the request was refused before processing (429, restart): hold this long
    whole: bool = False         # the refusal was for the whole request (an HTTP error), not for this order alone
    batch: int = 0              # orders in the request it went in
    http: int = 0               # the HTTP status of a refused request
    alone: bool = False         # the wait is this order's window's alone ("order timed out" for it), not the account's
    sent: bool = True           # False: not one byte of it was sent (a stop, an earlier batch refused): nothing rests
    sent_at: float = 0.0        # time.monotonic() its request went out (0: none did), and its answer came: for 🩺 最近开盘
    answered_at: float = 0.0


@dataclass
class Row:
    """An order as the CLOB shows it."""
    id: str
    asset: str
    market: str
    side: str
    price: D
    size: D
    matched: D
    status: str
    created: float | None = None

    @property
    def state(self) -> str:
        return self.status.upper().removeprefix("ORDER_STATUS_")

    @property
    def resting(self) -> bool:
        """Whether the order may still rest. An unknown status counts as resting while anything is unfilled: wrongly
        thinking an order gone stops it being cancelled; wrongly thinking it rests only costs another cancel."""
        state = self.state
        if self.matched >= self.size or state in TERMINAL or state.startswith("CANCEL"):
            return False
        return True

    @property
    def matched_out(self) -> bool:
        """Ended by matching, whatever size_matched says. The CLOB takes each fill off what is left of an order rounded
        up to 0.01 share, and takers buy by the dollar ($2.50 at 53¢ is 4.716982 shares): an order eaten whole ends
        MATCHED a hair under its size (11-25: 29.990568, 29.980005 and 29.981892 of 30). A fill, nobody's cancel."""
        return self.state in MATCHED_STATES


@dataclass
class Cancelled:
    canceled: set[str] = field(default_factory=set)
    not_canceled: dict[str, str] = field(default_factory=dict)
    throttle: tuple[str, float] | None = None   # a later chunk was refused (429, restart): (reason, seconds); its ids are in neither list
    unanswered: set[str] = field(default_factory=set)   # ids of the chunks not answered (refused, failed): asked again
    error: str = ""                                     # why a later chunk failed (not a refusal before processing)


def not_sent_after(stopped: Placed, spec: "OrderSpec", order: Any, h: str) -> Placed:
    """The answer of an order kept back because an earlier request was refused before processing: not one byte of it was
    sent; the refusal's code and wait, and its words after "前一批被拒，没发" (the words alone were given: the page then
    said why nothing was sent without what the exchange had said)."""
    return Placed(spec.ref, "not_sent", code=stopped.code, hash=h, salt=int(order.salt), wait=stopped.wait, sent=False,
                  message="前一批被拒，没发" + (f"：{stopped.message}" if stopped.wait > 0 and stopped.message else ""))


def held(results: Any) -> Placed | None:
    """The answer that holds what waits to be sent: a refusal of the whole account before processing (a 429, a restart,
    a request timed out). One order's own "order timed out" holds its window alone."""
    return next((r for r in results if r.status == "not_sent" and r.wait > 0 and not r.alone), None)


class Throttled(Exception):
    """The whole request was refused before it was processed (a 429, a restart, cancel-only): wait `seconds`."""

    def __init__(self, reason: str, seconds: float, code: str = "rate_limited"):
        super().__init__(reason)
        self.reason, self.seconds, self.code = reason, seconds, code


class Exchange(Protocol):
    wallet: str
    live: bool

    async def start(self) -> None: ...
    async def close(self) -> None: ...
    def prime(self, listing: Any) -> None: ...
    async def place(self, specs: list[OrderSpec], on_signed: OnSigned | None = None) -> list[Placed]: ...
    async def cancel(self, ids: list[str]) -> Cancelled: ...
    async def cancel_market(self, condition_id: str) -> Cancelled: ...   # every order of the API key on a market
    async def cancel_all(self) -> Cancelled: ...                          # every order of the API key
    async def open_orders(self) -> list[Row]: ...
    async def order(self, order_id: str) -> Row | None: ...
    async def fills(self, condition_id: str) -> dict[str, D]: ...       # order id -> shares bought, from the trades
    async def trade_log(self, condition_id: str) -> dict[str, list[tuple[float, D]]]: ...  # order id -> [(matched at, shares)]
    def failed_fills(self, condition_id: str) -> dict[str, D]: ...     # order id -> shares of the trades the chain failed,
                                                                        # as the last trade_log of the market saw them
    async def balance(self) -> D: ...
    async def redeem(self, condition_id: str, positions: list[str] | None = None) -> str: ...
    def redeem_problem(self) -> str: ...                                  # why winnings cannot be claimed from here ("")
    async def claimable(self) -> dict[str, D] | None: ...                 # condition id -> what the account can claim there
                                                                        # (None: nothing to tell, on paper)
    def identity(self) -> str: ...                                        # the account the orders belong to


class Bucket:
    """A local token bucket kept under the CLOB's per-signer limits (order and cancel buckets are separate)."""

    def __init__(self, rate: float, burst: int, clock=time.monotonic):
        self.rate, self.burst, self.clock = rate, burst, clock
        self.tokens, self.at = float(burst), clock()
        self.lock = asyncio.Lock()

    def _refill(self) -> None:
        now = self.clock()
        self.tokens = min(self.burst, self.tokens + (now - self.at) * self.rate)
        self.at = now

    async def take(self, n: int) -> None:
        n = min(n, self.burst)
        async with self.lock:
            while True:
                self._refill()
                if self.tokens >= n:
                    self.tokens -= n
                    return
                await asyncio.sleep((n - self.tokens) / self.rate)


def order_hash(signed: Any, *, neg_risk: bool, chain_id: int = 137) -> str:
    """keccak(0x1901 || domain || hashStruct(Order)) of a signed order: the CTF Exchange's hashOrder, which the CLOB
    uses as the order id. Computed from the public SignedOrder fields; "" if anything is off."""
    try:
        from eth_abi.abi import encode
        from eth_utils.crypto import keccak
        order_type = ("Order(uint256 salt,address maker,address signer,uint256 tokenId,uint256 makerAmount,"
                      "uint256 takerAmount,uint8 side,uint8 signatureType,uint256 timestamp,bytes32 metadata,bytes32 builder)")
        token = int(str(signed.token_id))
        v2 = token & ((1 << 256) - 1) and _is_v2_position(str(signed.token_id))
        version = "3" if v2 else "2"
        exchange = V2_EXCHANGE if v2 else NEG_RISK_EXCHANGE if neg_risk else STANDARD_EXCHANGE
        domain = keccak(encode(["bytes32", "bytes32", "bytes32", "uint256", "address"], [
            keccak(b"EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
            keccak(b"Polymarket CTF Exchange"), keccak(version.encode()), chain_id, exchange]))
        side = 0 if str(signed.side).upper() == "BUY" else 1
        struct = keccak(encode(
            ["bytes32", "uint256", "address", "address", "uint256", "uint256", "uint256", "uint8", "uint8", "uint256", "bytes32", "bytes32"],
            [keccak(order_type.encode()), int(signed.salt), str(signed.maker), str(signed.signer), token, int(signed.maker_amount),
             int(signed.taker_amount), side, int(signed.signature_type), int(signed.timestamp),
             bytes.fromhex(str(signed.metadata)[2:]), bytes.fromhex(str(signed.builder)[2:])]))
        return "0x" + keccak(b"\x19\x01" + domain + struct).hex()
    except Exception as error:  # the hash is a convenience: an order without it is still placed and found by its id
        LOG.debug("order hash: %s", error)
        return ""


def signing_speed(rounds: int = 5) -> tuple[str, float]:
    """The ECDSA backend eth-keys signs with, and the milliseconds one order takes to sign: measured on a throwaway key
    over a message of an order's shape. coincurve (libsecp256k1, in requirements.lock) ~1 ms; eth-keys' own pure-Python
    backend, which it falls back to when coincurve cannot be imported, ~6 ms: the same signatures, byte for byte.
    ("", 0.0) when it cannot be measured."""
    try:
        from eth_account import Account
        from eth_keys.backends import get_backend
        account = Account.create()
        message = {
            "types": {
                "EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                                 {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}],
                "Order": [{"name": n, "type": t} for n, t in (
                    ("salt", "uint256"), ("maker", "address"), ("signer", "address"), ("tokenId", "uint256"),
                    ("makerAmount", "uint256"), ("takerAmount", "uint256"), ("side", "uint8"), ("signatureType", "uint8"),
                    ("timestamp", "uint256"), ("metadata", "bytes32"), ("builder", "bytes32"))]},
            "primaryType": "Order",
            "domain": {"name": "Polymarket CTF Exchange", "version": "3", "chainId": 137, "verifyingContract": V2_EXCHANGE},
            "message": {"salt": 1, "maker": account.address, "signer": account.address, "tokenId": 10**70,
                        "makerAmount": 4_900_000, "takerAmount": 10_000_000, "side": 0, "signatureType": 3,
                        "timestamp": 1795500000000, "metadata": b"\x00" * 32, "builder": b"\x00" * 32}}
        account.sign_typed_data(full_message=message)   # the first one loads the library
        began = time.perf_counter()
        for _ in range(rounds):
            account.sign_typed_data(full_message=message)
        return type(get_backend()).__name__, (time.perf_counter() - began) / rounds * 1000
    except Exception as error:
        LOG.debug("signing speed: %s", error)
        return "", 0.0


PRIVATE_FIELDS = {"owner", "maker_address"}   # who an order or trade belongs to: left out of what is exported
TRANSFERS_MAX = 10_000    # /deposits reads the activity this far at most (a page is 500 rows)
CLAIM_FLOOR = 0.000001    # claimable(): the data API's value floor (USDC) that leaves out the lost positions still held


def _plain(v: Any) -> Any:
    """An SDK object as plain JSON values (Decimal and datetime as text), PRIVATE_FIELDS left out at every depth."""
    if hasattr(v, "model_dump"):
        v = v.model_dump(mode="json")
    elif hasattr(v, "__dict__") and not isinstance(v, type):
        v = dict(vars(v))
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items() if k not in PRIVATE_FIELDS}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, D):
        return str(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def v2_allowance_of(allowances: Any) -> D | None:
    """The pUSD that ExchangeV3 (Polymarket Protocol V2's exchange) may spend for the account, from the CLOB's COLLATERAL
    allowances by spender; None when the CLOB names no allowance for it (not known). A V2 BUY needs it: the CTF
    approvals do not cover it (docs: Polymarket Protocol V2 API Migration, 11-22)."""
    if not isinstance(allowances, dict):
        return None
    for spender, amount in allowances.items():
        if str(spender).lower() == V2_EXCHANGE.lower():
            try:
                return D(int(amount)) / D(1_000_000)
            except (TypeError, ValueError):
                return None
    return None


def raw_allowances(allowances: Any) -> dict[str, int]:
    """The pUSD each exchange may spend for the account, in the token's units (6 decimals), by its address in lower case:
    the CLOB's COLLATERAL allowances, those it names and that read as a whole number."""
    out: dict[str, int] = {}
    if isinstance(allowances, dict):
        for spender, amount in allowances.items():
            try:
                out[str(spender).lower()] = int(str(amount))
            except (TypeError, ValueError):
                continue
    return out


EXCHANGE_NAMES = {STANDARD_EXCHANGE.lower(): "旧市场的交易所（CTF Exchange）",
                  V2_EXCHANGE.lower(): "V2 市场的交易所（ExchangeV3）"}


def partial_allowances(allowances: dict[str, int], v1: bool, v2: bool) -> list[tuple[str, D]]:
    """The exchanges the bot quotes on whose pUSD allowance is known and not the maximum: (name, dollars). From 12-29
    the CLOB refuses every order from such a wallet (changelog 12-09). `v1`/`v2`: whether the old (CTF) markets and the
    Polymarket Protocol V2 markets are quoted."""
    out = []
    for address, wanted in ((STANDARD_EXCHANGE, v1), (V2_EXCHANGE, v2)):
        raw = allowances.get(address.lower())
        if wanted and raw is not None and raw < MAX_ALLOWANCE:
            out.append((EXCHANGE_NAMES[address.lower()], D(raw) / D(1_000_000)))
    return out


def _is_v2_position(asset: str) -> bool:
    try:
        from polymarket._internal.protocol import is_v2_position_id
        return bool(is_v2_position_id(asset))
    except Exception:
        return False


DISABLED_TEXTS = ("trading is currently disabled", "trading disabled", "trading is disabled")


def refused_before_processing(error: Any) -> str:
    """The code of an HTTP refusal that says the request was turned away before any order in it was processed, or "".
    425 (the matching engine restarting) and a 503 the SDK recognised as cancel-only or post-only mode, or whose text
    says trading is disabled; 401/403 (the key, the signature or the region refused at the gate). Any other 5xx (a
    gateway timing out, a proxy's 502/503/504) may come after the orders were processed: not this."""
    if error.restriction:
        return str(error.restriction)
    if error.status == 425:
        return "restarting"
    if error.status in (401, 403):
        return "auth"
    if error.status == 503 and any(t in str(error).lower() for t in DISABLED_TEXTS):
        return "trading_disabled"
    return ""


def _no_such_order(error: BaseException) -> bool:
    """Whether an unreadable single-order answer was an empty one (null, {}): the CLOB has no order with that id."""
    cause = error.__cause__
    try:
        from pydantic import ValidationError
    except ImportError:  # pragma: no cover
        return False
    if not isinstance(cause, ValidationError):
        return False
    inputs = [e.get("input") for e in cause.errors()]
    return bool(inputs) and all(i is None or i == {} or i == "" or i == [] for i in inputs)


def _cause_not_sent(error: BaseException) -> bool:
    """Whether a transport failure happened before the request left (no connection, a pool timeout)."""
    try:
        import httpx
    except ImportError:  # pragma: no cover
        return False
    cause = error.__cause__
    return isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))


def _row(o: Any) -> Row:
    """An order of the SDK's as a Row. A price, size or fill that is not a number of zero or more is a malformed answer,
    raised like one the SDK cannot read (it refuses NaN and infinities itself): no answer, no conclusion (12-17 audit
    8d4d4fb: a negative size read as an order eaten whole, off the book; a negative fill of a ghost as none)."""
    created = getattr(o, "created_at", None)
    price, size, matched = D(str(o.price)), D(str(o.original_size)), D(str(o.size_matched))
    if not all(x.is_finite() and x >= 0 for x in (price, size, matched)):
        raise ValueError(f"订单 {o.id} 的数值不对：价格 {price}，数量 {size}，已成交 {matched}")
    return Row(id=str(o.id), asset=str(o.asset_id), market=str(o.condition_id), side=str(o.side).upper(), price=price,
               size=size, matched=matched, status=str(o.status or "").upper(),
               created=created.timestamp() if created is not None else None)


class LiveExchange:
    """Polymarket through polymarket-client's AsyncSecureClient: signing, batches of 15, cancels by id and by market."""
    live = True

    def __init__(self, settings: Any, *, order_bucket: Bucket | None = None, cancel_bucket: Bucket | None = None):
        self.settings = settings
        self.client: Any = None
        # the trading clock (the engine's, set to the CLOB's time): an order whose expiry came too near while it waited
        # is not sent by it (_post). None: not checked (the adapter on its own, as in a one-off check)
        self.now: Callable[[], float] | None = None
        # the engine's answer, right before each POST, whether an order's record is still quoted (by its ref): one
        # withdrawn while its orders waited (by hand, new settings, the risk limits, its cancel time) is not sent
        self.wanted: Callable[[str], bool] | None = None
        self.wallet = ""
        self.wallet_type = ""
        self.v2_allowance: D | None = None   # what ExchangeV3 may spend (None: the CLOB does not say), read with the balance
        self.allowances: dict[str, int] = {}  # every exchange's pUSD allowance, raw, by its address (raw_allowances)
        self.failed_seen: dict[str, dict[str, D]] = {}   # market -> the FAILED trades' shares by order (trade_log)
        self.signing: tuple[str, float] = ("", 0.0)   # the ECDSA backend and the ms an order takes to sign (start())
        self.tier = ""
        self.rate_warning = False
        self.wallet_list_off_until = 0.0
        self.orders = order_bucket or Bucket(settings.order_rate, settings.order_burst)
        self.cancels = cancel_bucket or Bucket(settings.cancel_rate, settings.cancel_burst)
        self.configured = (float(settings.order_rate), int(settings.order_burst))   # the settings' order bucket
        self.sent: collections.deque = collections.deque(maxlen=4000)   # [monotonic, orders, tokens taken?] of every order request
        self.limited: collections.deque = collections.deque(maxlen=200)  # each 429 of the order bucket, with the bot's own pace
        self.backoff_at = 0.0
        self._outbox: list[tuple[list[tuple[OrderSpec, Any, str]], asyncio.Future]] = []   # signed, waiting for the sender
        self._senders: list[asyncio.Task] = []
        self._wake: asyncio.Event | None = None
        self._timeouts = 0              # "order timed out" answers in a row
        self._pauses = 0                # the exchange's own "no new orders" answers in a row (PAUSE_CODES; pause_wait)
        self._paused_at = 0.0           # ...and when the last one came (monotonic)
        self._epoch = 0                 # one more at each drop_unsent: what was signed or taken by the sender before it
        self._stopped = False           # is not sent after it (audit 12-07); stop_sending: nothing at all from then on

    def _on_rate(self, update: Any) -> None:
        if getattr(update, "tier", None) and str(update.tier) != self.tier:
            self.tier = str(update.tier)
            self.set_order_limits(*self.configured)  # the tier known: the local bucket kept under it
        if getattr(update, "warning", False):
            self.rate_warning = True

    def order_cap(self) -> tuple[float, int]:
        """The settings' order bucket, kept under the tier's own (its rate x 0.9, its burst less 5) once it is known."""
        rate, burst = self.configured
        tier = TIER_LIMITS.get(self.tier.lower())
        if tier:
            rate, burst = min(rate, tier[0] * RATE_MARGIN), min(burst, tier[1] - 5)
        return rate, burst

    def set_order_limits(self, rate: float, burst: int) -> None:
        """New settings (or the tier learned): the local order bucket at them, capped by the tier."""
        self.configured = (float(rate), int(burst))
        cap_rate, cap_burst = self.order_cap()
        self.orders.rate, self.orders.burst = cap_rate, cap_burst
        self.orders.tokens = min(self.orders.tokens, float(cap_burst))

    def own_left(self, now: float) -> float:
        """What the signer's order bucket would hold now had this program alone spent from it: the tier's burst, filled
        again at the tier's rate, less every order this program sent (docs, trading rate limits: POST /orders costs a
        token an order, whatever becomes of it; a request answered 429 is not processed and takes none). Below zero:
        this program sent more than the tier admits."""
        rate, burst = TIER_LIMITS.get(self.tier.lower(), TIER_LIMITS["standard"])
        level, at = float(burst), None
        for t, n, taken in self.sent:
            if at is not None:
                level = min(float(burst), level + (t - at) * rate)
            at = t
            if taken:
                level -= n
        return level if at is None else min(float(burst), level + (now - at) * rate)

    def note_limited(self, error: Any, orders: int = 0) -> None:
        """A 429 on an order request of `orders` orders: kept with what tells whose doing it was. `own_left`: what this
        program's own orders had left in the signer's bucket; `remaining`: what the exchange said was left (its
        Poly-RateLimit-Remaining; None when the answer carried no such state). `kind`:
          elsewhere   the exchange's own count covers the request: the signer's bucket was not what refused it, another
                      limiter did (live 11-25 15:31: 2 orders refused with 58 of 60 left; every such 429 came within
                      seconds of a market's opening)
          own         by this program's own count the bucket was short: it sent too fast
          signer      the exchange says the bucket was short though this program's own orders had left enough:
                      something else spends this signer's tokens
          unreported  no state with the answer and the program's own count fits: not told which limiter
        Only for its own doing is the program's pace halved and its bucket emptied: slowing down for the others (as it
        did until 11-25) left it at 5 orders a second through every opening."""
        now = time.monotonic()
        if self.sent:
            self.sent[-1][2] = False   # the request just answered (one POST is in flight at a time): not processed
        own = sum(n for t, n, _ in self.sent if now - t <= 10)
        left = self.own_left(now)
        tier = TIER_LIMITS.get(self.tier.lower(), TIER_LIMITS["standard"])
        remaining = getattr(getattr(error, "rate_limit", None), "remaining", None)
        kind = ("elsewhere" if remaining is not None and remaining >= orders else "own" if left < orders
                else "signer" if remaining is not None else "unreported")
        mine = kind == "own"
        self.limited.append({"at": time.time(), "orders": orders, "own10": own, "own_left": round(left, 1),
                             "allowance": tier[1] + 10 * tier[0], "burst": tier[1], "per_s": tier[0],
                             "remaining": remaining, "retry": float(error.retry_after or 0),
                             "rate": round(self.orders.rate, 1), "mine": mine, "kind": kind})
        if mine:
            self.orders.rate = max(MIN_ORDER_RATE, self.orders.rate / 2)
            self.orders.tokens = 0.0
            self.backoff_at = now

    def recover(self) -> None:
        cap, _ = self.order_cap()
        now = time.monotonic()
        if self.orders.rate < cap and now - self.backoff_at >= RATE_RECOVER_S:
            self.orders.rate = min(cap, self.orders.rate * 1.5)
            self.backoff_at = now

    def last_limited(self) -> dict[str, Any] | None:
        """The latest 429's record (note_limited): the engine marks there whether it came in a market's opening rush
        ("rush", Engine.opening_rush)."""
        return self.limited[-1] if self.limited else None

    def rate_status(self) -> dict[str, Any]:
        """The order pace for /check and 🧾 拒单: now, the cap, the tier, the 429s of the last hour but the opening rush's
        (`limited_hour`; those in `rush_hour`), how many of each kind (note_limited; `others`: all but the bot's own) and
        the latest of each kind."""
        recent = [x for x in self.limited if time.time() - x["at"] <= 3600]
        hour = [x for x in recent if not x.get("rush")]
        cap, _ = self.order_cap()
        tier = TIER_LIMITS.get(self.tier.lower())
        kinds = collections.Counter(x.get("kind") or "own" for x in hour)
        return {"rate": round(self.orders.rate, 1), "cap": round(cap, 1), "configured": self.configured[0], "tier": self.tier,
                "tier_rate": tier[0] if tier else None, "limited_hour": len(hour), "rush_hour": len(recent) - len(hour),
                "others": len(hour) - kinds["own"], "kinds": dict(kinds), "last": hour[-1] if hour else None,
                "last_of": {kind: next(x for x in reversed(hour) if (x.get("kind") or "own") == kind) for kind in kinds}}

    async def start(self) -> None:
        from polymarket import ApiKeyCreds, AsyncSecureClient, RelayerApiKey
        s = self.settings
        kwargs: dict[str, Any] = {"private_key": s.private_key, "on_rate_limit_update": self._on_rate,
                                  "logger": logging.getLogger("polymarket")}
        if s.wallet:
            kwargs["wallet"] = s.wallet
        if s.clob_key:
            kwargs["credentials"] = ApiKeyCreds(key=s.clob_key, secret=s.clob_secret, passphrase=s.clob_passphrase)
        if s.relayer_key:
            kwargs["api_key"] = RelayerApiKey(key=s.relayer_key, address=s.relayer_address)
        self.client = await AsyncSecureClient.create(**kwargs)
        try:   # derived from the key when not given: blotted out of the logs and messages like the given ones
            creds = self.client.credentials
            register(creds.key, creds.secret, creds.passphrase)
        except Exception as error:
            LOG.debug("API 凭证：%s", type(error).__name__)
        self.wallet = str(self.client.wallet)
        self.wallet_type = str(self.client.wallet_type)
        LOG.info("Polymarket 账户 %s（%s），签名地址 %s", self.wallet, self.wallet_type, self.client.signer)
        self.signing = signing_speed()
        LOG.info("签名：%s，每张单约 %.1f 毫秒", *self.signing)

    async def close(self) -> None:
        for task in self._senders:
            task.cancel()
        if self.client is not None:
            with contextlib.suppress(Exception):
                await self.client.close()

    def prime(self, listing: Any) -> None:
        """Seed the SDK's market-metadata cache from the Gamma listing (tick size, neg risk, the two tokens), so the
        first orders of a fresh listing are signed without the SDK's two reads (/markets-by-token, /clob-markets):
        the race for the queue starts the moment Gamma shows the market. Pinned-SDK internals; on any mismatch the
        SDK reads them itself as usual."""
        try:
            from polymarket._internal.actions.orders.market_data import MarketInfo, PlatformFeeInfo
            cache = self.client._ctx.order_metadata
            info = MarketInfo(fee_info=PlatformFeeInfo(rate=D(str(listing.fee_rate)), exponent=D(str(listing.fee_exponent))),
                              neg_risk=bool(listing.neg_risk), tick_size=D(str(listing.tick)),
                              token_ids=frozenset({listing.up, listing.down}))
            for asset in (listing.up, listing.down):
                cache._conditions.set(asset, listing.condition_id)
            cache._markets.set(listing.condition_id, info)
        except Exception as error:
            LOG.debug("prime %s: %s", getattr(listing, "slug", "?"), error)

    async def place(self, specs: list[OrderSpec], on_signed: OnSigned | None = None) -> list[Placed]:
        """Sign every order, hand the hashes to `on_signed` (the caller writes them down: if that raises, nothing is
        sent), then POST them: one POST of the account at a time, up to 15 orders, other windows' orders with them."""
        from polymarket import PolymarketError, UserInputError
        out: dict[str, Placed] = {}
        signed: list[tuple[OrderSpec, Any, str]] = []
        epoch = self._epoch
        for spec in specs:
            try:
                order = await self.client.create_limit_order(asset_id=spec.asset, price=str(spec.price), size=str(spec.size),
                                                             side="BUY", post_only=True, expiration=int(spec.expiration))
            except UserInputError as error:  # off the tick grid, under the size, an expiration too near: this order cannot be
                out[spec.ref] = Placed(spec.ref, "rejected", code="invalid", message=str(error))
                continue
            except PolymarketError as error:  # the market's metadata could not be read: nothing sent, placed again later
                out[spec.ref] = Placed(spec.ref, "not_sent", code="sign_failed", message=str(error) or type(error).__name__)
                continue
            signed.append((spec, order, order_hash(order, neg_risk=spec.neg_risk)))
        lone = {s.ref.rpartition("/")[0] for s in specs if s.ref in out}   # a record with a side not signed: its other
        if lone:                                                             # side is not sent alone (audit 96203d7)
            for spec, _, _ in [item for item in signed if item[0].ref.rpartition("/")[0] in lone]:
                out[spec.ref] = Placed(spec.ref, "not_sent", code="pair_unsigned", message="同一档的另一边没签上名，这一边也不发",
                                       sent=False)
            signed = [item for item in signed if item[0].ref.rpartition("/")[0] not in lone]
        if signed and (self._stopped or epoch != self._epoch):   # a pause, a stop or a switch while signing: not sent
            for spec, _, _ in signed:
                out[spec.ref] = Placed(spec.ref, "not_sent", code="stopped", message="签名时已暂停或停止，没发", sent=False)
            return [out[s.ref] for s in specs]
        if signed and on_signed is not None:
            on_signed([(spec.ref, h, int(o.salt)) for spec, o, h in signed])  # durable before the first byte is sent
        if signed:
            out.update(await self._submit(signed))
        return [out[s.ref] for s in specs]

    async def _submit(self, signed: list[tuple[OrderSpec, Any, str]]) -> dict[str, Placed]:
        """Hand signed orders to the sender and wait for their answers. One POST of the account is in flight at a time;
        orders signed meanwhile by the other workers wait and go together, up to 15 to a POST. A window's orders wait as
        requests of their own (batches: a level's two orders always in one), in the line lane() gives: a market's first
        level in its opening's race first, then other first levels, then deeper levels (12-08: a window's deeper levels,
        up to 38 orders, held another market's opening back; 12-17: so did the requests of a window already being sent,
        and the first levels of a settings change's re-placing, a whole day's windows of them)."""
        loop = asyncio.get_running_loop()
        waiting: list[tuple[list[tuple[OrderSpec, Any, str]], asyncio.Future]] = []
        for part in batches(signed):
            future: asyncio.Future = loop.create_future()
            at = lane(part)
            index = next((i for i, (group, _) in enumerate(self._outbox) if lane(group) > at), len(self._outbox))
            self._outbox.insert(index, (part, future))
            waiting.append((part, future))
        if self._wake is None:
            self._wake = asyncio.Event()
        self._senders = [t for t in self._senders if not t.done()]
        while len(self._senders) < POSTS_IN_FLIGHT:
            self._senders.append(loop.create_task(self._sender(), name="order-sender"))
        self._wake.set()
        out: dict[str, Placed] = {}
        errors: list[tuple[list[tuple[OrderSpec, Any, str]], Exception]] = []
        for part, future in waiting:
            try:
                out.update(await future)
            except asyncio.CancelledError:   # the caller gave up (the exit): its requests not sent yet are not sent
                for _, f in waiting:
                    f.cancel()
                raise
            except Exception as error:   # that request blew up: sent or not, unknown; the window's others answered
                errors.append((part, error))
        if errors:
            if len(errors) == len(waiting):
                raise errors[0][1]
            for part, error in errors:
                LOG.error("下单请求异常（%d 张单，按哈希核对）：%s", len(part), error, exc_info=error)
                for spec, o, h in part:
                    out[spec.ref] = Placed(spec.ref, "unknown", code="exception", message=str(error), hash=h, salt=int(o.salt))
        return out

    def drop_unsent(self, reason: str) -> int:
        """Orders signed and waiting for the sender (not one byte of them sent): answered not sent at once, so a pause,
        an emergency stop or a switch to paper trading is not followed by new orders reaching the book. Returns how
        many orders. A request already in flight is left to finish: its answer says what rests. Orders being signed,
        and those the sender took and waits to send (the bucket), are not sent either (the epoch; audit 12-07: only the
        queue was emptied)."""
        self._epoch += 1
        waiting, self._outbox = self._outbox, []
        n = 0
        for signed, future in waiting:
            if not future.done():
                future.set_result({spec.ref: Placed(spec.ref, "not_sent", code="stopped", message=reason, hash=h, salt=int(o.salt),
                                                    sent=False)
                                   for spec, o, h in signed})
                n += len(signed)
        return n

    def stop_sending(self) -> None:
        """The exit: nothing more is sent, whatever was signed (a request in flight finishes)."""
        self._stopped = True
        self.drop_unsent("程序退出")

    async def _sender(self) -> None:
        while True:
            if not self._outbox:
                self._wake.clear()
                await self._wake.wait()
                continue
            epoch = self._epoch   # a drop_unsent after this: what was taken is not sent
            groups = [self._outbox.pop(0)]
            size, alone = len(groups[0][0]), unsure(groups[0][0])
            while self._outbox and size + len(self._outbox[0][0]) <= BATCH and unsure(self._outbox[0][0]) == alone:
                group = self._outbox.pop(0)
                groups.append(group)
                size += len(group[0])
            groups = [g for g in groups if not g[1].done()]  # a caller that gave up (the exit stopped it) is not sent for:
            if not groups:                                    # no one would read the answer, nor know what rests
                continue
            items = [item for signed, _ in groups for item in signed]
            try:
                results = await self._post(items, epoch)
                if len(groups) > 1 and any(r.whole and r.status == "rejected" and r.code not in NO_SPLIT for r in results.values()):
                    # the whole request refused, perhaps for one window's order alone (a token the matching engine
                    # does not know yet, one market's balance): each window goes again on its own, so that the others
                    # are not held back by it. A request refused as a whole was not processed: sending again is safe.
                    results = await self._post_apart([signed for signed, _ in groups], epoch)
            except asyncio.CancelledError:
                for _, future in groups:
                    future.cancel()
                raise
            except BaseException as error:  # the request itself blew up: every caller of the batch sees it
                for _, future in groups:
                    if not future.done():
                        future.set_exception(error)
                continue
            for signed, future in groups:
                if not future.done():
                    future.set_result({spec.ref: results[spec.ref] for spec, _, _ in signed})
            stopped = held(results.values())
            if stopped is not None:  # refused before processing (429, a restart, timed out): what waits is not sent
                waiting, self._outbox = self._outbox, []
                for signed, future in waiting:
                    if not future.done():
                        future.set_result({spec.ref: not_sent_after(stopped, spec, o, h) for spec, o, h in signed})

    def pause_wait(self, code: str, retry_after: Any) -> float:
        """How long new orders wait after a request refused before processing (`code`: refused_before_processing): what
        the exchange said (Retry-After) when it did; a minute for the key or the region refused; and for the exchange's
        own pause (PAUSE_CODES) 2 s, then twice that at each refusal in a row, to 30 s (PAUSE_WAITS)."""
        if code in PAUSE_CODES:
            now = time.monotonic()
            self._pauses = self._pauses + 1 if now - self._paused_at <= PAUSE_FORGOTTEN_S else 1
            self._paused_at = now
        if retry_after:
            return float(retry_after)
        if code == "auth":
            return 60.0
        return PAUSE_WAITS[min(self._pauses, len(PAUSE_WAITS)) - 1] if code in PAUSE_CODES else 30.0

    async def _post_apart(self, groups: list[list[tuple[OrderSpec, Any, str]]], epoch: int | None = None) -> dict[str, Placed]:
        """Each group (a window's orders) in a request of its own; after a refusal before processing (429, a restart)
        the rest is not sent."""
        out: dict[str, Placed] = {}
        stopped: Placed | None = None
        for signed in sorted(groups, key=lambda g: (unsure(g), lane(g))):   # the markets known to the engine first
            if stopped is not None:
                out.update({spec.ref: not_sent_after(stopped, spec, o, h) for spec, o, h in signed})
                continue
            got = await self._post(signed, epoch)
            out.update(got)
            stopped = held(got.values())
        return out

    async def _post(self, signed: list[tuple[OrderSpec, Any, str]], epoch: int | None = None) -> dict[str, Placed]:
        """POST signed orders in batches of 15 and read each answer. A level's two orders (up, down: one record) never
        go in different requests, one sent and one refused (audit 12-07). Nothing is sent after a drop_unsent since
        `epoch`, nor once sending stopped."""
        from polymarket import PolymarketError, RateLimitError, RequestRejectedError
        out: dict[str, Placed] = {}
        stopped: Placed | None = None
        stamps: list[tuple[list[tuple[OrderSpec, Any, str]], float, float]] = []   # each request: sent, answered
        for batch in batches(signed):
            if stopped is not None:  # an earlier batch was refused before processing: the rest is not sent
                for spec, o, h in batch:
                    out[spec.ref] = not_sent_after(stopped, spec, o, h)
                continue
            self.recover()
            await self.orders.take(len(batch))
            if self._stopped or (epoch is not None and epoch != self._epoch):   # paused or stopped while it waited
                stopped = Placed("", "not_sent", code="stopped", message="等发的时候已暂停或停止，没发")
                for spec, o, h in batch:
                    out[spec.ref] = Placed(spec.ref, "not_sent", code="stopped", message=stopped.message, hash=h, salt=int(o.salt),
                                           sent=False)
                continue
            # a record withdrawn while its orders waited is not sent for (audit 96203d7: they reached the book at the
            # old price, past the risk limits or the cancel time, and rested until the next cancel pass). A record's two
            # sides are never in different requests (batches): they are kept back together
            kept: dict[str, bool] = {}   # asked once a record: its two sides go, or stay, together (its cancel time
            for spec, _, _ in batch:      # could come between the two questions)
                record = spec.ref.rpartition("/")[0]
                if record not in kept:
                    kept[record] = self.wanted is None or self.wanted(spec.ref)
            withdrawn = [(spec, o, h) for spec, o, h in batch if not kept[spec.ref.rpartition("/")[0]]]
            if withdrawn:
                for spec, o, h in withdrawn:
                    out[spec.ref] = Placed(spec.ref, "not_sent", code="withdrawn", message="等发的时候这一档已撤回，没发",
                                           hash=h, salt=int(o.salt), sent=False)
                batch = [item for item in batch if item not in withdrawn]
                if not batch:
                    continue
            # an order whose expiry came too near while it waited (a long queue, a slow bucket) is not sent: the CLOB
            # would refuse it (invalid expiration), a refusal of the whole account's (audit 96203d7)
            now = self.now() if self.now is not None else None
            late = [(spec, o, h) for spec, o, h in batch
                    if now is not None and int(spec.expiration) - now < GTD_MIN_AHEAD_S + LATE_MARGIN_S]
            if late:
                for spec, o, h in late:
                    out[spec.ref] = Placed(spec.ref, "not_sent", code="too_late", message="等发的时候离订单到期太近，没发",
                                           hash=h, salt=int(o.salt), sent=False)
                batch = [item for item in batch if item not in late]
                if not batch:
                    continue
            self.sent.append([time.monotonic(), len(batch), True])
            began = time.monotonic()
            try:
                responses = await self.client.post_orders([o for _, o, _ in batch])
            except RateLimitError as error:  # refused at the gate: nothing processed
                self.note_limited(error, len(batch))
                stopped = Placed("", "not_sent", code="rate_limited", message=f"下单被限流（429）：{error}",
                                 wait=float(error.retry_after or 10.0))
                for spec, o, h in batch:
                    out[spec.ref] = Placed(spec.ref, "not_sent", code=stopped.code, message=stopped.message, hash=h,
                                           salt=int(o.salt), wait=stopped.wait)
                continue
            except RequestRejectedError as error:
                code = refused_before_processing(error)
                if code:
                    wait = self.pause_wait(code, error.retry_after)
                    again = f"，连续第 {self._pauses} 次" if code in PAUSE_CODES and self._pauses > 1 else ""
                    stopped = Placed("", "not_sent", code=code, message=f"下单被拒（{error.status} {code}{again}）：{error}", wait=wait)
                    for spec, o, h in batch:
                        out[spec.ref] = Placed(spec.ref, "not_sent", code=code, message=stopped.message, hash=h,
                                               salt=int(o.salt), wait=wait, whole=True, batch=len(batch), http=error.status)
                    continue
                code = refusal_code(str(error), f"http_{error.status}")
                if code == "timed_out":  # 500 "order timed out": rejected before reaching the book, safe to send again
                    self._timeouts += 1
                    wait = min(TIMED_OUT_MAX_S, TIMED_OUT_WAIT_S * 2 ** min(self._timeouts - 1, 8))
                    stopped = Placed("", "not_sent", code=code, message=f"下单超时被拒（{error.status}，连续第 {self._timeouts} 次）：{error}",
                                     wait=wait)
                    for spec, o, h in batch:
                        out[spec.ref] = Placed(spec.ref, "not_sent", code=code, message=stopped.message, hash=h,
                                               salt=int(o.salt), wait=stopped.wait)
                    continue
                # a 4xx is the request refused as it stood (nothing rests), "Duplicated" aside (the very order is on the
                # book already) and NEX's "could not process order" (its state unknown); a 5xx without those words, a 408
                # or a 409 may come after processing: unknown, looked for by the hash
                refused = 400 <= error.status < 500 and error.status not in (408, 409) and code not in MAYBE_PLACED
                for spec, o, h in batch:
                    out[spec.ref] = Placed(spec.ref, "rejected" if refused else "unknown", code=code,
                                           message=str(error), hash=h, salt=int(o.salt), wait=TRANSIENT_WAIT.get(code, 0.0),
                                           whole=True, batch=len(batch), http=error.status)
                continue
            except PolymarketError as error:  # a transport failure or a malformed answer: sent or not, unknown
                status = "not_sent" if _cause_not_sent(error) else "unknown"
                for spec, o, h in batch:
                    out[spec.ref] = Placed(spec.ref, status, code="transport", message=str(error) or type(error).__name__,
                                           hash=h, salt=int(o.salt))
                continue
            except Exception as error:  # not the SDK's own (a bug, an answer it did not wrap): sent or not, unknown, this
                # request's orders alone. Raised, it reached every caller of the sender's batch, and the orders kept back
                # above (withdrawn, too late: not a byte sent) were looked for as sent (12-17 audit 8d4d4fb)
                LOG.error("下单请求异常（%d 张单，按哈希核对）：%s", len(batch), error, exc_info=error)
                for spec, o, h in batch:
                    out[spec.ref] = Placed(spec.ref, "unknown", code="exception", message=str(error) or type(error).__name__,
                                           hash=h, salt=int(o.salt))
                continue
            finally:
                stamps.append((batch, began, time.monotonic()))
            if len(responses) != len(batch):
                for spec, o, h in batch:
                    out[spec.ref] = Placed(spec.ref, "unknown", code="malformed", message=f"{len(responses)} 个应答对 {len(batch)} 张单",
                                           hash=h, salt=int(o.salt))
                continue
            timed_out = []
            for (spec, o, h), r in zip(batch, responses):
                if getattr(r, "ok", False):
                    self._pauses = 0   # the exchange takes orders: its next pause is waited out from the shortest wait
                    # filled at placement (a post-only order is not; said for completeness): what it took, never more than
                    # its size (audit 11-28: should the amount ever come in other units, the snapshots read the true one)
                    # nor less than nothing (12-17 audit 8d4d4fb: a negative one was kept as the order's fill)
                    took = D(str(getattr(r, "taking_amount", 0) or 0)) if str(r.status or "").lower() == "matched" else D(0)
                    out[spec.ref] = Placed(spec.ref, "open", order_id=str(r.order_id), hash=h, salt=int(o.salt),
                                           matched=took if took.is_finite() and 0 <= took <= D(str(spec.size)) else D(0))
                else:
                    message = str(getattr(r, "message", ""))
                    code = str(getattr(r, "code", "unknown"))
                    if code in ("unknown", "not_enough_balance"):  # words the SDK does not map: the documented ones are.
                        # The SDK's not_enough_balance is any "not enough balance / allowance", the allowance's own
                        # words among them (polymarket-client 0.18.0, _infer_error_code): told apart by the words. Audit
                        # f5e3843: an allowance refused per order in a 200 (NEX answers POST /orders so) was taken for the
                        # balance: every market held a minute at a time, said as the balance, the allowances never read
                        # afresh; a V2 one held the old markets too
                        code = refusal_code(message, code)
                    if code == "timed_out":  # "order timed out" for this order alone: off the book, its window sent
                        # again after the backoff (audit 12-07: a refusal sent again at once, the backoff reset by the
                        # 200 it came in). Its window's alone: the request was processed, the other orders in it and
                        # the other windows waiting go on (audit 12-08: every window waiting was answered not sent and
                        # the whole account held)
                        out[spec.ref] = Placed(spec.ref, "not_sent", code=code, message=message, hash=h, salt=int(o.salt),
                                               batch=len(batch), alone=True)
                        timed_out.append(out[spec.ref])
                        continue
                    out[spec.ref] = Placed(spec.ref, "unknown" if code in MAYBE_PLACED else "rejected", code=code,
                                           message=message, hash=h, salt=int(o.salt), wait=TRANSIENT_WAIT.get(code, 0.0),
                                           batch=len(batch))
            if timed_out:
                self._timeouts += 1
                wait = min(TIMED_OUT_MAX_S, TIMED_OUT_WAIT_S * 2 ** min(self._timeouts - 1, 8))
                for r in timed_out:
                    r.wait = wait
                    r.message = f"下单超时被拒（连续第 {self._timeouts} 次）：{r.message}"
            else:
                self._timeouts = 0
        for batch, began, ended in stamps:
            for spec, _, _ in batch:
                if spec.ref in out:
                    out[spec.ref].sent_at, out[spec.ref].answered_at = began, ended
        return out

    async def cancel(self, ids: list[str]) -> Cancelled:
        """Cancel by id in chunks the local bucket admits whole. A refusal before processing (429, a restart) ends the
        call with what earlier chunks did kept and `throttle` set; the ids not answered are in neither list."""
        from polymarket import RateLimitError, RequestRejectedError
        result = Cancelled()
        size = max(1, min(CANCEL_CHUNK, self.cancels.burst))
        for i in range(0, len(ids), size):
            chunk = ids[i:i + size]
            await self.cancels.take(len(chunk))
            try:
                r = await self.client.cancel_orders(order_ids=chunk)
            except RateLimitError as error:
                result.throttle = ("撤单被限流（429）", float(error.retry_after or 5.0))
                result.unanswered.update(ids[i:])
                return result
            except RequestRejectedError as error:
                if error.restriction == "restarting" or error.status in (425, 503):
                    result.throttle = (f"撤单被拒（{error.status}）：{error}", float(error.retry_after or 2.0))
                    result.unanswered.update(ids[i:])
                    return result
                if not result.canceled and not result.not_canceled:
                    raise
                result.unanswered.update(ids[i:])  # the rest is retried by the caller
                result.error = str(error) or type(error).__name__
                LOG.warning("撤单：后面 %d 张没收到答复（%s），稍后重撤", len(ids) - i, result.error)
                return result
            except Exception as error:
                if not result.canceled and not result.not_canceled:
                    raise
                result.unanswered.update(ids[i:])
                result.error = str(error) or type(error).__name__
                LOG.warning("撤单：后面 %d 张没收到答复（%s），稍后重撤", len(ids) - i, result.error)
                return result
            result.canceled.update(str(x) for x in r.canceled)
            result.not_canceled.update({str(k): str(v) for k, v in r.not_canceled.items()})
        return result

    async def cancel_market(self, condition_id: str) -> Cancelled:
        from polymarket import RateLimitError
        await self.cancels.take(1)
        try:
            r = await self.client.cancel_market_orders(market=condition_id)
        except RateLimitError as error:
            raise Throttled("撤单被限流（429）", error.retry_after or 5.0) from error
        return Cancelled(set(str(x) for x in r.canceled), {str(k): str(v) for k, v in r.not_canceled.items()})

    async def cancel_all(self) -> Cancelled:
        """Every open order of this API key (the emergency stop; a switch away from live trading)."""
        from polymarket import RateLimitError
        await self.cancels.take(1)
        try:
            r = await self.client.cancel_all()
        except RateLimitError as error:
            raise Throttled("撤单被限流（429）", error.retry_after or 5.0) from error
        return Cancelled(set(str(x) for x in r.canceled), {str(k): str(v) for k, v in r.not_canceled.items()})

    async def open_orders(self) -> list[Row]:
        """The open orders. On a Deposit Wallet the wallet-wide list (every signer's: the website's too), so the
        budget sees all the pUSD resting buys hold; elsewhere, or if that list fails, this key's own orders."""
        if self.wallet_type == "DEPOSIT_WALLET" and time.monotonic() >= self.wallet_list_off_until:
            try:
                rows = [_row(o) async for o in self.client.list_wallet_open_orders().iter_items()]
                return rows
            except Exception as error:
                self.wallet_list_off_until = time.monotonic() + 600
                LOG.warning("钱包级挂单列表读不到（%s），十分钟内改读本凭证的挂单", error)
        rows = []
        async for page in self.client.list_open_orders():
            rows.extend(_row(o) for o in page.items)
        return rows

    async def order(self, order_id: str) -> Row | None:
        """One order by id, open or not; None when the CLOB has no order with that id (a 404, an empty answer, a 400 in
        words that say so). Any other 400 is no answer and raises (audit 12-07: a 400 for anything at all was read as
        no such order, and a send judged refused was dropped unconfirmed)."""
        from polymarket import RequestRejectedError, UnexpectedResponseError
        try:
            return _row(await self.client.get_order(order_id=order_id))
        except RequestRejectedError as error:
            if error.status == 404 or (error.status == 400 and any(w in str(error).lower() for w in NO_ORDER_WORDS)):
                return None
            raise
        except UnexpectedResponseError as error:
            if _no_such_order(error):
                return None
            raise

    async def fills(self, condition_id: str) -> dict[str, D]:
        """What each of this account's orders bought on a market, from its trade history (order id -> shares)."""
        return {oid: sum((shares for _, shares in log), D(0)) for oid, log in (await self.trade_log(condition_id)).items()}

    async def trade_log(self, condition_id: str) -> dict[str, list[tuple[float, D]]]:
        """Each fill of this account's orders on a market with the moment it matched (order id -> [(epoch s, shares)]):
        the bot's orders are post-only, so they are the maker orders of the trades. A trade without a time has 0."""
        out: dict[str, list[tuple[float, D]]] = {}
        failed: dict[str, D] = {}
        fills: list[list[Any]] = []                     # [order id, FAILED, matched at, shares], in the order listed
        index: dict[tuple[str, str], list[Any]] = {}    # (trade id, order id) -> its fill
        async for page in self.client.list_account_trades(market=condition_id):
            for t in page.items:
                tid = str(getattr(t, "id", "") or "")
                bad = str(getattr(t, "status", "")).upper() == "FAILED"   # not settled on chain: no shares came of it
                at = getattr(t, "matched_at", None)
                ts = at.timestamp() if hasattr(at, "timestamp") else 0.0
                for m in t.maker_orders or []:
                    oid, shares = str(m.order_id), D(str(m.matched_amount))
                    known = index.get((tid, oid)) if tid else None
                    if known is None:   # a fill is a trade and a maker order: on NEX one trade id is a settlement group,
                        # several makers' fills (docs: nex/trading-reference, "deduplicate by (trade_id, order_id)")
                        fill = [oid, bad, ts, shares]
                        fills.append(fill)
                        if tid:
                            index[(tid, oid)] = fill
                    elif known[1] and not bad:   # listed twice (pages that shifted while new trades came in): once. Seen
                        known[1:] = [False, ts, shares]   # FAILED and settled, settled: on NEX FAILED is not final
        for oid, bad, ts, shares in fills:
            if bad:   # kept apart: a fill counted from the order's own record is taken out at settlement
                failed[oid] = failed.get(oid, D(0)) + shares
            else:
                out.setdefault(oid, []).append((ts, shares))
        self.failed_seen[condition_id] = failed
        while len(self.failed_seen) > 200:
            self.failed_seen.pop(next(iter(self.failed_seen)))
        return out

    def failed_fills(self, condition_id: str) -> dict[str, D]:
        """The FAILED trades' shares by order id, as the last trade_log of this market saw them. A copy, the record left
        (12-17 audit 8d4d4fb: taken out, a settlement's read emptied it for the engine's trades_of of the same market,
        whose failed_of could follow it; the record is bounded at 200 markets anyway)."""
        return dict(self.failed_seen.get(condition_id) or {})

    def failed_of(self, condition_id: str) -> dict[str, D]:
        """The same, left for the settlement (the engine's read of one order's trades: engine.trades_of)."""
        return dict(self.failed_seen.get(condition_id) or {})

    async def account_trades(self, after: float | None = None, before: float | None = None) -> list[dict]:
        """This account's trades as the exchange lists them, every status (MATCHED, MINED, CONFIRMED, RETRYING, FAILED),
        matched from `after` to `before` (epoch seconds; None: no bound), the oldest first, each a plain dict without the
        accounts' identifiers (owner: an API key's id; maker_address: a wallet — the other makers' too). For /export 成交:
        the exchange's side of an audit, to match against the ledger's records by order id."""
        kw = {k: str(int(v)) for k, v in (("after", after), ("before", before)) if v is not None and math.isfinite(v)}
        items: list[Any] = []
        from polymarket import RequestRejectedError
        try:
            async for page in self.client.list_account_trades(**kw):
                items.extend(page.items)
        except RequestRejectedError as error:
            if not kw or not 400 <= int(getattr(error, "status", 0) or 0) < 500 or getattr(error, "status", 0) == 429:
                raise   # a failure, not the bounds refused: said, not answered with the whole history (audit 96203d7)
            items = []   # the bounds refused: everything, bounded here
            async for page in self.client.list_account_trades():
                items.extend(page.items)

        def plain() -> list[dict]:   # in a thread (audit f5e3843: 100 000 trades took 2.4 s of the event loop)
            rows = []
            for t in items:
                at = getattr(t, "matched_at", None)
                ts = at.timestamp() if hasattr(at, "timestamp") else None
                if ts is not None and ((after is not None and ts < after) or (before is not None and ts >= before)):
                    continue
                rows.append((ts or 0.0, _plain(t)))
            return [r for _, r in sorted(rows, key=lambda r: r[0])]
        return await asyncio.to_thread(plain)

    async def account_transfers(self, after: float | None = None, before: float | None = None) -> list[dict]:
        """The account's deposits and withdrawals as Polymarket's activity lists them (the data API's DEPOSIT and
        WITHDRAWAL rows of the wallet: pUSD credited to it, or sent out), from `after` to `before` (epoch seconds; None:
        no bound, the whole history), the oldest first, each {"type", "at", "amount", "tx"}: without the profile fields
        the rows carry (name, pseudonym, bio, picture). For /deposits. A claim of winnings is no deposit (REDEEM)."""
        lo = int(after) if after is not None and math.isfinite(after) else None
        hi = math.ceil(before) if before is not None and math.isfinite(before) else None
        bounds: dict[str, Any] = {"start": max(lo or 1, 1), "end": hi} if lo is not None or hi is not None else {"full_history": True}
        rows: list[dict] = []
        async for page in self.client.list_activity(user=self.wallet, activity_types=["DEPOSIT", "WITHDRAWAL"],
                                                    page_size=500, **bounds):
            for a in page.items:
                kind = str(getattr(getattr(a, "type", None), "value", getattr(a, "type", "")) or "")
                at = getattr(a, "timestamp", None)
                ts = at.timestamp() if hasattr(at, "timestamp") else None
                if kind not in ("DEPOSIT", "WITHDRAWAL") or ts is None:
                    continue
                if (after is not None and ts < after) or (before is not None and ts >= before):
                    continue
                rows.append({"type": kind, "at": ts, "amount": str(getattr(a, "amount", None) or 0),
                             "tx": str(getattr(a, "transaction_hash", None) or "")})
            if len(rows) >= TRANSFERS_MAX:
                break
        return sorted(rows, key=lambda r: r["at"])

    def identity(self) -> str:
        """The account the orders and records belong to: the wallet (the funds) and the signer (the API key's owner,
        which alone can cancel them)."""
        signer = str(getattr(self.client, "signer", "") or "")
        return f"{self.wallet.lower()}|{signer.lower()}"

    async def balance(self) -> D:
        """The pUSD balance; the exchanges' allowances read with it (v2_allowance, allowances)."""
        b = await self.client.get_balance_allowance(asset_type="COLLATERAL")
        self.v2_allowance = v2_allowance_of(getattr(b, "allowances", None))
        self.allowances = raw_allowances(getattr(b, "allowances", None))
        return D(int(b.balance)) / D(1_000_000)

    async def refresh_allowance(self) -> None:
        """Have the CLOB read the account's pUSD allowances afresh (an approval made on the website shows then). The
        SDK's own refresh after an approval, through its internals: on any mismatch nothing is refreshed."""
        try:
            from polymarket._internal.actions import account as account_actions
            from polymarket._internal.wallet import signature_type_for
            ctx = self.client._ctx
            path, params = account_actions.build_update_balance_allowance_request(
                asset_type="COLLATERAL", signature_type=signature_type_for(ctx.wallet_type))
            await ctx.secure_clob.get_bytes(path, params=params)
        except Exception as error:
            LOG.debug("refresh allowance: %s", error)

    def redeem_problem(self) -> str:
        """Why winnings cannot be claimed from here ("" when they can): a smart wallet (the website's) claims through
        the Relayer, which takes a Relayer API key; an EOA sends its own transaction."""
        if self.wallet_type != "EOA" and not self.settings.relayer_key:
            return ("没配 Relayer Key，领取不了：网页钱包（智能钱包）领取要走 Relayer。到 polymarket.com → Settings → API Keys → Relayer API Keys 创建一个，把 API Key 和 Signer Address 填到 Railway 的 POLY_RELAYER_API_KEY 和 POLY_RELAYER_API_KEY_ADDRESS（重启后自动补领）；或者先到网页上手动领取")
        return ""

    async def claimable(self) -> dict[str, D]:
        """What the account can claim now, market by market: its resolved positions still held that pay something
        (the data API's REDEEMABLE positions worth more than nothing; a lost one stays held at nothing for ever and is
        left out by the value floor), condition id -> USDC. Polymarket claims the winnings of most wallets by itself
        about half a minute after a window ends (12-05, public wallets): a win claimed so, or on the website, is no
        longer here. Read whole, every page, or it raises: a part read is no answer. Archived positions too: the data
        API leaves them out unless asked (include_archived), and a win still unclaimed went missing (audit 12-07)."""
        out: dict[str, D] = {}
        async for page in self.client.list_positions(user=self.wallet, status="REDEEMABLE", filter_type="CASH",
                                                     filter_amount=CLAIM_FLOOR, include_archived=True, page_size=500):
            for p in page.items:
                value = D(str(getattr(p, "current_value", None) or 0))
                cond = str(getattr(p, "condition_id", "") or "").lower()
                if value > 0 and cond:
                    out[cond] = out.get(cond, D(0)) + value
        return out

    async def redeem(self, condition_id: str, positions: list[str] | None = None) -> str:
        """A resolved market's winnings claimed. A Polymarket Protocol V2 market by its positions (its outcome ids), one
        claim each held: by its condition the SDK looks the market up among the CTF (v1) markets only, finds none, and
        every V2 claim failed (audit 96203d7, polymarket-client 0.18.0)."""
        if why := self.redeem_problem():
            raise RuntimeError(why)
        from polymarket import UserInputError
        done: list[str] = []
        for kw in ([{"position_id": p} for p in positions] if positions else [{"condition_id": condition_id}]):
            try:
                handle = await self.client.redeem_positions(**kw)
            except UserInputError as error:  # nothing held there: claimed already (the auto-redeem), or the losing side
                if "no balance to redeem" in str(error):
                    continue
                raise
            result = await asyncio.wait_for(handle.wait(), timeout=180)
            done.append(str(getattr(result, "transaction_hash", "") or getattr(result, "state", "") or "ok"))
        return "；".join(done) or "已领取（账户里这一场已经没有持仓）"


class PaperExchange:
    """LIVE=off: orders are kept in memory and never fill; the discovery, the timing and the bookkeeping run as live.
    The balance rule is Polymarket's, market by market: a market's open BUYs, a new one included, add up to at most the
    balance, and other markets' orders do not count (funds are not shared); an order over it is refused with "not
    enough balance / allowance". When the balance falls under a market's open BUYs (fills elsewhere spent it), that
    market's orders are cancelled (CANCELED_NOT_ENOUGH_BALANCE)."""
    live = False

    def __init__(self, balance: D = D("1000"), clock=time.time):
        self.wallet = "paper"
        self.clock = clock
        self.cash = balance
        self.book: dict[str, Row] = {}
        self.gone: dict[str, Row] = {}
        self.seq = 0
        self.placed: list[OrderSpec] = []      # every order ever placed (the tests read it)
        self.cancel_calls: list[list[str]] = []
        self.market_cancels: list[str] = []
        self.reject: dict[str, tuple[str, str]] = {}   # ref -> (status, code) the next placement of that ref answers (tests)
        self.refuse_market: dict[str, tuple[str, str]] = {}  # condition id -> (status, code) every order there answers (tests)
        self.fail_place: Exception | None = None
        self.fail_cancel: Exception | None = None
        self.fail_read: Exception | None = None      # set: every order() and fills() raises it (tests)
        self.fail_balance: Exception | None = None   # set: every balance() raises it (tests)
        self.markets: dict[str, str] = {}      # asset -> condition id (rows of the paper book carry it)
        self.fill_log: dict[str, list[tuple[float, D]]] = {}   # order id -> [(when, shares)] of fill() (tests)
        self.failed_log: dict[str, D] = {}   # order id -> shares of trades the chain failed (tests: fill(), then this)
        self.left: dict[str, D] = {}           # order id -> what is left of it as the CLOB counts (after its first fill)
        self.v2_allowance: D | None = None   # V2 approvals do not exist on paper; a test sets D(0) to play them missing
        self.allowances: dict[str, int] = {}  # none on paper; a test sets one below MAX_ALLOWANCE to play a partial one

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def prime(self, listing: Any) -> None:
        return None

    def identity(self) -> str:
        return "paper"

    def redeem_problem(self) -> str:
        return ""

    async def claimable(self) -> dict[str, D] | None:
        return None   # nothing is held on paper: the records' own count stands

    async def place(self, specs: list[OrderSpec], on_signed: OnSigned | None = None) -> list[Placed]:
        """As live: every order "signed" (its id, which is its hash, drawn) and handed to `on_signed` before any rests."""
        if self.fail_place is not None:
            error, self.fail_place = self.fail_place, None
            raise error
        ids = []
        for _ in specs:
            self.seq += 1
            ids.append(("0x" + format(self.seq, "064x"), self.seq))
        if on_signed is not None:
            on_signed([(spec.ref, oid, salt) for spec, (oid, salt) in zip(specs, ids)])
        out = []
        for spec, (oid, salt) in zip(specs, ids):
            if spec.ref in self.reject or (spec.market and spec.market in self.refuse_market):
                status, code = self.reject.pop(spec.ref) if spec.ref in self.reject else self.refuse_market[spec.market]
                out.append(Placed(spec.ref, status, code=code, message=code, hash=oid, salt=salt))
                continue
            market = spec.market or self.markets.get(spec.asset, "")
            if self.market_open(market) + spec.price * spec.size > self.cash:  # this market's BUYs against the balance
                out.append(Placed(spec.ref, "rejected", code="not_enough_balance", message="not enough balance / allowance",
                                  hash=oid, salt=salt))
                continue
            self.placed.append(spec)
            self.book[oid] = Row(id=oid, asset=spec.asset, market=market, side="BUY", price=spec.price,
                                 size=spec.size, matched=D(0), status="LIVE", created=self.clock())
            out.append(Placed(spec.ref, "open", order_id=oid, hash=oid, salt=salt))
        return out

    async def cancel(self, ids: list[str]) -> Cancelled:
        if self.fail_cancel is not None:
            error, self.fail_cancel = self.fail_cancel, None
            raise error
        self.cancel_calls.append(list(ids))
        result = Cancelled()
        for oid in ids:
            row = self.book.pop(oid, None)
            if row is None:
                result.not_canceled[oid] = "order not found"
                continue
            row.status = "CANCELED" if row.matched < row.size else "MATCHED"
            self.gone[oid] = row
            result.canceled.add(oid)
        return result

    async def refresh_allowance(self) -> None:
        return None

    async def cancel_market(self, condition_id: str) -> Cancelled:
        self.market_cancels.append(condition_id)
        ids = [oid for oid, row in self.book.items() if row.market == condition_id]
        return await self.cancel(ids) if ids else Cancelled()

    async def cancel_all(self) -> Cancelled:
        return await self.cancel(list(self.book)) if self.book else Cancelled()

    async def open_orders(self) -> list[Row]:
        return [Row(**vars(r)) for r in self.book.values()]

    async def order(self, order_id: str) -> Row | None:
        if self.fail_read is not None:
            raise self.fail_read
        row = self.book.get(order_id) or self.gone.get(order_id)
        return Row(**vars(row)) if row else None

    async def fills(self, condition_id: str) -> dict[str, D]:
        if self.fail_read is not None:
            raise self.fail_read
        return {oid: row.matched for oid, row in {**self.gone, **self.book}.items()
                if row.market == condition_id and row.matched > 0}

    async def trade_log(self, condition_id: str) -> dict[str, list[tuple[float, D]]]:
        if self.fail_read is not None:
            raise self.fail_read
        rows = {**self.gone, **self.book}
        return {oid: list(log) for oid, log in self.fill_log.items() if oid in rows and rows[oid].market == condition_id}

    def failed_fills(self, condition_id: str) -> dict[str, D]:
        rows = {**self.gone, **self.book}
        return {oid: sh for oid, sh in self.failed_log.items() if oid in rows and rows[oid].market == condition_id}

    def failed_of(self, condition_id: str) -> dict[str, D]:
        return self.failed_fills(condition_id)

    async def balance(self) -> D:
        if self.fail_balance is not None:
            raise self.fail_balance
        return self.cash

    async def redeem(self, condition_id: str, positions: list[str] | None = None) -> str:
        return "paper"

    def market_open(self, market: str) -> D:
        return sum((r.price * (r.size - r.matched) for r in self.book.values() if r.market == market and r.side == "BUY"), D(0))

    def enforce(self) -> list[str]:
        """The CLOB keeps checking: a market whose open BUYs add up to more than the balance has them cancelled."""
        gone = []
        for market in {r.market for r in self.book.values()}:
            if self.market_open(market) > self.cash:
                for oid in [i for i, r in self.book.items() if r.market == market]:
                    row = self.book.pop(oid)
                    row.status = "CANCELED_NOT_ENOUGH_BALANCE"
                    self.gone[oid] = row
                    gone.append(oid)
        return gone

    def cancel_elsewhere(self, ids: list[str] | None = None) -> list[str]:
        """Test helper: orders cancelled from outside the bot (the website's 取消所有 when `ids` is None)."""
        gone = []
        for oid in list(self.book) if ids is None else ids:
            if oid in self.book:
                row = self.book.pop(oid)
                row.status = "CANCELED"
                self.gone[oid] = row
                gone.append(oid)
        return gone

    # --- test helpers ---
    def fill(self, order_id: str, shares: D) -> None:
        """A fill as the CLOB books it: what is left of the order goes down by the fill rounded up to 0.01 share, and
        at nothing left the order ends MATCHED, its size_matched the shares really bought (a hair under its size when
        the fills were odd amounts; measured 11-25 on seven orders of three markets)."""
        row = self.book[order_id]
        left = self.left.get(order_id, row.size - row.matched)
        took = min(shares, left)
        self.fill_log.setdefault(order_id, []).append((self.clock(), took))
        row.matched += took
        self.cash -= took * row.price
        self.left[order_id] = left - took.quantize(LOT, rounding=ROUND_UP)
        if self.left[order_id] <= 0:
            row.status = "MATCHED"
            self.gone[order_id] = self.book.pop(order_id)
        self.enforce()
