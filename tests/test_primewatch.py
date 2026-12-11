#!/usr/bin/env python3
"""Unit tests for PRIMEWATCH. No network: transports are fakes."""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import primewatch as pw

GEN = pw.WEI
MIN_STAKE = 42_000 * GEN
GAUCON = "0xfd24f8a2374ee17c771ab5cbadbcf03776bd1f04"


def word(value: int) -> str:
    return format(value, "064x")


def addr_word(address: str) -> str:
    return address[2:].rjust(64, "0")


def view_hex(e_banned=0, e_primed=2, vstake=1 * GEN, vshares=1 * GEN,
             dstake=0, dshares=0, vdeposit=42_000 * GEN, vwithdrawal=0,
             rewards=0):
    return "0x" + "".join(word(x) for x in (
        e_banned, e_primed, vstake, vshares, dstake, dshares, vdeposit,
        vwithdrawal, rewards))


def make_state(**overrides):
    view = {
        "e_banned": 0, "e_primed": 2, "vstake_wei": 1 * GEN,
        "vshares": 1 * GEN, "dstake_wei": 0, "dshares": 0,
        "vdeposit_wei": 42_000 * GEN, "vwithdrawal_wei": 0,
        "has_unclaimed_rewards": False,
    }
    view.update(overrides.pop("view", {}))
    base = dict(
        address=GAUCON, view=view, pending_deposit_wei=42_000 * GEN,
        pending_withdrawal_wei=0, is_banned=False,
        in_selectable_set=False, node_status="unknown",
    )
    base.update(overrides)
    return pw.ValidatorState(**base)


def make_snap(epoch=2, validators=None, events=None):
    return pw.Snapshot(
        rpc_url=pw.DEFAULT_RPC, chain_id=4221,
        staking_address=pw.EXPECTED_STAKING, observed_at_unix=1_796_900_000,
        block_number=956_217, block_timestamp=1_796_900_000,
        current_epoch=epoch, min_stake_wei=MIN_STAKE,
        epoch_min_duration=86_400, epoch_start_unix=1_796_907_937,
        can_advance=False, selectable_count=48, joined_count=107,
        banned=[], quarantined=[], validators=validators or [],
        events=events or [], scan_from_block=954_218,
        scan_to_block=956_217,
    )


class KeccakTests(unittest.TestCase):
    def test_empty_vector(self):
        self.assertEqual(
            pw.keccak256(b"").hex(),
            "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470")

    def test_abc_vector(self):
        self.assertEqual(
            pw.keccak256(b"abc").hex(),
            "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45")

    def test_selector_transfer(self):
        self.assertEqual(pw.selector("transfer(address,uint256)"),
                         "0xa9059cbb")

    def test_event_topic_transfer(self):
        self.assertEqual(
            pw.event_topic("Transfer(address,address,uint256)"),
            "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef")

    def test_prime_topic_matches_live_derivation(self):
        self.assertEqual(
            pw.EVENT_TOPICS["ValidatorPrime"],
            "0x83a4d1d5fed63cb49275488e05bc88ce0504f7542a75a6568e8922cbbe777505")

    def test_long_input_multiblock(self):
        digest = pw.keccak256(b"x" * 500)
        self.assertEqual(len(digest), 32)
        self.assertNotEqual(digest, pw.keccak256(b"x" * 499))


