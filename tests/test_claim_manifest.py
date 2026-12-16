"""Public claim references must rebuild exact local evidence without publishing captions."""
from __future__ import annotations

from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import runpy
import tempfile
import unittest

from signal_lab.claim_manifest import export_manifest, load_manifest, load_review_inputs
from signal_lab.models import Evidence, Segment, Transcript, jsonable
from signal_lab.semantic_claims import GroundedField, SemanticClaim


ROOT = Path(__file__).resolve().parents[1]
CAPTURED = datetime(2026, 11, 13, 23, tzinfo=timezone.utc)
SOURCE = Transcript("synthetic-context", "Synthetic discussion", "https://example.com/synthetic", CAPTURED, CAPTURED, (
    Segment("s1", 0, 10, "The preceding chart showed Bitcoin's volatility indicator."),
    Segment("s2", 10, 20, "À propos, Ethereum could advance toward 3200."),
    Segment("s3", 20, 30, "If it closes the day above 3000, that move becomes more likely."),
    Segment("s4", 30, 40, "A daily close below 2800 cancels that scenario."),
    Segment("s5", 40, 50, "I have not given a deadline for the move."),
), kind="synthetic")
TRANSCRIPTS = {SOURCE.source_id: SOURCE}


def private_bundle() -> dict:
    def field(value, segment, quote):
        return GroundedField(value, (Evidence(segment, quote),))

    claim = SemanticClaim(
        id="eth-conditional", source_id=SOURCE.source_id, first_segment_id="s2", last_segment_id="s5",
        ticker=field("ETH", "s2", "Ethereum"), stance="conditional",
        expected_move=field("A possible rise toward 3,200.", "s2", "could advance toward 3200."),
        conditions=(field("A daily close above 3,000.", "s3", "If it closes the day above 3000"),),
        invalidation=field("A daily close below 2,800.", "s4", "A daily close below 2800 cancels that scenario."),
        timeframe=GroundedField(None, ()), targets=(field("3,200", "s2", "3200"),),
        interpretation="The condition and cancellation apply to Ethereum. No move deadline is specified.",
        author_kind="assistant", author_name="Synthetic fixture author", created_at=CAPTURED)
    return {"schema_version": 1, "selection_basis": "Synthetic evidence reference test.", "claims": [claim.to_dict()]}


class ClaimManifestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.public = export_manifest(private_bundle(), TRANSCRIPTS)

    def save(self, value, name="claims.json") -> Path:
        path = self.root / name
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    def test_export_publishes_offsets_not_quotes_and_round_trips_exactly(self):
        serialized = json.dumps(self.public, ensure_ascii=False)
        self.assertNotIn('"quote":', serialized)
        self.assertNotIn("could advance toward 3200.", serialized)
        evidence = self.public["claims"][0]["ticker"]["evidence"][0]
        self.assertEqual((evidence["start_char"], evidence["end_char"]), (len("À propos, "), len("À propos, Ethereum")))
        selection, claims = load_manifest(self.save(self.public), TRANSCRIPTS)
        self.assertEqual(claims[0].to_dict(), private_bundle()["claims"][0])

    def test_changed_source_text_rejects_the_whole_source(self):
        changed = replace(SOURCE, segments=(replace(SOURCE.segments[0], text="A different introduction."),
                                            *SOURCE.segments[1:]))
        with self.assertRaises(ValueError):
            load_manifest(self.save(self.public), {SOURCE.source_id: changed})

    def test_tampered_references_and_unpinned_sources_are_rejected(self):
        for name, mutation in (("hash", {"quote_sha256": "0" * 64}), ("offset", {"end_char": 9999}),
                               ("segment time", {"start_seconds": 11}),
                               ("inline caption text", {"quote": "unwanted caption text"})):
            altered = deepcopy(self.public)
            altered["claims"][0]["ticker"]["evidence"][0].update(mutation)
            with self.subTest(name), self.assertRaises(ValueError):
                load_manifest(self.save(altered), TRANSCRIPTS)
        altered = deepcopy(self.public)
        altered["claims"][0]["source_id"] = "different"
        with self.assertRaises(ValueError):
            load_manifest(self.save(altered), TRANSCRIPTS)
        duplicate = json.dumps(self.public).replace('"schema_version": 1', '"schema_version": 1, "schema_version": 1', 1)
        (self.root / "duplicate.json").write_text(duplicate, encoding="utf-8")
        with self.assertRaises(ValueError):
            load_manifest(self.root / "duplicate.json", TRANSCRIPTS)

    def test_annotation_without_its_source_or_outside_its_context_cannot_be_exported(self):
        with self.assertRaises(ValueError):
            export_manifest(private_bundle(), {})
        for name, evidence in (("quote not in the caption", {"segment_id": "s2", "quote": "not present in the transcript"}),
                               ("quote outside the selected context", {"segment_id": "s1", "quote": "Bitcoin's volatility"})):
            private = private_bundle()
            private["claims"][0]["ticker"]["evidence"][0] = evidence
            with self.subTest(name), self.assertRaises(ValueError):
                export_manifest(private, TRANSCRIPTS)

    def test_source_id_cannot_escape_the_transcript_directory(self):
        altered = deepcopy(self.public)
        altered["claims"][0]["source_id"] = "../outside"
        with self.assertRaises(ValueError):
            load_review_inputs(self.save(altered), self.root)

    def test_checker_script_validates_without_a_model_request_or_caption_output(self):
        transcripts = self.root / "transcripts"
        transcripts.mkdir()
        (transcripts / f"{SOURCE.source_id}.json").write_text(json.dumps(jsonable(SOURCE)), encoding="utf-8")
        checker = runpy.run_path(str(ROOT / "scripts/check_semantic_claims.py"))["main"]
        tampered = deepcopy(self.public)
        tampered["claims"][0]["ticker"]["evidence"][0]["quote_sha256"] = "0" * 64
        for name, manifest, code, status in (("valid", self.public, 0, "validated"),
                                             ("tampered", tampered, 1, "error")):
            with self.subTest(name), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(checker(["--claims", str(self.save(manifest)), "--transcripts", str(transcripts)]), code)
            report = json.loads(output.getvalue())
            self.assertEqual((report["status"], report["model_requests"]), (status, 0))
            self.assertNotIn("Ethereum", output.getvalue())
