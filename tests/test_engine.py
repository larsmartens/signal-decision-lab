"""Entry eligibility on one completed bar: every gate must pass, nothing is defaulted."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import unittest

from signal_lab.engine import Policy, decide
from signal_lab.models import Bar, Evidence, Signal


T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SIGNAL = Signal("s1", "video-1", "BTCUSDT", "long", "conditional", "close_above", 100, 90, 130, 60, 1440,
                T0, T0 + timedelta(days=1), (Evidence("s1", "BTC closes above 100; stop 90; target 130."),),
                reviewed=True)


def bar(close=101, open=100):
    return Bar("BTCUSDT", T0, T0 + timedelta(hours=1), open, max(open, close) + 1, min(open, close) - 1, close)


class EligibilityTests(unittest.TestCase):
    def test_trigger_requires_a_close_strictly_beyond_the_level(self):
        self.assertEqual(decide(SIGNAL, bar(101)).action, "enter_long")
        self.assertEqual(decide(SIGNAL, bar(100)).reasons, ("trigger_not_met",))

    def test_signal_is_visible_from_its_availability_time_only(self):
        self.assertEqual(decide(replace(SIGNAL, available_at=T0 + timedelta(hours=1)), bar()).action, "enter_long")
        late = decide(replace(SIGNAL, available_at=T0 + timedelta(hours=1, seconds=1)), bar())
        self.assertEqual((late.action, late.reasons), ("wait", ("not_available",)))

    def test_incomplete_or_unapproved_signals_are_rejected(self):
        cases = {
            "review_required": {"reviewed": False},
            "extraction_issues": {"issues": ("unsupported_condition",)},
            "not_actionable": {"statement_type": "negated"},
            "stop_missing": {"stop": None},
            "asset_mismatch": {"asset": "ETHUSDT"},
            "timeframe_mismatch": {"timeframe_minutes": 240},
            "expired": {"horizon_minutes": 60},
            "short_disabled": {"side": "short", "trigger": "close_below", "level": 102, "stop": 112, "target": 70},
        }
        for reason, change in cases.items():
            with self.subTest(reason):
                result = decide(replace(SIGNAL, **change), bar())
                self.assertEqual(result.action, "reject")
                self.assertIn(reason, result.reasons)

    def test_bracket_and_reward_risk_are_checked_at_the_decision_price(self):
        self.assertIn("invalid_bracket", decide(replace(SIGNAL, stop=105), bar()).reasons)
        self.assertIn("reward_risk_too_low", decide(SIGNAL, bar(120, open=119)).reasons)

    def test_policy_rejects_values_that_would_oversize_or_enable_shorts_implicitly(self):
        for kwargs in ({"risk_fraction": 2}, {"fee_bps": -1}, {"allow_short": "yes"}):
            with self.subTest(kwargs), self.assertRaises(ValueError):
                Policy(**kwargs)
