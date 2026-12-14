from __future__ import annotations

import contextlib
import os
import plistlib
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from freehand_scheduler.acp import ACP
from freehand_scheduler.__main__ import execute, launch_agent
from freehand_scheduler.config import due_slot, read_config

FAKE_AGENT = """
import json
import subprocess
import sys

if sys.argv[1] == "--version":
    print("freehand 0.1.5")
    raise SystemExit()

for line in sys.stdin:
    message = json.loads(line)
    method = message["method"]
    result = {}
    if method == "initialize":
        result["protocolVersion"] = 1
    elif method == "session/new":
        result["sessionId"] = "fixture-session"
    elif method == "session/prompt":
        if "try tool" in message["params"]["prompt"][0]["text"]:
            print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{
                "update":{"sessionUpdate":"tool_call","toolCallId":"fixture"}}}), flush=True)
            subprocess.run(["bash", "-lc", "touch unexpected-write"], capture_output=True)
        print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{
            "update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"Sample complete"}}}}),
            flush=True)
        result["stopReason"] = "end_turn"
    print(json.dumps({"jsonrpc":"2.0","id":message["id"],"result":result}), flush=True)
"""


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.profile = self.root / "profile"
        self.profile.mkdir()
        self.fake = self.root / "fixture-agent"
        self.fake.write_text(f"#!{sys.executable}\n" + FAKE_AGENT)
        self.fake.chmod(0o700)
        (self.root / "prompt.md").write_text("Summarize the sample.")
        self.config = self.root / "jobs.toml"
        self.config.write_text("""
timezone = "UTC"
freehand = "fixture-agent"
[[jobs]]
id = "sample"
at = "09:00"
prompt_file = "prompt.md"
weekdays = ["mon"]
enabled = true
""")
        self.monday = datetime(2026, 12, 14, 9, 10, tzinfo=UTC)

    def test_relative_paths_and_launch_agent(self):
        cfg = read_config(self.config)
        self.assertEqual(cfg.jobs[0].prompt_file, self.root / "prompt.md")
        agent = plistlib.loads(plistlib.dumps(launch_agent(cfg)))
        self.assertIn(str(self.config), agent["ProgramArguments"])
        self.assertEqual(agent["StartInterval"], 60)
        self.assertNotIn("StandardErrorPath", agent)
        self.assertNotIn("WorkingDirectory", agent)

    def test_launch_agent_retains_interactive_cli_discovery(self):
        self.config.write_text(self.config.read_text().replace('freehand = "fixture-agent"\n', ""))
        bindir = self.root / "tools" / "bin"
        bindir.mkdir(parents=True)
        (bindir / "freehand").symlink_to(self.fake)
        with contextlib.chdir(self.root), mock.patch.dict("os.environ", {"PATH": "tools/bin"}):
            agent = launch_agent(read_config(self.config))
        with contextlib.chdir(bindir), mock.patch.dict("os.environ", agent["EnvironmentVariables"]):
            self.assertEqual(Path(shutil.which("freehand")), bindir / "freehand")

    def test_empty_manual_job_does_not_dispatch_due_jobs(self):
        cfg = read_config(self.config)
        with self.assertRaisesRegex(ValueError, "Unknown job"):
            execute(cfg, "", now=self.monday)
        self.assertFalse(cfg.state_directory.exists())

    def test_weekday_and_catch_up(self):
        cfg = read_config(self.config)
        job, = cfg.jobs
        self.assertEqual(due_slot(job, self.monday, cfg.zone, cfg.catch_up),
                         self.monday - timedelta(minutes=10))
        self.assertIsNone(due_slot(job, self.monday + timedelta(hours=1), cfg.zone, cfg.catch_up))
        self.assertIsNone(due_slot(job, self.monday + timedelta(days=1), cfg.zone, cfg.catch_up))

    def test_dst_gaps_and_repeated_hours(self):
        from dataclasses import replace
        from datetime import time
        cfg = read_config(self.config)
        schedule = replace(cfg.jobs[0], at=time(2, 30), weekdays=(6,))
        ny = ZoneInfo("America/New_York")
        self.assertIsNone(due_slot(schedule, datetime(2026, 3, 8, 7, 30, tzinfo=UTC), ny, cfg.catch_up))
        repeated = replace(schedule, at=time(1, 30))
        self.assertEqual(due_slot(repeated, datetime(2026, 11, 1, 6, 35, tzinfo=UTC), ny,
                                  timedelta(minutes=90)), datetime(2026, 11, 1, 5, 30, tzinfo=UTC))

    def test_bad_time_is_rejected(self):
        self.config.write_text(self.config.read_text().replace("09:00", "27:01"))
        with self.assertRaisesRegex(ValueError, "HH:MM"):
            read_config(self.config)

    def results(self, cfg):
        with sqlite3.connect(cfg.state_directory / "runs.sqlite3") as db:
            return db.execute("SELECT trigger,status,tool_calls,session_id,report FROM runs ORDER BY started_at").fetchall()

    def test_report_and_duplicate_tick(self):
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, now=self.monday), 0)
            self.assertEqual(execute(cfg, now=self.monday), 0)
            self.assertEqual(execute(cfg, "sample", now=self.monday), 0)
        self.assertEqual(self.results(cfg), [
            ("scheduled", "succeeded", 0, "fixture-session", "Sample complete"),
            ("manual", "succeeded", 0, "fixture-session", "Sample complete"),
        ])

    def test_tool_attempt_is_blocked_and_recorded(self):
        (self.root / "prompt.md").write_text("try tool")
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, "sample", now=self.monday), 1)
        self.assertFalse((self.root / "unexpected-write").exists())
        self.assertEqual(self.results(cfg), [("manual", "failed", 1, "fixture-session", None)])

    def test_lifecycle_hooks_are_refused(self):
        (self.profile / "config.json").write_text('{"hooks":{"on_session_start":[{"command":"false"}]}}')
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, "sample", now=self.monday), 1)
        self.assertEqual(self.results(cfg), [("manual", "failed", 0, None, None)])

    def test_stalled_child_times_out(self):
        self.fake.write_text(f"#!{sys.executable}\nimport sys,time\n"
                             "if sys.argv[1] == '--version': print('freehand 0.1.5')\n"
                             "else: time.sleep(20)\n")
        self.config.write_text(self.config.read_text() + "timeout_seconds = 1\n")
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, "sample", now=self.monday), 1)
        self.assertEqual(self.results(cfg), [("manual", "failed", 0, None, None)])


    def test_stop_during_cleanup_reaps_child(self):
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                              start_new_session=True) as child:
            client = ACP(child, time.monotonic() + 1)
            timer = threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM))
            timer.start()
            try:
                with self.assertRaises(KeyboardInterrupt):
                    client.close(cancel=True)
                self.assertIsNotNone(child.poll())
            finally:
                timer.cancel()
                timer.join()
                if child.poll() is None:
                    child.kill()
                    child.wait()


if __name__ == "__main__":
    unittest.main()
