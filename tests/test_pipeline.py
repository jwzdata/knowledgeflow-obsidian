import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from threading import Event, Lock
from unittest.mock import patch

from knowledgeflow.pipeline import (
    Store,
    append_jsonl,
    canonical_url,
    extract_detail_summary,
    health,
    keyword_matches,
    load_jsonl,
    parse_feed,
    promote,
    render_dashboard,
    run,
    save_json,
    score_item,
    sync,
)
from knowledgeflow.cli import main


CONFIG = {
    "schema_version": 1,
    "project_name": "Test",
    "inbox_note": "20-inbox/00-dashboard.md",
    "home_note": "00-home.md",
    "knowledge_root": "10-kb",
    "policy": {
        "min_score": 60,
        "min_summary_chars": 30,
        "max_age_days": 730,
        "max_items_per_source": 8,
        "max_promotions_per_run": 24,
    },
    "topics": [
        {"id": "ai", "title": "AI", "directory": "10-kb/ai", "keywords": ["agent", "ai"]},
        {"id": "general", "title": "General", "directory": "10-kb/general", "keywords": []},
    ],
    "sources": [
        {"id": "official", "title": "Official feed", "url": "https://example.test/feed.xml", "authority": "Example Authority", "tier": "A", "active": True, "topics": ["ai"], "tags": ["official"]}
    ],
}


