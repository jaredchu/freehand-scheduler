from __future__ import annotations

import contextlib
import json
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
from freehand_scheduler.__main__ import check_files, execute, launch_agent
from freehand_scheduler.config import due_slot, read_config
from freehand_scheduler.updates import UpdateFailure, open_workspace, rename_entry

FAKE_AGENT = """
import json
import os
import subprocess
import sys
from pathlib import Path

if sys.argv[1] == "--version":
    print("freehand 0.1.5")
    raise SystemExit()


def send(**message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def update(kind, **fields):
    send(method="session/update", params={"update": {"sessionUpdate": kind, **fields}})


def expect_cancel():
    assert json.loads(sys.stdin.readline()) == {
        "jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "fixture-session"}}
    Path("cancel-confirmed").touch()


def expect_permission_cancel(request_id):
    assert json.loads(sys.stdin.readline()) == {
        "jsonrpc": "2.0", "id": request_id, "result": {"outcome": {"outcome": "cancelled"}}}


for line in sys.stdin:
    message = json.loads(line)
    method = message["method"]
    result = {}
    if method == "initialize":
        result["protocolVersion"] = 1
    elif method == "session/new":
        result["sessionId"] = "fixture-session"
    elif method == "session/prompt":
        mode = message["params"]["prompt"][0]["text"]
        proposed_files = None
        if mode.startswith("This scheduled maintenance job"):
            context = json.loads(mode.split("\\n\\n", 1)[1])
            mode, proposed_files = context["task"], context["files"]
        request_id = message["id"]
        if mode in ("tool_call", "tool_call_update", "tool with pending permission"):
            update("tool_call" if mode == "tool_call" else "tool_call_update", toolCallId="fixture")
            if mode == "tool with pending permission":
                send(id=request_id, method="session/request_permission", params={})
            expect_cancel()
            if mode == "tool with pending permission":
                expect_permission_cancel(request_id)
                Path("permission-confirmed").touch()
            subprocess.run(["bash", "-lc", "touch unexpected-write"], capture_output=True)
            send(id=request_id, result={"stopReason": "cancelled"})
            continue
        if mode == "try permission":
            send(id=request_id, method="session/request_permission", params={})
            expect_permission_cancel(request_id)
            expect_cancel()
            send(id=request_id, result={"stopReason": "cancelled"})
            continue
        if mode == "permission without ID" or mode.endswith(" with ID"):
            if mode == "permission without ID":
                send(method="session/request_permission", params={})
            else:
                send(id=request_id, method="session/update", params={"update": {
                    "sessionUpdate": mode.removesuffix(" with ID"), "toolCallId": "fixture",
                    "content": {"type": "text", "text": "Malformed update"}}})
            update("agent_message_chunk", content={"type": "text", "text": "Unexpected success"})
            send(id=request_id, result={"stopReason": "end_turn"})
            expect_cancel()
            continue
        if mode == "invalid diagnostic":
            send(id=request_id, error={"code": -32603, "message": chr(0xd800)})
            expect_cancel()
            continue
        if mode == "unknown request":
            send(id=request_id, method="fixture/unknown", params={})
            reply = json.loads(sys.stdin.readline())
            assert reply["id"] == request_id and reply["error"]["code"] == -32601
        if mode == "invalid frame":
            print("[]", flush=True)
            continue
        if mode == "null content":
            update("agent_message_chunk", content=None)
            continue
        if mode == "show profile":
            report = Path(os.environ["FREEHAND_HOME"], "fixture.txt").read_text()
        elif mode in ("propose updates", "propose unlisted update"):
            paths = proposed_files if proposed_files is not None else {"context.md": None}
            files = {path: (content or "# Weekly review\\n") + "Fixture update.\\n" for path, content in paths.items()}
            if mode == "propose unlisted update":
                files["unlisted.md"] = "Unauthorized change"
            report = json.dumps({"summary": "Updated the sample.", "files": files})
        else:
            report = "Sample complete"
        update("agent_message_chunk", content={"type": "text", "text": report})
        result["stopReason"] = "end_turn"
    elif method == "session/cancel":
        assert "id" not in message
        continue
    send(id=message["id"], result=result)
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
        self.assertEqual(agent["Label"], "io.freehand-scheduler.user")
        self.assertIn(str(self.config), agent["ProgramArguments"])
        self.assertEqual(agent["StartInterval"], 60)
        self.assertNotIn("StandardErrorPath", agent)
        self.assertNotIn("WorkingDirectory", agent)

    def test_launch_agent_label_only_changes_plist_identity(self):
        cfg = read_config(self.config)
        label = "io.freehand-scheduler.daily-2"
        cmd = [sys.executable, "-B", "-m", "freehand_scheduler", "--config", str(self.config), "launch-agent"]
        default = subprocess.run(cmd, capture_output=True, check=True, timeout=10)
        custom = subprocess.run([*cmd, "--label", label], capture_output=True, check=True, timeout=10)
        self.assertEqual(plistlib.loads(custom.stdout), {**plistlib.loads(default.stdout), "Label": label})
        invalid = subprocess.run([*cmd, "--label", "other.user"], capture_output=True, timeout=10)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertEqual(invalid.stdout, b"")
        self.assertIn(b"label", invalid.stderr)
        self.assertFalse(cfg.state_directory.exists())

    def test_launch_agent_label_is_a_single_namespaced_job_id(self):
        cfg = read_config(self.config)
        prefix = "io.freehand-scheduler."
        longest = prefix + "a" * 64
        self.assertEqual(launch_agent(cfg, label=longest)["Label"], longest)
        for label in ("", "other.user", prefix, longest + "a", prefix + "-active", prefix + "X",
                      prefix + "a.b", prefix + "a/b", prefix + "a b", prefix + "a\n"):
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, "label"):
                launch_agent(cfg, label=label)

    def test_launch_agent_retains_interactive_cli_discovery(self):
        self.config.write_text(self.config.read_text().replace('freehand = "fixture-agent"\n', ""))
        bindir = self.root / "tools" / "bin"
        bindir.mkdir(parents=True)
        (bindir / "freehand").symlink_to(self.fake)
        with contextlib.chdir(self.root), mock.patch.dict("os.environ", {"PATH": "tools/bin"}):
            agent = launch_agent(read_config(self.config))
        with contextlib.chdir(bindir), mock.patch.dict("os.environ", agent["EnvironmentVariables"]):
            self.assertEqual(Path(shutil.which("freehand")), bindir / "freehand")

    def scheduled_subprocess(self, env):
        return subprocess.run([sys.executable, "-B", "-c",
                               "from pathlib import Path; from datetime import datetime; "
                               "from freehand_scheduler.__main__ import execute, read_config; "
                               "import sys; raise SystemExit(execute(read_config(Path(sys.argv[1])), "
                               "now=datetime.fromisoformat(sys.argv[2])))",
                               str(self.config), self.monday.isoformat()],
                              env=env, cwd=self.root, capture_output=True, text=True, timeout=12)

    def test_launch_agent_preserves_custom_profile_and_wrapper_path(self):
        bindir = self.root / "tools" / "bin"
        bindir.mkdir(parents=True)
        (bindir / "fixture-python").symlink_to(sys.executable)
        self.fake.write_text("#!/usr/bin/env fixture-python\n" + FAKE_AGENT)
        (self.root / "prompt.md").write_text("show profile")
        (self.profile / "fixture.txt").write_text("Custom profile selected")
        cfg = read_config(self.config)
        with contextlib.chdir(self.root), mock.patch.dict(
                "os.environ", {"PATH": "tools/bin", "FREEHAND_HOME": "profile", "SECRET_FIXTURE": "secret"}):
            env = launch_agent(cfg)["EnvironmentVariables"]
        self.assertEqual(env["FREEHAND_HOME"], str(self.profile))
        self.assertIn(str(bindir), env["PATH"].split(os.pathsep))
        self.assertNotIn("SECRET_FIXTURE", env)
        result = self.scheduled_subprocess(env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.results(cfg), [
            ("scheduled", "succeeded", 0, "fixture-session", "Custom profile selected"),
        ])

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
        with contextlib.closing(sqlite3.connect(cfg.state_directory / "runs.sqlite3")) as db:
            return db.execute("SELECT trigger,status,tool_calls,session_id,report FROM runs ORDER BY started_at").fetchall()

    def test_command_guard_accepts_only_verified_versions_before_acp(self):
        cfg = read_config(self.config)
        supported = ("freehand 0.1.5", "freehand 0.1.6", "freehand 0.2.0")
        rejected = ("freehand 0.1.60", "freehand 0.1.7", "freehand 0.1.6-dev", "other 0.1.6",
                    "freehand 0.2.00", "freehand 0.2.0-dev", "freehand 0.2.1", "other 0.2.0", "")
        for i, version in enumerate(supported + rejected):
            with self.subTest(version=version), mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
                self.fake.write_text(f"#!{sys.executable}\n" + FAKE_AGENT.replace('"freehand 0.1.5"', repr(version)))
                now = self.monday + timedelta(weeks=i)
                if version in supported:
                    self.assertEqual(execute(cfg, now=now), 0)
                    self.assertEqual(self.results(cfg)[-1][1], "succeeded")
                else:
                    with mock.patch("freehand_scheduler.__main__.ACP") as acp:
                        self.assertEqual(execute(cfg, now=now), 1)
                        acp.assert_not_called()
                    self.assertEqual(self.results(cfg)[-1][1:4], ("failed", 0, None))

    def test_report_and_duplicate_tick(self):
        prompt = self.root / "prompt.md"
        prompt.rename(self.root / "shared-prompt.md")
        prompt.symlink_to("shared-prompt.md")
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, now=self.monday), 0)
            self.assertEqual(execute(cfg, now=self.monday), 0)
            self.assertEqual(execute(cfg, "sample", now=self.monday), 0)
        self.assertEqual(self.results(cfg), [
            ("scheduled", "succeeded", 0, "fixture-session", "Sample complete"),
            ("manual", "succeeded", 0, "fixture-session", "Sample complete"),
        ])

    def test_scheduled_write_job_updates_only_listed_documents_once(self):
        paths = ("context.md", "working-notes.md", "weekly-review.md")
        self.config.write_text(self.config.read_text() + "write_files = " + json.dumps(paths) + "\n")
        (self.root / "prompt.md").write_text("propose updates")
        (self.root / paths[0]).write_text("# Context\nKeep this.\n")
        (self.root / paths[0]).chmod(0o640)
        (self.root / paths[1]).write_text("# Working notes\nKeep this as well.\n")
        (self.root / "unlisted.md").write_text("Keep unchanged.\n")
        cfg = read_config(self.config)
        check_files(cfg)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, now=self.monday), 0)
            self.assertEqual(execute(cfg, now=self.monday), 0)
        self.assertEqual((self.root / paths[0]).read_text(), "# Context\nKeep this.\nFixture update.\n")
        self.assertEqual((self.root / paths[0]).stat().st_mode & 0o777, 0o640)
        self.assertEqual((self.root / paths[1]).read_text(), "# Working notes\nKeep this as well.\nFixture update.\n")
        self.assertEqual((self.root / paths[2]).read_text(), "# Weekly review\nFixture update.\n")
        self.assertEqual((self.root / "unlisted.md").read_text(), "Keep unchanged.\n")
        self.assertEqual(self.results(cfg), [(
            "scheduled", "succeeded", 0, "fixture-session",
            "Updated the sample.\n\nUpdated files:\n- context.md\n- working-notes.md\n- weekly-review.md",
        )])

    def test_write_proposals_require_opt_in_and_reject_unlisted_paths(self):
        (self.root / "context.md").write_text("Original\n")
        (self.root / "prompt.md").write_text("propose updates")
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(read_config(self.config), "sample", now=self.monday), 0)
            self.config.write_text(self.config.read_text() + 'write_files = ["context.md"]\n')
            (self.root / "prompt.md").write_text("propose unlisted update")
            cfg = read_config(self.config)
            self.assertEqual(execute(cfg, now=self.monday), 1)
        self.assertIn("outside write_files", self.last_error(cfg))
        self.assertEqual((self.root / "context.md").read_text(), "Original\n")
        self.assertFalse((self.root / "unlisted.md").exists())

    def test_write_job_refuses_a_profile_with_global_mcp_servers(self):
        self.config.write_text(self.config.read_text() + 'write_files = ["context.md"]\n')
        (self.profile / "config.json").write_text('{"mcp_servers":{"fixture":{"command":"false"}}}')
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, now=self.monday), 1)
        self.assertIn("without configured MCP servers", self.last_error(cfg))
        self.assertEqual(self.results(cfg), [("scheduled", "failed", 0, None, None)])

    def test_write_paths_reject_traversal_aliases_and_symlinked_directories(self):
        initial = self.config.read_text()
        for paths in (("../outside.md",), ("/outside.md",), (".git/config.md",), ("A.md", "a.md")):
            with self.subTest(paths=paths):
                self.config.write_text(initial + "write_files = " + json.dumps(paths) + "\n")
                with self.assertRaisesRegex(ValueError, "write_files"):
                    read_config(self.config)
        (self.root / "linked").symlink_to(self.profile, target_is_directory=True)
        self.config.write_text(initial + 'write_files = ["linked/outside.md"]\n')
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, now=self.monday), 1)
        self.assertFalse((self.profile / "outside.md").exists())

    def test_write_job_leaves_concurrent_changes_in_place(self):
        path = self.root / "context.md"
        path.write_text("Original\n")
        with open_workspace(self.root, ("context.md", "working-notes.md")) as workspace:
            path.write_text("Another editor's update\n")
            proposal = json.dumps({"summary": "Updated notes", "files": {"working-notes.md": "New\n"}})
            with self.assertRaisesRegex(ValueError, "changed during the run"):
                workspace.apply(proposal)
        self.assertEqual(path.read_text(), "Another editor's update\n")
        self.assertFalse((self.root / "working-notes.md").exists())

    def test_write_failure_restores_already_updated_documents(self):
        (self.root / "context.md").write_text("Original context\n")
        (self.root / "working-notes.md").write_text("Original notes\n")
        proposal = json.dumps({"summary": "Updated notes", "files": {
            "context.md": "Changed\n", "weekly-review.md": "New review\n", "working-notes.md": "Changed\n",
        }})
        def fail_second_replace(directory, source, destination, flags):
            if destination == "working-notes.md":
                raise OSError("Fixture replacement failure")
            return rename_entry(directory, source, destination, flags)

        with open_workspace(self.root, ("context.md", "working-notes.md", "weekly-review.md")) as workspace:
            with mock.patch("freehand_scheduler.updates.rename_entry", side_effect=fail_second_replace):
                with self.assertRaisesRegex(OSError, "Fixture replacement failure"):
                    workspace.apply(proposal)
        self.assertEqual((self.root / "context.md").read_text(), "Original context\n")
        self.assertEqual((self.root / "working-notes.md").read_text(), "Original notes\n")
        self.assertFalse((self.root / "weekly-review.md").exists())
        self.assertFalse(list(self.root.glob(".freehand-update-*")))

    def test_editor_save_immediately_before_install_is_preserved(self):
        target = self.root / "context.md"
        target.write_text("Original\n")
        edit = self.root / "editor.md"
        edit.write_text("The editor's replacement\n")
        inode = edit.stat().st_ino

        def save_at_exchange(directory, source, destination, flags):
            if edit.exists():
                os.replace(edit, target)
            return rename_entry(directory, source, destination, flags)

        with open_workspace(self.root, (target.name,)) as workspace:
            with mock.patch("freehand_scheduler.updates.rename_entry", side_effect=save_at_exchange):
                with self.assertRaisesRegex(ValueError, "changed during replacement"):
                    workspace.apply(json.dumps({"summary": "Updated", "files": {target.name: "Proposed\n"}}))
        self.assertEqual(target.read_text(), "The editor's replacement\n")
        self.assertEqual(target.stat().st_ino, inode)
        self.assertFalse(list(self.root.glob(".freehand-update-*")))

    def test_symlink_introduced_at_install_is_not_followed(self):
        target = self.root / "context.md"
        target.write_text("Original\n")
        outside = self.profile / "external.md"
        outside.write_text("External content\n")
        raced = False

        def link_at_exchange(directory, source, destination, flags):
            nonlocal raced
            if not raced:
                raced = True
                target.unlink()
                target.symlink_to(outside)
            return rename_entry(directory, source, destination, flags)

        with open_workspace(self.root, (target.name,)) as workspace:
            with mock.patch("freehand_scheduler.updates.rename_entry", side_effect=link_at_exchange):
                with self.assertRaises((OSError, ValueError)):
                    workspace.apply(json.dumps({"summary": "Updated", "files": {target.name: "Proposed\n"}}))
        self.assertTrue(target.is_symlink())
        self.assertEqual(outside.read_text(), "External content\n")
        self.assertFalse(list(self.root.glob(".freehand-update-*")))

    def test_editor_save_immediately_before_rollback_is_preserved(self):
        target = self.root / "context.md"
        target.write_text("Original context\n")
        notes = self.root / "working-notes.md"
        notes.write_text("Original notes\n")
        edit = self.root / "editor.md"
        edit.write_text("The editor's replacement\n")
        failed = False

        def save_at_restore(directory, source, destination, flags):
            nonlocal failed
            if destination == notes.name:
                failed = True
                raise OSError("Fixture replacement failure")
            if failed and edit.exists():
                os.replace(edit, target)
            return rename_entry(directory, source, destination, flags)

        proposal = json.dumps({"summary": "Updated", "files": {target.name: "Proposed\n", notes.name: "New notes\n"}})
        with open_workspace(self.root, (target.name, notes.name)) as workspace:
            with mock.patch("freehand_scheduler.updates.rename_entry", side_effect=save_at_restore):
                with self.assertRaises(UpdateFailure) as failed_run:
                    workspace.apply(proposal)
        self.assertIn("Write target changed during rollback", failed_run.exception.report)
        self.assertIn("Retained recovery file", failed_run.exception.report)
        self.assertEqual(target.read_text(), "The editor's replacement\n")
        self.assertEqual(notes.read_text(), "Original notes\n")
        self.assertEqual([path.read_text() for path in self.root.glob(".freehand-update-*")], ["Original context\n"])

    def test_rollback_does_not_reverse_an_intervening_permission_change(self):
        target = self.root / "context.md"
        target.write_text("Original context\n")
        target.chmod(0o640)
        notes = self.root / "working-notes.md"
        notes.write_text("Original notes\n")

        def change_permissions_then_fail(directory, source, destination, flags):
            if destination == notes.name:
                target.chmod(0o600)
                raise OSError("Fixture replacement failure")
            return rename_entry(directory, source, destination, flags)

        proposal = json.dumps({"summary": "Updated", "files": {target.name: "Proposed\n", notes.name: "New notes\n"}})
        with open_workspace(self.root, (target.name, notes.name)) as workspace:
            with mock.patch("freehand_scheduler.updates.rename_entry", side_effect=change_permissions_then_fail):
                with self.assertRaises(UpdateFailure) as failed_run:
                    workspace.apply(proposal)
        self.assertIn("Write target changed before rollback", failed_run.exception.report)
        self.assertIn("Retained recovery file", failed_run.exception.report)
        self.assertEqual(target.read_text(), "Proposed\n")
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        saved, = self.root.glob(".freehand-update-*")
        self.assertEqual(saved.read_text(), "Original context\n")
        self.assertEqual(saved.stat().st_mode & 0o777, 0o640)

    def test_committed_updates_stay_in_the_ledger_when_staging_cleanup_fails(self):
        self.config.write_text(self.config.read_text() + 'write_files = ["context.md"]\n')
        target = self.root / "context.md"
        target.write_text("# Original\n")
        (self.root / "prompt.md").write_text("propose updates")
        cfg = read_config(self.config)
        unlink = os.unlink

        def fail_staging_cleanup(path, **kwargs):
            if str(path).startswith(".freehand-update-"):
                raise PermissionError("Fixture staging cleanup failure")
            return unlink(path, **kwargs)

        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}), mock.patch(
                "freehand_scheduler.updates.os.unlink", side_effect=fail_staging_cleanup):
            self.assertEqual(execute(cfg, now=self.monday), 0)
        outcome, = self.results(cfg)
        self.assertEqual(outcome[:4], ("scheduled", "succeeded", 0, "fixture-session"))
        self.assertIsNone(self.last_error(cfg))
        self.assertIn("Updated files:\n- context.md", outcome[4])
        self.assertIn("Fixture staging cleanup failure", outcome[4])
        self.assertEqual(target.read_text(), "# Original\nFixture update.\n")

    def test_committed_updates_stay_in_the_ledger_when_workspace_cleanup_fails(self):
        self.config.write_text(self.config.read_text() + 'write_files = ["context.md"]\n')
        (self.root / "prompt.md").write_text("propose updates")
        cfg = read_config(self.config)

        @contextlib.contextmanager
        def fail_workspace_cleanup(*args):
            with open_workspace(*args) as workspace:
                yield workspace
            raise OSError("Fixture workspace cleanup failure")

        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}), mock.patch(
                "freehand_scheduler.__main__.open_workspace", side_effect=fail_workspace_cleanup):
            self.assertEqual(execute(cfg, now=self.monday), 0)
        outcome, = self.results(cfg)
        self.assertEqual(outcome[:4], ("scheduled", "succeeded", 0, "fixture-session"))
        self.assertIsNone(self.last_error(cfg))
        self.assertIn("Updated files:\n- context.md", outcome[4])
        self.assertIn("Cleanup warning: Fixture workspace cleanup failure", outcome[4])

    def test_failed_rollback_keeps_recovery_details_when_workspace_cleanup_also_fails(self):
        target = self.root / "context.md"
        target.write_text("Original context\n")
        target.chmod(0o640)
        notes = self.root / "working-notes.md"
        notes.write_text("Original notes\n")
        (self.root / "prompt.md").write_text("propose updates")
        self.config.write_text(self.config.read_text() + 'write_files = ["context.md", "working-notes.md"]\n')
        cfg = read_config(self.config)

        def change_permissions_then_fail(directory, source, destination, flags):
            if destination == notes.name:
                target.chmod(0o600)
                raise OSError("Fixture file application failure")
            return rename_entry(directory, source, destination, flags)

        @contextlib.contextmanager
        def fail_workspace_cleanup(*args):
            try:
                with open_workspace(*args) as workspace:
                    yield workspace
            finally:
                raise OSError("Fixture workspace cleanup failure")

        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}), mock.patch(
                "freehand_scheduler.updates.rename_entry", side_effect=change_permissions_then_fail), mock.patch(
                "freehand_scheduler.__main__.open_workspace", side_effect=fail_workspace_cleanup):
            self.assertEqual(execute(cfg, now=self.monday), 1)

        outcome, = self.results(cfg)
        self.assertEqual(outcome[:4], ("scheduled", "failed", 0, "fixture-session"))
        self.assertEqual(self.last_error(cfg), "Fixture file application failure")
        saved, = self.root.glob(".freehand-update-*")
        self.assertIn(f"Retained recovery file {saved.name}", outcome[4])
        self.assertIn("Cleanup warning: Fixture workspace cleanup failure", outcome[4])
        self.assertEqual(saved.read_text(), "Original context\n")
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(notes.read_text(), "Original notes\n")

    def test_stop_during_install_is_delivered_after_recording_applied_files(self):
        self.config.write_text(self.config.read_text() + 'write_files = ["context.md"]\n')
        target = self.root / "context.md"
        target.write_text("# Original\n")
        (self.root / "prompt.md").write_text("propose updates")
        cfg = read_config(self.config)

        def stop_after_exchange(directory, source, destination, flags):
            rename_entry(directory, source, destination, flags)
            os.kill(os.getpid(), signal.SIGTERM)

        old_handler = signal.signal(signal.SIGTERM, signal.default_int_handler)
        try:
            with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}), mock.patch(
                    "freehand_scheduler.updates.rename_entry", side_effect=stop_after_exchange):
                with self.assertRaises(KeyboardInterrupt):
                    execute(cfg, now=self.monday)
            self.assertEqual(signal.getsignal(signal.SIGTERM), signal.default_int_handler)
        finally:
            signal.signal(signal.SIGTERM, old_handler)
        outcome, = self.results(cfg)
        self.assertEqual(outcome[:4], ("scheduled", "succeeded", 0, "fixture-session"))
        self.assertIn("Updated files:\n- context.md", outcome[4])
        self.assertEqual(target.read_text(), "# Original\nFixture update.\n")

    def last_error(self, cfg):
        with contextlib.closing(sqlite3.connect(cfg.state_directory / "runs.sqlite3")) as db:
            return db.execute("SELECT error FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()[0]

    def test_tool_notifications_cancel_without_permission_requests(self):
        self.config.write_text(self.config.read_text() + "timeout_seconds = 3\n")
        cfg = read_config(self.config)
        for minutes, mode in enumerate(("tool_call", "tool_call_update")):
            with self.subTest(mode=mode), mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
                (self.root / "cancel-confirmed").unlink(missing_ok=True)
                (self.root / "prompt.md").write_text(mode)
                self.assertEqual(execute(cfg, "sample", now=self.monday + timedelta(minutes=minutes)), 1)
                self.assertEqual(self.last_error(cfg), "The report attempted a tool call")
                self.assertTrue((self.root / "cancel-confirmed").is_file())
                self.assertFalse((self.root / "unexpected-write").exists())

    def test_cancelling_tool_attempt_replies_to_pending_permission(self):
        (self.root / "prompt.md").write_text("tool with pending permission")
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, "sample", now=self.monday), 1)
        self.assertFalse((self.root / "unexpected-write").exists())
        self.assertTrue((self.root / "permission-confirmed").is_file())
        self.assertEqual(self.last_error(cfg), "The report attempted a tool call")
        self.assertEqual(self.results(cfg), [("manual", "failed", 1, "fixture-session", None)])

    def test_permission_request_with_colliding_id_is_cancelled(self):
        (self.root / "prompt.md").write_text("try permission")
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, "sample", now=self.monday), 1)
        self.assertTrue((self.root / "cancel-confirmed").is_file())
        self.assertEqual(self.last_error(cfg), "The report requested tool permission")
        self.assertEqual(self.results(cfg), [("manual", "failed", 1, "fixture-session", None)])

    def test_permission_without_id_cannot_make_a_successful_report(self):
        (self.root / "prompt.md").write_text("permission without ID")
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, "sample", now=self.monday), 1)
        self.assertTrue((self.root / "cancel-confirmed").is_file())
        self.assertIn("permission request without a valid ID", self.last_error(cfg))
        self.assertEqual(self.results(cfg), [("manual", "failed", 1, "fixture-session", None)])

    def test_updates_with_colliding_ids_fail_and_cancel_the_report(self):
        cfg = read_config(self.config)
        cases = (("tool_call", 1, "The report attempted a tool call"),
                 ("tool_call_update", 1, "The report attempted a tool call"),
                 ("agent_message_chunk", 0, "Freehand ACP sent a session update with a request ID"))
        for minutes, (kind, calls, error) in enumerate(cases):
            with self.subTest(kind=kind), mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
                (self.root / "cancel-confirmed").unlink(missing_ok=True)
                (self.root / "prompt.md").write_text(f"{kind} with ID")
                self.assertEqual(execute(cfg, "sample", now=self.monday + timedelta(minutes=minutes)), 1)
                self.assertTrue((self.root / "cancel-confirmed").is_file())
                self.assertEqual(self.last_error(cfg), error)
                self.assertEqual(self.results(cfg)[-1], ("manual", "failed", calls, "fixture-session", None))

    def test_unknown_request_with_colliding_id_gets_method_not_found(self):
        (self.root / "prompt.md").write_text("unknown request")
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, "sample", now=self.monday), 0)
        self.assertEqual(self.results(cfg), [("manual", "succeeded", 0, "fixture-session", "Sample complete")])

    def test_invalid_acp_messages_are_recorded(self):
        cfg = read_config(self.config)
        for minutes, (mode, error) in enumerate((
            ("invalid frame", "invalid JSON-RPC message"), ("null content", "invalid report content"),
        )):
            with self.subTest(mode=mode), mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
                (self.root / "prompt.md").write_text(mode)
                self.assertEqual(execute(cfg, "sample", now=self.monday + timedelta(minutes=minutes)), 1)
                with contextlib.closing(sqlite3.connect(cfg.state_directory / "runs.sqlite3")) as db:
                    status, recorded = db.execute("SELECT status,error FROM runs ORDER BY started_at DESC").fetchone()
                self.assertEqual(status, "failed")
                self.assertIn(error, recorded)

    def test_non_object_profile_is_recorded(self):
        (self.profile / "config.json").write_text("[]")
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, "sample", now=self.monday), 1)
        with contextlib.closing(sqlite3.connect(cfg.state_directory / "runs.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT status,error FROM runs").fetchone(),
                             ("failed", "Freehand profile config must be a JSON object"))

    def add_following_job(self):
        self.config.write_text(self.config.read_text() + """
