from __future__ import annotations

import asyncio
import base64
import json
from time import time
from typing import Any

import httpx
import pytest
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0, to_bytes_versioned
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction

from dexscreener_cli import sniper as sn
from dexscreener_cli.state import StateStore

MINT = "TokenA"
AMOUNT = 100_000_000


class FakeDex:
    def __init__(self) -> None:
        self.payments: list[tuple[float, float]] = [(30, 5)]  # (amount, seconds ago)
        self.price = 0.0001
        self.liquidity: float | None = 20_000.0
        self.age_hours: float | None = 1.0

    async def get_orders(self, _chain: str, _token: str) -> dict[str, Any]:
        return {"boosts": [{"amount": a, "paymentTimestamp": (time() - ago) * 1000} for a, ago in self.payments]}

    async def get_pairs_for_tokens(self, _chain: str, tokens: list[str]) -> list[dict[str, Any]]:
        return [
            {
                "baseToken": {"address": t, "symbol": "TST"},
                "quoteToken": {"address": sn.SOL},
                "priceNative": str(self.price),
                "liquidity": {"usd": self.liquidity},
                "pairCreatedAt": self.age_hours and (time() - self.age_hours * 3600) * 1000,
            }
            for t in tokens
        ]


class FakeChain:
    """Holds a wallet and a price; every token has 6 decimals and 0.1 SOL buys 1000 tokens."""

    def __init__(self) -> None:
        self.info: dict[str, Any] = {"decimals": 6}
        self.sell_value = 1.0  # what all 1000 tokens sell for, relative to the buy
        self.route = True
        self.wallet: dict[str, int] = {}
        self.executed: list[dict[str, Any]] = []
        self.execute_error: Exception | None = None
        self.lands: list[bool | None] = [True]
        self.rug: tuple[bool, float | None] = (False, 100.0)
        self.keypair: Keypair | None = None

    async def mint_info(self, _token: str) -> dict[str, Any]:
        return self.info

    async def order(self, sell: str, buy: str, amount: int, taker: str | None = None):
        if sell == sn.SOL:
            out = amount * 10
        else:
            if not self.route:
                raise sn.SnipeError("Jupiter: no route")
            out = int(amount / 10 * self.sell_value)
        tx = make_tx(self.keypair) if taker and self.keypair else None
        return {"inAmount": str(amount), "outAmount": str(out), "requestId": "r", "lastValidBlockHeight": "9",
                "transaction": tx, "sell": sell, "buy": buy}

    async def execute(self, _signed: str, order: dict[str, Any]) -> None:
        self.executed.append(order)
        if self.lands[0]:
            for mint, delta in ((order["sell"], -int(order["inAmount"])), (order["buy"], int(order["outAmount"]))):
                if mint != sn.SOL:
                    self.wallet[mint] = self.wallet.get(mint, 0) + delta
        if self.execute_error:
            raise self.execute_error

    async def landed(self, _signature: str, _last_valid: int) -> bool | None:
        return self.lands[0] if len(self.lands) == 1 else self.lands.pop(0)

    async def balances(self, _owner: str) -> dict[str, int]:
        return dict(self.wallet)

    async def rug_report(self, _token: str) -> tuple[bool, float | None]:
        return self.rug


def make_tx(payer: Keypair, extra_signer: Pubkey | None = None) -> str:
    instructions = [transfer(TransferParams(from_pubkey=payer.pubkey(), to_pubkey=Pubkey.new_unique(), lamports=1))]
    if extra_signer:
        instructions.append(transfer(TransferParams(from_pubkey=extra_signer, to_pubkey=payer.pubkey(), lamports=1)))
    message = MessageV0.try_compile(payer.pubkey(), instructions, [], Hash.default())
    unsigned = VersionedTransaction.populate(message, [Signature.default()] * message.header.num_required_signatures)
    return base64.b64encode(bytes(unsigned)).decode()