class PipelineTest(unittest.TestCase):

    def test_source_limit_queues_older_items_before_new_feed_entries(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        config = store.config()
        config["policy"]["max_items_per_source"] = 1
        save_json(store.config_file, config)
        def feed(names):
            items = "".join(f"<item><title>{name}</title><link>https://example.test/{name}</link></item>" for name in names)
            return f"<rss><channel>{items}</channel></rss>".encode()

        with patch("knowledgeflow.pipeline._fetch", side_effect=[feed(["A", "B", "C"]), feed(["D"]), TimeoutError("offline"), feed(["D"])]):
            self.assertEqual(sync(store)["deferred_candidates"], 2)
            self.assertEqual(sync(store, offline=True)["deferred_candidates"], 2)
            self.assertEqual(sync(store)["deferred_candidates"], 2)
            failed = sync(store)
            self.assertEqual(failed["source_errors"], 1)
            self.assertEqual(failed["new_candidates"], 1)
            self.assertEqual(failed["deferred_candidates"], 1)
            self.assertEqual(sync(store)["deferred_candidates"], 0)
        history = load_jsonl(store.data / "candidates.jsonl")
        self.assertEqual([item["title"] for item in history], ["A", "B", "C", "D"])

    def test_deferred_queue_keeps_entries_beyond_initial_scan_window(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        config = store.config()
        config["sources"][0]["max_items_per_run"] = 2
        save_json(store.config_file, config)
        items = [{"title": str(i), "url": f"https://example.test/{i}"} for i in range(60)]
        with patch("knowledgeflow.pipeline.fetch_source_items", side_effect=[items, []]):
            first = sync(store)
            self.assertEqual((first["new_candidates"], first["deferred_candidates"]), (2, 58))
            second = sync(store)
            self.assertEqual((second["new_candidates"], second["deferred_candidates"]), (2, 56))

    def test_four_digit_note_numbers_continue_after_999(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        folder = store.vault / self.candidate()["topic_directory"]
        folder.mkdir(parents=True)
        for number in (999, 1000):
            (folder / f"{number}-existing.md").write_text("existing", "utf-8")
        append_jsonl(store.data / "candidates.jsonl", [self.candidate()])
        path = Path(promote(store)["items"][0]["path"])
        self.assertTrue(path.name.startswith("1001-"))

    def test_candidate_translations_survive_promotion(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        item = {**self.candidate(), "title_zh": "智能体框架", "summary_zh": "可搜索的中文摘要"}
        append_jsonl(store.data / "candidates.jsonl", [item])
        result = promote(store)
        note = (store.vault / result["items"][0]["path"]).read_text("utf-8")
        self.assertIn('title_zh: "智能体框架"', note)
        self.assertIn('summary_zh: "可搜索的中文摘要"', note)

    def test_parallel_listings_preserve_source_order_and_duplicate_ownership(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        config = store.config()
        template = config["sources"][0]
        config["sources"] = [dict(template, id=name, title=name, url=f"https://{name}.test/feed")
                             for name in ("first", "second", "broken")]
        save_json(store.config_file, config)
        second_ready = Event()

        def fetch(source):
            if source["id"] == "first" and not second_ready.wait(3):
                raise AssertionError("different hosts should overlap")
            if source["id"] == "broken":
                raise TimeoutError("source timeout")
            if source["id"] == "second":
                second_ready.set()
            return [{"title": name, "summary": "evidence " * 30, "url": f"https://article.test/{name}"}
                    for name in ("shared", source["id"])]

        with patch("knowledgeflow.pipeline.fetch_source_items", side_effect=fetch) as read:
            report = sync(store)
            offline = sync(store, offline=True)
            self.assertEqual(read.call_count, 3)
        rows = load_jsonl(store.data / "candidates.jsonl")
        self.assertEqual([(r["title"], r["source_id"]) for r in rows],
                         [("shared", "first"), ("first", "first"), ("second", "second")])
        self.assertEqual([r["status"] for r in report["results"]], ["ok", "ok", "error"])
        self.assertEqual((report["sources_checked"], report["source_errors"], offline["sources_checked"]), (3, 1, 0))
        self.assertTrue(all(r["fetch_ms"] >= 0 for r in report["results"]))
        status = render_dashboard(store)["source_check"]
        self.assertEqual((status["state"], status["latest_mode"], status["sources"]), ("error", "offline", 3))
        self.assertEqual(status["duration_ms"], report["duration_ms"])
        times = [row["fetch_ms"] for row in status["slowest_fetches"]]
        self.assertEqual(times, sorted(times, reverse=True))

    def test_slow_first_listing_leaves_work_for_the_other_reader(self):
        from knowledgeflow.source_fetch import ordered_fetch

        sources = [{"id": i, "url": f"https://host-{i}.test/feed"} for i in range(3)]
        third_started = Event()

        def read(source, _):
            if source["id"] == 0 and not third_started.wait(2):
                raise TimeoutError("third listing could not start while the first was waiting")
            if source["id"] == 2:
                third_started.set()
            return source["id"]

        outcomes = [outcome for _, outcome in ordered_fetch(sources, read, workers=2)]
        self.assertEqual([outcome.error for outcome in outcomes], [None] * 3)
        self.assertEqual([outcome.value for outcome in outcomes], [0, 1, 2])

    def test_listing_worker_limits_and_host_serialization(self):
        from knowledgeflow.source_fetch import ordered_fetch
        sources = [{"id": i, "url": f"https://{host}.test/{i}"} for i, host in enumerate(("a", "a", "b", "b"))]
        first_started, other_started = Event(), Event()
        guard = Lock()
        active_hosts = set()
        collisions = []

        def fetch(source, _):
            host = source["url"].split("/")[2]
            with guard:
                if host in active_hosts:
                    collisions.append(host)
                active_hosts.add(host)
            try:
                if source["id"] == 0:
                    first_started.set()
                    if not other_started.wait(3):
                        raise AssertionError("other host never ran")
                if source["id"] == 2:
                    if not first_started.wait(3):
                        raise AssertionError("first host never ran")
                    other_started.set()
                return source["id"]
            finally:
                with guard:
                    active_hosts.discard(host)

        results = [outcome for _, outcome in ordered_fetch(sources, fetch, 4)]
        self.assertEqual([row.error for row in results], [None] * 4)
        self.assertEqual([row.value for row in results], list(range(4)))
        self.assertEqual(collisions, [])
        self.assertEqual([row.value for _, row in ordered_fetch(sources, lambda src, _: src["id"], 1)], list(range(4)))
        for invalid in (0, 9, True, "4", 1.5):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                list(ordered_fetch(sources, fetch, invalid))

    def make_store(self):
        temp = tempfile.TemporaryDirectory()
        vault = Path(temp.name)
        config_file = vault / ".knowledgeflow/config.json"
        config_file.parent.mkdir(parents=True)
        config_file.write_text(json.dumps(CONFIG), "utf-8")
        return temp, Store(vault)

    def candidate(self):
        return {
            "id": "ki-0123456789abcdef",
            "status": "pending",
            "title": "A practical AI agent evaluation framework",
            "url": "https://example.test/research/agent-evaluation",
            "summary": "A sufficiently detailed source summary explaining the evaluation framework and its intended use.",
            "published_at": "2026-07-20",
            "discovered_at": "2026-07-22T00:00:00+00:00",
            "source_id": "official",
            "source_title": "Official feed",
            "source_authority": "Example Authority",
            "source_tier": "A",
            "topic_id": "ai",
            "topic_title": "AI",
            "topic_directory": "10-kb/ai",
            "tags": ["official"],
            "quality": {"overall": 91.0, "authority": 100, "relevance": 90, "freshness": 100, "structured": 88, "keyword_hits": ["agent", "ai"]},
        }

    def test_canonical_url_removes_tracking_and_fragment(self):
        self.assertEqual(
            canonical_url("HTTPS://Example.COM/a/?utm_source=x&keep=1#part"),
            "https://example.com/a?keep=1",
        )

    def test_parse_rss_and_atom(self):
        rss = b"""<rss><channel><item><title>AI update</title><link>https://example.test/a</link><description>Useful &amp; structured summary</description><pubDate>Mon, 20 Jul 2026 10:00:00 GMT</pubDate></item></channel></rss>"""
        atom = b"""<feed xmlns='http://www.w3.org/2005/Atom'><entry><title>Agent paper</title><link href='/paper'/><summary>New research</summary><updated>2026-07-21T12:00:00Z</updated></entry></feed>"""
        self.assertEqual(parse_feed(rss)[0]["title"], "AI update")
        self.assertEqual(parse_feed(atom, "https://example.test/feed")[0]["url"], "https://example.test/paper")
        self.assertEqual(parse_feed(b"<rss><channel/></rss>"), [])
        self.assertEqual(parse_feed(b"<rss><item><title>No link</title></item></rss>", "https://example.test/feed")[0]["url"], "")
        with self.assertRaises(ValueError):
            parse_feed(b"<html><body>Temporarily unavailable</body></html>")

    def test_cli_reports_failed_sources_and_offline_preserves_last_online_state(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        args = ["knowledgeflow", "--vault", str(store.vault), "run"]
        output = io.StringIO()
        with patch("sys.argv", args), redirect_stdout(output):
            with patch("knowledgeflow.pipeline._fetch", side_effect=TimeoutError("source timed out")):
                with self.assertRaises(SystemExit) as error:
                    main()
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(json.loads(output.getvalue())["sync"]["source_errors"], 1)
        with patch("knowledgeflow.pipeline._fetch") as fetch:
            result = run(store, offline=True, retry_rejected=True)
        fetch.assert_not_called()
        self.assertEqual(result["dashboard"]["source_check"]["latest_mode"], "offline")
        self.assertEqual(result["dashboard"]["source_check"]["state"], "error")
        self.assertEqual(result["health"]["source_errors"], 1)

    def test_first_offline_run_keeps_legacy_online_status(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        save_json(store.data / "sync_latest.json", {
            "ran_at": "2026-11-15T00:00:00+00:00", "offline": False, "source_errors": 0, "sources": 1,
        })
        report = run(store, offline=True)
        self.assertEqual(report["health"]["source_check"]["state"], "ok")
        self.assertEqual(report["dashboard"]["source_check"]["checked_at"], "2026-11-15T00:00:00+00:00")

    def test_extract_detail_summary_ignores_navigation_and_scripts(self):
        html = """
        <nav>Navigation should not enter the evidence summary</nav>
        <main class='article-body'><h1>Official update</h1><p>Primary evidence is in the article body.</p>
        <script>secret_tracking_payload()</script></main>
        """
        summary = extract_detail_summary(html)
        self.assertIn("Primary evidence is in the article body", summary)
        self.assertNotIn("Navigation should not", summary)
        self.assertNotIn("secret_tracking", summary)

    def test_score_is_bounded_and_explained(self):
        item = {"title": "AI agent", "summary": "x" * 200, "url": "https://example.test/a", "published_at": "2026-07-20"}
        result = score_item(item, CONFIG["sources"][0], ["ai", "agent"], CONFIG)
        self.assertGreaterEqual(result["overall"], 60)
        self.assertLessEqual(result["overall"], 100)
        self.assertEqual(result["keyword_hits"], ["ai", "agent"])

    def test_short_ascii_keyword_uses_word_boundaries(self):
        self.assertTrue(keyword_matches("AI agent systems", "ai"))
        self.assertFalse(keyword_matches("differential equations", "ai"))
        self.assertTrue(keyword_matches("智能体工程", "智能体"))

    def test_promote_numbers_routes_and_never_reflows(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        append_jsonl(store.data / "candidates.jsonl", [self.candidate()])
        first = promote(store)
        self.assertEqual(first["promoted"], 1)
        relative = Path(first["items"][0]["path"])
        self.assertTrue(relative.name.startswith("001-2026-07-20-"))
        note = store.vault / relative
        text = note.read_text("utf-8")
        self.assertIn("auto_ingested: true", text)
        self.assertIn("candidate_id:", text)
        self.assertIn("自动入库 · 待抽检", text)
        note.unlink()
        second = promote(store)
        self.assertEqual(second["promoted"], 0)
        self.assertFalse(note.exists())
        self.assertEqual(len(load_jsonl(store.data / "decisions.jsonl")), 1)

    def test_dashboard_and_health_contract(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        append_jsonl(store.data / "candidates.jsonl", [self.candidate()])
        promote(store)
        status = render_dashboard(store)
        report = health(store)
        self.assertEqual(status["published"], 1)
        self.assertTrue(report["healthy"])
        self.assertEqual(report["generated_notes"], 1)
        self.assertTrue((store.vault / CONFIG["inbox_note"]).exists())

    def test_health_requires_values_in_note_properties(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        (store.vault / "manual.md").write_text("# Code example\n```\nauto_ingested: true\n```\n", "utf-8")
        (store.vault / "incomplete.md").write_text(
            "\ufeff---\nauto_ingested: true\nsources: []\n---\n"
            "candidate_id: something\nreview_status: unreviewed\nverification: source-only\n",
            "utf-8",
        )
        report = health(store)
        self.assertFalse(report["healthy"])
        self.assertEqual(report["generated_notes"], 1)
        self.assertEqual(len(report["metadata_errors"]), 4)

    def test_broad_source_requires_topic_keyword(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        config = store.config()
        config["sources"][0]["require_keyword"] = True
        store.config_file.write_text(json.dumps(config), "utf-8")
        candidate = self.candidate()
        candidate["quality"]["keyword_hits"] = []
        append_jsonl(store.data / "candidates.jsonl", [candidate])
        result = promote(store, dry_run=True)
        self.assertEqual(result["promoted"], 0)
        self.assertEqual(result["rejected"], 1)
        self.assertIn("required-topic-keyword-missing", result["rejected_items"][0]["reasons"])

    def test_retry_rejected_requeues_after_detail_enrichment(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        config = store.config()
        config["sources"][0]["kind"] = "html_detail"
        store.config_file.write_text(json.dumps(config), "utf-8")
        candidate = self.candidate()
        candidate["summary"] = ""
        append_jsonl(store.data / "candidates.jsonl", [candidate])
        append_jsonl(store.data / "decisions.jsonl", [{"candidate_id": candidate["id"], "decision": "rejected", "reason": "summary<30"}])
        enriched = "A detailed official page summary with enough evidence context to pass the promotion gate."
        with patch("knowledgeflow.pipeline.fetch_detail_summary", return_value=enriched):
            result = promote(store, retry_rejected=True)
        self.assertEqual(result["requeued"], 1)
        self.assertEqual(result["promoted"], 1)
        decisions = load_jsonl(store.data / "decisions.jsonl")
        self.assertEqual([row["decision"] for row in decisions[-2:]], ["requeued", "published"])
        self.assertEqual(load_jsonl(store.data / "candidates.jsonl")[0]["summary"], enriched)

    def test_offline_skips_detail_fetch_and_deferred_retry_is_promoted_later(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        config = store.config()
        config["sources"][0]["detail_fallback"] = True
        config["policy"]["max_promotions_per_run"] = 1
        store.config_file.write_text(json.dumps(config), "utf-8")
        first = self.candidate()
        second = {**first, "id": "ki-fedcba9876543210", "summary": ""}
        append_jsonl(store.data / "candidates.jsonl", [first, second])
        append_jsonl(store.data / "decisions.jsonl", [{"candidate_id": second["id"], "decision": "rejected"}])
        with patch("knowledgeflow.pipeline.fetch_detail_summary") as fetch:
            offline = run(store, offline=True, retry_rejected=True)
        fetch.assert_not_called()
        self.assertFalse(offline["promote"]["retry_rejected"])
        # Reset the fixture to a run with both a stronger pending item and an enriched retry.
        (store.data / "decisions.jsonl").unlink()
        (store.vault / offline["promote"]["items"][0]["path"]).unlink()
        append_jsonl(store.data / "decisions.jsonl", [{"candidate_id": second["id"], "decision": "rejected"}])
        enriched = "An official AI agent page explaining the evaluation framework and its intended use in sufficient detail."
        with patch("knowledgeflow.pipeline.fetch_detail_summary", return_value=enriched):
            report = promote(store, retry_rejected=True)
        self.assertEqual(report["deferred"], 1)
        self.assertEqual(render_dashboard(store)["pending"], 1)
        self.assertEqual(promote(store)["items"][0]["id"], second["id"])

    def test_offline_short_candidate_resumes_on_an_online_run_without_duplicate_notes(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        config = store.config()
        config["sources"][0]["detail_fallback"] = True
        save_json(store.config_file, config)
        row = {**self.candidate(), "summary": "A short excerpt"}
        append_jsonl(store.data / "candidates.jsonl", [row])
        ledger = store.data / "decisions.jsonl"
        with patch("knowledgeflow.pipeline.fetch_source_items", return_value=[]), \
             patch("knowledgeflow.pipeline.fetch_detail_summary", side_effect=AssertionError("unexpected request")):
            first = run(store, offline=True, retry_rejected=True)
            self.assertEqual((first["promote"]["awaiting_detail"], first["dashboard"]["pending"]), (1, 1))
            self.assertEqual(first["promote"]["rejected"], 0)
            self.assertEqual(load_jsonl(ledger)[0]["mode"], "offline-detail")
            decisions = ledger.read_bytes()
            run(store, offline=True)
            self.assertEqual(promote(store)["awaiting_detail"], 1)
            self.assertEqual(promote(store, retry_rejected=True)["awaiting_detail"], 1)
            self.assertEqual(ledger.read_bytes(), decisions)

        detail = self.candidate()["summary"]
        with patch("knowledgeflow.pipeline.fetch_source_items", return_value=[]), \
             patch("knowledgeflow.pipeline.fetch_detail_summary", side_effect=["", "tiny", detail]) as fetch:
            for _ in range(2):
                unavailable = run(store)
                self.assertEqual(unavailable["promote"]["awaiting_detail"], 1)
                self.assertEqual(unavailable["dashboard"]["pending"], 1)
                self.assertEqual(ledger.read_bytes(), decisions)
                self.assertEqual(load_jsonl(store.data / "candidates.jsonl")[0]["summary"], row["summary"])
            complete = run(store)
            self.assertEqual((complete["promote"]["promoted"], complete["dashboard"]["pending"]), (1, 0))
            self.assertEqual(run(store)["promote"]["promoted"], 0)
            self.assertEqual(fetch.call_count, 3)
        self.assertEqual([e["decision"] for e in load_jsonl(ledger)], ["requeued", "published"])
        self.assertEqual(len(list((store.vault / row["topic_directory"]).glob("*.md"))), 1)

    def test_offline_keeps_other_filter_decisions_and_only_defers_fetchable_details(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        config = store.config()
        config["sources"][0]["detail_fallback"] = True
        config["sources"].append({**config["sources"][0], "id": "no-detail", "detail_fallback": False})
        save_json(store.config_file, config)
        base = {**self.candidate(), "summary": "short"}
        items = [{**base, "id": "low", "quality": {"overall": 5}},
                 {**base, "id": "unsupported", "source_id": "no-detail"},
                 {**base, "id": "missing-url", "url": ""},
                 {**base, "id": "removed"}, {**base, "id": "rejected"}, {**base, "id": "published"}]
        append_jsonl(store.data / "candidates.jsonl", items)
        ledger = store.data / "decisions.jsonl"
        old = [{"candidate_id": state, "decision": state} for state in ("removed", "rejected", "published")]
        old[-1]["path"] = "10-kb/ai/previously-published.md"
        append_jsonl(ledger, old)
        with patch("knowledgeflow.pipeline.fetch_detail_summary", side_effect=AssertionError("unexpected request")):
            report = run(store, offline=True, retry_rejected=True)["promote"]
        self.assertEqual(report["awaiting_detail"], 0)
        self.assertEqual({item["id"] for item in report["rejected_items"]}, {"low", "unsupported", "missing-url"})
        self.assertEqual(load_jsonl(ledger)[:len(old)], old)
        self.assertEqual(len(load_jsonl(ledger)), len(items))

    def test_dry_run_simulates_sequential_numbers(self):
        temp, store = self.make_store()
        self.addCleanup(temp.cleanup)
        first = self.candidate()
        second = self.candidate()
        second["id"] = "ki-fedcba9876543210"
        second["url"] = "https://example.test/research/second"
        second["title"] = "A second AI agent framework"
        append_jsonl(store.data / "candidates.jsonl", [first, second])
        result = promote(store, dry_run=True)
        names = [Path(item["path"]).name for item in result["items"]]
        self.assertTrue(names[0].startswith("001-"))
        self.assertTrue(names[1].startswith("002-"))
        self.assertFalse((store.vault / first["topic_directory"]).exists())


if __name__ == "__main__":
    unittest.main()
