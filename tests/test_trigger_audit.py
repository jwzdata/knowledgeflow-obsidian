import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from knowledgeflow.cli import main
from knowledgeflow.pipeline import Store, save_json
from test_pipeline import CONFIG


class TriggerAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name))
        save_json(self.store.config_file, CONFIG)
        self.log = self.store.data / "trigger_log.jsonl"

    def invoke(self, *args):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch("sys.argv", ["knowledgeflow", "--vault", str(self.store.vault), *args]), \
             redirect_stdout(stdout), redirect_stderr(stderr):
            main()
        return stdout.getvalue(), stderr.getvalue()

    def records(self):
        return [json.loads(line) for line in self.log.read_text("utf-8").splitlines()]

    def test_cli_records_only_updates_with_origin_and_calling_process(self):
        with patch.dict(os.environ, {"KNOWLEDGEFLOW_TRIGGER": "obsidian-manual"}):
            self.invoke("search", "steel")
            self.invoke("promote", "--dry-run")
            self.assertFalse(self.log.exists())
            self.invoke("run", "--offline")
        with patch.dict(os.environ, {"KNOWLEDGEFLOW_TRIGGER": "scheduled"}):
            self.invoke("sync", "--offline")
        with patch.dict(os.environ, {"KNOWLEDGEFLOW_TRIGGER": "arbitrary untrusted trigger"}):
            self.invoke("sync", "--offline")
        rows = self.records()
        self.assertEqual([row["trigger"] for row in rows], ["obsidian-manual", "scheduled", "external"])
        self.assertEqual([row["command"] for row in rows], ["run", "sync", "sync"])
        for row in rows:
            self.assertIsNotNone(datetime.fromisoformat(row["started_at"]).tzinfo)
            self.assertEqual(row["pid"], os.getpid())
            self.assertEqual(row["parent_pid"], os.getppid())
            self.assertEqual(row["callers"][0]["pid"], os.getppid())
            self.assertTrue(row["offline"])

    def test_start_survives_failure_in_pipeline(self):
        with patch("knowledgeflow.cli.run", side_effect=ValueError("fixture failure")):
            with self.assertRaisesRegex(ValueError, "fixture failure"):
                self.invoke("run", "--offline")
        self.assertEqual(self.records()[0]["command"], "run")

    def test_unwritable_log_does_not_block_pipeline(self):
        self.log.mkdir(parents=True)
        stdout, stderr = self.invoke("run", "--offline")
        self.assertTrue(json.loads(stdout)["sync"]["offline"])
        self.assertIn("trigger log could not be written", stderr)

    def test_rejected_concurrent_run_does_not_record_a_start(self):
        with self.store.lock_updates():
            with self.assertRaises(SystemExit) as error:
                self.invoke("sync", "--offline")
        self.assertEqual(error.exception.code, 1)
        self.assertFalse(self.log.exists())
