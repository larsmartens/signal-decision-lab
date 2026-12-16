"""Paper replay: fills, costs, exits and risk limits; a model judge can only veto."""
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
import json
import unittest

from signal_lab.engine import Policy
from signal_lab.models import Bar, Evidence, Signal
from signal_lab.replay import run_replay


T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
FREE = Policy(fee_bps=0, slippage_bps=0)
SIGNAL = Signal("s1", "video-1", "BTCUSDT", "long", "conditional", "close_above", 100, 90, 140, 60, 1440,
                T0, T0 + timedelta(days=1), (Evidence("s1", "BTC closes above 100; stop 90; target 140."),),
                reviewed=True)


def signal(**changes):
    return replace(SIGNAL, **changes)


def bar(index=0, open=100, high=102, low=99, close=101):
    return Bar("BTCUSDT", T0 + timedelta(hours=index), T0 + timedelta(hours=index + 1), open, high, low, close)


def iso(hours):
    return (T0 + timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def judgment(value="buy", **changes):
    probabilities = {"buy": .005, "sell": .005, "hold": .005, value: .99}
    return {"value": value, "confidence": .99, "abstained": False, "calibrated": True,
            "probabilities": probabilities, **changes}


def jev_judgment(**changes):
    return judgment(**{"confidence": .8, "probabilities": {"buy": .8, "sell": .1, "hold": .1}, "calibrated": False,
                       "provider": "typesafe", "model": "jev-1.14.0", "provider_confidence": .7,
                       "probability_source": "jev_model",
                       "calibration_source": "provider_claim_not_locally_validated", **changes})


def policy_hold(error_code, model_decision=None):
    return judgment("hold", confidence=0.0, calibrated=False, abstained=True,
                    probabilities={"buy": 0.0, "sell": 0.0, "hold": 1.0}, probability_source="fail_closed_policy",
                    error_code=error_code, model_decision=model_decision)


def judged(answer):
    return run_replay([SIGNAL], [bar(), bar(1)], judge=lambda *_: answer)


class FillAndCostTests(unittest.TestCase):
    def test_decision_at_close_fills_next_open_and_charges_both_legs(self):
        result = run_replay([SIGNAL], [bar(), bar(1, 102, 141, 101, 140)])
        trade = result["trades"][0]
        self.assertEqual(trade["entry_time"], iso(1))
        self.assertAlmostEqual(trade["entry_price"], 102 * 1.0002)
        self.assertAlmostEqual(trade["exit_price"], 140 * .9998)
        self.assertAlmostEqual(trade["fees"], (trade["entry_price"] + trade["exit_price"]) * trade["quantity"] * .0005)
        self.assertAlmostEqual(trade["net_pnl"], trade["gross_pnl"] - trade["fees"])
        self.assertAlmostEqual(result["summary"]["final_equity"], 10_000 + trade["net_pnl"])

    def test_short_trade_profits_when_price_falls_after_costs(self):
        short = signal(side="short", trigger="close_below", level=102, stop=112, target=70)
        trade = run_replay([short], [bar(), bar(1, 100, 101, 69, 72)], Policy(allow_short=True))["trades"][0]
        self.assertAlmostEqual(trade["entry_price"], 100 * .9998)
        self.assertAlmostEqual(trade["exit_price"], 70 * 1.0002)
        self.assertGreater(trade["net_pnl"], 0)

    def test_stopped_trade_loses_exactly_the_risk_budget_including_costs(self):
        result = run_replay([SIGNAL], [bar(), bar(1, 101, 102, 89, 92)])
        self.assertAlmostEqual(result["trades"][0]["net_pnl"], -25, places=9)

    def test_exposure_cap_limits_a_tight_stop(self):
        policy = replace(FREE, risk_fraction=.5, max_exposure_fraction=.2)
        result = run_replay([signal(stop=99, target=200)], [bar(), bar(1, 101, 102, 100, 101)], policy)
        self.assertLessEqual(next(e for e in result["events"] if e["type"] == "entry")["notional"], 2_000)

    def test_future_prices_cannot_change_the_entry_decision(self):
        down = run_replay([SIGNAL], [bar(), bar(1, 102, 103, 91, 95)], FREE)
        up = run_replay([SIGNAL], [bar(), bar(1, 102, 145, 101, 144)], FREE)
        self.assertEqual(down["events"][:2], up["events"][:2])


class ExitTests(unittest.TestCase):
    def exit_of(self, *later):
        return run_replay([SIGNAL], [bar(), *later], FREE)["trades"][0]

    def test_stop_wins_when_stop_and_target_share_a_bar(self):
        trade = self.exit_of(bar(1, 101, 150, 80, 120))
        self.assertEqual((trade["exit_reason"], trade["exit_price"]), ("stop_before_target", 90))

    def test_gap_through_stop_fills_at_the_worse_open(self):
        trade = self.exit_of(bar(1, 101, 102, 99, 100), bar(2, 75, 80, 70, 78))
        self.assertEqual((trade["exit_reason"], trade["exit_price"]), ("stop_gap", 75))

    def test_gap_through_target_fills_at_the_target_not_the_better_open(self):
        trade = self.exit_of(bar(1), bar(2, 145, 150, 80, 85))
        self.assertEqual((trade["exit_reason"], trade["exit_price"]), ("target_gap", 140))

    def test_expiry_exits_at_the_first_open_at_or_after_the_deadline(self):
        s = signal(expires_at=T0 + timedelta(minutes=150), horizon_minutes=150)
        trade = run_replay([s], [bar(), bar(1), bar(2), bar(3)], FREE)["trades"][0]
        self.assertEqual((trade["exit_reason"], trade["exit_time"]), ("expired", iso(3)))

    def test_stopped_signal_is_not_entered_again(self):
        result = run_replay([SIGNAL], [bar(), bar(1, 101, 103, 89, 92), bar(2), bar(3)], FREE)
        self.assertEqual(result["summary"]["entries"], 1)


class OrderGuardTests(unittest.TestCase):
    def assert_cancelled(self, result, reason):
        self.assertEqual(result["summary"]["entries"], 0)
        self.assertEqual(result["events"][-1]["reasons"], [reason])

    def test_gap_beyond_target_cancels_the_order_even_when_the_model_agreed(self):
        result = run_replay([SIGNAL], [bar(), bar(1, 150, 155, 145, 151)], FREE, judge=lambda *_: jev_judgment())
        self.assert_cancelled(result, "entry_gap_outside_bracket")

    def test_reward_risk_is_rechecked_at_the_fill_price(self):
        self.assert_cancelled(run_replay([SIGNAL], [bar(), bar(1, 125, 130, 120, 126)], FREE),
                              "fill_reward_risk_too_low")
        # A fill at 110 gives reward 30 against risk 20, exactly the 1.5 minimum, which is allowed.
        self.assertEqual(run_replay([SIGNAL], [bar(), bar(1, 110, 111, 109, 110)], FREE)["summary"]["entries"], 1)

    def test_missing_next_bar_cancels_instead_of_chasing(self):
        self.assert_cancelled(run_replay([SIGNAL], [bar(), bar(3)], FREE), "noncontiguous_next_bar")

    def test_order_still_pending_at_end_of_data_is_reported_unfilled(self):
        result = run_replay([SIGNAL], [bar()], FREE)
        self.assertEqual(result["summary"]["entries"], 0)
        self.assertEqual((result["events"][-1]["type"], result["events"][-1]["reasons"]), ("order_unfilled", ["end_of_data"]))

    def test_no_second_entry_while_a_position_is_open(self):
        result = run_replay([SIGNAL, signal(id="s2")], [bar(), bar(1), bar(2)], FREE)
        self.assertEqual(result["summary"]["entries"], 1)

    def test_opposing_signals_on_the_same_bar_both_abstain(self):
        short = signal(id="s2", side="short", trigger="close_below", level=110, stop=150, target=20)
        result = run_replay([SIGNAL, short], [bar(), bar(1)], replace(FREE, allow_short=True))
        self.assertEqual((result["summary"]["entries"], result["summary"]["rejected_signals"]), (0, 2))

    def test_inputs_that_could_duplicate_or_reorder_trades_fail_loud(self):
        for name, signals, bars in (("duplicate id", [SIGNAL, SIGNAL], [bar()]),
                                    ("unsorted bars", [SIGNAL], [bar(1), bar(0)]),
                                    ("two assets", [SIGNAL], [bar(), replace(bar(1), asset="ETHUSDT")])):
            with self.subTest(name), self.assertRaises(ValueError):
                run_replay(signals, bars)


class EventLogTests(unittest.TestCase):
    def test_future_signal_leaves_no_trace_and_is_not_judged(self):
        result = run_replay([signal(available_at=T0 + timedelta(hours=4))], [bar(), bar(1)],
                            judge=lambda *_: self.fail("future signal reached the judge"))
        self.assertEqual(result["events"], [])

    def test_rejected_signal_is_logged_with_its_reasons_and_not_judged(self):
        result = run_replay([signal(stop=None)], [bar(), bar(1)], judge=lambda *_: self.fail("judged"))
        self.assertEqual(result["events"][0]["type"], "signal_rejected")
        self.assertIn("stop_missing", result["events"][0]["reasons"])

    def test_waiting_signal_is_logged_once_per_reason(self):
        result = run_replay([signal(level=110)], [bar(), bar(1)], FREE)
        self.assertEqual([(e["type"], e["reasons"]) for e in result["events"]], [("signal_waiting", ["trigger_not_met"])])


class DrawdownTests(unittest.TestCase):
    POLICY = replace(FREE, risk_fraction=.5, max_drawdown_fraction=.05)
    WIDE = signal(level=99, stop=50, target=220)

    def test_halt_liquidates_at_the_next_open_and_blocks_later_entries(self):
        later = replace(self.WIDE, id="s2", available_at=T0 + timedelta(hours=2))
        bars = [bar(close=100), bar(1, 100, 101, 89, 90), bar(2, 70, 101, 60, 100), bar(3, 100, 101, 99, 100),
                bar(4, 100, 101, 99, 100)]
        result = run_replay([self.WIDE, later], bars, self.POLICY)
        trade = result["trades"][0]
        self.assertEqual((trade["exit_reason"], trade["exit_price"], trade["exit_time"]), ("max_drawdown", 70, iso(2)))
        self.assertEqual(trade["net_pnl"], -3000)
        self.assertEqual(result["summary"]["entries"], 1)

    def test_drawdown_is_measured_from_the_equity_peak(self):
        first = signal(level=99, stop=90, target=120)
        second = replace(self.WIDE, id="s2", available_at=T0 + timedelta(hours=3))
        bars = [bar(close=100), bar(1, 100, 121, 99, 120), bar(2, 120, 121, 99, 100), bar(3, 100, 101, 95, 95.5)]
        summary = run_replay([first, second], bars, self.POLICY)["summary"]
        # +2,000 on the first trade, then 120 units lose 540: 4.5 % of the 12,000 peak.
        self.assertAlmostEqual(summary["max_drawdown_pct"], 4.5)
        self.assertFalse(summary["halted"])

    def test_end_of_data_keeps_the_position_open_without_a_fictitious_exit(self):
        result = run_replay([self.WIDE], [bar(close=100), bar(1, 100, 101, 89, 90)], self.POLICY)
        self.assertTrue(result["summary"]["halted"])
        self.assertEqual(result["trades"], [])
        self.assertLess(result["open_position"]["unrealized_pnl"], 0)
        self.assertEqual(result["events"][-1]["type"], "risk_exit_unfilled")


class ModelJudgeTests(unittest.TestCase):
    def test_judge_sees_only_the_completed_decision_bar_and_may_approve(self):
        seen = []

        def judge(s, b):
            seen.append(b.close_time)
            with self.assertRaises(FrozenInstanceError):
                b.close = 999
            return judgment()

        result = run_replay([SIGNAL], [bar(), bar(1, 102, 141, 101, 140)], judge=judge)
        self.assertEqual(seen, [T0 + timedelta(hours=1)])
        self.assertEqual((result["summary"]["entries"], result["summary"]["model_calls"]), (1, 1))

    def test_anything_but_a_valid_confident_agreeing_answer_vetoes_the_entry(self):
        answers = {
            "abstained": judgment(abstained=True),
            "uncalibrated": judgment(calibrated=False),
            "hold": judgment("hold"),
            "low confidence": judgment(confidence=.5, probabilities={"buy": .5, "sell": .3, "hold": .2}),
            "confidence differs from probability": judgment(confidence=.8),
            "probabilities do not sum to one": judgment(probabilities={"buy": .99, "sell": .5, "hold": .5}),
            "non-boolean calibration flag": judgment(calibrated="true"),
            "non-finite probability": judgment(probabilities={"buy": float("nan"), "sell": 0, "hold": 0}),
            "unpinned Jev model": jev_judgment(model="jev-latest"),
            "provider score cannot lift the gate": jev_judgment(confidence=.75, provider_confidence=.99,
                                                                probabilities={"buy": .75, "sell": .125, "hold": .125}),
        }
        for name, answer in answers.items():
            with self.subTest(name):
                result = judged(answer)
                self.assertEqual(result["summary"]["entries"], 0)
                json.dumps(result, allow_nan=False)

    def test_judge_failure_is_a_veto_and_its_text_is_not_recorded(self):
        def broken(*_):
            raise RuntimeError("secret=do-not-copy")

        result = run_replay([SIGNAL], [bar(), bar(1)], judge=broken)
        self.assertEqual(result["summary"]["entries"], 0)
        self.assertNotIn("do-not-copy", json.dumps(result))

    def test_jev_experiment_records_both_scores_and_its_uncalibrated_status(self):
        result = judged(jev_judgment())
        event = next(e for e in result["events"] if e["type"] == "model_judgment")
        self.assertEqual(result["summary"]["entries"], 1)
        self.assertEqual((event["confidence"], event["provider_confidence"], event["calibrated"]), (.8, .7, False))
        self.assertEqual(event["calibration_source"], "provider_claim_not_locally_validated")

    def test_policy_hold_keeps_the_cause_and_valid_model_evidence_but_no_raw_diagnostics(self):
        original = jev_judgment(value="sell", confidence=.9, probabilities={"buy": .05, "sell": .9, "hold": .05},
                                debug="secret-provider-diagnostics")
        result = judged(policy_hold("opposite_direction", original))
        event = next(e for e in result["events"] if e["type"] == "model_judgment")
        self.assertEqual(result["summary"]["entries"], 0)
        self.assertEqual((event["error_code"], event["model_decision"]["value"]), ("opposite_direction", "sell"))
        self.assertEqual(event["probability_source"], "fail_closed_policy")
        self.assertNotIn("secret-provider-diagnostics", json.dumps(result))

    def test_policy_hold_drops_malformed_model_evidence_and_stays_finite_json(self):
        for name, original in (("missing", None), ("non-finite score", jev_judgment(provider_confidence=float("nan"))),
                               ("huge probability", jev_judgment(probabilities={"buy": 10**400, "sell": 0, "hold": 0}))):
            with self.subTest(name):
                result = judged(policy_hold("opposite_direction", original))
                self.assertNotIn("model_decision", result["events"][0])
                json.dumps(result, allow_nan=False)
