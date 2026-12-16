"""Rule extraction and review: only an explicit, complete, grounded setup becomes approvable.

All operational timestamps and prices are synthetic. One short, attributed Krown
quotation checks genuine source wording; it is not a validated trade.
"""
from dataclasses import replace
from datetime import timedelta
import unittest

from signal_lab.extract import extract_rules, review_signal, validate_grounding
from signal_lab.models import Evidence, Segment, Transcript, utc


PUBLISHED = utc("2026-11-13T10:00:00Z")
AVAILABLE = utc("2026-11-13T10:02:00Z")
REVIEWED = utc("2026-11-13T10:05:00Z")
COMPLETE = "Buy BTC if the 1h candle closes above 100; stop at 95; target 120; valid for 4 hours."


def transcript(text, *, available=AVAILABLE):
    return Transcript("synthetic-extraction-test", "Synthetic test", "https://example.invalid/test",
                      PUBLISHED, available, (Segment("s1", 0, 12, text),), "synthetic")


def only_signal(text):
    source = transcript(text)
    [signal] = extract_rules(source)
    return signal, source


class ExtractionTests(unittest.TestCase):
    def assert_not_reviewable(self, text):
        signal, source = only_signal(text)
        with self.assertRaises(ValueError):
            review_signal(signal, source, reviewed_at=REVIEWED)
        return signal

    def test_explicit_setup_keeps_every_field_and_still_needs_review(self):
        signal, source = only_signal(COMPLETE)
        self.assertEqual((signal.asset, signal.side, signal.statement_type, signal.trigger),
                         ("BTCUSDT", "long", "conditional", "close_above"))
        self.assertEqual((signal.level, signal.stop, signal.target), (100, 95, 120))
        self.assertEqual((signal.timeframe_minutes, signal.horizon_minutes), (60, 240))
        self.assertEqual((signal.reviewed, signal.issues), (False, ()))
        self.assertTrue(review_signal(signal, source, reviewed_at=REVIEWED).reviewed)

    def test_real_uncertain_commentary_gets_no_invented_levels(self):
        # Genuine source wording, 10 words; all harness metadata is synthetic.
        # https://www.buzzsprout.com/2646521/episodes/19753958-bitcoin-likely-to-4x-in-the-next-2-years-erik-crown-breaks-down-the-data-proof-of-thesis?t=0
        signal = self.assert_not_reviewable("Now, does Bitcoin finish above six digits? I don't know.")
        self.assertEqual((signal.statement_type, signal.side), ("commentary", "none"))
        for name in ("level", "stop", "target", "timeframe_minutes", "horizon_minutes", "expires_at"):
            self.assertIsNone(getattr(signal, name), name)

    def test_negated_historical_and_hypothetical_wording_is_classified_not_traded(self):
        suffix = " if the 1h candle closes above 100; stop at 95; target 120; valid for 4 hours."
        cases = {
            "Do not buy BTC" + suffix: "negated",
            "I can no longer buy BTC" + suffix: "negated",
            "Yesterday I went long BTC when the 1h candle closes above 100; stop at 95; target 120.": "retrospective",
            "For example, " + COMPLETE: "commentary",
            "Another trader said: " + COMPLETE: "commentary",
        }
        for text, kind in cases.items():
            with self.subTest(text):
                self.assertEqual(self.assert_not_reviewable(text).statement_type, kind)

    def test_wording_outside_the_executable_grammar_blocks_review(self):
        for text in (COMPLETE.replace("above 100;", "above 100 and RSI is above 50;"),
                     COMPLETE.replace("above 100;", "above 100 unless momentum is bearish;"),
                     COMPLETE.replace("stop at 95", "stop at 95%"),
                     COMPLETE.replace("stop at 95", "stop at 95 bps"),
                     COMPLETE.replace("stop at 95", "stop at 95-96"),
                     COMPLETE.replace("above 100;", "above 100 to 105;"),
                     COMPLETE.replace("stop at 95;", "stop at 95, sorry, 90;"),
                     COMPLETE + " This setup is valid for 24 hours.",
                     COMPLETE.replace("1h", "0.5h")):
            with self.subTest(text):
                self.assert_not_reviewable(text)


class GroundingTests(unittest.TestCase):
    def test_numbers_and_quotes_must_match_their_role_and_source(self):
        signal, source = only_signal(COMPLETE)
        for change in ({"stop": 120, "target": 95}, {"trigger": "close_below"},
                       {"evidence": (Evidence("s1", "Buy BTC at 99"),)}, {"source_id": "different-video"},
                       {"evidence": (Evidence("missing", COMPLETE),)},
                       {"evidence": (Evidence("s1", COMPLETE.replace("Buy BTC", "Buy  BTC")),)}):
            with self.subTest(change), self.assertRaises(ValueError):
                validate_grounding(replace(signal, **change), source)
        unstated, source = only_signal(COMPLETE.replace(" stop at 95;", ""))
        self.assertIn("missing_stop", unstated.issues)
        with self.assertRaises(ValueError):
            validate_grounding(replace(unstated, stop=95), source)

    def test_forged_signal_cannot_crop_away_what_blocks_it(self):
        negated = transcript("Do not " + COMPLETE[0].lower() + COMPLETE[1:])
        condition = transcript(COMPLETE + " Only enter if RSI is above 50.")
        alternative = transcript(COMPLETE + " Or buy BTC if the 1h candle closes above 105.")
        cases = {
            "negation": (negated, {"statement_type": "conditional", "side": "long", "issues": (),
                                   "evidence": (Evidence("s1", COMPLETE[0].lower() + COMPLETE[1:]),)}),
            "condition": (condition, {"issues": (), "evidence": (Evidence("s1", COMPLETE),)}),
            "alternative setup": (alternative, {"trigger": "close_above", "level": 100, "issues": ()}),
        }
        for name, (source, change) in cases.items():
            [signal] = extract_rules(source)
            with self.subTest(name), self.assertRaises(ValueError):
                review_signal(replace(signal, **change), source, reviewed_at=REVIEWED)

    def test_late_extraction_and_review_keep_the_source_expiry(self):
        source = transcript(COMPLETE)
        [backdated] = extract_rules(source, extracted_at=PUBLISHED)
        self.assertEqual(backdated.available_at, AVAILABLE)
        [late] = extract_rules(source, extracted_at=AVAILABLE + timedelta(hours=1))
        self.assertEqual((late.available_at, late.extracted_at), (AVAILABLE + timedelta(hours=1),) * 2)
        reviewed = review_signal(late, source, reviewed_at=AVAILABLE + timedelta(hours=2))
        self.assertEqual(reviewed.expires_at, PUBLISHED + timedelta(hours=4))
        self.assertEqual((reviewed.available_at, reviewed.extracted_at),
                         (AVAILABLE + timedelta(hours=2), AVAILABLE + timedelta(hours=1)))

    def test_review_outside_the_source_window_or_with_shifted_expiry_is_rejected(self):
        signal, source = only_signal(COMPLETE)
        expired = transcript(COMPLETE, available=PUBLISHED + timedelta(hours=5))
        [stale] = extract_rules(expired)
        for name, call in (
            ("before availability", lambda: review_signal(signal, source, reviewed_at=PUBLISHED)),
            ("after expiry", lambda: review_signal(stale, expired, reviewed_at=expired.available_at)),
            ("expiry moved", lambda: validate_grounding(replace(signal, expires_at=signal.expires_at + timedelta(hours=1)),
                                                        source)),
        ):
            with self.subTest(name), self.assertRaises(ValueError):
                call()