class SlashMathTests(unittest.TestCase):
    def test_one_event_self_loss_336_gen(self):
        loss = pw.slash_loss_wei(42_001 * GEN, 1, 8000)
        self.assertAlmostEqual(loss / GEN, 336.008, places=3)

    def test_three_events_1008_gen(self):
        loss = pw.slash_loss_wei(42_001 * GEN, 3, 8000)
        self.assertAlmostEqual(loss / GEN, 1008.024, places=3)

    def test_bucket_cap_at_1000_bps(self):
        self.assertEqual(pw.bucket_bps(10), 1000)
        self.assertEqual(pw.bucket_bps(25), 1000)
        loss = pw.slash_loss_wei(42_001 * GEN, 25, 8000)
        self.assertAlmostEqual(loss / GEN, 3360.08, places=2)

    def test_zero_events_no_loss(self):
        self.assertEqual(pw.slash_loss_wei(42_001 * GEN, 0, 8000), 0)

    def test_negative_events_rejected(self):
        with self.assertRaises(ValueError):
            pw.bucket_bps(-1)

    def test_delegated_share_does_not_shift_to_self(self):
        scenario = pw.slash_scenario(42_001 * GEN, 0, 1, MIN_STAKE)
        self.assertEqual(scenario["delegated_loss_wei"], 0)
        self.assertAlmostEqual(scenario["self_loss_wei"] / GEN, 336.008,
                               places=3)

    def test_delegated_pool_bears_its_share(self):
        scenario = pw.slash_scenario(42_001 * GEN, 10_000 * GEN, 1,
                                     MIN_STAKE)
        self.assertAlmostEqual(scenario["delegated_loss_wei"] / GEN, 20.0,
                               places=3)

    def test_one_strike_drops_below_minimum(self):
        scenario = pw.slash_scenario(42_001 * GEN, 0, 1, MIN_STAKE)
        self.assertFalse(scenario["stays_eligible"])
        self.assertAlmostEqual(scenario["post_slash_vstake_wei"] / GEN,
                               41_664.992, places=3)

    def test_reentry_after_one_strike_about_335(self):
        scenario = pw.slash_scenario(42_001 * GEN, 0, 1, MIN_STAKE)
        self.assertAlmostEqual(scenario["reentry_needed_wei"] / GEN,
                               335.008, places=3)

    def test_reentry_after_three_strikes_about_1007(self):
        scenario = pw.slash_scenario(42_001 * GEN, 0, 3, MIN_STAKE)
        self.assertAlmostEqual(scenario["reentry_needed_wei"] / GEN,
                               1007.024, places=3)
        self.assertTrue(scenario["ban_triggered"])

    def test_two_strikes_no_ban(self):
        scenario = pw.slash_scenario(42_001 * GEN, 0, 2, MIN_STAKE)
        self.assertFalse(scenario["ban_triggered"])

    def test_buffer_needed_one_event_42339(self):
        needed = pw.buffer_needed_wei(1, MIN_STAKE)
        self.assertAlmostEqual(needed / GEN, 42338.71, places=2)
        self.assertGreaterEqual(
            pw.slash_scenario(needed, 0, 1, MIN_STAKE)["post_slash_vstake_wei"],
            MIN_STAKE)

    def test_buffer_needed_three_events_43033(self):
        needed = pw.buffer_needed_wei(3, MIN_STAKE)
        self.assertAlmostEqual(needed / GEN, 43032.79, places=2)
        self.assertGreaterEqual(
            pw.slash_scenario(needed, 0, 3, MIN_STAKE)["post_slash_vstake_wei"],
            MIN_STAKE)

    def test_strikes_to_quarantine(self):
        self.assertEqual(pw.strikes_to_quarantine(0), 3)
        self.assertEqual(pw.strikes_to_quarantine(2), 1)
        self.assertEqual(pw.strikes_to_quarantine(3), 0)
        self.assertEqual(pw.strikes_to_quarantine(7), 0)


class EpochLogicTests(unittest.TestCase):
    def test_prime_record_serves_next_epoch(self):
        self.assertEqual(pw.selection_epoch_of_prime(2), 3)
        self.assertEqual(pw.selection_epoch_of_prime(3), 4)

    def test_prime_window_opens_epoch_after_deposit(self):
        # Deposit in epoch 2, ePrimed 2: window closed in epoch 2...
        self.assertFalse(pw.prime_window_open(2, 2))
        # ...open in epoch 3, pricing the deposit for selection epoch 4.
        self.assertTrue(pw.prime_window_open(3, 2))

    def test_sdk_flag_misleading_in_decisive_epoch(self):
        self.assertFalse(pw.needs_priming_sdk(3, 2))
        self.assertTrue(pw.prime_window_open(3, 2))
        self.assertTrue(pw.needs_priming_sdk(4, 2))

    def test_countdown_before_boundary(self):
        cd = pw.epoch_countdown(1_796_907_937, 86_400, 1_796_900_000)
        self.assertEqual(cd["earliest_next_epoch_unix"], 1_796_994_337)
        self.assertGreater(cd["seconds_to_earliest_next_epoch"], 0)
        self.assertFalse(cd["min_duration_elapsed"])

    def test_countdown_after_boundary_clamps_zero(self):
        cd = pw.epoch_countdown(1_796_907_937, 86_400, 1_797_000_000)
        self.assertEqual(cd["seconds_to_earliest_next_epoch"], 0)
        self.assertTrue(cd["min_duration_elapsed"])


