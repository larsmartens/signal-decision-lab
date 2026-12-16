"""Calibration arithmetic on analytic fixtures; none are trading performance observations."""
import math
import unittest

from signal_lab.evaluate import calibration_report


def row(probabilities=None, label="buy", **changes):
    return {"probabilities": probabilities or {"buy": .8, "sell": .1, "hold": .1}, "label": label,
            "predicted_at": "2026-01-01T10:00:00Z", "observed_at": "2026-01-01T11:00:00Z", **changes}


class CalibrationReportTests(unittest.TestCase):
    def test_brier_ece_accuracy_and_coverage_match_hand_calculation(self):
        result = calibration_report([row(), row({"buy": .6, "sell": .3, "hold": .1}, "sell", abstained=True)], bins=1)
        # Brier (.06 + .86) / 2; one of two correct; mean confidence .7; one of two accepted.
        self.assertAlmostEqual(result["brier_multiclass_sum"], .46)
        self.assertAlmostEqual(result["accuracy"], .5)
        self.assertAlmostEqual(result["ece"], .2)
        self.assertAlmostEqual(result["coverage"], .5)

    def test_full_confidence_lands_in_the_last_bin(self):
        result = calibration_report([row({"buy": 1.0, "sell": 0.0, "hold": 0.0})])
        self.assertEqual([(b["upper"], b["count"]) for b in result["buckets"]], [(1, 1)])

    def test_ties_resolve_to_hold_whatever_the_key_order(self):
        for probabilities in ({"buy": .5, "sell": 0, "hold": .5}, {"hold": .5, "sell": 0, "buy": .5}):
            with self.subTest(list(probabilities)):
                self.assertEqual(calibration_report([row(probabilities, "hold")])["accuracy"], 1)

    def test_outcome_at_the_same_instant_in_another_offset_is_accepted(self):
        result = calibration_report([row(predicted_at="2026-01-01T11:00:00+01:00", observed_at="2026-01-01T10:00:00Z")])
        self.assertEqual(result["rows"], 1)

    def test_invalid_rows_are_rejected(self):
        for name, item in (("non-finite", row({"buy": math.nan, "sell": .1, "hold": .1})),
                           ("boolean", row({"buy": True, "sell": 0, "hold": 0})),
                           ("bad sum", row({"buy": .5, "sell": .1, "hold": .1})),
                           ("missing classes", row({"buy": 1})),
                           ("not an object", None),
                           ("missing fields", {"label": "buy"}),
                           ("unknown label", row(label="long")),
                           ("outcome before prediction", row(observed_at="2026-01-01T09:59:59Z")),
                           ("naive time", row(predicted_at="2026-01-01T10:00:00")),
                           ("non-boolean abstention", row(abstained="false"))):
            with self.subTest(name), self.assertRaises(ValueError):
                calibration_report([item])
        for rows, bins in (([row()], 0), ([row()], 1.5), ([], 10)):
            with self.subTest(rows=len(rows), bins=bins), self.assertRaises(ValueError):
                calibration_report(rows, bins=bins)