[[jobs]]
id = "later"
at = "09:00"
prompt_file = "later.md"
enabled = true
""")
        (self.root / "later.md").write_text("Summarize the sample.")

    def test_non_regular_prompt_fails_and_later_due_job_runs(self):
        self.add_following_job()
        cfg = read_config(self.config)
        cfg.jobs[0].prompt_file.unlink()
        os.mkfifo(cfg.jobs[0].prompt_file)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            result = self.scheduled_subprocess(launch_agent(cfg)["EnvironmentVariables"])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("sample: failed (sample: prompt must be a regular file)", result.stderr)
        self.assertEqual(self.results(cfg), [
            ("scheduled", "failed", 0, None, None),
            ("scheduled", "succeeded", 0, "fixture-session", "Sample complete"),
        ])

    def test_cyclic_prompt_symlink_fails_and_later_due_job_runs(self):
        self.add_following_job()
        prompt = self.root / "prompt.md"
        prompt.unlink()
        prompt.symlink_to(prompt.name)
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, now=self.monday), 1)
        self.assertEqual(self.results(cfg), [
            ("scheduled", "failed", 0, None, None),
            ("scheduled", "succeeded", 0, "fixture-session", "Sample complete"),
        ])

    def test_unknown_job_path_home_fails_and_later_due_job_runs(self):
        missing_home = f"~freehand-scheduler-test-user-does-not-exist-{self.root.name}"
        self.config.write_text(self.config.read_text().replace('"prompt.md"', f'"{missing_home}/prompt.md"') + f"""
