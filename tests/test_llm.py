"""Optional chat-completions extractor against a loopback stub, not a real language model."""
from datetime import datetime, timedelta, timezone
import json

from http_stub import StubTestCase
from signal_lab.llm import LLMExtractor
from signal_lab.models import Segment, Transcript


T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
TEXT = "BTC: go long if the 1 hour close above 100. Stop 90. Target 140. Valid for 24 hours."


def transcript(text=TEXT, segments=None):
    return Transcript("test-source", "Synthetic test", "https://example.test/video", T0, T0 + timedelta(minutes=5),
                      tuple(segments or [Segment("s1", 0, 20, text)]), "synthetic")


def candidate(**changes):
    return {"asset": "BTCUSDT", "side": "long", "statement_type": "conditional", "trigger": "close_above",
            "level": 100, "stop": 90, "target": 140, "timeframe_minutes": 60, "horizon_minutes": 1440,
            "evidence": [{"segment_id": "s1", "quote": TEXT}], **changes}


def completion(content):
    return {"choices": [{"message": {"content": content}}]}


class LLMExtractionTests(StubTestCase):
    def extract(self, candidates, source=None, *, api_key=None, **kwargs):
        self.stub.reply(completion(json.dumps({"candidates": candidates})))
        return LLMExtractor(self.stub.url + "/v1", "local-test-model", api_key).extract(
            source or transcript(), **{"extracted_at": T0 + timedelta(minutes=10), **kwargs})

    def test_grounded_candidate_becomes_an_unreviewed_signal(self):
        [signal] = self.extract([candidate()])
        self.assertEqual((signal.side, signal.trigger, signal.level, signal.stop, signal.target),
                         ("long", "close_above", 100, 90, 140))
        self.assertFalse(signal.reviewed)
        self.assertEqual(signal.issues, ())
        self.assertEqual(signal.available_at, T0 + timedelta(minutes=10))
        [request] = self.stub.requests
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertEqual([m["role"] for m in request["body"]["messages"]], ["system", "user"])

    def test_model_output_cannot_approve_itself_or_bend_the_source(self):
        incomplete = candidate()
        del incomplete["stop"]
        cases = {
            "sets reviewed": [candidate(reviewed=True)],
            "omits a field": [incomplete],
            "edits the quote": [candidate(evidence=[{"segment_id": "s1", "quote": TEXT.replace("90", "95")}])],
            "swaps stop and target": [candidate(stop=140, target=90)],
            "invents a timeframe": [candidate(timeframe_minutes=240)],
            "boolean price": [candidate(level=True)],
            "malformed evidence": [candidate(evidence="evidence")],
            "evidence of another type": [candidate(evidence=42)],
            "evidence with extra fields": [candidate(evidence=[{"segment_id": "s1", "quote": TEXT, "reviewed": True}])],
            "too many candidates": [candidate()] * 101,
        }
        for name, candidates in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.extract(candidates)

    def test_quote_cannot_drop_a_negation_from_its_segment(self):
        with self.assertRaises(ValueError):
            self.extract([candidate()], transcript("Do not buy. " + TEXT))

    def test_unrepresented_condition_stays_a_review_blocker(self):
        text = TEXT + " Enter only if volume confirms."
        [signal] = self.extract([candidate(evidence=[{"segment_id": "s1", "quote": text}])], transcript(text))
        self.assertIn("unsupported_condition", signal.issues)

    def test_malformed_envelopes_are_rejected(self):
        for name, wire in (("not JSON", b"not JSON"), ("no choices", b'{"choices": []}'),
                           ("extra top-level key", json.dumps(completion('{"candidates": [], "reviewed": true}')).encode()),
                           ("oversized", b" " * 2_000_001)):
            with self.subTest(name):
                self.stub.reply(raw=wire)
                with self.assertRaises(ValueError):
                    LLMExtractor(self.stub.url + "/v1", "test").extract(transcript(), extracted_at=T0)

    def test_overlapping_chunks_carry_timestamps_and_duplicates_collapse(self):
        segments = [Segment(f"s{i}", (i - 1) * 20, i * 20, TEXT if i == 3 else "General discussion.")
                    for i in range(1, 6)]
        item = candidate(evidence=[{"segment_id": "s3", "quote": TEXT}])
        self.stub.reply(completion(json.dumps({"candidates": [item]})))
        signals = self.extract([item], transcript(segments=segments), chunk_size=3, overlap=1)
        self.assertEqual(len(signals), 1)
        batches = [json.loads(r["body"]["messages"][1]["content"])["segments"] for r in self.stub.requests]
        self.assertEqual([[s["id"] for s in batch] for batch in batches], [["s1", "s2", "s3"], ["s3", "s4", "s5"]])
        self.assertEqual((batches[1][0]["start"], batches[1][0]["end"]), (40, 60))

    def test_later_chunk_outage_returns_nothing_and_hides_provider_text(self):
        segments = [Segment("s1", 0, 20, TEXT), Segment("s2", 20, 40, "More discussion.")]
        self.stub.reply(completion(json.dumps({"candidates": [candidate()]})))
        self.stub.reply(status=503, raw=b"private provider diagnostics")
        with self.assertRaises(ValueError) as error:
            LLMExtractor(self.stub.url + "/v1", "test").extract(transcript(segments=segments), extracted_at=T0,
                                                                chunk_size=1, overlap=0)
        self.assertEqual(len(self.stub.requests), 2)
        self.assertNotIn("private provider diagnostics", str(error.exception))

    def test_redirect_cannot_forward_the_key(self):
        secret = "fake-test-key-never-forward"
        self.stub.reply(status=302, headers={"Location": self.stub.url + "/leak"})
        self.stub.reply(completion(json.dumps({"candidates": []})))
        with self.assertRaises(ValueError) as error:
            LLMExtractor(self.stub.url + "/v1", "test", api_key=secret).extract(transcript(), extracted_at=T0)
        self.assertEqual([r["path"] for r in self.stub.requests], ["/v1/chat/completions"])
        self.assertEqual(self.stub.requests[0]["headers"]["Authorization"], "Bearer " + secret)
        self.assertNotIn(secret, str(error.exception))

    def test_insecure_configuration_is_rejected_before_any_request(self):
        for url in ("http://example.com/v1", "ftp://localhost/v1", "https://user:secret@example.com/v1",
                    "https://example.com/v1?key=secret", "https://example.com/v1#secret"):
            with self.subTest(url), self.assertRaises(ValueError) as error:
                LLMExtractor(url, "test")
            self.assertNotIn("secret", str(error.exception))
        for timeout in (float("nan"), True, 0, 301):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                LLMExtractor(self.stub.url + "/v1", "test", timeout=timeout)
        LLMExtractor(self.stub.url + "/v1", "test", timeout=300)  # the upper bound itself is allowed
        for chunk_size in (True, 101):
            with self.subTest(chunk_size=chunk_size), self.assertRaises(ValueError):
                LLMExtractor(self.stub.url + "/v1", "test").extract(transcript(), chunk_size=chunk_size, overlap=0)
        self.assertEqual(self.stub.requests, [])

    def test_inference_time_sets_availability_but_never_renews_or_backdates(self):
        late = T0 + timedelta(days=2)
        [signal] = self.extract([candidate()], extracted_at=late)
        self.assertEqual((signal.available_at, signal.expires_at), (late, T0 + timedelta(days=1)))
        [signal] = self.extract([candidate()], extracted_at=T0)
        self.assertEqual(signal.available_at, transcript().available_at)