@pytest.fixture
def make(tmp_path, monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(sn.asyncio, "sleep", lambda _s: real_sleep(0))

    def build(*, live: bool = False, chain: FakeChain | None = None, cap: float = 1.5, key: Keypair | None = None):
        chain = chain or FakeChain()
        chain.keypair = (key or Keypair()) if live else None
        events: list[tuple[str, str]] = []
        bot = sn.Sniper(
            dex=FakeDex(), chain=chain, emit=lambda k, m: events.append((k, m)), amount_sol=0.1,  # type: ignore[arg-type]
            min_boost=30, daily_cap_sol=cap, keypair=chain.keypair, store=StateStore(tmp_path),
        )
        bot.events = events  # type: ignore[attr-defined]
        bot.started -= 86_400  # so the payments in these tests count as made while running
        return bot

    return build


async def settle(bot: sn.Sniper) -> None:
    while bot._tasks:
        await asyncio.gather(*bot._tasks)


async def tick(bot: sn.Sniper) -> None:
    await bot.check_prices()
    await settle(bot)


def kinds(bot: sn.Sniper) -> list[str]:
    return [k for k, _ in bot.events]  # type: ignore[attr-defined]


def row(amount: float, total: float, token: str = MINT, chain: str = "solana") -> dict[str, Any]:
    return {"chainId": chain, "tokenAddress": token, "amount": amount, "totalAmount": total}


# ── Finding boosts ──────────────────────────────────────────────────


def test_first_list_is_ignored_and_only_new_solana_rows_count(make) -> None:
    bot = make()
    assert bot.new_boosts("stream", [row(30, 30, "Old")]) == []
    rows = [row(30, 30, "Old"), row(30, 30, "New"), row(29, 29, "Small"), row(500, 500, "0xabc", "bsc")]
    assert bot.new_boosts("stream", rows) == ["New"]
    assert bot.new_boosts("stream", rows) == []


@pytest.mark.parametrize(
    ("payments", "buys"),
    [
        ([(30, 5)], True),
        ([(29, 5)], False),
        ([(10, 5), (10, 60), (10, 90)], False),  # adds up to 30, but no single payment does
        ([(10, 5), (30, 4000)], False),  # small new boost on top of an old big one
        ([(10, 5), (100, 20)], True),
        ([], False),
        ([(30, 590)], True),
        ([(30, 610)], False),
    ],
)
def test_needs_one_recent_payment_of_30(make, payments, buys) -> None:
    bot = make()
    bot.dex.payments = payments
    asyncio.run(bot.consider(MINT, time()))
    assert (MINT in bot.positions) is buys


def test_payment_that_shows_up_late_in_the_cached_list_is_still_found(make) -> None:
    bot = make()
    answers = [[(30, 9000)], [(30, 9000)], [(30, 9000), (50, 40)]]

    async def orders(_chain: str, _token: str) -> dict[str, Any]:
        bot.dex.payments = answers.pop(0)
        return await FakeDex.get_orders(bot.dex, _chain, _token)

    bot.dex.get_orders = orders
    assert time() - asyncio.run(bot.paid_at(MINT)) == pytest.approx(40, abs=2)


def test_boost_without_a_payment_record_is_reported(make) -> None:
    bot = make()
    bot.dex.payments = []
    assert asyncio.run(bot.paid_at(MINT)) is None
    assert "no single payment of 30+" in bot.events[-1][1]


def test_too_old_boost_is_reported_with_its_age(make) -> None:
    bot = make()
    bot.dex.payments = [(30, 1200)]
    assert asyncio.run(bot.paid_at(MINT)) is None
    assert "20 min ago" in bot.events[-1][1]


def test_stream_reconnects_and_finds_a_boost_the_open_connection_never_announced(make, monkeypatch) -> None:
    lists = [[row(30, 30, "Old")], [row(30, 30, "Old"), row(50, 50)]]
    found = asyncio.Event()

    class Stream:
        async def __aenter__(self):
            self.first = True
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        def __aiter__(self):
            return self

        async def __anext__(self) -> str:
            if not self.first:
                await asyncio.Event().wait()  # connection stays open but silent
            self.first = False
            return json.dumps({"data": lists[0] if len(lists) == 1 else lists.pop(0)})

    monkeypatch.setattr(sn.websockets, "connect", lambda *_a, **_k: Stream())
    monkeypatch.setattr(sn, "STREAM_REFRESH", 0.01)

    async def scenario() -> list[str]:
        bot = make()
        tokens: list[str] = []

        async def consider(token: str, _seen: float) -> None:
            tokens.append(token)
            found.set()

        bot.consider = consider
        task = asyncio.create_task(bot._watch_stream())
        await asyncio.wait_for(found.wait(), 2)
        task.cancel()
        return tokens

    assert asyncio.run(scenario()) == [MINT]


# ── Traps ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "info",
    [
        {"freezeAuthority": "X"},
        {"mintAuthority": "X"},
        {"extensions": [{"extension": "nonTransferable"}]},
        {"extensions": [{"extension": "permanentDelegate", "state": {"delegate": "X"}}]},
        {"extensions": [{"extension": "transferHook", "state": {"authority": None, "programId": "X"}}]},
        {"extensions": [{"extension": "pausableConfig", "state": {"authority": "X", "paused": False}}]},
        {"extensions": [{"extension": "defaultAccountState", "state": {"accountState": "frozen"}}]},
        {"extensions": [{"extension": "transferFeeConfig", "state": {"transferFeeConfigAuthority": "X"}}]},
        {"extensions": [{"extension": "transferFeeConfig", "state": {"newerTransferFee": {"transferFeeBasisPoints": 900}}}]},
    ],
)
def test_every_trap_type_is_skipped(make, info) -> None:
    bot = make()
    bot.chain.info = info | {"decimals": 6}
    asyncio.run(bot.consider(MINT, time()))
    assert bot.positions == {}
    assert kinds(bot) == ["boost", "skip"]


