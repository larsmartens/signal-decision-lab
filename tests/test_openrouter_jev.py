"""OpenRouter Decisions client over real loopback HTTP; no live model request."""
from __future__ import annotations

from copy import deepcopy
import json
import os
from unittest.mock import patch

from http_stub import StubTestCase
from signal_lab.openrouter_jev import ENDPOINT, OpenRouterJevClient


KEY = "local-openrouter-test-key"
QUESTIONS = {
    "subject": {"type": "choice", "instructions": "What does the price expectation concern?",
                "criteria": {"bitcoin": "Bitcoin's price", "other": "Another asset or an indicator"}},
    "condition": {"type": "choice", "instructions": "Does this claim require a future event?",
                  "criteria": {"conditional": "An unfulfilled condition is required",
                               "current": "No future condition is required"}},
}
DELETE = object()
STATE = {"passage": "If Bitcoin recovers 82,000, the long case returns; below 79,000 it is invalidated."}


def response() -> dict:
    return {"model": "typesafe/jev-1.14-20261014", "provider": "TypeSafe", "id": "gen-dec-local-001",
            "answers": {"subject": {"type": "choice", "choice": "bitcoin", "confidence": 0.8,
                                    "probabilities": {"bitcoin": 0.9, "other": 0.1}},
                        "condition": {"type": "choice", "choice": "conditional", "confidence": 0.9,
                                      "probabilities": {"conditional": 0.95, "current": 0.05}}},
            "usage": {"input_tokens": 500, "output_tokens": 40, "cost": 0.000021}}