[[jobs]]
id = "bad-cwd"
at = "09:00"
prompt_file = "prompt.md"
working_directory = "{missing_home}/work"
enabled = true
""")
        self.add_following_job()
        cfg = read_config(self.config)
        with self.assertRaisesRegex(ValueError, "sample: cannot resolve home directory for prompt file"):
            check_files(cfg)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, now=self.monday), 1)
        with contextlib.closing(sqlite3.connect(cfg.state_directory / "runs.sqlite3")) as db:
            rows = db.execute("SELECT job_id,status,error,finished_at FROM runs ORDER BY started_at").fetchall()
        self.assertEqual([row[:3] for row in rows], [
            ("sample", "failed", "sample: cannot resolve home directory for prompt file"),
            ("bad-cwd", "failed", "bad-cwd: cannot resolve home directory for working directory"),
            ("later", "succeeded", None),
        ])
        self.assertTrue(all(row[3] for row in rows))

    def test_job_home_paths_expand_at_check_and_execution(self):
        self.config.write_text(self.config.read_text().replace('"prompt.md"', '"~/prompt.md"') +
                               'working_directory = "~/project"\n')
        (self.root / "project").mkdir()
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"HOME": str(self.root), "FREEHAND_HOME": str(self.profile)}):
            check_files(cfg)
            self.assertEqual(execute(cfg, "sample", now=self.monday), 0)
        self.assertEqual(self.results(cfg), [("manual", "succeeded", 0, "fixture-session", "Sample complete")])

    def test_invalid_diagnostic_is_saved_and_later_due_job_runs(self):
        self.add_following_job()
        (self.root / "prompt.md").write_text("invalid diagnostic")
        cfg = read_config(self.config)
        with mock.patch.dict("os.environ", {"FREEHAND_HOME": str(self.profile)}):
            self.assertEqual(execute(cfg, now=self.monday), 1)
        self.assertEqual(self.results(cfg), [
            ("scheduled", "failed", 0, "fixture-session", None),
            ("scheduled", "succeeded", 0, "fixture-session", "Sample complete"),
        ])
        with contextlib.closing(sqlite3.connect(cfg.state_directory / "runs.sqlite3")) as db:
            error, finished_at = db.execute("SELECT error,finished_at FROM runs WHERE job_id='sample'").fetchone()
        self.assertIn(r"\ud800", error)
        self.assertIsNotNone(finished_at)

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
        self.assertEqual(self.last_error(cfg), "Freehand ACP exceeded the job timeout")

    def test_stop_during_cleanup_reaps_child(self):
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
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