def test_normal_pump_fun_token_is_not_a_trap() -> None:
    extensions = [{"extension": "metadataPointer", "state": {"authority": None}}, {"extension": "tokenMetadata", "state": {}}]
    assert sn.mint_trap({"freezeAuthority": None, "mintAuthority": None, "extensions": extensions}) is None


@pytest.mark.parametrize("setup", [{"route": False}, {"sell_value": 0.4}])
def test_unsellable_token_is_skipped(make, setup) -> None:
    bot = make()
    vars(bot.chain).update(setup)
    asyncio.run(bot.consider(MINT, time()))
    assert bot.positions == {}


@pytest.mark.parametrize(("liquidity", "buys"), [(3999.0, False), (4000.0, True), (None, False)])
def test_minimum_liquidity(make, liquidity, buys) -> None:
    bot = make()
    bot.dex.liquidity = liquidity
    asyncio.run(bot.consider(MINT, time()))
    assert (MINT in bot.positions) is buys


@pytest.mark.parametrize(("hours", "buys"), [(23.9, True), (24.1, False), (None, False)])
def test_old_coins_are_skipped(make, hours, buys) -> None:
    bot = make()
    bot.dex.age_hours = hours
    asyncio.run(bot.consider(MINT, time()))
    assert (MINT in bot.positions) is buys


@pytest.mark.parametrize(("started_ago", "buys"), [(60, True), (30, False)])
def test_boost_paid_before_the_start_is_ignored(make, started_ago, buys) -> None:
    bot = make()
    bot.started = time() - started_ago
    bot.dex.payments = [(30, 45)]
    asyncio.run(bot.consider(MINT, time()))
    assert (MINT in bot.positions) is buys
    assert buys or "before the sniper started" in bot.events[-1][1]


