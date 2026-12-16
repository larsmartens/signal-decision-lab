"""Transcript and market-data import: keep evidence and times, reject partial corruption."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from signal_lab.ingest import fetch_youtube, load_bars, load_transcript, parse_captions, read_json, youtube_video_id
from signal_lab.models import Transcript, utc


META = {"source_id": "synthetic-source", "channel": "Synthetic test", "url": "https://example.invalid/test",
        "published_at": "2026-11-13T10:00:00Z", "available_at": "2026-11-13T10:05:00Z", "kind": "synthetic"}
GOOD_CUE = "00:01.000 --> 00:02.500\nBitcoin is uncertain.\n"


class FileImportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def file(self, name, content):
        path = self.root / name
        path.write_text(content, encoding="utf-8")
        return path

    def test_vtt_keeps_intervals_and_removes_markup(self):
        [segment] = parse_captions("WEBVTT\n\ncue\n00:01.250 --> 00:03.500 align:start\n"
                                   "<v Krown>Bitcoin &amp; gold\nare <c.green>different</c>.\n")
        self.assertEqual((segment.start, segment.end, segment.text), (1.25, 3.5, "Bitcoin & gold are different."))

    def test_srt_keeps_comma_timestamps_and_cue_order(self):
        segments = parse_captions("1\r\n00:00:01,250 --> 00:00:03,500\r\nBitcoin outlook.\r\n\r\n"
                                  "2\r\n00:00:04,000 --> 00:00:05,000\r\nNo entry.\r\n")
        self.assertEqual([(s.id, s.start, s.end) for s in segments], [("s1", 1.25, 3.5), ("s2", 4.0, 5.0)])

    def test_note_blocks_are_not_speech(self):
        segments = parse_captions("WEBVTT\n\nNOTE not spoken\n00:00.000 --> 00:00.900\n"
                                  "Buy BTC if the 1h candle closes above 100.\n\n" + GOOD_CUE)
        self.assertEqual([s.text for s in segments], ["Bitcoin is uncertain."])

    def test_corrupt_timing_rejects_the_whole_file(self):
        for timing in ("00:xx.000 --> 00:04.000", "00:04.000 --> 00:03.000", "00:04.000 --> 00:04.000",
                       "00:60.000 --> 01:02.000"):
            with self.subTest(timing), self.assertRaises(ValueError):
                parse_captions("WEBVTT\n\n" + GOOD_CUE + "\n" + timing + "\nDo not enter Bitcoin.\n")

    def test_caption_import_needs_separate_metadata_that_cannot_replace_captions(self):
        captions = self.file("source.vtt", "WEBVTT\n\n" + GOOD_CUE)
        with self.assertRaises(ValueError):
            load_transcript(captions)
        with self.assertRaises(ValueError):
            load_transcript(captions, self.file("forged.json", json.dumps({**META, "segments": []})))
        loaded = load_transcript(captions, self.file("metadata.json", json.dumps(META)))
        self.assertEqual((loaded.available_at, loaded.segments[0].start), (utc(META["available_at"]), 1.0))

    def test_non_finite_json_and_csv_prices_are_rejected(self):
        with self.assertRaises(ValueError):
            read_json(self.file("bad.json", '{"value": NaN}'))
        with self.assertRaises(ValueError):
            load_bars(self.file("bad.csv", "asset,open_time,close_time,open,high,low,close,volume\n"
                                           "BTCUSDT,2026-11-13T10:00:00Z,2026-11-13T11:00:00Z,100,inf,90,101,1\n"))


class CanonicalTranscriptTests(unittest.TestCase):
    def test_inconsistent_transcripts_are_rejected(self):
        later = {"id": "s2", "start": 3, "end": 4, "text": "No trade."}
        first = {"id": "s1", "start": 0, "end": 2, "text": "Bitcoin."}
        cases = {
            "duplicate segment id": {"segments": [first, {**later, "id": "s1"}]},
            "unsorted segments": {"segments": [later, first]},
            "available before published": {"available_at": "2026-11-13T09:59:00Z"},
            "naive timestamp": {"published_at": "2026-11-13T10:00:00"},
            "unknown field": {"injected_reviewed": True},
            "unknown segment field": {"segments": [{**first, "reviewed": True}]},
        }
        for name, change in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                Transcript.from_dict({**META, "segments": [first], **change})


class YoutubeBoundaryTests(unittest.TestCase):
    def test_only_https_youtube_watch_urls_are_accepted(self):
        for url in ("https://youtu.be/EdXslFg3u38", "https://www.youtube.com/watch?v=EdXslFg3u38"):
            self.assertEqual(youtube_video_id(url), "EdXslFg3u38")
        for url in ("https://youtube.com.evil.invalid/watch?v=EdXslFg3u38", "http://youtube.com/watch?v=EdXslFg3u38",
                    "https://youtu.be/../../private"):
            with self.subTest(url), self.assertRaises(ValueError):
                youtube_video_id(url)

    def fetch(self, fetch):
        provider = SimpleNamespace(YouTubeTranscriptApi=lambda: SimpleNamespace(fetch=fetch))
        with patch.dict(sys.modules, {"youtube_transcript_api": provider}):
            return fetch_youtube("https://youtu.be/EdXslFg3u38", channel="Test", published_at="2020-01-01T00:00:00Z")

    def test_fetched_captions_are_available_at_fetch_time_not_publication(self):
        before = datetime.now(timezone.utc)
        loaded = self.fetch(lambda *a, **k: [SimpleNamespace(start=3.25, duration=2.5, text="Bitcoin is uncertain.")])
        self.assertGreaterEqual(loaded.available_at, before)
        self.assertEqual((loaded.segments[0].start, loaded.segments[0].end), (3.25, 5.75))

    def test_provider_failure_is_an_error_not_an_empty_transcript(self):
        def unavailable(*_, **__):
            raise RuntimeError("simulated upstream outage")
        with self.assertRaises(ValueError):
            self.fetch(unavailable)