class AbiDecodeTests(unittest.TestCase):
    def test_validator_view(self):
        view = pw.decode_validator_view(view_hex())
        self.assertEqual(view["e_primed"], 2)
        self.assertEqual(view["vstake_wei"], 1 * GEN)
        self.assertEqual(view["vdeposit_wei"], 42_000 * GEN)
        self.assertFalse(view["has_unclaimed_rewards"])

    def test_validator_view_short_rejected(self):
        with self.assertRaises(ValueError):
            pw.decode_validator_view("0x" + word(1))

    def test_address_array(self):
        a, b = "0x" + "11" * 20, "0x" + "22" * 20
        data = "0x" + word(32) + word(2) + addr_word(a) + addr_word(b)
        self.assertEqual(pw.decode_address_array(data), [a, b])

    def test_banned_list(self):
        v = "0x0c1200dedb4b2663a9ff082effc7183ba652d261"
        data = "0x" + word(32) + word(1) + addr_word(v) + word(4) + word(0)
        out = pw.decode_banned_list(data)
        self.assertEqual(out, [{"validator": v, "until_epoch_banned": 4,
                                "permanently_banned": False}])

    def test_encode_address_arg_validation(self):
        self.assertEqual(len(pw.encode_address_arg(GAUCON)), 64)
        with self.assertRaises(ValueError):
            pw.encode_address_arg("0x1234")


class EventDecodeTests(unittest.TestCase):
    def _log(self, name, data_words, block=956_000):
        return {"topics": [pw.EVENT_TOPICS[name]],
                "data": "0x" + "".join(word(x) for x in data_words),
                "blockNumber": hex(block), "transactionHash": "0xabc",
                "logIndex": "0x1"}

    def test_prime_event(self):
        log = self._log("ValidatorPrime",
                        [int(GAUCON, 16), 3, 10, 20, 30, 40])
        ev = pw.decode_event(log)
        self.assertEqual(ev["event"], "ValidatorPrime")
        self.assertEqual(ev["validator"], GAUCON)
        self.assertEqual(ev["epoch"], 3)
        self.assertFalse(ev["system_prime"])

    def test_system_prime_event_zero_validator(self):
        # Live-observed at Clarke block 954836 (validatorJoin tx): the
        # join flow emits ValidatorPrime with validator = address(0).
        log = self._log("ValidatorPrime", [0, 2, 0, 0, 0, 0])
        ev = pw.decode_event(log)
        self.assertTrue(ev["system_prime"])
        self.assertEqual(ev["epoch"], 2)

    def test_slash_event(self):
        log = self._log("ValidatorSlash",
                        [int(GAUCON, 16), 336 * GEN, 0, 2])
        ev = pw.decode_event(log)
        self.assertEqual(ev["validator_slashing_wei"], 336 * GEN)
        self.assertEqual(ev["epoch"], 2)

    def test_banned_idleness_event(self):
        log = self._log("ValidatorBannedIdleness",
                        [int(GAUCON, 16), 12345, 2, 4])
        ev = pw.decode_event(log)
        self.assertEqual(ev["banned_at_epoch"], 2)
        self.assertEqual(ev["banned_until_epoch"], 4)
        self.assertEqual(ev["tx_id"], "0x" + format(12345, "064x"))

    def test_unknown_topic_ignored(self):
        log = {"topics": ["0x" + "00" * 32], "data": "0x",
               "blockNumber": "0x1", "transactionHash": "0x0",
               "logIndex": "0x0"}
        self.assertIsNone(pw.decode_event(log))