@pytest.mark.parametrize(
    ("before", "new", "payments", "buys"),
    [
        ([], [row(30, 30)], [], True),
        ([row(10, 10)], [row(30, 40)], [], False),  # already on the list
        ([], [row(10, 40)], [], False),  # no single boost of 30
        ([], [row(30, 30)], [(30, 9000)], False),  # an old payment put back on the list
    ],
)
def test_boost_without_payment_record_needs_a_new_listing(make, before, new, payments, buys) -> None:
    bot = make()
    bot.dex.payments = payments
    bot.new_boosts("rest", before)
    assert bot.new_boosts("rest", new) == [MINT]
    asyncio.run(bot.consider(MINT, time()))
    assert (MINT in bot.positions) is buys
    if buys:
        assert bot.positions[MINT]["unconfirmed"]


def test_boost_without_payment_record_right_after_the_start_is_ignored(make) -> None:
    bot = make()
    bot.started = time() - 60
    bot.dex.payments = []
    bot.new_boosts("rest", [])
    bot.new_boosts("rest", [row(30, 30)])
    asyncio.run(bot.consider(MINT, time()))
    assert not bot.positions


@pytest.mark.parametrize(
    ("held", "payments", "sells"),
    [(599, [], False), (601, [], True), (601, [(10, 60)], False), (601, [(30, 9000)], True)],
)
def test_unconfirmed_buy_is_sold_without_a_boost_payment(make, held, payments, sells) -> None:
    bot = bought(make)
    bot.positions[MINT] |= {"unconfirmed": True, "opened_at": time() - held}
    bot.dex.payments = payments

    async def scenario() -> None:
        await bot.check_confirmed(MINT)
        await tick(bot)

    asyncio.run(scenario())
    assert (bot.positions[MINT]["status"] == "closed") is sells


# ── Buying safely ───────────────────────────────────────────────────


def test_live_buy_sends_once_and_never_rebuys_after_restart(make) -> None:
    key, chain = Keypair(), FakeChain()
    bot = make(live=True, chain=chain, key=key)
    asyncio.run(bot.consider(MINT, time()))
    assert bot.positions[MINT]["status"] == "open"
    again = make(live=True, chain=chain, key=key)
    again.new_boosts("stream", [])
    assert again.new_boosts("stream", [row(30, 60)]) == []
    assert len(chain.executed) == 1


def test_unclear_answer_is_resolved_on_chain_not_by_buying_again(make) -> None:
    chain = FakeChain()
    chain.execute_error = httpx.ReadTimeout("no answer")
    chain.lands = [True]
    bot = make(live=True, chain=chain)
    asyncio.run(bot.consider(MINT, time()))
    assert bot.positions[MINT]["status"] == "open"
    assert len(chain.executed) == 1


def test_buy_that_never_lands_is_failed_and_frees_the_cap(make) -> None:
    chain = FakeChain()
    chain.lands = [False]
    bot = make(live=True, chain=chain)
    asyncio.run(bot.consider(MINT, time()))
    assert bot.positions[MINT]["status"] == "failed"
    assert bot.spent_today() == 0


def test_signature_is_on_disk_before_sending_and_picked_up_after_a_crash(make, tmp_path) -> None:
    key, chain = Keypair(), FakeChain()
    chain.execute_error = KeyboardInterrupt()
    bot = make(live=True, chain=chain, key=key)
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(bot.consider(MINT, time()))
    saved = json.loads((tmp_path / "sniper-live.json").read_text())["positions"][MINT]
    assert saved["pending"]["signature"]

    async def restart() -> sn.Sniper:
        fresh = make(live=True, chain=chain, key=key)
        await fresh._settle(MINT, fresh.positions[MINT])
        return fresh

    assert asyncio.run(restart()).positions[MINT]["status"] == "open"
    assert len(chain.executed) == 1


