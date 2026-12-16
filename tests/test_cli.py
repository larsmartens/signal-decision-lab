"""Public `signal-lab` commands end to end; no remote providers or investment assertions."""
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from signal_lab.cli import main
from signal_lab.extract import extract_rules
from signal_lab.ingest import load_transcript, write_json
from signal_lab.models import jsonable
from signal_lab.report import render_report


ROOT = Path(__file__).resolve().parents[1]
TRANSCRIPT = ROOT / "examples/synthetic-transcript.json"
BARS = ROOT / "examples/synthetic-bars.csv"


class CommandTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name)

    def cli(self, *args):
        with redirect_stdout(StringIO()) as stream:
            code = main(list(args))
        return code, stream.getvalue()

    def test_module_demo_runs_the_pipeline_and_writes_an_honest_report(self):
        completed = subprocess.run([sys.executable, "-m", "signal_lab", "demo", "--out", str(self.output),
                                    "--format", "json"], cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        summary = json.loads(completed.stdout)
        self.assertEqual((summary["entries"], summary["completed_trades"], summary["model_calls"]), (1, 1, 0))
        bundle = json.loads((self.output / "run.json").read_text())
        self.assertEqual(bundle["transcript"]["kind"], "synthetic")
        self.assertEqual(bundle["replay"]["trades"][0]["entry_time"], "2026-01-01T01:00:00Z")
        self.assertIn("SYNTHETIC SCENARIO", (self.output / "report.html").read_text())
        manifest = json.loads((self.output / "manifest.json").read_text())
        self.assertEqual(len(manifest["sha256_canonical_payload"]), 64)

    def test_extract_review_replay_round_trip_with_explicit_historical_times(self):
        extracted, reviewed, replayed = (self.output / name for name in ("extracted.json", "reviewed.json", "replay.json"))
        self.assertEqual(self.cli("extract", str(TRANSCRIPT), "--as-of", "2026-01-01T00:05:00Z",
                                  "--out", str(extracted))[0], 0)
        first = json.loads(extracted.read_text())["signals"][0]
        self.assertFalse(first["reviewed"])
        self.assertEqual((first["level"], first["stop"], first["target"]), (100000, 97000, 108000))
        self.assertEqual(self.cli("review", "--input", str(extracted), "--signal", first["id"], "--reviewer", "tester",
                                  "--reviewed-at", "2026-01-01T00:10:00Z", "--out", str(reviewed))[0], 0)
        code, stdout = self.cli("replay", "--signals", str(reviewed), "--bars", str(BARS), "--out", str(replayed),
                                "--report", str(self.output / "report.html"), "--format", "json")
        self.assertEqual((code, json.loads(stdout)["entries"]), (0, 1))
        saved = json.loads(replayed.read_text())
        self.assertEqual(saved["replay"]["summary"]["entries"], 1)
        self.assertEqual(saved["input_hashes"], {"signals": hashlib.sha256(reviewed.read_bytes()).hexdigest(),
                                                 "bars": hashlib.sha256(BARS.read_bytes()).hexdigest()})

    def test_replay_rejects_a_signal_whose_numbers_are_not_in_its_quote(self):
        source = load_transcript(TRANSCRIPT)
        forged = replace(extract_rules(source)[0], stop=108000, reviewed=True)
        write_json(self.output / "forged.json", {"schema_version": 1, "transcript": source, "signals": [forged]})
        code, _ = self.cli("replay", "--signals", str(self.output / "forged.json"), "--bars", str(BARS),
                           "--out", str(self.output / "bad.json"))
        self.assertEqual(code, 1)
        self.assertFalse((self.output / "bad.json").exists())

    def test_no_arguments_lists_the_next_commands(self):
        code, stdout = self.cli()
        self.assertEqual(code, 0)
        self.assertIn("python -m signal_lab demo", stdout)

    def test_unknown_flag_is_a_usage_error(self):
        code, stdout = self.cli("demo", "--judeg", "jev")
        self.assertEqual(code, 2)
        self.assertIn("--help", stdout)

    def test_report_escapes_source_text_and_rejects_markup_in_statistics(self):
        source = load_transcript(TRANSCRIPT)
        bundle = {"transcript": jsonable(source), "signals": jsonable(extract_rules(source))}
        bundle["signals"][0]["evidence"][0]["quote"] = "<script>window.PWNED=1</script>"
        render_report(bundle, self.output / "report.html")
        page = (self.output / "report.html").read_text()
        self.assertIn("&lt;script&gt;window.PWNED=1&lt;/script&gt;", page)
        self.assertNotIn("<script>window.PWNED=1</script>", page)
        with self.assertRaises(ValueError):
            render_report({"signals": [], "replay": {"summary": {"entries": "<img src=x onerror=alert(1)>"}}},
                          self.output / "malicious.html")
        self.assertFalse((self.output / "malicious.html").exists())
