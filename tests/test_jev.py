"""TypeSafe Jev judge over real loopback HTTP: fail closed, never leak, never follow redirects."""
from __future__ import annotations

from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from http_stub import StubTestCase
from signal_lab.cli import main
from signal_lab.jev import MODEL, JevClient
from signal_lab.models import Bar, Evidence, Signal


NOW = datetime(2026, 11, 13, 10, 0, tzinfo=timezone.utc)
KEY = "local-test-key"
SIGNAL = Signal("s1", "source1", "BTCUSDT", "long", "conditional", "close_above", 100, 95, 110, 5, 60,
                NOW, NOW + timedelta(hours=1),
                (Evidence("seg1", "Buy if the five-minute candle closes above 100; stop 95; target 110."),),
                reviewed=True)
BAR = Bar("BTCUSDT", NOW - timedelta(minutes=5), NOW, 99, 102, 98, 101, 500)


def choice(value="buy", *, model=MODEL, **changes) -> dict:
    answer = {"type": "choice", "choice": value, "confidence": 0.7,
              "probabilities": {"buy": 0.1, "sell": 0.1, "hold": 0.1, value: 0.8}, **changes}
    return {"model": model, "answers": {"direction": answer}, "usage": {"input_tokens": 350, "output_tokens": 30}}


