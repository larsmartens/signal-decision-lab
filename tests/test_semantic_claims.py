"""Semantic claims: exact evidence, bounded paid review, honest resume behavior."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from http_stub import StubTestCase
from signal_lab.models import Evidence, Segment, Transcript, jsonable
from signal_lab.openrouter_jev import OpenRouterJevClient, REQUEST_MODEL, RESOLVED_MODEL
from signal_lab.semantic_claims import (
    GroundedField, MissingCredentialError, SemanticClaim, fidelity_verdict, load_claims, prepare_state,
    review_questions, run_semantic_review,
)


CAPTURED = datetime(2026, 11, 13, 22, tzinfo=timezone.utc)
AUTHORED = datetime(2026, 11, 14, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 11, 14, 1, tzinfo=timezone.utc)
SOURCE = Transcript(
    source_id="context-source", channel="Synthetic fixture", url="https://example.com/fixture",
    published_at=datetime(2026, 11, 12, 20, tzinfo=timezone.utc), available_at=CAPTURED, kind="synthetic",
    segments=(Segment("s1", 0, 8, "That ends the Bitcoin discussion."),
              Segment("s2", 8, 18, "The next question is about MSTZ, not Bitcoin's price."),
              Segment("s3", 18, 28, "If MSTZ closes above 12 on a weekly basis, I would look for 15."),
              Segment("s4", 28, 38, "Until that weekly close happens, this is only a conditional scenario."),
              Segment("s5", 38, 48, "A weekly close below 10 would invalidate that scenario."),
              Segment("s6", 48, 58, "I have not said how long the move would take."),
              Segment("s7", 58, 68, "Let us turn to another instrument now.")))


def field(value, segment_id=None, quote=None) -> GroundedField:
    return GroundedField(value, (Evidence(segment_id, quote),) if segment_id else ())


def candidate(identifier="mstz-conditional") -> SemanticClaim:
    rule = "If MSTZ closes above 12 on a weekly basis, I would look for 15."
    return SemanticClaim(
        id=identifier, source_id="context-source", first_segment_id="s2", last_segment_id="s6",
        ticker=field("MSTZ", "s2", "The next question is about MSTZ, not Bitcoin's price."), stance="conditional",
        expected_move=field("A possible rise toward 15 after the weekly close condition.", "s3", rule),
        conditions=(field("MSTZ must close above 12 on a weekly basis.", "s3", rule),),
        invalidation=field("A weekly close below 10.", "s5", "A weekly close below 10 would invalidate that scenario."),
        timeframe=field(None), targets=(field("15", "s3", "I would look for 15."),),
        interpretation="The candle interval belongs to the prerequisite. The move's horizon is unknown.",
        author_kind="assistant", author_name="Fixture contextual reader", created_at=AUTHORED)


def provider_result(questions: dict, *, cost: float = .001) -> dict:
    answers = {name: {"type": "choice", "choice": "faithful", "confidence": .85,
                      "probabilities": {"faithful": .9, "unsupported": .05, "unclear": .05}} for name in questions}
    return {"ok": True, "answers": answers, "request_model": REQUEST_MODEL, "model": RESOLVED_MODEL,
            "provider": "TypeSafe", "request_id": "gen-semantic-test", "latency_ms": 12.5, "request_sent": True,
            "cost_known": True, "usage": {"input_tokens": 1_000, "output_tokens": 40, "cost": cost}}


class Client:
    """Review client double; its preflight is the real request serializer."""
    configured = True
    model = REQUEST_MODEL
    expected_model = RESOLVED_MODEL
    endpoint = "http://127.0.0.1:1/api/alpha/decisions"

    def __init__(self, *responses):
        self.calls = 0
        self.responses = list(responses)

    def preflight(self, state, questions):
        return OpenRouterJevClient("test-only-credential", endpoint=self.endpoint).preflight(state, questions)

    def decide(self, state, questions):
        self.calls += 1
        response = self.responses.pop(0) if self.responses else provider_result(questions)
        if isinstance(response, BaseException):
            raise response
        return deepcopy(response)


class ClaimTests(unittest.TestCase):
    def test_round_trip_keeps_unknowns_and_the_author(self):
        restored = SemanticClaim.from_dict(json.loads(json.dumps(candidate().to_dict())))
        self.assertEqual(restored, candidate())
        self.assertEqual((restored.timeframe.value, restored.timeframe.evidence), (None, ()))

    def test_stated_values_need_evidence_and_unknowns_need_none(self):
        for value in ({"value": "82,000", "evidence": []}, {"value": None, "evidence": [{"segment_id": "s1", "quote": "x"}]},
                      {"value": None, "evidence": [], "reviewed": True}):
            with self.subTest(value), self.assertRaises(ValueError):
                GroundedField.from_dict(value)

    def test_unknown_fields_and_duplicate_json_keys_are_rejected(self):
        data = candidate().to_dict()
        data["reviewed"] = True
        with self.assertRaises(ValueError):
            SemanticClaim.from_dict(data)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "claims.json"
            bundle = json.dumps({"schema_version": 1, "selection_basis": "x", "claims": [candidate().to_dict()]})
            path.write_text(bundle.replace('"selection_basis": "x"', '"selection_basis": "x", "selection_basis": "x"'))
            with self.assertRaises(ValueError):
                load_claims(path)

    def test_review_state_contains_the_surrounding_captions_and_capture_time(self):
        state = prepare_state(candidate(), SOURCE)
        self.assertEqual([s["id"] for s in state["caption_context"]["segments"]], [f"s{i}" for i in range(1, 8)])
        self.assertEqual(state["source"]["captions_available_at"], jsonable(CAPTURED))

    def test_claims_that_do_not_match_their_source_are_rejected(self):
        for name, claim in (("invented quote", replace(candidate(), ticker=field("BTC", "s2", "This is a Bitcoin long."))),
                            ("reversed context", replace(candidate(), first_segment_id="s6", last_segment_id="s2")),
                            ("written before capture", replace(candidate(), created_at=SOURCE.published_at)),
                            ("other source", replace(candidate(), source_id="different-source")),
                            ("unknown segment", replace(candidate(), last_segment_id="missing")),
                            ("evidence outside the context", replace(candidate(), first_segment_id="s3"))):
            with self.subTest(name), self.assertRaises(ValueError):
                prepare_state(claim, SOURCE)
        with self.assertRaises(ValueError):
            prepare_state(candidate(), SOURCE, max_context_bytes=30)

    def test_verdict_needs_every_check_to_be_faithful_and_confident(self):
        answers = provider_result(review_questions())["answers"]
        self.assertEqual(fidelity_verdict(answers)["verdict"], "model_supported")
        answers["subject"] = {"choice": "unsupported", "probabilities": {"faithful": .05, "unsupported": .9, "unclear": .05}}
        disagreed = fidelity_verdict(answers)
        self.assertEqual((disagreed["verdict"], disagreed["unsupported_fields"]), ("model_disagreed", ["subject"]))
        answers["subject"] = {"choice": "faithful", "probabilities": {"faithful": .4, "unsupported": .3, "unclear": .3}}
        self.assertEqual(fidelity_verdict(answers)["verdict"], "uncertain")
        with self.assertRaises(ValueError):
            fidelity_verdict({})


class ReviewRunTests(StubTestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name) / "run"

    def run_review(self, client, claims=None, **kwargs):
        return run_semantic_review(claims or [candidate()], {"context-source": SOURCE}, client, str(self.out),
                                   selection_basis="A synthetic passage.", clock=lambda: NOW, **kwargs)

    def test_runner_and_real_client_complete_over_http_and_publish_no_caption_text(self):
        result = provider_result(review_questions())
        self.stub.reply({"model": result["model"], "provider": result["provider"], "id": result["request_id"],
                         "answers": result["answers"], "usage": result["usage"]})
        client = OpenRouterJevClient("test-only-credential", endpoint=self.stub.url + "/api/alpha/decisions")
        summary = self.run_review(client)
        self.assertEqual((summary["status"], summary["transport"], summary["http_attempts"]), ("complete", "loopback_test", 1))
        self.assertEqual(set(self.stub.requests[0]["body"]["questions"]), set(review_questions()))
        self.assertEqual(summary["results"][0]["assessment"]["verdict"], "model_supported")
        public = (self.out / "summary.json").read_text()
        self.assertNotIn('"quote":', public)
        self.assertNotIn("I would look for", public)

    def test_resume_reuses_the_receipt_instead_of_paying_again(self):
        client = Client()
        self.run_review(client)
        resumed = self.run_review(client)
        self.assertEqual(client.calls, 1)
        self.assertEqual((resumed["cached_receipts_this_invocation"], resumed["observed_cost_usd"], resumed["input_tokens"]),
                         (1, .001, 1_000))

    def test_production_transport_is_accepted(self):
        client = Client()
        client.endpoint = "https://openrouter.ai/api/alpha/decisions"
        self.assertEqual(self.run_review(client)["transport"], "openrouter")

    def test_whole_batch_is_validated_before_the_first_paid_request(self):
        base = candidate()
        oversized = replace(candidate("second"), conditions=tuple(
            GroundedField(f"Condition {index}: " + "x" * 1900, base.conditions[0].evidence) for index in range(20)))
        ungrounded = replace(candidate("second"), ticker=field("BTC", "s2", "Invented source wording"))
        for name, second in (("oversized", oversized), ("ungrounded", ungrounded)):
            client = Client()
            with self.subTest(name), self.assertRaises(ValueError):
                self.run_review(client, [base, second])
            self.assertEqual(client.calls, 0)
            self.assertFalse(self.out.exists())

    def test_missing_key_stops_before_a_run_directory_exists(self):
        client = Client()
        client.configured = False
        with self.assertRaises(MissingCredentialError):
            self.run_review(client)
        self.assertFalse(self.out.exists())

    def test_request_cap_holds_across_resumes(self):
        client = Client()
        claims = [candidate(), candidate("second")]
        self.run_review(client, claims, max_requests=1)
        resumed = self.run_review(client, claims, max_requests=1)
        self.assertEqual((resumed["status"], client.calls), ("request_limit_reached", 1))

    def test_observed_cost_stop_halts_later_requests(self):
        client = Client(provider_result(review_questions(), cost=.015))
        claims = [candidate(), candidate("second")]
        first = self.run_review(client, claims, cost_stop_usd=.01)
        self.run_review(client, claims, cost_stop_usd=.01)
        self.assertEqual((first["status"], client.calls), ("observed_cost_stop_reached", 1))

    def test_changed_protocol_needs_a_new_output_directory(self):
        client = Client()
        self.run_review(client)
        for kwargs in ({"minimum_probability": .7}, {"claims": [replace(candidate(), interpretation="Revised.")]}):
            with self.subTest(list(kwargs)), self.assertRaises(ValueError):
                self.run_review(client, **kwargs)
        client.endpoint = "https://openrouter.ai/api/alpha/decisions"
        with self.assertRaises(ValueError):
            self.run_review(client)
        self.assertEqual(client.calls, 1)

    def test_provider_failure_stops_without_retry_and_keeps_no_provider_text(self):
        secret = "never-persist-this-secret"
        failure = {"ok": False, "answers": {}, "request_sent": True, "cost_known": False, "usage": None,
                   "error_code": "unavailable", "error": secret}
        forged = {**provider_result(review_questions()), "model": "wrong-model"}
        unanswered = {**provider_result(review_questions()), "answers": {}}
        for name, response in (("reported failure", failure), ("exception", RuntimeError(secret)),
                               ("forged success", forged), ("success without answers", unanswered)):
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                self.out = Path(directory)
                client = Client(response)
                claims = [candidate(), candidate("second")]
                first = self.run_review(client, claims)
                resumed = self.run_review(client, claims)
                self.assertEqual(first["status"], "unpriced_request_requires_reconciliation")
                self.assertEqual((resumed["status"], resumed["completed_claims"], client.calls), (first["status"], 0, 1))
                for path in Path(directory).rglob("*.json"):
                    self.assertNotIn(secret, path.read_text())

    def test_interrupted_request_is_reported_as_unknown_not_resent(self):
        client = Client(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.run_review(client)
        resumed = self.run_review(client)
        self.assertEqual((resumed["status"], resumed["reserved_requests"], client.calls),
                         ("interrupted_request_requires_reconciliation", 1, 1))

    def test_tampered_receipt_is_neither_reused_nor_requeried(self):
        client = Client()
        self.run_review(client)
        path = next((self.out / "requests").glob("*.json"))
        receipt = json.loads(path.read_text())
        receipt["result"]["usage"]["cost"] = 0
        path.write_text(json.dumps(receipt))
        with self.assertRaises(ValueError):
            self.run_review(client)
        self.assertEqual(client.calls, 1)