def test_daily_cap_holds_for_simultaneous_buys(make) -> None:
    bot = make(cap=0.25)

    async def many() -> None:
        await asyncio.gather(*(bot.consider(f"T{i}", time()) for i in range(5)))

    asyncio.run(many())
    assert len(bot.positions) == 2


def test_damaged_state_file_stops_the_bot(make, tmp_path) -> None:
    (tmp_path / "sniper-paper.json").write_text("{broken")
    with pytest.raises(json.JSONDecodeError):
        make()


def test_paper_positions_are_invisible_to_live(make) -> None:
    asyncio.run(make().consider(MINT, time()))
    assert make(live=True).positions == {}


# ── Exits ───────────────────────────────────────────────────────────


def bought(make, live: bool = True) -> sn.Sniper:
    bot = make(live=live)
    asyncio.run(bot.consider(MINT, time()))
    return bot


@pytest.mark.parametrize("live", [True, False])
def test_sells_half_once_at_plus_130_percent(make, live) -> None:
    bot = bought(make, live)
    bot.dex.price, bot.chain.sell_value = 0.000229, 2.29
    asyncio.run(tick(bot))
    assert not bot.positions[MINT]["half_sold"]
    bot.dex.price, bot.chain.sell_value = 0.000231, 2.31
    asyncio.run(tick(bot))
    bot.dex.price, bot.chain.sell_value = 0.01, 100
    asyncio.run(tick(bot))
    position = bot.positions[MINT]
    assert (position["half_sold"], position["status"], position["tokens"]) == (True, "open", 500_000_000)
    assert kinds(bot).count("sell") == 1


def test_listed_price_that_cannot_be_obtained_does_not_sell(make) -> None:
    bot = bought(make)
    bot.dex.price, bot.chain.sell_value = 0.0005, 1.5
    asyncio.run(tick(bot))
    assert kinds(bot).count("sell") == 0


@pytest.mark.parametrize("liquidity", [9_000.0, 0.0])
def test_liquidity_drop_sells_the_rest_after_two_readings(make, liquidity) -> None:
    bot = bought(make)
    bot.dex.price, bot.chain.sell_value = 0.0003, 3
    asyncio.run(tick(bot))
    assert bot.positions[MINT]["half_sold"]
    bot.dex.liquidity = liquidity
    asyncio.run(tick(bot))
    assert bot.positions[MINT]["status"] == "open"
    asyncio.run(tick(bot))
    assert bot.positions[MINT]["status"] == "closed"
    assert bot.chain.wallet[MINT] == 0


@pytest.mark.parametrize(("report", "sells"), [((False, 79.0), True), ((True, 100.0), True), ((False, 85.0), False)])
def test_lp_unlock_or_rug_report_sells_everything(make, report, sells) -> None:
    bot = bought(make)

    async def scenario() -> None:
        await bot.check_rug(MINT)
        bot.chain.rug = report
        await bot.check_rug(MINT)
        assert not bot.positions[MINT].get("danger")
        await bot.check_rug(MINT)
        await tick(bot)

    asyncio.run(scenario())
    assert (bot.positions[MINT]["status"] == "closed") is sells


def test_failed_danger_sale_is_retried(make) -> None:
    bot = bought(make)
    bot.positions[MINT]["danger"] = "test"
    bot.chain.lands = [False]
    for _ in range(3):
        asyncio.run(tick(bot))
        bot.positions[MINT]["retry_at"] = 0
    bot.chain.lands = [True]
    asyncio.run(tick(bot))
    assert bot.positions[MINT]["status"] == "closed"


def test_tokens_you_sold_yourself_close_the_position(make) -> None:
    bot = bought(make)
    bot.chain.wallet.clear()
    asyncio.run(bot.check_balances())
    assert bot.positions[MINT]["status"] == "open"  # too soon after the buy to trust a zero
    bot.positions[MINT]["traded_at"] -= 200
    asyncio.run(bot.check_balances())
    assert bot.positions[MINT]["status"] == "closed"


