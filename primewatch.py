#!/usr/bin/env python3
"""PRIMEWATCH — Clarke staking & priming risk monitor.

Read-only monitor for GenLayer Clarke testnet validators. It reads the
Staking contract through public JSON-RPC (eth_call / eth_getLogs), derives
each validator's priming and slashing exposure from the verified Clarke
staking mechanics, and emits a reproducible JSON snapshot plus a Markdown
report with SAFE / WATCH / ALARM verdicts.

Why this exists: on Clarke, ``validatorPrime`` is permissionless and a
prime recorded in epoch N serves selection in epoch N+1. A validator whose
node is offline can therefore be primed into the selection set by a third
party (including a network-wide ``prime-all`` run, which applies no
filtering) and accumulate idleness strikes: 100 bps per event into an
epoch bucket capped at 1,000 bps, of which the self-stake bears 80%
(0.8% per event), with a quarantine ban [E, E+2) at 3 strikes and slash
enactment at prime epoch E+2. The SDK ``needsPriming`` flag
(``ePrimed < epoch - 1``) reads *false* during the decisive epoch, so
operators cannot rely on it as a safety signal. PRIMEWATCH makes that
risk visible before it becomes a slash.

No keys, no transactions: every value comes from public reads against the
Staking contract resolved through the Clarke AddressManager, and every
number can be re-checked with the block height recorded in the snapshot.

Usage:
    python primewatch.py snapshot --validators 0x...[,0x...] \
        --scan-blocks 2000 --out data/snapshot.json --report-out data/report.md
    python primewatch.py report --in data/snapshot.json --out data/report.md
    python primewatch.py risk --stake 42001 --dstake 0

Exit codes: 0 = all SAFE, 1 = any WATCH, 2 = any ALARM or RPC failure.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field

DEFAULT_RPC = "https://rpc.testnet-chain.genlayer.com/"
EXPECTED_CHAIN_ID = 4221
ADDRESS_MANAGER = "0xA79dA7c238905fD0F10298cD579B0733ad1B1d0E"
# Resolved live via AddressManager.getAddress("Staking") on Clarke and
# re-verified at runtime by resolve_staking(); kept as the expected value.
EXPECTED_STAKING = "0x711d111510Af2Bb35c3929b709677a1E9f8ffce2"
WEI = 10 ** 18

# --------------------------------------------------------------------------
# Keccak-256 (pure Python; Ethereum padding 0x01, not NIST SHA3)
# --------------------------------------------------------------------------

_MASK64 = (1 << 64) - 1
_RC = [
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A,
    0x8000000080008000, 0x000000000000808B, 0x0000000080000001,
    0x8000000080008081, 0x8000000000008009, 0x000000000000008A,
    0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089,
    0x8000000000008003, 0x8000000000008002, 0x8000000000000080,
    0x000000000000800A, 0x800000008000000A, 0x8000000080008081,
    0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
]
_RHO = [
    [0, 36, 3, 41, 18], [1, 44, 10, 45, 2], [62, 6, 43, 15, 61],
    [28, 55, 25, 21, 56], [27, 20, 39, 8, 14],
]


def _rotl(x: int, n: int) -> int:
    return ((x << n) | (x >> (64 - n))) & _MASK64 if n else x


def _keccak_f1600(state: list) -> None:
    for rc in _RC:
        c = [state[x] ^ state[x + 5] ^ state[x + 10] ^ state[x + 15]
             ^ state[x + 20] for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rotl(c[(x + 1) % 5], 1) for x in range(5)]
        for x in range(5):
            for y in range(5):
                state[x + 5 * y] ^= d[x]
        b = [0] * 25
        for x in range(5):
            for y in range(5):
                b[y + 5 * ((2 * x + 3 * y) % 5)] = _rotl(
                    state[x + 5 * y], _RHO[x][y])
        for x in range(5):
            for y in range(5):
                state[x + 5 * y] = (
                    b[x + 5 * y]
                    ^ ((~b[(x + 1) % 5 + 5 * y]) & b[(x + 2) % 5 + 5 * y])
                ) & _MASK64
        state[0] ^= rc


def keccak256(data: bytes) -> bytes:
    rate = 136  # 1088-bit rate for 256-bit output
    state = [0] * 25
    padded = bytearray(data)
    padded.append(0x01)
    while len(padded) % rate != rate - 1:
        padded.append(0x00)
    padded.append(0x80)
    for off in range(0, len(padded), rate):
        block = padded[off:off + rate]
        for i in range(rate // 8):
            state[i] ^= int.from_bytes(block[i * 8:(i + 1) * 8], "little")
        _keccak_f1600(state)
    out = bytearray()
    while len(out) < 32:
        for i in range(rate // 8):
            out += state[i].to_bytes(8, "little")
        if len(out) < 32:
            _keccak_f1600(state)
    return bytes(out[:32])


def selector(signature: str) -> str:
    return "0x" + keccak256(signature.encode()).hex()[:8]


def event_topic(signature: str) -> str:
    return "0x" + keccak256(signature.encode()).hex()


# --------------------------------------------------------------------------
# Verified Clarke staking mechanics (see docs/RISK-MODEL.md for sources)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class SlashParams:
    """Live Clarke parameters, epoch 2, verified 2026-12-11.

    Governance can change these; the monitor treats them as explicit,
    overridable inputs rather than hidden constants.
    """

    idleness_bps_per_event: int = 100      # bucket increment per event
    bucket_cap_bps: int = 1000             # per-epoch bucket cap
    self_share_bps: int = 8000             # 80% of the rate hits self-stake
    delegated_share_bps: int = 2000        # 20% hits delegated stake
    strikes_max: int = 3                   # strikes -> ban [E, E+2)
    ban_period_epochs: int = 2
    enact_delay_epochs: int = 2            # slash E enacts at prime E+2
    exit_lock_epochs: int = 7              # exited stake claim lock


DEFAULT_PARAMS = SlashParams()


def bucket_bps(events: int, params: SlashParams = DEFAULT_PARAMS) -> int:
    if events < 0:
        raise ValueError("events must be >= 0")
    return min(events * params.idleness_bps_per_event, params.bucket_cap_bps)


def slash_loss_wei(stake_wei: int, events: int, share_bps: int,
                   params: SlashParams = DEFAULT_PARAMS) -> int:
    """Slash charged to one pool (self or delegated) for `events` events.

    The epoch bucket rate applies per pool with its share of the rate:
    self bears 80% of the bucket rate on vStake, delegated bears 20% on
    dStake. With dStake = 0 the delegated part is 0 and does not shift
    onto self-stake.
    """
    rate_bps = bucket_bps(events, params) * share_bps // 10_000
    return stake_wei * rate_bps // 10_000


def slash_scenario(vstake_wei: int, dstake_wei: int, events: int,
                   min_stake_wei: int,
                   params: SlashParams = DEFAULT_PARAMS) -> dict:
    self_loss = slash_loss_wei(vstake_wei, events, params.self_share_bps,
                               params)
    deleg_loss = slash_loss_wei(dstake_wei, events,
                                params.delegated_share_bps, params)
    post = vstake_wei - self_loss
    return {
        "events": events,
        "bucket_bps": bucket_bps(events, params),
        "self_loss_wei": self_loss,
        "delegated_loss_wei": deleg_loss,
        "post_slash_vstake_wei": post,
        "stays_eligible": post >= min_stake_wei,
        "reentry_needed_wei": max(0, min_stake_wei - post),
        "ban_triggered": events >= params.strikes_max,
    }


def buffer_needed_wei(events: int, min_stake_wei: int,
                      params: SlashParams = DEFAULT_PARAMS) -> int:
    """Minimum vStake that stays >= min_stake after `events` slashes."""
    rate_bps = bucket_bps(events, params) * params.self_share_bps // 10_000
    keep_bps = 10_000 - rate_bps
    if keep_bps <= 0:
        raise ValueError("slash rate consumes the whole stake")
    # smallest stake with stake * keep_bps // 10000 >= min_stake
    return -(-min_stake_wei * 10_000 // keep_bps)


def strikes_to_quarantine(current_strikes: int,
                          params: SlashParams = DEFAULT_PARAMS) -> int:
    return max(0, params.strikes_max - current_strikes)


# --------------------------------------------------------------------------
# Epoch / priming logic
# --------------------------------------------------------------------------

def selection_epoch_of_prime(e_primed: int) -> int:
    """A prime recorded in epoch N serves selection in epoch N+1."""
    return e_primed + 1


def prime_window_open(current_epoch: int, e_primed: int) -> bool:
    """True when a prime *now* would advance the prime record.

    Pending deposits from epochs < current_epoch become priceable once
    the prime record advances. For a deposit made in epoch D this opens
    at epoch D+1 — one epoch earlier than the SDK flag suggests.
    """
    return current_epoch > e_primed


def needs_priming_sdk(current_epoch: int, e_primed: int) -> bool:
    """The SDK/CLI flag: ePrimed < epoch - 1.

    Reads False during the decisive epoch (e.g. epoch 3 with ePrimed 2)
    even though priming then already prices the pending deposit for
    selection epoch 4. Exposed here so reports can flag the discrepancy.
    """
    return e_primed < current_epoch - 1


def epoch_countdown(epoch_start_unix: int, epoch_min_duration: int,
                    chain_now_unix: int) -> dict:
    earliest_next = epoch_start_unix + epoch_min_duration
    return {
        "epoch_start_unix": epoch_start_unix,
        "epoch_min_duration_seconds": epoch_min_duration,
        "earliest_next_epoch_unix": earliest_next,
        "seconds_to_earliest_next_epoch": max(
            0, earliest_next - chain_now_unix),
        "min_duration_elapsed": chain_now_unix >= earliest_next,
    }


# --------------------------------------------------------------------------
# ABI helpers (only the shapes this monitor reads)
# --------------------------------------------------------------------------

def _words(hex_data: str) -> list:
    h = hex_data[2:] if hex_data.startswith("0x") else hex_data
    if len(h) % 64:
        raise ValueError("ABI data is not word-aligned")
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def _word_address(word: int) -> str:
    return "0x" + format(word, "040x")


def encode_address_arg(address: str) -> str:
    a = address.lower()
    if not (a.startswith("0x") and len(a) == 42):
        raise ValueError(f"invalid address: {address}")
    return a[2:].rjust(64, "0")


def encode_uint_arg(value: int) -> str:
    return format(value, "064x")


def decode_uint(hex_data: str) -> int:
    return int(hex_data, 16)


def decode_bool(hex_data: str) -> bool:
    return decode_uint(hex_data) != 0


def decode_address(hex_data: str) -> str:
    return _word_address(_words(hex_data)[0])


def decode_validator_view(hex_data: str) -> dict:
    w = _words(hex_data)
    if len(w) < 9:
        raise ValueError("validatorView returned fewer than 9 words")
    return {
        "e_banned": w[0],
        "e_primed": w[1],
        "vstake_wei": w[2],
        "vshares": w[3],
        "dstake_wei": w[4],
        "dshares": w[5],
        "vdeposit_wei": w[6],
        "vwithdrawal_wei": w[7],
        "has_unclaimed_rewards": bool(w[8]),
    }


def decode_address_array(hex_data: str) -> list:
    w = _words(hex_data)
    if not w:
        return []
    offset = w[0] // 32
    count = w[offset]
    return [_word_address(w[offset + 1 + i]) for i in range(count)]


def decode_banned_list(hex_data: str) -> list:
    """(address validator, uint256 untilEpochBanned, bool permanentlyBanned)[]"""
    w = _words(hex_data)
    if not w:
        return []
    offset = w[0] // 32
    count = w[offset]
    out = []
    for i in range(count):
        base = offset + 1 + i * 3
        out.append({
            "validator": _word_address(w[base]),
            "until_epoch_banned": w[base + 1],
            "permanently_banned": bool(w[base + 2]),
        })
    return out


# Event signatures (all fields non-indexed in the Clarke Staking ABI).
EVENT_SIGNATURES = {
    "ValidatorPrime":
        "ValidatorPrime(address,uint256,uint256,uint256,uint256,uint256)",
    "ValidatorSlash": "ValidatorSlash(address,uint256,uint256,uint256)",
    "ValidatorBannedIdleness":
        "ValidatorBannedIdleness(address,bytes32,uint256,uint256)",
    "ValidatorQuarantined": "ValidatorQuarantined(address,uint256)",
    "ValidatorDeposit": "ValidatorDeposit(address,uint256)",
    "ValidatorExit": "ValidatorExit(address,uint256)",
    "EpochAdvance": "EpochAdvance(uint256)",
}
EVENT_TOPICS = {name: event_topic(sig)
                for name, sig in EVENT_SIGNATURES.items()}
TOPIC_TO_NAME = {topic: name for name, topic in EVENT_TOPICS.items()}


def decode_event(log: dict) -> dict | None:
    topics = log.get("topics") or []
    if not topics:
        return None
    name = TOPIC_TO_NAME.get(topics[0].lower())
    if name is None:
        return None
    w = _words(log.get("data", "0x"))
    ev = {
        "event": name,
        "block_number": int(log["blockNumber"], 16),
        "tx_hash": log.get("transactionHash", ""),
        "log_index": int(log.get("logIndex", "0x0"), 16),
    }
    if name == "ValidatorPrime":
        ev.update(validator=_word_address(w[0]), epoch=w[1],
                  validator_rewards_wei=w[2], delegator_rewards_wei=w[3],
                  fee_rewards_wei=w[4], fee_penalties_wei=w[5])
        # Observed live (block 954836, a validatorJoin tx): the join flow
        # emits ValidatorPrime with validator = address(0). Flag it so
        # reports do not attribute it to a real validator.
        ev["system_prime"] = w[0] == 0
    elif name == "ValidatorSlash":
        ev.update(validator=_word_address(w[0]),
                  validator_slashing_wei=w[1],
                  delegator_slashing_wei=w[2], epoch=w[3])
    elif name == "ValidatorBannedIdleness":
        ev.update(validator=_word_address(w[0]),
                  tx_id="0x" + format(w[1], "064x"),
                  banned_at_epoch=w[2], banned_until_epoch=w[3])
    elif name == "ValidatorQuarantined":
        ev.update(validator=_word_address(w[0]), quarantined_at_epoch=w[1])
    elif name in ("ValidatorDeposit", "ValidatorExit"):
        ev.update(validator=_word_address(w[0]), amount_wei=w[1])
    elif name == "EpochAdvance":
        ev.update(epoch=w[0])
    return ev


# --------------------------------------------------------------------------
# Transport: batched JSON-RPC with pacing + backoff (public endpoint is
# rate-limited; batching keeps a snapshot to a handful of HTTP requests)
# --------------------------------------------------------------------------

class RpcError(Exception):
    pass


class RequestsTransport:
    def __init__(self, url: str = DEFAULT_RPC, timeout: float = 30.0,
                 max_retries: int = 8, backoff_seconds: float = 10.0,
                 pace_seconds: float = 2.5, sleep_fn=time.sleep):
        import requests  # local import so unit tests need no network stack

        self._session = requests.Session()
        self.url = url
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.pace_seconds = pace_seconds
        self.sleep_fn = sleep_fn
        self._id = 0
        self.http_requests = 0

    def _post(self, payload):
        last_error = None
        for attempt in range(self.max_retries):
            try:
                resp = self._session.post(self.url, json=payload,
                                          timeout=self.timeout)
                self.http_requests += 1
                resp.raise_for_status()
                body = resp.json()
            except Exception as exc:
                last_error = exc
                self.sleep_fn(self.backoff_seconds * (attempt + 1))
                continue
            items = body if isinstance(body, list) else [body]
            rate_limited = any(
                isinstance(x, dict) and "error" in x
                and "rate limit" in str(x["error"]).lower()
                for x in items)
            if rate_limited:
                last_error = RpcError("rate limited by RPC endpoint")
                self.sleep_fn(self.backoff_seconds * (attempt + 1))
                continue
            if isinstance(body, list):
                for x in body:
                    if "error" in x:
                        raise RpcError(str(x["error"]))
                return [x["result"] for x in sorted(body,
                                                    key=lambda x: x["id"])]
            if "error" in body:
                raise RpcError(str(body["error"]))
            return body["result"]
        raise RpcError(f"RPC request failed after retries: {last_error}")

    def call(self, method: str, params: list | None = None):
        self._id += 1
        result = self._post({"jsonrpc": "2.0", "id": self._id,
                             "method": method, "params": params or []})
        if self.pace_seconds:
            self.sleep_fn(self.pace_seconds)
        return result

    def batch(self, requests_list: list) -> list:
        # Chunk into small batches: the public endpoint rate-limits by
        # request volume, and one oversized batch can trip the limit
        # even when the same calls succeed a few at a time.
        results = []
        for i in range(0, len(requests_list), 5):
            chunk = requests_list[i:i + 5]
            payload = []
            for method, params in chunk:
                self._id += 1
                payload.append({"jsonrpc": "2.0", "id": self._id,
                                "method": method, "params": params or []})
            results.extend(self._post(payload))
            if self.pace_seconds:
                self.sleep_fn(self.pace_seconds)
        return results


def eth_call(to: str, signature: str, args_hex: str = "") -> tuple:
    return ("eth_call",
            [{"to": to, "data": selector(signature) + args_hex}, "latest"])


# --------------------------------------------------------------------------
# Snapshot collection
# --------------------------------------------------------------------------

@dataclass
class ValidatorState:
    address: str
    view: dict
    pending_deposit_wei: int
    pending_withdrawal_wei: int
    is_banned: bool
    in_selectable_set: bool
    banned_record: dict | None = None
    quarantined_record: dict | None = None
    node_status: str = "unknown"  # operator-supplied: online/offline/unknown

    def to_dict(self) -> dict:
        return {
            "address": self.address,
            "node_status": self.node_status,
            "e_banned": self.view["e_banned"],
            "e_primed": self.view["e_primed"],
            "vstake_wei": self.view["vstake_wei"],
            "vshares": self.view["vshares"],
            "dstake_wei": self.view["dstake_wei"],
            "dshares": self.view["dshares"],
            "vdeposit_wei": self.view["vdeposit_wei"],
            "vwithdrawal_wei": self.view["vwithdrawal_wei"],
            "has_unclaimed_rewards": self.view["has_unclaimed_rewards"],
            "pending_deposit_wei": self.pending_deposit_wei,
            "pending_withdrawal_wei": self.pending_withdrawal_wei,
            "is_banned": self.is_banned,
            "in_selectable_set": self.in_selectable_set,
            "banned_record": self.banned_record,
            "quarantined_record": self.quarantined_record,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ValidatorState":
        return cls(
            address=d["address"],
            view={k: d[k] for k in (
                "e_banned", "e_primed", "vstake_wei", "vshares", "dstake_wei",
                "dshares", "vdeposit_wei", "vwithdrawal_wei",
                "has_unclaimed_rewards")},
            pending_deposit_wei=d["pending_deposit_wei"],
            pending_withdrawal_wei=d["pending_withdrawal_wei"],
            is_banned=d["is_banned"],
            in_selectable_set=d["in_selectable_set"],
            banned_record=d.get("banned_record"),
            quarantined_record=d.get("quarantined_record"),
            node_status=d.get("node_status", "unknown"),
        )


@dataclass
class Snapshot:
    rpc_url: str
    chain_id: int
    staking_address: str
    observed_at_unix: int
    block_number: int
    block_timestamp: int
    current_epoch: int
    min_stake_wei: int
    epoch_min_duration: int
    epoch_start_unix: int
    can_advance: bool
    selectable_count: int
    joined_count: int
    banned: list
    quarantined: list
    validators: list = field(default_factory=list)
    events: list = field(default_factory=list)
    scan_from_block: int | None = None
    scan_to_block: int | None = None

    def to_dict(self) -> dict:
        return {
            "rpc_url": self.rpc_url,
            "chain_id": self.chain_id,
            "staking_address": self.staking_address,
            "observed_at_unix": self.observed_at_unix,
            "block_number": self.block_number,
            "block_timestamp": self.block_timestamp,
            "current_epoch": self.current_epoch,
            "min_stake_wei": self.min_stake_wei,
            "epoch_min_duration": self.epoch_min_duration,
            "epoch_start_unix": self.epoch_start_unix,
            "can_advance": self.can_advance,
            "selectable_count": self.selectable_count,
            "joined_count": self.joined_count,
            "banned": self.banned,
            "quarantined": self.quarantined,
            "validators": [v.to_dict() for v in self.validators],
            "events": self.events,
            "scan_from_block": self.scan_from_block,
            "scan_to_block": self.scan_to_block,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Snapshot":
        return cls(
            rpc_url=d["rpc_url"], chain_id=d["chain_id"],
            staking_address=d["staking_address"],
            observed_at_unix=d["observed_at_unix"],
            block_number=d["block_number"],
            block_timestamp=d["block_timestamp"],
            current_epoch=d["current_epoch"],
            min_stake_wei=d["min_stake_wei"],
            epoch_min_duration=d["epoch_min_duration"],
            epoch_start_unix=d["epoch_start_unix"],
            can_advance=d["can_advance"],
            selectable_count=d["selectable_count"],
            joined_count=d["joined_count"],
            banned=d["banned"], quarantined=d["quarantined"],
            validators=[ValidatorState.from_dict(v)
                        for v in d["validators"]],
            events=d.get("events", []),
            scan_from_block=d.get("scan_from_block"),
            scan_to_block=d.get("scan_to_block"),
        )


def resolve_staking(transport) -> str:
    """Resolve Staking through the AddressManager, as the protocol does."""
    name_arg = encode_uint_arg(32) + encode_uint_arg(7) + \
        b"Staking".hex().ljust(64, "0")
    result = transport.call(
        "eth_call",
        [{"to": ADDRESS_MANAGER,
          "data": selector("getAddress(string)") + name_arg}, "latest"])
    return decode_address(result)


def scan_events(transport, staking: str, from_block: int, to_block: int,
                chunk: int = 500) -> list:
    topics = [list(EVENT_TOPICS.values())]
    events = []
    start = from_block
    while start <= to_block:
        end = min(start + chunk - 1, to_block)
        logs = transport.call("eth_getLogs", [{
            "address": staking,
            "fromBlock": hex(start),
            "toBlock": hex(end),
            "topics": topics,
        }])
        for log in logs:
            ev = decode_event(log)
            if ev is not None:
                events.append(ev)
        start = end + 1
    events.sort(key=lambda e: (e["block_number"], e["log_index"]))
    return events


def _progress(message: str) -> None:
    print(f"[primewatch] {message}", file=sys.stderr, flush=True)


def take_snapshot(transport, validators: list, scan_blocks: int = 2000,
                  node_statuses: dict | None = None,
                  now_fn=time.time) -> Snapshot:
    node_statuses = {k.lower(): v for k, v in (node_statuses or {}).items()}
    chain_id = decode_uint(transport.call("eth_chainId"))
    if chain_id != EXPECTED_CHAIN_ID:
        raise RpcError(f"unexpected chainId {chain_id}, "
                       f"expected {EXPECTED_CHAIN_ID}")
    staking = resolve_staking(transport)
    _progress(f"chain {chain_id}, staking {staking}")
    head = transport.call("eth_getBlockByNumber", ["latest", False])
    block_number = int(head["number"], 16)
    block_timestamp = int(head["timestamp"], 16)
    _progress(f"head block {block_number}")

    core = transport.batch([
        eth_call(staking, "epoch()"),
        eth_call(staking, "validatorMinStake()"),
        eth_call(staking, "epochMinDuration()"),
        eth_call(staking, "canAdvance()"),
        eth_call(staking, "selectableValidators()"),
        eth_call(staking, "validatorsJoinedCount()"),
        eth_call(staking, "getAllBannedValidators(uint256,uint256)",
                 encode_uint_arg(0) + encode_uint_arg(200)),
        eth_call(staking, "getAllQuarantinedValidators(uint256,uint256)",
                 encode_uint_arg(0) + encode_uint_arg(200)),
        eth_call(staking, "epochEven()"),
        eth_call(staking, "epochOdd()"),
    ])
    current_epoch = decode_uint(core[0])
    min_stake = decode_uint(core[1])
    epoch_min_duration = decode_uint(core[2])
    can_advance = decode_bool(core[3])
    selectable = decode_address_array(core[4])
    joined_count = decode_uint(core[5])
    banned = decode_banned_list(core[6])
    quarantined = decode_banned_list(core[7])
    epoch_words = _words(core[8] if current_epoch % 2 == 0 else core[9])
    epoch_start = epoch_words[0]
    selectable_set = {a.lower() for a in selectable}
    banned_by = {b["validator"].lower(): b for b in banned}
    quarantined_by = {q["validator"].lower(): q for q in quarantined}

    states = []
    if validators:
        reqs = []
        for addr in validators:
            arg = encode_address_arg(addr)
            reqs += [
                eth_call(staking, "validatorView(address)", arg),
                eth_call(staking, "getPendingValidatorDeposits(address)",
                         arg),
                eth_call(staking, "getPendingValidatorWithdrawals(address)",
                         arg),
                eth_call(staking, "isValidatorBanned(address)", arg),
            ]
        res = transport.batch(reqs)
        for i, addr in enumerate(validators):
            view = decode_validator_view(res[i * 4])
            low = addr.lower()
            states.append(ValidatorState(
                address=low,
                view=view,
                pending_deposit_wei=decode_uint(res[i * 4 + 1]),
                pending_withdrawal_wei=decode_uint(res[i * 4 + 2]),
                is_banned=decode_bool(res[i * 4 + 3]),
                in_selectable_set=low in selectable_set,
                banned_record=banned_by.get(low),
                quarantined_record=quarantined_by.get(low),
                node_status=node_statuses.get(low, "unknown"),
            ))

    events = []
    scan_from = scan_to = None
    if scan_blocks > 0:
        scan_to = block_number
        scan_from = max(0, block_number - scan_blocks + 1)
        _progress(f"scanning events {scan_from}..{scan_to}")
        events = scan_events(transport, staking, scan_from, scan_to)
        _progress(f"decoded {len(events)} events")

    return Snapshot(
        rpc_url=getattr(transport, "url", DEFAULT_RPC),
        chain_id=chain_id,
        staking_address=staking,
        observed_at_unix=int(now_fn()),
        block_number=block_number,
        block_timestamp=block_timestamp,
        current_epoch=current_epoch,
        min_stake_wei=min_stake,
        epoch_min_duration=epoch_min_duration,
        epoch_start_unix=epoch_start,
        can_advance=can_advance,
        selectable_count=len(selectable),
        joined_count=joined_count,
        banned=banned,
        quarantined=quarantined,
        validators=states,
        events=events,
        scan_from_block=scan_from,
        scan_to_block=scan_to,
    )


# --------------------------------------------------------------------------
# Risk assessment
# --------------------------------------------------------------------------

def assess_validator(state: ValidatorState, snap: Snapshot,
                     params: SlashParams = DEFAULT_PARAMS) -> dict:
    epoch = snap.current_epoch
    min_stake = snap.min_stake_wei
    v = state.view
    vstake = v["vstake_wei"]
    projected = vstake + v["vdeposit_wei"] - v["vwithdrawal_wei"]
    window_open = prime_window_open(epoch, v["e_primed"])
    crosses_on_prime = projected >= min_stake and vstake < min_stake
    banned_now = (
        state.is_banned
        or (state.banned_record is not None
            and state.banned_record["until_epoch_banned"] > epoch)
        or (state.quarantined_record is not None
            and state.quarantined_record["until_epoch_banned"] > epoch)
        or v["e_banned"] > epoch
    )
    exposure_stake = max(vstake, projected) if crosses_on_prime else vstake
    scenarios = [slash_scenario(exposure_stake, v["dstake_wei"], n,
                                min_stake, params)
                 for n in (1, params.strikes_max, 10)]
    one_event = scenarios[0]
    thin_buffer = (
        vstake >= min_stake and not one_event["stays_eligible"]
        and exposure_stake == vstake
    )
    prime_events = [e for e in snap.events
                    if e["event"] == "ValidatorPrime"
                    and e.get("validator") == state.address]
    slash_events = [e for e in snap.events
                    if e["event"] in ("ValidatorSlash",
                                      "ValidatorBannedIdleness",
                                      "ValidatorQuarantined")
                    and e.get("validator") == state.address]

    reasons = []
    level = "SAFE"
    if banned_now:
        level = "ALARM"
        reasons.append("validator is banned/quarantined in the current "
                       "epoch window")
    if state.in_selectable_set and state.node_status == "offline":
        level = "ALARM"
        reasons.append("validator is in the selectable set while its node "
                       "is reported offline: idleness strikes can accrue "
                       "in the current epoch")
    if crosses_on_prime and window_open and state.node_status == "offline":
        level = "ALARM"
        reasons.append("a permissionless prime now would price the pending "
                       "deposit and put this offline validator into "
                       f"selection epoch {epoch + 1}")
    if level != "ALARM":
        if crosses_on_prime and window_open:
            level = "WATCH"
            reasons.append("prime window is open: any prime now prices the "
                           "pending deposit and crosses the minimum stake "
                           f"for selection epoch {epoch + 1}")
        elif crosses_on_prime:
            level = "WATCH"
            reasons.append("pending deposit crosses the minimum stake once "
                           "priced; the prime window opens next epoch "
                           f"(epoch {epoch + 1} prime -> selection "
                           f"epoch {epoch + 2})")
        if state.in_selectable_set and state.node_status == "unknown":
            level = "WATCH"
            reasons.append("validator is selectable but node status is "
                           "unknown; confirm the node is serving")
        if thin_buffer:
            level = "WATCH"
            reasons.append("buffer is thinner than one idleness event "
                           f"({one_event['self_loss_wei'] / WEI:.3f} GEN): a "
                           "single strike drops the validator below the "
                           "minimum stake at enactment")
        if slash_events:
            level = "WATCH"
            reasons.append(f"{len(slash_events)} slash/ban event(s) for "
                           "this validator in the scanned window")
    if not reasons:
        reasons.append("no priming, selection, ban or thin-buffer risk "
                       "detected in this snapshot")

    return {
        "address": state.address,
        "risk_level": level,
        "reasons": reasons,
        "node_status": state.node_status,
        "in_selectable_set": state.in_selectable_set,
        "banned_now": banned_now,
        "e_primed": v["e_primed"],
        "selection_epoch_of_prime_record":
            selection_epoch_of_prime(v["e_primed"]),
        "prime_window_open": window_open,
        "needs_priming_sdk": needs_priming_sdk(epoch, v["e_primed"]),
        "vstake_wei": vstake,
        "dstake_wei": v["dstake_wei"],
        "vdeposit_wei": v["vdeposit_wei"],
        "vwithdrawal_wei": v["vwithdrawal_wei"],
        "projected_stake_after_prime_wei": projected,
        "crosses_threshold_on_prime": crosses_on_prime,
        "exposure_stake_wei": exposure_stake,
        "buffer_above_min_wei": vstake - min_stake,
        "scenarios": scenarios,
        "buffer_needed_1_event_wei":
            buffer_needed_wei(1, min_stake, params),
        "buffer_needed_3_events_wei":
            buffer_needed_wei(params.strikes_max, min_stake, params),
        "prime_events_in_scan": len(prime_events),
        "slash_events_in_scan": len(slash_events),
    }


def diff_alerts(prev: Snapshot, snap: Snapshot) -> list:
    """Alert conditions between two snapshots (operator alerting hook)."""
    alerts = []
    prev_by = {v.address: v for v in prev.validators}
    for state in snap.validators:
        old = prev_by.get(state.address)
        if old is None:
            continue
        if state.view["e_primed"] > old.view["e_primed"]:
            alerts.append({
                "validator": state.address, "alert": "eprimed_advanced",
                "detail": f"ePrimed {old.view['e_primed']} -> "
                          f"{state.view['e_primed']}"})
        if (old.view["vstake_wei"] < snap.min_stake_wei
                <= state.view["vstake_wei"]):
            alerts.append({
                "validator": state.address,
                "alert": "vstake_crossed_minimum",
                "detail": f"vStake crossed {snap.min_stake_wei / WEI:.0f} GEN"})
        if state.in_selectable_set and not old.in_selectable_set:
            alerts.append({
                "validator": state.address,
                "alert": "entered_selectable_set",
                "detail": "validator entered the selectable set"})
        if state.is_banned and not old.is_banned:
            alerts.append({
                "validator": state.address, "alert": "became_banned",
                "detail": "validator became banned/quarantined"})
    prev_primes = {(e["tx_hash"], e["log_index"]) for e in prev.events
                   if e["event"] == "ValidatorPrime"}
    for e in snap.events:
        if (e["event"] == "ValidatorPrime"
                and (e["tx_hash"], e["log_index"]) not in prev_primes):
            alerts.append({
                "validator": e.get("validator"),
                "alert": "new_validator_prime_event",
                "detail": f"ValidatorPrime at block {e['block_number']} "
                          f"tx {e['tx_hash']}"})
    return alerts


def analyze(snap: Snapshot, prev: Snapshot | None = None,
            params: SlashParams = DEFAULT_PARAMS) -> dict:
    assessments = [assess_validator(v, snap, params)
                   for v in snap.validators]
    levels = [a["risk_level"] for a in assessments]
    overall = ("ALARM" if "ALARM" in levels else
               "WATCH" if "WATCH" in levels else "SAFE")
    event_counts = {}
    for e in snap.events:
        event_counts[e["event"]] = event_counts.get(e["event"], 0) + 1
    return {
        "overall_risk": overall,
        "countdown": epoch_countdown(snap.epoch_start_unix,
                                     snap.epoch_min_duration,
                                     snap.block_timestamp),
        "assessments": assessments,
        "event_counts": event_counts,
        "alerts": diff_alerts(prev, snap) if prev is not None else [],
        "params": {
            "idleness_bps_per_event": params.idleness_bps_per_event,
            "bucket_cap_bps": params.bucket_cap_bps,
            "self_share_bps": params.self_share_bps,
            "delegated_share_bps": params.delegated_share_bps,
            "strikes_max": params.strikes_max,
            "ban_period_epochs": params.ban_period_epochs,
            "enact_delay_epochs": params.enact_delay_epochs,
            "exit_lock_epochs": params.exit_lock_epochs,
        },
    }


def exit_code_for(analysis: dict) -> int:
    return {"SAFE": 0, "WATCH": 1, "ALARM": 2}[analysis["overall_risk"]]


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------

def gen(wei: int) -> str:
    return f"{wei / WEI:,.3f}"


def render_report(snap: Snapshot, analysis: dict) -> str:
    cd = analysis["countdown"]
    lines = [
        "# PRIMEWATCH snapshot — Clarke staking & priming risk",
        "",
        f"- RPC: `{snap.rpc_url}` (public, read-only)",
        f"- Chain ID: {snap.chain_id} · Block: {snap.block_number} · "
        f"Block timestamp (unix): {snap.block_timestamp}",
        f"- Staking (via AddressManager): `{snap.staking_address}`",
        f"- Current epoch: {snap.current_epoch} · Minimum validator stake: "
        f"{gen(snap.min_stake_wei)} GEN",
        f"- Epoch start (unix): {snap.epoch_start_unix} · Minimum duration: "
        f"{snap.epoch_min_duration}s · Earliest next epoch (unix): "
        f"{cd['earliest_next_epoch_unix']} · Seconds to earliest next "
        f"epoch: {cd['seconds_to_earliest_next_epoch']} · "
        f"canAdvance: {str(snap.can_advance).lower()}",
        f"- Selectable validators: {snap.selectable_count} · Joined: "
        f"{snap.joined_count} · Banned records: {len(snap.banned)} · "
        f"Quarantined records: {len(snap.quarantined)}",
        f"- Overall risk: **{analysis['overall_risk']}**",
        "",
        "## Banned / quarantined validators (live)",
        "",
    ]
    if snap.banned or snap.quarantined:
        lines += ["| Validator | Until epoch | Permanent | List |",
                  "|---|---|---|---|"]
        for b in snap.banned:
            lines.append(f"| `{b['validator']}` | "
                         f"{b['until_epoch_banned']} | "
                         f"{str(b['permanently_banned']).lower()} | banned |")
        for q in snap.quarantined:
            lines.append(f"| `{q['validator']}` | "
                         f"{q['until_epoch_banned']} | "
                         f"{str(q['permanently_banned']).lower()} | "
                         "quarantined |")
    else:
        lines.append("None.")
    lines += ["", "## Validators", ""]
    for a in analysis["assessments"]:
        lines += [
            f"### `{a['address']}` — {a['risk_level']}",
            "",
            f"- Node status (operator-supplied): {a['node_status']} · "
            f"In selectable set: {str(a['in_selectable_set']).lower()} · "
            f"Banned now: {str(a['banned_now']).lower()}",
            f"- ePrimed: {a['e_primed']} (prime record serves selection "
            f"epoch {a['selection_epoch_of_prime_record']}) · "
            f"Prime window open: {str(a['prime_window_open']).lower()} · "
            f"SDK needsPriming: {str(a['needs_priming_sdk']).lower()}",
            f"- vStake: {gen(a['vstake_wei'])} GEN · dStake: "
            f"{gen(a['dstake_wei'])} GEN · vDeposit (pending): "
            f"{gen(a['vdeposit_wei'])} GEN · vWithdrawal (pending): "
            f"{gen(a['vwithdrawal_wei'])} GEN",
            f"- Projected stake after prime: "
            f"{gen(a['projected_stake_after_prime_wei'])} GEN · Crosses "
            f"minimum on prime: "
            f"{str(a['crosses_threshold_on_prime']).lower()} · Buffer "
            f"above minimum: {gen(a['buffer_above_min_wei'])} GEN",
            f"- Prime events in scan: {a['prime_events_in_scan']} · "
            f"Slash/ban events in scan: {a['slash_events_in_scan']}",
            "",
            "Risk reasons:",
            "",
        ]
        for r in a["reasons"]:
            lines.append(f"- {r}")
        lines += [
            "",
            f"Slash exposure on {gen(a['exposure_stake_wei'])} GEN "
            "(verified Clarke parameters: 100 bps/event, 1,000 bps epoch "
            "cap, self bears 80% of the rate):",
            "",
            "| Events | Bucket (bps) | Self loss (GEN) | Delegated loss "
            "(GEN) | Post-slash vStake (GEN) | Stays eligible | Re-entry "
            "needed (GEN) | Ban |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for s in a["scenarios"]:
            lines.append(
                f"| {s['events']} | {s['bucket_bps']} | "
                f"{gen(s['self_loss_wei'])} | "
                f"{gen(s['delegated_loss_wei'])} | "
                f"{gen(s['post_slash_vstake_wei'])} | "
                f"{str(s['stays_eligible']).lower()} | "
                f"{gen(s['reentry_needed_wei'])} | "
                f"{str(s['ban_triggered']).lower()} |")
        lines += [
            "",
            f"- Buffer to survive 1 event: "
            f"{gen(a['buffer_needed_1_event_wei'])} GEN · to survive a "
            f"3-strike epoch: {gen(a['buffer_needed_3_events_wei'])} GEN",
            "",
        ]
    lines += ["## Event scan", ""]
    if snap.scan_from_block is not None:
        lines.append(
            f"- Blocks {snap.scan_from_block}–{snap.scan_to_block} "
            f"({snap.scan_to_block - snap.scan_from_block + 1} blocks), "
            f"{len(snap.events)} staking events decoded")
        for name in sorted(analysis["event_counts"]):
            lines.append(f"- {name}: {analysis['event_counts'][name]}")
        interesting = [e for e in snap.events if e["event"] in (
            "ValidatorSlash", "ValidatorBannedIdleness",
            "ValidatorQuarantined", "EpochAdvance")]
        if interesting:
            lines += ["", "| Block | Event | Validator | Detail |",
                      "|---|---|---|---|"]
            for e in interesting:
                detail = ""
                if e["event"] == "ValidatorSlash":
                    detail = (f"self {gen(e['validator_slashing_wei'])} GEN, "
                              f"epoch {e['epoch']}")
                elif e["event"] == "ValidatorBannedIdleness":
                    detail = (f"banned at epoch {e['banned_at_epoch']} "
                              f"until {e['banned_until_epoch']}")
                elif e["event"] == "ValidatorQuarantined":
                    detail = f"quarantined at epoch {e['quarantined_at_epoch']}"
                elif e["event"] == "EpochAdvance":
                    detail = f"epoch {e['epoch']}"
                lines.append(f"| {e['block_number']} | {e['event']} | "
                             f"`{e.get('validator', '-')}` | {detail} |")
    else:
        lines.append("- Event scan disabled for this snapshot.")
    if analysis["alerts"]:
        lines += ["", "## Alerts vs previous snapshot", ""]
        for al in analysis["alerts"]:
            lines.append(f"- `{al['validator']}` {al['alert']}: "
                         f"{al['detail']}")
    lines += [
        "",
        "Every number above derives from public `eth_call` / `eth_getLogs` "
        "reads recorded in the accompanying JSON snapshot; re-check any "
        "value at the recorded block height. Read-only observation: no "
        "keys, no transactions. Slash parameters are the live Clarke "
        "values verified 2026-12-11 and are governance-adjustable; node "
        "status is operator-supplied input, not chain data.",
        "",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _parse_node_statuses(items: list) -> dict:
    out = {}
    for item in items or []:
        addr, _, status = item.partition("=")
        if status not in ("online", "offline", "unknown"):
            raise SystemExit(f"invalid node status in {item!r} "
                             "(online|offline|unknown)")
        out[addr.lower()] = status
    return out


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="primewatch")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_snap = sub.add_parser("snapshot", help="read chain state, write JSON")
    p_snap.add_argument("--rpc", default=DEFAULT_RPC)
    p_snap.add_argument("--validators", required=True,
                        help="comma-separated validator addresses")
    p_snap.add_argument("--scan-blocks", type=int, default=2000)
    p_snap.add_argument("--node-status", action="append", default=[],
                        help="address=online|offline|unknown (repeatable)")
    p_snap.add_argument("--prev", help="previous snapshot JSON for alerts")
    p_snap.add_argument("--out", required=True)
    p_snap.add_argument("--report-out")

    p_rep = sub.add_parser("report", help="render report from saved JSON")
    p_rep.add_argument("--in", dest="in_path", required=True)
    p_rep.add_argument("--prev")
    p_rep.add_argument("--out", required=True)

    p_risk = sub.add_parser("risk", help="offline slash-exposure calculator")
    p_risk.add_argument("--stake", type=float, required=True,
                        help="self-stake in GEN")
    p_risk.add_argument("--dstake", type=float, default=0.0,
                        help="delegated stake in GEN")
    p_risk.add_argument("--min-stake", type=float, default=42000.0)

    args = parser.parse_args(argv)

    if args.cmd == "risk":
        vstake = int(args.stake * WEI)
        dstake = int(args.dstake * WEI)
        min_stake = int(args.min_stake * WEI)
        out = {
            "vstake_gen": args.stake,
            "dstake_gen": args.dstake,
            "min_stake_gen": args.min_stake,
            "scenarios": [
                {k: (v / WEI if k.endswith("_wei") else v)
                 for k, v in slash_scenario(vstake, dstake, n,
                                            min_stake).items()}
                for n in (1, 2, 3, 5, 10)],
            "buffer_needed_1_event_gen":
                buffer_needed_wei(1, min_stake) / WEI,
            "buffer_needed_3_events_gen":
                buffer_needed_wei(3, min_stake) / WEI,
            "strikes_to_quarantine_from_0": strikes_to_quarantine(0),
        }
        print(json.dumps(out, indent=1))
        return 0

    prev = None
    if getattr(args, "prev", None):
        with open(args.prev, encoding="utf-8") as fh:
            prev = Snapshot.from_dict(json.load(fh))

    if args.cmd == "snapshot":
        validators = [a.strip().lower()
                      for a in args.validators.split(",") if a.strip()]
        transport = RequestsTransport(args.rpc)
        try:
            snap = take_snapshot(
                transport, validators, scan_blocks=args.scan_blocks,
                node_statuses=_parse_node_statuses(args.node_status))
        except RpcError as exc:
            print(f"RPC error: {exc}", file=sys.stderr)
            return 2
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(snap.to_dict(), fh, indent=1)
        analysis = analyze(snap, prev)
        print(json.dumps({
            "overall_risk": analysis["overall_risk"],
            "epoch": snap.current_epoch,
            "block": snap.block_number,
            "event_counts": analysis["event_counts"],
            "alerts": analysis["alerts"],
            "validators": [
                {"address": a["address"], "risk": a["risk_level"],
                 "reasons": a["reasons"]}
                for a in analysis["assessments"]],
        }, indent=1))
        if args.report_out:
            with open(args.report_out, "w", encoding="utf-8") as fh:
                fh.write(render_report(snap, analysis))
        return exit_code_for(analysis)

    with open(args.in_path, encoding="utf-8") as fh:
        snap = Snapshot.from_dict(json.load(fh))
    analysis = analyze(snap, prev)
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(render_report(snap, analysis))
    return exit_code_for(analysis)


if __name__ == "__main__":
    raise SystemExit(main())
