import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from knowledgeflow.pipeline import Store, load_jsonl, save_json, sync


class CandidateLedgerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name))
        self.ledger = self.store.data / "candidates.jsonl"
        self.ledger.parent.mkdir(parents=True)
        config = {"sources": [{"id": "feed", "title": "Feed", "url": "https://example.test/list", "tier": "A",
                               "authority": "Test", "active": True}],
                  "policy": {"max_items_per_source": 5},
                  "topics": [{"id": "general", "title": "General", "directory": "notes", "keywords": []}]}
        save_json(self.store.config_file, config)
        self.item = {"url": "https://example.test/new", "title": "New result", "summary": "An evidence excerpt. " * 12}

    def test_offline_collection_skips_the_ledger_and_network(self):
        self.ledger.write_bytes(b"broken data")
        with patch("knowledgeflow.pipeline.iter_jsonl", side_effect=AssertionError("ledger opened")), \
             patch("knowledgeflow.pipeline.fetch_source_items", side_effect=AssertionError("network opened")):
            report = sync(self.store, offline=True)
        self.assertEqual(report["sources_checked"], 0)
        self.assertEqual(self.ledger.read_bytes(), b"broken data")

    def test_extend_preserves_history_and_is_idempotent_without_final_newline(self):
        raw = '{"id": "one", "title": "条目\u2028跨段"}\r\n\r\n { "id" : "two" }'.encode("utf-8")
        self.ledger.write_bytes(raw)
        with patch("knowledgeflow.pipeline.fetch_source_items", return_value=[self.item]):
            self.assertEqual(sync(self.store)["new_candidates"], 1)
            after = self.ledger.stat()
            self.assertEqual(sync(self.store)["new_candidates"], 0)
        self.assertEqual(after.st_mtime_ns, self.ledger.stat().st_mtime_ns)
        self.assertTrue(self.ledger.read_bytes().startswith(raw + b"\n"))
        rows = load_jsonl(self.ledger)
        self.assertEqual([row.get("id") for row in rows[:2]], ["one", "two"])
        self.assertEqual(rows[-1]["url"], self.item["url"])

    def test_interruption_discards_partial_increment_and_retry_succeeds(self):
        raw = b'{"id":"kept"}\n'
        self.ledger.write_bytes(raw)
        def interrupt(source, target, **options):
            target.write(b"incomplete")
            raise OSError("interrupted write")
        with patch("knowledgeflow.pipeline.fetch_source_items", return_value=[self.item]):
            with patch("knowledgeflow.pipeline.shutil.copyfileobj", side_effect=interrupt), self.assertRaises(OSError):
                sync(self.store)
            self.assertEqual(self.ledger.read_bytes(), raw)
            self.assertFalse(list(self.store.data.glob(".*.tmp")))
            self.assertEqual(sync(self.store)["new_candidates"], 1)
        self.assertEqual(len(load_jsonl(self.ledger)), 2)

    def test_malformed_online_ledger_never_publishes_an_increment(self):
        original = b'{"id":"old"}\n{"id":'
        self.ledger.write_bytes(original)
        with patch("knowledgeflow.pipeline.fetch_source_items") as fetch, self.assertRaises(json.JSONDecodeError):
            sync(self.store)
        fetch.assert_not_called()
        self.assertEqual(self.ledger.read_bytes(), original)