# ── Keys and signing ────────────────────────────────────────────────


def test_signs_correctly_and_refuses_foreign_signers() -> None:
    key = Keypair()
    signed, signature = sn.sign_swap(make_tx(key), key)
    tx = VersionedTransaction.from_bytes(base64.b64decode(signed))
    assert tx.verify_with_results() == [True]
    assert str(tx.signatures[0]) == signature
    assert tx.signatures[0].verify(key.pubkey(), to_bytes_versioned(tx.message))
    with pytest.raises(sn.SnipeError):
        sn.sign_swap(make_tx(key, extra_signer=Pubkey.new_unique()), key)
    with pytest.raises(sn.SnipeError):
        sn.sign_swap(make_tx(Keypair()), key)


def test_private_key_formats_and_errors_never_leak(monkeypatch) -> None:
    key = Keypair()
    for value in (str(key), json.dumps(list(bytes(key)))):
        monkeypatch.setenv("SOLANA_PRIVATE_KEY", value)
        assert sn.load_keypair().pubkey() == key.pubkey()
    monkeypatch.setenv("SOLANA_PRIVATE_KEY", "secret-but-wrong")
    with pytest.raises(sn.SnipeError) as err:
        sn.load_keypair()
    assert "secret" not in str(err.value)
    request = httpx.Request("POST", "https://rpc.example/?api-key=hunter2")
    failure = httpx.HTTPStatusError("bad https://rpc.example/?api-key=hunter2", request=request, response=httpx.Response(429))
    assert "hunter2" not in sn.describe(failure)


def handler_chain(handler) -> sn.Chain:
    chain = sn.Chain()
    chain.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return chain


@pytest.mark.parametrize(
    ("height", "status", "expected"),
    [
        (5, None, None),
        (11, None, False),
        (5, {"err": None, "confirmationStatus": "processed"}, None),
        (5, {"err": None, "confirmationStatus": "confirmed"}, True),
        (5, {"err": {"InstructionError": [0, 1]}, "confirmationStatus": "confirmed"}, False),
    ],
)
def test_landing_verdict(height, status, expected) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        method = json.loads(request.content)["method"]
        return httpx.Response(200, json={"result": height if method == "getBlockHeight" else {"value": [status]}})

    assert asyncio.run(handler_chain(handler).landed("sig", 10)) is expected


def test_rpc_falls_back_when_the_first_one_fails(monkeypatch) -> None:
    monkeypatch.setenv("SOLANA_RPC_URL", "https://mine.example/?api-key=hunter2")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429) if request.url.host == "mine.example" else httpx.Response(200, json={"result": 7})

    assert asyncio.run(handler_chain(handler).rpc("getBlockHeight", [])) == 7


def test_jupiter_error_becomes_a_readable_message() -> None:
    body = {"outAmount": "5", "transaction": "", "errorMessage": "Insufficient funds"}
    chain = handler_chain(lambda _r: httpx.Response(200, json=body))
    with pytest.raises(sn.SnipeError, match="Insufficient funds"):
        asyncio.run(chain.order(sn.SOL, MINT, 1, "me"))


def test_real_swaps_carry_slippage_and_priority_fee() -> None:
    seen: list[httpx.QueryParams] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params)
        return httpx.Response(200, json={"outAmount": "1", "transaction": "x"})

    async def go() -> None:
        chain = handler_chain(answer)
        await chain.order(sn.SOL, MINT, 1)
        await chain.order(sn.SOL, MINT, 1, "me")
        await chain.order(MINT, sn.SOL, 1, "me")

    asyncio.run(go())
    assert not {"slippageBps", "priorityFeeLamports"} & set(seen[0])
    keys = ("slippageBps", "priorityFeeLamports", "broadcastFeeType")
    assert [[q[k] for k in keys] for q in seen[1:]] == [["2000", "500000", "exactFee"], ["5000", "500000", "exactFee"]]