class OpenRouterJevTests(StubTestCase):
    def setUp(self):
        super().setUp()
        self.endpoint = self.stub.url + "/api/alpha/decisions"

    def decide(self, state=STATE, questions=QUESTIONS, **kwargs):
        return OpenRouterJevClient(KEY, endpoint=self.endpoint, **kwargs).decide(state, questions)

    def assert_failure(self, result, code, *, sent):
        self.assertFalse(result["ok"])
        self.assertEqual((result["error_code"], result["answers"], result["usage"]), (code, {}, None))
        self.assertEqual((result["request_sent"], result["cost_known"]), (sent, not sent))
        self.assertNotIn(KEY, json.dumps(result))

    def test_environment_key_sends_the_exact_request_and_returns_checked_answers(self):
        self.stub.reply(response())
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": KEY}, clear=True):
            result = OpenRouterJevClient(endpoint=self.endpoint).decide(STATE, QUESTIONS)
        [request] = self.stub.requests
        self.assertEqual(request["headers"]["Authorization"], f"Bearer {KEY}")
        self.assertEqual(request["body"], {"model": "typesafe/jev-1.14", "state": STATE, "questions": QUESTIONS})
        self.assertTrue(result["ok"])
        self.assertEqual(result["answers"], response()["answers"])
        self.assertEqual((result["model"], result["request_id"]), ("typesafe/jev-1.14-20261014", "gen-dec-local-001"))
        self.assertEqual(result["usage"], {"input_tokens": 500, "output_tokens": 40, "cost": 0.000021})
        self.assertNotIn(KEY, json.dumps(result))

    def test_missing_key_sends_nothing(self):
        with patch.dict(os.environ, {}, clear=True):
            client = OpenRouterJevClient(endpoint=self.endpoint)
            self.assertFalse(client.configured)
            self.assert_failure(client.decide(STATE, QUESTIONS), "missing_api_key", sent=False)
        self.assertEqual(self.stub.requests, [])

    def test_preflight_needs_no_key_and_counts_exactly_the_bytes_later_sent(self):
        state = {"passage": "The price is quoted in €; the scenario is conditional."}
        with patch.dict(os.environ, {}, clear=True):
            plan = OpenRouterJevClient(endpoint=self.endpoint).preflight(state, QUESTIONS)
            production = OpenRouterJevClient().preflight(state, QUESTIONS)
        self.assertEqual(self.stub.requests, [])
        self.assertEqual((production["endpoint"], production["transport"]), (ENDPOINT, "openrouter"))
        self.assertEqual(plan["transport"], "loopback_test")
        self.stub.reply(response())
        self.assertTrue(self.decide(state)["ok"])
        self.assertEqual(plan["request_bytes"], self.stub.requests[0]["bytes"])

    def test_invalid_or_oversized_requests_never_leave_the_process(self):
        def question(**changes):
            changed = deepcopy(QUESTIONS)
            changed["subject"].update(changes)
            return changed

        for name, state, questions in (("non-finite number", {"price": float("nan")}, QUESTIONS),
                                       ("non-string key", {"nested": [{1: "bad"}]}, QUESTIONS),
                                       ("state of another type", 12, QUESTIONS),
                                       ("no questions", STATE, {}),
                                       ("unnamed question", STATE, {"": QUESTIONS["subject"]}),
                                       ("non-choice question", STATE, question(type="noul")),
                                       ("blank instructions", STATE, question(instructions=" ")),
                                       ("no choices", STATE, question(criteria={})),
                                       ("blank choice description", STATE, question(criteria={"yes": ""}))):
            with self.subTest(name):
                self.assert_failure(self.decide(state, questions), "invalid_request", sent=False)
        self.assertTrue(OpenRouterJevClient(endpoint=self.endpoint, max_input_bytes=1024).preflight("x" * 300, QUESTIONS))
        # 300 euro signs are 900 UTF-8 bytes; the limit counts bytes, not characters.
        self.assert_failure(self.decide("€" * 300, max_input_bytes=1024), "request_too_large", sent=False)
        self.assertEqual(self.stub.requests, [])

    def test_responses_outside_the_pinned_contract_are_rejected_whole(self):
        def changed(path, value):
            body = response()
            target = body
            for key in path[:-1]:
                target = target[key]
            if value is DELETE:
                del target[path[-1]]
            else:
                target[path[-1]] = value
            return json.dumps(body).encode()

        good = json.dumps(response()).encode()
        bodies = {
            "other snapshot": changed(["model"], "typesafe/jev-1.14"),
            "other provider": changed(["provider"], "Another Provider"),
            "credential in request id": changed(["id"], f"gen-dec-{KEY}"),
            "cost missing": changed(["usage", "cost"], DELETE),
            "negative cost": changed(["usage", "cost"], -0.1),
            "missing usage": changed(["usage"], None),
            "boolean token count": changed(["usage", "input_tokens"], True),
            "negative token count": changed(["usage", "output_tokens"], -1),
            "malformed request id": changed(["id"], "bad\nidentifier"),
            "unasked answer": changed(["answers", "unasked"], response()["answers"]["condition"]),
            "not a Choice answer": changed(["answers", "subject", "type"], "noul"),
            "unrequested label": changed(["answers", "subject", "probabilities"], {"bitcoin": .9, "other": .1, "third": 0}),
            "selected choice is not the most likely": changed(["answers", "subject", "probabilities"],
                                                              {"bitcoin": .1, "other": .9}),
            "boolean probability": changed(["answers", "subject", "probabilities"], {"bitcoin": True, "other": 0}),
            "confidence above one": changed(["answers", "subject", "confidence"], 1.1),
            "not an object": b"[]",
            "unknown choice": changed(["answers", "subject", "choice"], "missing"),
            "probabilities do not sum to one": changed(["answers", "subject", "probabilities"], {"bitcoin": .9, "other": .2}),
            "missing answer": changed(["answers", "condition"], DELETE),
            "duplicate key": good.replace(b'"bitcoin": 0.9', b'"bitcoin": 0.9, "bitcoin": 0.9'),
            "reflected error": json.dumps({"error": {"message": KEY}}).encode(),
        }
        for name, raw in bodies.items():
            with self.subTest(name):
                self.stub.reply(raw=raw)
                self.assert_failure(self.decide(), "malformed_response", sent=True)

    def test_oversized_response_returns_no_partial_answer_and_unknown_cost(self):
        self.stub.reply(response())
        self.assert_failure(self.decide(max_response_bytes=100), "response_too_large", sent=True)

    def test_http_errors_are_not_retried_or_reflected(self):
        for status in (402, 500):
            with self.subTest(status):
                self.stub.requests.clear()
                self.stub.reply({"error": KEY}, status=status)
                result = self.decide()
                self.assert_failure(result, "http_error", sent=True)
                self.assertEqual(result["http_status"], status)
                self.assertEqual(len(self.stub.requests), 1)

    def test_redirect_never_sends_the_key_or_evidence_onward(self):
        self.stub.reply(status=302, headers={"Location": self.stub.url + "/elsewhere"})
        self.stub.reply(response())
        self.assert_failure(self.decide(), "http_error", sent=True)
        self.assertEqual([r["path"] for r in self.stub.requests], ["/api/alpha/decisions"])

    def test_timeout_stops_after_one_attempt_with_unknown_cost(self):
        self.stub.reply(response(), delay=.1)
        self.assert_failure(self.decide(timeout=.02), "unavailable", sent=True)
        self.assertEqual(len(self.stub.requests), 1)

    def test_constructor_rejects_unpinned_models_and_credential_destinations(self):
        for kwargs in ({"model": "~typesafe/jev-latest"}, {"expected_model": "typesafe/jev-1.13-20260917"},
                       {"endpoint": "https://openrouter.ai.evil.test/api/alpha/decisions"},
                       {"endpoint": "http://openrouter.ai/api/alpha/decisions"},
                       {"endpoint": ENDPOINT + "?key=secret"},
                       {"endpoint": "https://user:password@openrouter.ai/api/alpha/decisions"},
                       {"endpoint": "http://user@127.0.0.1:1234/api/alpha/decisions"},
                       {"endpoint": "http://127.0.0.1:bad/api/alpha/decisions"},
                       {"timeout": True}, {"timeout": float("nan")}, {"timeout": 0},
                       {"max_input_bytes": 0}, {"max_input_bytes": 262145}, {"max_response_bytes": 1.5},
                       {"api_key": "with\nnewline"}):
            with self.subTest(kwargs), self.assertRaises(ValueError):
                OpenRouterJevClient(**kwargs)
