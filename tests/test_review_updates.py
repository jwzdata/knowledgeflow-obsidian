import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from knowledgeflow.agent_tools import search_vault
from knowledgeflow.datasets import query_dataset, sync_dataset
from knowledgeflow.pipeline import Store, append_jsonl, fetch_source_items, load_jsonl, run, save_json, sync
from knowledgeflow.review import candidates


class ReviewUpdateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = Store(Path(temporary.name))

    def test_ledger_views_use_first_local_publication_latest_decision_and_live_review(self):
        now = datetime.now().astimezone()
        yesterday = (now - timedelta(days=1)).isoformat()
        today = now.isoformat()
        rows, events = [], []
        for number, name in enumerate(["prior", "reviewed", "deleted", "pending", "high", "low", "rejected"]):
            rows.append(
                dict(
                    id=name,
                    title=name,
                    title_zh="译文" if name == "high" else "",
                    source_id="a" if name != "prior" else "b",
                    url="https://example.org/" + name,
                    discovered_at=yesterday,
                    quality={"overall": 74 if name == "low" else 85},
                )
            )
            path = f"{number}.md"
            if name != "deleted":
                state = "reviewed" if name == "reviewed" else "unreviewed"
                (self.store.vault / path).write_text(f"---\nreview_status: {state}\n---\n# {name}", "utf-8")
            if name == "pending":
                continue
            if name == "prior":
                events.append(dict(candidate_id=name, decision="published", path=path, decided_at=yesterday))
            events.append(dict(candidate_id=name, decision="published", path=path, decided_at=today))
            if name == "rejected":
                events.append(dict(candidate_id=name, decision="rejected", decided_at=today))
        append_jsonl(self.store.data / "candidates.jsonl", rows)
        append_jsonl(self.store.data / "decisions.jsonl", events)
        recent = candidates(self.store, "today", "", 0, 100)
        self.assertEqual({r["id"] for r in recent["results"]}, {"high", "reviewed", "deleted", "low"})
        self.assertEqual(next(r["path"] for r in recent["results"] if r["id"] == "deleted"), "")
        high = candidates(self.store, "priority", "a", 0, 20)
        self.assertEqual([r["title"] for r in high["results"]], ["译文"])
        self.assertEqual(candidates(self.store, "all", "b", 1, 20), {"count": 1, "offset": 1, "results": []})

    def test_partial_evidence_and_due_dates_reach_search_results(self):
        base = "---\ntitle: Topic\nstatus: active\n{}---\ncontext topic"
        for filename, extra in [("a", ""), ("b", "verification: partial\nnext_review: 2000-01-01\n")]:
            (self.store.vault / (filename + ".md")).write_text(base.format(extra), "utf-8")
        result = search_vault(self.store, "topic")
        self.assertEqual([r["source"] for r in result["results"]], ["a.md", "b.md"])
        self.assertEqual(result["results"][1]["quality_labels"], ["待核验", "已到复核日期"])
        self.assertEqual(search_vault(self.store, "unrelated")["count"], 0)

    def test_term_frequency_orders_equally_long_documents(self):
        for name, body in [("rare", "iron zinc gold"), ("often", "iron iron iron")]:
            (self.store.vault / (name + ".md")).write_text("# Example\n" + body, "utf-8")
        result = search_vault(self.store, "iron")
        self.assertEqual(result["results"][0]["source"], "often.md")
        self.assertGreater(result["results"][0]["score"], result["results"][1]["score"])

    def test_official_indexes_dispatch_and_link_filter(self):
        source = {"kind": "official_index", "parser": "gcloud-final-reports", "url": "https://example.test"}
        rows = [
            {
                "id": "incident-1",
                "external_desc": "Storage",
                "updates": [
                    {"text": "Investigating", "when": "2026-01-01"},
                    {"text": "# Incident Report\nDetails", "when": "2026-01-02"},
                ],
            }
        ]
        with patch("knowledgeflow.pipeline._fetch", return_value=json.dumps(rows).encode()):
            self.assertEqual(fetch_source_items(source)[0]["published_at"], "2026-01-02")
        with patch("knowledgeflow.pipeline._fetch", return_value=b"{}"):
            with self.assertRaises(ValueError):
                fetch_source_items(source)
        items = b"<rss><channel><item><title>A</title><link>https://example.test/blog/a</link></item><item><title>B</title><link>https://example.test/jobs/b</link></item></channel></rss>"
        with patch("knowledgeflow.pipeline._fetch", return_value=items):
            self.assertEqual(
                [i["title"] for i in fetch_source_items({"url": source["url"], "include_pattern": "/blog/"})],
                ["A"],
            )

    def test_nfra_reads_only_due_documents_and_recovers_from_mismatched_body(self):
        root = Path(__file__).resolve().parents[1]
        pack = json.loads((root / "examples/production-source-pack.json").read_text("utf-8"))
        source = next(s for s in pack["sources"] if s["id"] == "nfra-news")
        config = json.loads((root / ".knowledgeflow/config.json").read_text("utf-8"))
        config["sources"] = [dict(source, max_items_per_run=1)]
        save_json(self.store.config_file, config)
        today = date.today().isoformat()
        row = {"docId": 18, "docSubtitle": "监管动态", "publishDate": today + " 18:30:00"}
        listing = json.dumps({"rptCode": 200, "data": {"rows": [row, row, dict(row, docId=19)]}}).encode()

        def body(doc_id):
            text = "<head><title>网站导航</title></head><p>银行占比<span>4</span><span>4.9%</span></p>"
            doc = {"docId": doc_id, "docClob": text + "<p>公开信息摘录。</p>" * 12}
            return json.dumps({"rptCode": 200, "data": doc}).encode()

        responses = [listing, body(18), listing, body(99), listing, body(19), listing]
        with patch("knowledgeflow.pipeline._fetch", side_effect=responses) as fetch:
            first = run(self.store)
            self.assertEqual((first["promote"]["promoted"], first["sync"]["deferred_candidates"]), (1, 1))
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(run(self.store, offline=True)["promote"]["promoted"], 0)
            self.assertEqual(fetch.call_count, 2)
            failed = sync(self.store)
            self.assertEqual((failed["source_errors"], failed["new_candidates"], failed["deferred_candidates"]), (1, 0, 1))
            self.assertEqual(run(self.store)["promote"]["promoted"], 1)
            self.assertEqual(sync(self.store)["new_candidates"], 0)
            self.assertEqual(fetch.call_count, 7)
        records = load_jsonl(self.store.data / "candidates.jsonl")
        self.assertEqual([r["url"].split("?")[1] for r in records], ["docId=18&itemId=915", "docId=19&itemId=915"])
        self.assertEqual(records[0]["published_at"], today)
        self.assertEqual(records[0]["publication_date_basis"], "official-index-reported")
        self.assertEqual(records[0]["quality"]["keyword_hits"], ["银行"])
        self.assertTrue(records[0]["summary"].startswith("银行占比44.9%"))

    def test_nfra_rejects_missing_or_invalid_listings(self):
        source = {"kind": "official_index", "parser": "nfra-news", "url": "https://example.test"}
        for payload in (b"<html></html>", b'{"rptCode":500}', b'{"rptCode":200,"data":{"rows":[]}}'):
            with patch("knowledgeflow.pipeline._fetch", return_value=payload), self.assertRaises(ValueError):
                fetch_source_items(source)

    def test_snapshot_replay_revision_and_failed_capture_preserve_last_good_data(self):
        source = "cftc-cot-copper"
        rows = [
            {
                "market_and_exchange_names": "COMEX COPPER",
                "cftc_contract_market_code": "085692",
                "report_date_as_yyyy_mm_dd": (date(2025, 12, 2) - timedelta(weeks=i)).isoformat(),
                "open_interest_all": "100",
                "m_money_positions_long_all": "60",
                "m_money_positions_short_all": "40",
            }
            for i in range(12)
        ]
        with patch("knowledgeflow.datasets.fetch", return_value=json.dumps(rows).encode()):
            first = sync_dataset(self.store, source)
            repeated = sync_dataset(self.store, source)
        self.assertEqual(first["version"], repeated["version"])
        self.assertEqual(repeated["observations"], 36)
        self.assertEqual(repeated["retrieved_at"], first["retrieved_at"])
        rows[0]["open_interest_all"] = "101"
        with patch("knowledgeflow.datasets.fetch", return_value=json.dumps(rows).encode()):
            revision = sync_dataset(self.store, source)
        self.assertNotEqual(revision["version"], first["version"])
        self.assertTrue(
            (self.store.data / "datasets" / source / "versions" / first["version"] / "cot.json").is_file()
        )
        rows[1]["report_date_as_yyyy_mm_dd"] = rows[0]["report_date_as_yyyy_mm_dd"]
        with (
            patch("knowledgeflow.datasets.fetch", return_value=json.dumps(rows).encode()),
            self.assertRaises(ValueError),
        ):
            sync_dataset(self.store, source)
        result = query_dataset(self.store, source, "open_interest_all", "2025-12", 1)
        self.assertEqual(result["matching_observations"], 1)
        self.assertEqual(result["rows"][0]["value"], "101")
        self.assertEqual(result["snapshot"]["version"], revision["version"])