class RiskAssessmentTests(unittest.TestCase):
    def test_gaucon_epoch2_is_watch(self):
        snap = make_snap(epoch=2, validators=[make_state()])
        a = pw.assess_validator(snap.validators[0], snap)
        self.assertEqual(a["risk_level"], "WATCH")
        self.assertTrue(a["crosses_threshold_on_prime"])
        self.assertFalse(a["prime_window_open"])
        self.assertEqual(a["projected_stake_after_prime_wei"],
                         42_001 * GEN)

    def test_gaucon_epoch3_offline_is_alarm(self):
        state = make_state(node_status="offline")
        snap = make_snap(epoch=3, validators=[state])
        a = pw.assess_validator(state, snap)
        self.assertEqual(a["risk_level"], "ALARM")
        self.assertTrue(a["prime_window_open"])
        self.assertFalse(a["needs_priming_sdk"])

    def test_gaucon_epoch3_online_is_watch_not_alarm(self):
        state = make_state(node_status="online")
        snap = make_snap(epoch=3, validators=[state])
        a = pw.assess_validator(state, snap)
        self.assertEqual(a["risk_level"], "WATCH")

    def test_banned_validator_is_alarm(self):
        state = make_state(
            view={"vstake_wei": 42_050 * GEN, "vdeposit_wei": 0},
            is_banned=True,
            banned_record={"validator": GAUCON, "until_epoch_banned": 4,
                           "permanently_banned": False})
        snap = make_snap(epoch=2, validators=[state])
        a = pw.assess_validator(state, snap)
        self.assertEqual(a["risk_level"], "ALARM")
        self.assertTrue(a["banned_now"])

    def test_selectable_offline_is_alarm(self):
        state = make_state(
            view={"vstake_wei": 42_500 * GEN, "vdeposit_wei": 0,
                  "e_primed": 1},
            in_selectable_set=True, node_status="offline")
        snap = make_snap(epoch=2, validators=[state])
        a = pw.assess_validator(state, snap)
        self.assertEqual(a["risk_level"], "ALARM")

    def test_thin_buffer_is_watch(self):
        state = make_state(
            view={"vstake_wei": 42_100 * GEN, "vdeposit_wei": 0,
                  "e_primed": 1},
            in_selectable_set=True, node_status="online")
        snap = make_snap(epoch=2, validators=[state])
        a = pw.assess_validator(state, snap)
        self.assertEqual(a["risk_level"], "WATCH")

    def test_healthy_validator_is_safe(self):
        state = make_state(
            view={"vstake_wei": 50_000 * GEN, "vdeposit_wei": 0,
                  "e_primed": 1},
            in_selectable_set=True, node_status="online")
        snap = make_snap(epoch=2, validators=[state])
        a = pw.assess_validator(state, snap)
        self.assertEqual(a["risk_level"], "SAFE")

    def test_exposure_uses_projected_stake_when_crossing(self):
        snap = make_snap(epoch=2, validators=[make_state()])
        a = pw.assess_validator(snap.validators[0], snap)
        self.assertEqual(a["exposure_stake_wei"], 42_001 * GEN)
        self.assertAlmostEqual(a["scenarios"][0]["self_loss_wei"] / GEN,
                               336.008, places=3)

    def test_slash_event_in_scan_raises_watch(self):
        state = make_state(
            view={"vstake_wei": 50_000 * GEN, "vdeposit_wei": 0,
                  "e_primed": 1},
            in_selectable_set=True, node_status="online")
        events = [{"event": "ValidatorSlash", "validator": GAUCON,
                   "block_number": 956_100, "log_index": 0,
                   "tx_hash": "0x1", "validator_slashing_wei": 1,
                   "delegator_slashing_wei": 0, "epoch": 1}]
        snap = make_snap(epoch=2, validators=[state], events=events)
        a = pw.assess_validator(state, snap)
        self.assertEqual(a["risk_level"], "WATCH")
        self.assertEqual(a["slash_events_in_scan"], 1)


class AlertDiffTests(unittest.TestCase):
    def test_eprimed_advanced_alert(self):
        prev = make_snap(epoch=2, validators=[make_state()])
        cur_state = make_state(view={"e_primed": 3,
                                     "vstake_wei": 42_001 * GEN,
                                     "vdeposit_wei": 0},
                               in_selectable_set=True)
        cur = make_snap(epoch=3, validators=[cur_state])
        alerts = pw.diff_alerts(prev, cur)
        kinds = {a["alert"] for a in alerts}
        self.assertIn("eprimed_advanced", kinds)
        self.assertIn("vstake_crossed_minimum", kinds)
        self.assertIn("entered_selectable_set", kinds)

    def test_new_prime_event_alert(self):
        prev = make_snap(epoch=2, validators=[make_state()], events=[])
        events = [{"event": "ValidatorPrime", "validator": GAUCON,
                   "block_number": 956_500, "log_index": 2,
                   "tx_hash": "0xfeed", "epoch": 3}]
        cur = make_snap(epoch=3, validators=[make_state()], events=events)
        alerts = pw.diff_alerts(prev, cur)
        self.assertIn("new_validator_prime_event",
                      {a["alert"] for a in alerts})

    def test_no_change_no_alerts(self):
        prev = make_snap(epoch=2, validators=[make_state()])
        cur = make_snap(epoch=2, validators=[make_state()])
        self.assertEqual(pw.diff_alerts(prev, cur), [])