class JevClientTests(StubTestCase):
    def judge(self, candidate=SIGNAL, **kwargs):
        return JevClient(self.stub.url, KEY, **kwargs).judge(candidate, BAR)

    def assert_closed(self, result, code):
        self.assertEqual((result["value"], result["abstained"], result["confidence"]), ("hold", True, 0))
        self.assertEqual(result["probability_source"], "fail_closed_policy")
        self.assertEqual(result["error_code"], code)
        self.assertNotIn(KEY, json.dumps(result))

    def test_request_carries_only_the_completed_snapshot_and_answer_is_normalized(self):
        self.stub.reply(choice())
        result = self.judge()
        [request] = self.stub.requests
        self.assertEqual((request["method"], request["path"]), ("POST", "/v1/systemone"))
        self.assertEqual(request["headers"]["Authorization"], f"Bearer {KEY}")
        self.assertEqual(request["body"]["model"], MODEL)
        self.assertEqual(set(request["body"]["state"]), {"decision_time", "signal", "completed_bar"})
        self.assertNotIn(KEY, json.dumps(request["body"]))
        self.assertEqual((result["value"], result["confidence"], result["provider_confidence"]), ("buy", .8, .7))
        self.assertFalse(result["calibrated"])

    def test_no_request_without_key_or_for_a_candidate_that_cannot_trade_now(self):
        cases = {"missing_api_key": SIGNAL,
                 "future_signal": replace(SIGNAL, available_at=NOW + timedelta(seconds=1)),
                 "expired_signal": replace(SIGNAL, expires_at=NOW),
                 "asset_mismatch": replace(SIGNAL, asset="ETHUSDT")}
        for code, candidate in cases.items():
            with self.subTest(code), patch.dict(os.environ, {}, clear=True):
                key = None if code == "missing_api_key" else KEY
                self.assert_closed(JevClient(self.stub.url, key).judge(candidate, BAR), code)
        self.assertEqual(self.stub.requests, [])

    def test_only_directions_the_signal_permits_pass_through(self):
        for side, value, expected in (("long", "sell", "hold"), ("short", "sell", "sell"), ("long", "hold", "hold")):
            with self.subTest(side=side, value=value):
                self.stub.reply(choice(value))
                result = self.judge(replace(SIGNAL, side=side))
                self.assertEqual(result["value"], expected)
                if value != expected:
                    self.assert_closed(result, "opposite_direction")
                    self.assertEqual(result["model_decision"]["value"], value)
                else:
                    self.assertFalse(result["abstained"])

    def test_responses_outside_the_pinned_contract_fail_closed(self):
        valid = json.dumps(choice()).encode()
        bodies = {
            "other model": json.dumps(choice(model="jev-1.13.0")).encode(),
            "unknown label": json.dumps(choice(choice="wait")).encode(),
            "probabilities do not sum to one": json.dumps(choice(probabilities={"buy": .8, "sell": .2, "hold": .2})).encode(),
            "selected label is not the most likely": json.dumps(choice(probabilities={"buy": .1, "sell": .8, "hold": .1})).encode(),
            "boolean probability": json.dumps(choice(probabilities={"buy": True, "sell": 0, "hold": 0})).encode(),
            "probability outside zero to one": json.dumps(choice(probabilities={"buy": 1.1, "sell": -.1, "hold": 0})).encode(),
            "extra label": json.dumps(choice(probabilities={"buy": .8, "sell": .1, "hold": .1, "other": 0})).encode(),
            "answer not an object": json.dumps({**choice(), "answers": {"direction": []}}).encode(),
            "not a Choice answer": json.dumps(choice(type="noul")).encode(),
            "boolean token count": json.dumps({**choice(), "usage": {"input_tokens": True, "output_tokens": 0}}).encode(),
            "negative token count": json.dumps({**choice(), "usage": {"input_tokens": 1, "output_tokens": -1}}).encode(),
            "not an object": b"[]",
            "non-finite number": valid.replace(b'"confidence": 0.7', b'"confidence": NaN'),
            "duplicate key": valid.replace(b'"choice": "buy"', b'"choice": "sell", "choice": "buy"'),
            "missing usage": json.dumps({**choice(), "usage": None}).encode(),
            "not JSON": b"not JSON",
            "oversized": b" " * 1_048_577,
        }
        for name, raw in bodies.items():
            with self.subTest(name):
                self.stub.reply(raw=raw)
                self.assert_closed(self.judge(), "malformed_response")

    def test_http_errors_are_not_retried_and_do_not_reflect_the_body(self):
        for status in (401, 500):
            with self.subTest(status):
                self.stub.requests.clear()
                self.stub.reply(status=status, raw=f"private {KEY}".encode())
                result = self.judge()
                self.assert_closed(result, "http_error")
                self.assertNotIn("private", json.dumps(result))
                self.assertEqual(len(self.stub.requests), 1)

    def test_redirect_is_not_followed_with_credentials_or_evidence(self):
        self.stub.reply(status=303, headers={"Location": self.stub.url + "/elsewhere"})
        self.stub.reply(choice())
        self.assert_closed(self.judge(), "http_error")
        self.assertEqual([r["path"] for r in self.stub.requests], ["/v1/systemone"])

    def test_timeout_abstains_after_one_attempt(self):
        self.stub.reply(choice(), delay=.1)
        self.assert_closed(self.judge(timeout=.02), "unavailable")
        self.assertEqual(len(self.stub.requests), 1)

    def test_configuration_that_could_leak_credentials_is_rejected(self):
        for kwargs in ({"base_url": "http://api.typesafe.ai"}, {"base_url": "https://user:pw@api.typesafe.ai"},
                       {"base_url": "https://api.typesafe.ai?key=secret"}, {"base_url": "https://api.typesafe.ai#f"},
                       {"base_url": "ftp://api.typesafe.ai"}, {"base_url": "https://api.typesafe.ai\n"},
                       {"base_url": "https://api.typesafe.ai:invalid"}, {"api_key": "key\nheader"}, {"api_key": ""},
                       {"model": "jev-latest"}, {"timeout": 0}):
            with self.subTest(kwargs), self.assertRaises(ValueError):
                JevClient(**kwargs)

    def test_cli_demo_with_jev_records_scores_and_provenance_without_the_key(self):
        self.stub.reply(choice())
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as output:
            with patch.dict(os.environ, {"TYPESAFE_API_KEY": KEY, "TYPESAFE_BASE_URL": self.stub.url}):
                status = main(["demo", "--judge", "jev", "--out", directory, "--format", "json"])
            saved = (Path(directory) / "run.json").read_text()
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output.getvalue())["entries"], 1)
        event = next(e for e in json.loads(saved)["replay"]["events"] if e["type"] == "model_judgment")
        self.assertEqual((event["reasons"], event["model"], event["provider_confidence"]), (["model_agreed"], MODEL, .7))
        self.assertNotIn(KEY, saved)
