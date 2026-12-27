"""Boost sniper: buys Solana tokens on new Dexscreener boosts and manages the exits.

Paper mode uses real prices and never signs anything. Live mode signs locally and
lands swaps through Jupiter; the wallet key is only ever read from the environment.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
from collections.abc import Awaitable, Callable
from time import time
from typing import Any

import httpx
import websockets
from solders.keypair import Keypair
from solders.message import to_bytes_versioned
from solders.transaction import VersionedTransaction

from .client import DexScreenerClient
from .state import StateStore

BOOST_STREAM = "wss://api.dexscreener.com/token-boosts/latest/v1"
JUPITER = "https://api.jup.ag/swap/v2"
RUGCHECK = "https://api.rugcheck.xyz/v1/tokens"
FALLBACK_RPC = "https://api.mainnet-beta.solana.com"  # unlike other keyless RPCs, it can read wallet balances
SOL = "So11111111111111111111111111111111111111112"
LAMPORTS = 1_000_000_000
TOKEN_PROGRAMS = ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")

MAX_BOOST_AGE = 300  # seconds; an older payment is a stale row, not a new boost
PAYMENT_WAITS = (0, 1, 2, 3, 4, 10, 20, 30)  # payment lists are cached for up to 60 s, so keep asking a little longer
MIN_ROUND_TRIP = 0.5  # buying and instantly selling must return at least half
TAKE_PROFIT = 2.3  # +130%
LIQUIDITY_FLOOR = 0.5  # exit when liquidity falls to half of what it was at entry
LP_UNLOCK_POINTS = 20  # exit when locked LP drops this many percentage points
PRICE_INTERVAL = 5
BALANCE_INTERVAL = 60
RECORD_WAIT = 10  # seconds before a newly listed boost without a payment record is bought anyway
SETTLE_IN = 120  # seconds after the start in which such a boost may have been paid before it
CONFIRM_WITHIN = 600  # seconds such a buy may be held without any boost payment showing up
CONFIRM_INTERVAL = 30
REST_INTERVAL = 10
STREAM_REFRESH = 5  # about 10 connections a minute; the documented limit is 60
PRIORITY_FEE = 500_000  # lamports (0.0005 SOL) per live swap, to land ahead of others when blocks are full
BUY_SLIPPAGE, SELL_SLIPPAGE = 2000, 5000  # basis points: worst fill accepted (20% on buys, 50% on sells)
LOCK_PORT = 47831

Emit = Callable[[str, str], None]


class SnipeError(Exception):
    """A failure that is safe to show: never contains a URL, since RPC URLs carry API keys."""


def describe(exc: Exception) -> str:
    if isinstance(exc, SnipeError):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


def load_keypair() -> Keypair:
    raw = os.environ.get("SOLANA_PRIVATE_KEY", "").strip()
    if not raw:
        raise SnipeError("SOLANA_PRIVATE_KEY is not set in .env")
    try:
        return Keypair.from_bytes(bytes(json.loads(raw))) if raw.startswith("[") else Keypair.from_base58_string(raw)
    except Exception:
        # `from None`: the original error can echo the key.
        raise SnipeError("SOLANA_PRIVATE_KEY is not a valid Solana private key") from None


def mint_trap(info: dict[str, Any]) -> str | None:
    """Reason the token's creator can trap buyers, or None. `info` is the RPC's jsonParsed mint."""
    if info.get("freezeAuthority"):
        return "creator can freeze your tokens"
    if info.get("mintAuthority"):
        return "creator can print more tokens"
    for ext in info.get("extensions") or []:
        kind, state = ext.get("extension"), ext.get("state") or {}
        if kind == "nonTransferable":
            return "token cannot be transferred"
        if kind == "permanentDelegate" and state.get("delegate"):
            return "creator can take your tokens"
        if kind == "transferHook" and (state.get("programId") or state.get("authority")):
            return "creator can block transfers"
        if kind == "pausableConfig" and state.get("authority"):
            return "creator can pause transfers"
        if kind == "defaultAccountState" and state.get("accountState") != "initialized":
            return "new accounts start frozen"
        if kind == "transferFeeConfig":
            fee = (state.get("newerTransferFee") or {}).get("transferFeeBasisPoints", 0)
            if state.get("transferFeeConfigAuthority") or fee > 500:
                return "transfer tax is high or can be raised"
    return None


def sign_swap(encoded: str, keypair: Keypair) -> tuple[str, str]:
    """Sign a Jupiter transaction. Returns (base64 transaction, signature)."""
    tx = VersionedTransaction.from_bytes(base64.b64decode(encoded))
    # With us as the only signer, our signature is the transaction id, so the swap
    # can be looked up on-chain even if Jupiter never answers.
    if tx.message.header.num_required_signatures != 1 or tx.message.account_keys[0] != keypair.pubkey():
        raise SnipeError("swap needs another signer, refused")
    signature = keypair.sign_message(to_bytes_versioned(tx.message))
    signed = VersionedTransaction.populate(tx.message, [signature])
    return base64.b64encode(bytes(signed)).decode(), str(signature)


class Chain:
    """Jupiter, Solana RPC and RugCheck calls."""

    def __init__(self) -> None:
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(10.0), trust_env=False)
        key = os.environ.get("JUPITER_API_KEY", "").strip()
        self._jupiter_headers = {"x-api-key": key} if key else {}
        self._rpcs = list(dict.fromkeys(filter(None, [os.environ.get("SOLANA_RPC_URL", "").strip(), FALLBACK_RPC])))

    async def rpc(self, method: str, params: list[Any]) -> Any:
        error = "no RPC"
        for url in self._rpcs:
            try:
                resp = await self.http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                resp.raise_for_status()
                body = resp.json()
                if "result" in body:
                    return body["result"]
                error = f"code {(body.get('error') or {}).get('code')}"
            except (httpx.HTTPError, ValueError) as exc:
                error = describe(exc)
        raise SnipeError(f"RPC {method} failed: {error}")

    async def mint_info(self, token: str) -> dict[str, Any]:
        result = await self.rpc("getAccountInfo", [token, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        try:
            parsed = result["value"]["data"]["parsed"]
            if parsed["type"] == "mint":
                return parsed["info"]
        except (KeyError, TypeError):
            pass
        raise SnipeError("token could not be read on-chain")

    async def balances(self, owner: str) -> dict[str, int]:
        totals: dict[str, int] = {}
        for program in TOKEN_PROGRAMS:
            params = [owner, {"programId": program}, {"encoding": "jsonParsed", "commitment": "confirmed"}]
            for row in (await self.rpc("getTokenAccountsByOwner", params))["value"]:
                info = row["account"]["data"]["parsed"]["info"]
                totals[info["mint"]] = totals.get(info["mint"], 0) + int(info["tokenAmount"]["amount"])
        return totals

    async def landed(self, signature: str, last_valid: int) -> bool | None:
        """True: succeeded. False: failed or can never land. None: not decided yet."""
        # Height first: if the status is still missing after expiry, it can no longer land.
        height = await self.rpc("getBlockHeight", [{"commitment": "finalized"}])
        result = await self.rpc("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}])
        status = result["value"][0]
        if status is None:
            return False if height > last_valid else None
        if status.get("err") is not None:
            return False
        return True if status.get("confirmationStatus") in ("confirmed", "finalized") else None

    async def order(self, sell: str, buy: str, amount: int, taker: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"inputMint": sell, "outputMint": buy, "amount": amount, "excludeRouters": "jupiterz"}
        if taker:
            params |= {
                "taker": taker, "slippageBps": BUY_SLIPPAGE if sell == SOL else SELL_SLIPPAGE,
                "priorityFeeLamports": PRIORITY_FEE, "broadcastFeeType": "exactFee",
            }
        resp = await self.http.get(f"{JUPITER}/order", params=params, headers=self._jupiter_headers)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code != 200 or not int(body.get("outAmount") or 0):
            raise SnipeError(f"Jupiter: {body.get('error') or f'HTTP {resp.status_code}'}")
        if taker and not body.get("transaction"):
            raise SnipeError(f"Jupiter: {body.get('errorMessage') or 'no transaction'}")
        return body

    async def execute(self, signed: str, order: dict[str, Any]) -> None:
        payload = {
            "signedTransaction": signed,
            "requestId": order["requestId"],
            "lastValidBlockHeight": str(order["lastValidBlockHeight"]),
        }
        # Lands and confirms the swap, so it can take much longer than a quote.
        await self.http.post(f"{JUPITER}/execute", json=payload, headers=self._jupiter_headers, timeout=60.0)

    async def rug_report(self, token: str) -> tuple[bool, float | None]:
        """(rugged, percent of the biggest pool's LP that is locked or burned)."""
        resp = await self.http.get(f"{RUGCHECK}/{token}/report")
        resp.raise_for_status()
        body = resp.json()
        pools = [m["lp"] for m in body.get("markets") or [] if m.get("lp")]
        main = max(pools, key=lambda lp: lp.get("lpLockedUSD") or 0, default=None)
        return bool(body.get("rugged")), main.get("lpLockedPct") if main else None


class Sniper:
    def __init__(
        self,
        *,
        dex: DexScreenerClient,
        chain: Chain,
        emit: Emit,
        amount_sol: float,
        min_boost: float,
        daily_cap_sol: float,
        keypair: Keypair | None = None,
        store: StateStore | None = None,
        min_liquidity: float = 4000,
        max_age_hours: float = 24,
    ) -> None:
        self.max_age_hours = max_age_hours
        self.started = time()
        self.min_liquidity = min_liquidity
        self.dex = dex
        self.chain = chain
        self.emit = emit
        self.amount = round(amount_sol * LAMPORTS)
        self.min_boost = min_boost
        self.daily_cap = round(daily_cap_sol * LAMPORTS)
        self.keypair = keypair
        self.taker = str(keypair.pubkey()) if keypair else None
        self._store = store or StateStore()
        # Separate files, so a paper position can never be sold for real.
        self._path = self._store.base_dir / ("sniper-live.json" if keypair else "sniper-paper.json")
        self.positions: dict[str, dict[str, Any]] = (
            # Strict parse: treating a damaged file as empty would buy everything again.
            json.loads(self._path.read_text(encoding="utf-8"))["positions"] if self._path.exists() else {}
        )
        self._ssl = httpx.create_ssl_context()
        self._known: dict[str, set[tuple[Any, ...]]] = {}
        # Every token seen in a list -> did it first appear after the start, with one big enough boost?
        self._newly_listed: dict[str, bool] = {}
        self._busy: set[str] = set()
        self._strikes: dict[str, str] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def save(self) -> None:
        self._store._save_json(self._path, {"positions": self.positions})

    def _spawn(self, token: str, work: Awaitable[None]) -> None:
        """Run one job per token in the background; a failing token never stops the bot."""

        async def guarded() -> None:
            try:
                await work
            except Exception as exc:
                self.emit("error", f"{self._name(token)} {describe(exc)}")
            finally:
                self._busy.discard(token)

        self._busy.add(token)
        task = asyncio.create_task(guarded())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _name(self, token: str) -> str:
        return (self.positions.get(token) or {}).get("symbol") or token[:8]

    # ── Finding boosts ───────────────────────────────────────────────

    def new_boosts(self, source: str, rows: list[dict[str, Any]]) -> list[str]:
        """Solana tokens whose boost row changed since this source's first list."""
        # The total must reach the threshold too, which rules out most rows without an API call.
        keys = {
            (r["tokenAddress"], r.get("amount"), r.get("totalAmount"))
            for r in rows
            if r.get("chainId") == "solana" and (r.get("totalAmount") or 0) >= self.min_boost
        }
        first = source not in self._known
        known = self._known.setdefault(source, set())
        fresh = [] if first else list(dict.fromkeys(k[0] for k in keys - known))
        known |= keys
        listed: dict[str, float] = {}
        for r in rows:
            if r.get("chainId") == "solana":
                listed[r["tokenAddress"]] = max(listed.get(r["tokenAddress"], 0), r.get("amount") or 0)
        for token, amount in listed.items():
            if first:
                self._newly_listed[token] = False
            else:
                self._newly_listed.setdefault(token, amount >= self.min_boost)
        return [t for t in fresh if t not in self.positions and t not in self._busy]

    async def paid_at(self, token: str) -> float | None:
        """When a single payment of at least `min_boost` was made, if that was just now.

        0 means: newly listed, but Dexscreener has no record of the payment (that happens).
        """
        latest, waited = 0.0, 0
        for wait in PAYMENT_WAITS:
            await asyncio.sleep(wait)
            waited += wait
            boosts = (await self.dex.get_orders("solana", token)).get("boosts") or []
            times = [b["paymentTimestamp"] / 1000 for b in boosts if (b.get("amount") or 0) >= self.min_boost]
            latest = max([latest, *times])
            if latest >= self.started and time() - latest <= MAX_BOOST_AGE:
                return latest
            settled = time() - self.started >= SETTLE_IN
            if not latest and waited >= RECORD_WAIT and settled and self._newly_listed.get(token):
                return 0.0
        if self.started > latest >= time() - MAX_BOOST_AGE - sum(PAYMENT_WAITS):
            self.emit("skip", f"{token} was boosted before the sniper started")
        elif latest:
            self.emit("skip", f"{token} last {self.min_boost:g}+ boost was paid {(time() - latest) / 60:.0f} min ago, too old")
        else:
            self.emit("skip", f"{token} Dexscreener shows no single payment of {self.min_boost:g}+")
        return None

    def _handle_rows(self, source: str, rows: list[dict[str, Any]]) -> None:
        for token in self.new_boosts(source, rows):
            self._spawn(token, self.consider(token, time()))

    async def _watch_stream(self) -> None:
        delay, connected = 1, False
        while True:
            try:
                async with websockets.connect(
                    BOOST_STREAM, ssl=self._ssl, max_size=2**22, close_timeout=1
                ) as stream:
                    if not connected:
                        self.emit("info", "Boost stream connected")
                    delay, connected = 1, True
                    try:
                        # An open connection was seen to miss new boosts for minutes, while a new
                        # one always starts with the full, uncached list. So reconnect often.
                        async with asyncio.timeout(STREAM_REFRESH):
                            async for raw in stream:
                                message = json.loads(raw)
                                if "data" in message:
                                    self._handle_rows("stream", message["data"])
                    except TimeoutError:
                        pass
                await asyncio.sleep(1)
            except Exception as exc:
                connected = False
                self.emit("warn", f"Boost stream dropped ({type(exc).__name__}), reconnecting")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def _watch_rest(self) -> None:
        while True:
            try:
                self._handle_rows("rest", await self.dex.get_token_boosts_latest())
            except Exception as exc:
                self.emit("warn", f"Backup boost list failed: {describe(exc)}")
            await asyncio.sleep(REST_INTERVAL)

    # ── Buying ───────────────────────────────────────────────────────

    async def consider(self, token: str, seen_at: float) -> None:
        paid = await self.paid_at(token)
        if paid is None:
            return
        timing = f"seen {seen_at - paid:.1f}s after payment" if paid else "no payment record yet"
        self.emit("boost", f"{token} new boost of {self.min_boost:g}+, {timing}")
        try:
            order, info, pairs = await asyncio.gather(
                self.chain.order(SOL, token, self.amount, self.taker),
                self.chain.mint_info(token),
                self.dex.get_pairs_for_tokens("solana", [token]),
            )
            pairs = [p for p in pairs if p["baseToken"]["address"] == token]
            liquidity = max(((p.get("liquidity") or {}).get("usd") or 0 for p in pairs), default=0)
            if liquidity < self.min_liquidity:
                raise SnipeError(f"liquidity ${liquidity:,.0f} is under ${self.min_liquidity:,.0f}")
            born = min((p["pairCreatedAt"] / 1000 for p in pairs if p.get("pairCreatedAt")), default=0)
            if not born:
                raise SnipeError("age of the coin is unknown")
            if (age := (time() - born) / 3600) > self.max_age_hours:
                raise SnipeError(f"coin is {age:,.0f} hours old, the limit is {self.max_age_hours:g}")
            if trap := mint_trap(info):
                raise SnipeError(trap)
            tokens = int(order["outAmount"])
            back = int((await self.chain.order(token, SOL, tokens))["outAmount"])
            if back < self.amount * MIN_ROUND_TRIP:
                raise SnipeError(f"selling right away would return only {back / self.amount:.0%}")
        except SnipeError as exc:
            self.emit("skip", f"{token} {exc}")
            return
        # No await between the cap check and recording the position, so parallel buys cannot overshoot.
        if self.spent_today() + self.amount > self.daily_cap:
            self.emit("skip", f"{token} daily cap of {self.daily_cap / LAMPORTS:g} SOL reached")
            return
        position = self.positions[token] = {
            "symbol": token[:8],
            "status": "opening",
            "opened_at": time(),
            "traded_at": time(),
            "sol_in": self.amount,
            "sol_out": 0,
            "tokens": tokens,
            "decimals": int(info["decimals"]),
            "half_sold": False,
            "unconfirmed": not paid,
        }
        self.emit("info", f"{token} checked and quoted in {time() - seen_at:.2f}s")
        try:
            await self._swap(token, position, "buy", order)
        except SnipeError:  # refused before anything was sent
            position["status"] = "failed"
            self.save()
            raise

    def spent_today(self) -> int:
        since = time() - 86_400
        return sum(p["sol_in"] for p in self.positions.values() if p["opened_at"] > since and p["status"] != "failed")

    # ── Swapping ─────────────────────────────────────────────────────

    async def _swap(self, token: str, position: dict[str, Any], kind: str, order: dict[str, Any]) -> None:
        """Carry out one swap (kind: buy, half or all) and record the result."""
        pending = {"kind": kind, "in": int(order["inAmount"]), "out": int(order["outAmount"])}
        if self.keypair is None:
            self._finish(token, position, pending, landed=True)
            return
        signed, signature = sign_swap(order["transaction"], self.keypair)
        position["pending"] = pending | {"signature": signature, "last_valid": int(order["lastValidBlockHeight"])}
        self.save()  # before sending: after a crash we look this up instead of trading twice
        try:
            await self.chain.execute(signed, order)
        except httpx.HTTPError:
            pass  # unclear answer; the chain decides below
        await self._settle(token, position)

    async def _settle(self, token: str, position: dict[str, Any]) -> None:
        pending = position["pending"]
        while True:
            try:
                landed = await self.chain.landed(pending["signature"], pending["last_valid"])
                if landed is False and pending["kind"] == "buy":
                    # An RPC can forget old signatures; holding the token proves the buy went through.
                    landed = token in {t for t, n in (await self.chain.balances(self.taker or "")).items() if n}
            except SnipeError as exc:
                self.emit("warn", f"{self._name(token)} waiting for confirmation: {exc}")
                landed = None
            if landed is not None:
                break
            await asyncio.sleep(2)
        self._finish(token, position, pending, landed=landed)

    def _finish(self, token: str, position: dict[str, Any], pending: dict[str, Any], *, landed: bool) -> None:
        kind = pending["kind"]
        position.pop("pending", None)
        position["traded_at"] = time()
        link = f" https://solscan.io/tx/{pending['signature']}" if "signature" in pending else " (paper)"
        if kind == "buy":
            position["status"] = "open" if landed else "failed"
            if landed:
                self.emit("buy", f"{token} bought for {pending['in'] / LAMPORTS:g} SOL{link}")
            else:
                self.emit("error", f"{token} buy did not go through, nothing bought{link}")
        elif landed:
            position["tokens"] -= pending["in"]
            position["sol_out"] += pending["out"]
            position["sell_fails"] = 0
            if kind == "half":
                position["half_sold"] = True
            else:
                position["status"] = "closed"
            what = "half" if kind == "half" else "everything"
            self.emit("sell", f"{self._name(token)} sold {what} for {pending['out'] / LAMPORTS:.4f} SOL{link}")
        else:
            self._sell_failed(token, position, "sale did not go through")
        self.save()

    def _sell_failed(self, token: str, position: dict[str, Any], reason: str) -> None:
        fails = position["sell_fails"] = position.get("sell_fails", 0) + 1
        wait = min(5 * 2**fails, 600)  # a dead token must not eat the Jupiter quota needed for buys
        position["retry_at"] = time() + wait
        self.emit("error", f"{self._name(token)} {reason}, retrying in {wait}s")
        self.save()

    # ── Exits ────────────────────────────────────────────────────────

    def _open(self) -> dict[str, dict[str, Any]]:
        return {t: p for t, p in self.positions.items() if p["status"] == "open" and t not in self._busy}

    async def sell(self, token: str, position: dict[str, Any], kind: str) -> None:
        amount = position["tokens"]
        if self.taker:
            # The real balance: you may have sold some yourself, and buys rarely fill exactly as quoted.
            amount = (await self.chain.balances(self.taker)).get(token, 0)
        if not amount:
            return  # the balance pass closes it
        position["tokens"] = amount
        try:
            order = await self.chain.order(token, SOL, amount // 2 if kind == "half" else amount, self.taker)
            if kind == "half" and 2 * int(order["outAmount"]) < TAKE_PROFIT * position["sol_in"]:
                return  # the listed price was not really obtainable
            await self._swap(token, position, kind, order)
        except (SnipeError, httpx.HTTPError) as exc:
            self._sell_failed(token, position, f"could not sell: {describe(exc)}")

    def _flag_danger(self, token: str, position: dict[str, Any], check: str, reason: str | None) -> None:
        """Require two readings in a row, so one glitchy API answer cannot dump a position."""
        slot = f"{token}:{check}"
        if reason is None:
            self._strikes.pop(slot, None)
        elif slot not in self._strikes:
            self._strikes[slot] = reason
        elif not position.get("danger"):
            position["danger"] = reason
            self.emit("danger", f"{self._name(token)} {reason}, selling everything")
            self.save()

    async def check_prices(self) -> None:
        positions = self._open()
        if not positions:
            return
        best: dict[str, dict[str, Any]] = {}
        for pair in await self.dex.get_pairs_for_tokens("solana", list(positions)):
            token = pair["baseToken"]["address"]
            liquidity = (pair.get("liquidity") or {}).get("usd") or 0
            if pair["quoteToken"]["address"] == SOL and (
                token not in best or liquidity > ((best[token].get("liquidity") or {}).get("usd") or 0)
            ):
                best[token] = pair
        for token, position in positions.items():
            if token in self._busy or position["status"] != "open":
                continue
            if pair := best.get(token):
                position["symbol"] = pair["baseToken"].get("symbol") or position["symbol"]
                position["value"] = float(pair["priceNative"]) * position["tokens"] / 10 ** position["decimals"]
                liquidity = (pair.get("liquidity") or {}).get("usd")
                if liquidity is not None:  # 0 is the clearest rug pull there is
                    start = position.setdefault("liquidity", liquidity)
                    self._flag_danger(token, position, "liquidity",
                                      f"liquidity fell from ${start:,.0f} to ${liquidity:,.0f}"
                                      if liquidity < start * LIQUIDITY_FLOOR else None)
            if time() < position.get("retry_at", 0):
                continue
            if position.get("danger"):
                self._spawn(token, self.sell(token, position, "all"))
            elif not position["half_sold"] and position.get("value", 0) * LAMPORTS >= TAKE_PROFIT * position["sol_in"]:
                self._spawn(token, self.sell(token, position, "half"))
        self.save()

    async def check_rug(self, token: str) -> None:
        position = self.positions[token]
        rugged, locked = await self.chain.rug_report(token)
        reason = "RugCheck reports a rug pull" if rugged else None
        if locked is not None:
            start = position.setdefault("lp_locked", locked)
            if locked <= start - LP_UNLOCK_POINTS:
                reason = reason or f"locked LP fell from {start:.0f}% to {locked:.0f}%"
        self._flag_danger(token, position, "rug", reason)

    async def check_confirmed(self, token: str) -> None:
        """Sell a coin bought without a payment record if no boost payment shows up in time."""
        position = self.positions[token]
        boosts = (await self.dex.get_orders("solana", token)).get("boosts") or []
        if any(b["paymentTimestamp"] / 1000 >= position["opened_at"] - MAX_BOOST_AGE for b in boosts):
            position["unconfirmed"] = False
            self.emit("info", f"{self._name(token)} boost payment confirmed")
        elif time() - position["opened_at"] >= CONFIRM_WITHIN and not position.get("danger"):
            position["danger"] = "no boost payment within 10 minutes"
            self.emit("danger", f"{self._name(token)} {position['danger']}, selling everything")
        self.save()

    async def check_balances(self) -> None:
        """Close positions you sold yourself."""
        if not self.taker or not self._open():
            return
        balances = await self.chain.balances(self.taker)
        for token, position in self._open().items():
            if time() - position["traded_at"] < 120:
                continue  # the RPC can lag right after a trade
            position["tokens"] = balances.get(token, 0)
            if not position["tokens"]:
                position["status"] = "closed"
                self.emit("info", f"{self._name(token)} is no longer in the wallet, closed")
        self.save()

    async def _manage(self) -> None:
        for token, position in self.positions.items():
            if position.get("pending"):  # interrupted mid-swap last time
                self._spawn(token, self._settle(token, position))
        rounds = 0
        while True:
            jobs = [self.check_prices()]
            # RugCheck allows 15 calls a minute, so look at one position per round.
            if tokens := list(self._open()):
                jobs.append(self.check_rug(tokens[rounds % len(tokens)]))
            if rounds % (CONFIRM_INTERVAL // PRICE_INTERVAL) == 0:
                jobs += [self.check_confirmed(t) for t, p in self._open().items() if p.get("unconfirmed")]
            if rounds % (BALANCE_INTERVAL // PRICE_INTERVAL) == 0:
                jobs.append(self.check_balances())
            for result in await asyncio.gather(*jobs, return_exceptions=True):
                if isinstance(result, Exception):
                    self.emit("warn", f"Position check failed: {describe(result)}")
            rounds += 1
            await asyncio.sleep(PRICE_INTERVAL)

    async def run(self) -> None:
        await asyncio.gather(self._watch_stream(), self._watch_rest(), self._manage())


async def run_sniper(
    *, emit: Emit, amount_sol: float, min_boost: float, daily_cap_sol: float,
    keypair: Keypair | None, min_liquidity: float, max_age_hours: float
) -> None:
    with socket.socket() as lock:
        try:
            lock.bind(("127.0.0.1", LOCK_PORT + (keypair is None)))
        except OSError:
            raise SnipeError("the sniper is already running on this computer") from None
        chain = Chain()
        async with DexScreenerClient(cache_ttl_seconds=0) as dex, chain.http:
            await Sniper(
                dex=dex, chain=chain, emit=emit, amount_sol=amount_sol, min_boost=min_boost,
                daily_cap_sol=daily_cap_sol, keypair=keypair, min_liquidity=min_liquidity,
                max_age_hours=max_age_hours,
            ).run()


async def check_services() -> list[tuple[str, bool, str]]:
    """Connection checks for `ds doctor`."""

    async def stream(_: Chain) -> str:
        async with websockets.connect(BOOST_STREAM, ssl=httpx.create_ssl_context(), max_size=2**22) as ws:
            return f"{len(json.loads(await ws.recv())['data'])} boosts"

    async def jupiter(chain: Chain) -> str:
        await chain.order(SOL, "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", LAMPORTS // 100)
        return "quote ok" if os.environ.get("JUPITER_API_KEY") else "quote ok (no JUPITER_API_KEY, half speed limit)"

    async def rpc(chain: Chain) -> str:
        started = time()
        await chain.rpc("getLatestBlockhash", [])
        own = "" if os.environ.get("SOLANA_RPC_URL") else " (public fallback, SOLANA_RPC_URL not set)"
        return f"{(time() - started) * 1000:.0f} ms{own}"

    async def wallet(chain: Chain) -> str:
        if not os.environ.get("SOLANA_PRIVATE_KEY"):
            return "not set (only needed for ds snipe --live)"
        address = str(load_keypair().pubkey())
        return f"{address} {(await chain.rpc('getBalance', [address]))['value'] / LAMPORTS:.4f} SOL"

    async def check(name: str, probe: Callable[[Chain], Awaitable[str]]) -> tuple[str, bool, str]:
        try:
            return name, True, await asyncio.wait_for(probe(chain), 12)
        except Exception as exc:
            return name, False, describe(exc)

    chain = Chain()
    async with chain.http:
        return list(await asyncio.gather(
            check("Snipe: boost stream", stream), check("Snipe: Jupiter", jupiter),
            check("Snipe: Solana RPC", rpc), check("Snipe: wallet", wallet),
        ))