class FakeTransport:
    url = "fake://rpc"

    def __init__(self, fail_first=False):
        self.fail_first = fail_first
        self.calls = 0

    def call(self, method, params=None):
        self.calls += 1
        if method == "eth_chainId":
            return hex(4221)
        if method == "eth_call":
            data = params[0]["data"]
            if data.startswith(pw.selector("getAddress(string)")):
                return "0x" + addr_word(pw.EXPECTED_STAKING)
            raise AssertionError(f"unexpected eth_call {data[:10]}")
        if method == "eth_getBlockByNumber":
            return {"number": hex(956_217),
                    "timestamp": hex(1_796_900_000)}
        if method == "eth_getLogs":
            return []
        raise AssertionError(method)

    def batch(self, requests_list):
        out = []
        for method, params in requests_list:
            data = params[0]["data"]
            sel = data[:10]
            if sel == pw.selector("epoch()"):
                out.append("0x" + word(2))
            elif sel == pw.selector("validatorMinStake()"):
                out.append("0x" + word(MIN_STAKE))
            elif sel == pw.selector("epochMinDuration()"):
                out.append("0x" + word(86_400))
            elif sel == pw.selector("canAdvance()"):
                out.append("0x" + word(0))
            elif sel == pw.selector("selectableValidators()"):
                other = "0x" + "33" * 20
                out.append("0x" + word(32) + word(1) + addr_word(other))
            elif sel == pw.selector("validatorsJoinedCount()"):
                out.append("0x" + word(107))
            elif sel == pw.selector(
                    "getAllBannedValidators(uint256,uint256)"):
                out.append("0x" + word(32) + word(0))
            elif sel == pw.selector(
                    "getAllQuarantinedValidators(uint256,uint256)"):
                out.append("0x" + word(32) + word(0))
            elif sel in (pw.selector("epochEven()"),
                         pw.selector("epochOdd()")):
                out.append("0x" + word(1_796_907_937) + word(0) * 10)
            elif sel == pw.selector("validatorView(address)"):
                out.append(view_hex())
            elif sel == pw.selector("getPendingValidatorDeposits(address)"):
                out.append("0x" + word(42_000 * GEN))
            elif sel == pw.selector(
                    "getPendingValidatorWithdrawals(address)"):
                out.append("0x" + word(0))
            elif sel == pw.selector("isValidatorBanned(address)"):
                out.append("0x" + word(0))
            else:
                raise AssertionError(f"unexpected selector {sel}")
        return out


class SnapshotTests(unittest.TestCase):
    def test_take_snapshot_with_fake_transport(self):
        snap = pw.take_snapshot(FakeTransport(), [GAUCON],
                                scan_blocks=100,
                                node_statuses={GAUCON: "offline"})
        self.assertEqual(snap.current_epoch, 2)
        self.assertEqual(snap.staking_address.lower(),
                         pw.EXPECTED_STAKING.lower())
        self.assertEqual(len(snap.validators), 1)
        self.assertEqual(snap.validators[0].node_status, "offline")
        self.assertEqual(snap.scan_from_block, 956_217 - 99)
        analysis = pw.analyze(snap)
        self.assertEqual(analysis["overall_risk"], "WATCH")
        self.assertEqual(pw.exit_code_for(analysis), 1)

    def test_snapshot_json_round_trip(self):
        snap = pw.take_snapshot(FakeTransport(), [GAUCON], scan_blocks=0)
        restored = pw.Snapshot.from_dict(json.loads(json.dumps(
            snap.to_dict())))
        self.assertEqual(restored.validators[0].view["e_primed"], 2)
        self.assertEqual(restored.block_number, snap.block_number)

    def test_report_contains_key_numbers(self):
        snap = pw.take_snapshot(FakeTransport(), [GAUCON], scan_blocks=0,
                                node_statuses={GAUCON: "offline"})
        report = pw.render_report(snap, pw.analyze(snap))
        self.assertIn("336.008", report)
        self.assertIn("42,001.000", report)
        self.assertIn("WATCH", report)
        self.assertIn(GAUCON, report)


class CliTests(unittest.TestCase):
    def test_risk_subcommand(self):
        self.assertEqual(pw.main(["risk", "--stake", "42001"]), 0)

    def test_node_status_parsing(self):
        out = pw._parse_node_statuses([f"{GAUCON}=offline"])
        self.assertEqual(out[GAUCON], "offline")
        with self.assertRaises(SystemExit):
            pw._parse_node_statuses([f"{GAUCON}=sleeping"])


if __name__ == "__main__":
    unittest.main()
