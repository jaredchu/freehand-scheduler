"""Offline tests for pinned local script mode and the timer registry (fictional data only)."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import plistlib
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
import unittest
from datetime import UTC, datetime, time as wall_time, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from unittest import mock

from freehand_scheduler import __main__ as cli_main
from freehand_scheduler import local_script as ls

REAL_LAUNCHCTL = ls.launchctl
JOB = "fictional-report"
LABEL = "io.freehand-scheduler." + JOB
OUTSIDE = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
INSIDE = datetime(2026, 12, 18, 9, 5, tzinfo=UTC)
BEFORE = datetime(2026, 12, 18, 8, 59, tzinfo=UTC)
EARLY = datetime(2026, 12, 18, 8, 50, tzinfo=UTC)
ALL_DAYS = 'weekdays = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]\n'


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path: Path, data: str | bytes, mode: int = 0o600) -> Path:
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    path.chmod(mode)
    return path


class FakeLaunchd:
    def __init__(self, path: Path, *, loaded=True, disabled=False, running=False, label=LABEL):
        self.path, self.loaded, self.disabled, self.running, self.label = path, loaded, disabled, running, label
        self.calls: list[tuple[str, ...]] = []
        self.bootstrap_works = True
        self.wrap = False
        self.disabled_output = None  # Override print-disabled output verbatim.
        self.on_enable = None

    def __call__(self, *args):
        self.calls.append(args)
        command = args[0]
        if command == "print":
            if not self.loaded:
                return 113, ""
            state = "running\n\tpid = 4242" if self.running else "not running"
            return 0, (f"gui/501/{self.label} = {{\n\tactive count = {int(self.running)}\n\tpath = {self.path}\n"
                       f"\ttype = LaunchAgent\n\tstate = {state}\n\tevent triggers = {{\n"
                       "\t\tfictional.trigger = {\n\t\t\tstate = active\n\t\t}\n\t}\n}\n")
        if command == "print-disabled":
            if self.disabled_output is not None:
                return 0, self.disabled_output
            lines = ['"other.fictional" => enabled']
            if self.disabled is not None:  # None: no override recorded for this label.
                lines.append(f'"{self.label}" => {"disabled" if self.disabled else "enabled"}')
            block = "disabled services = {\n" + "".join(f"\t{line}\n" for line in lines) + "}\n"
            if self.wrap:
                block = ("gui/501 = {\n" + "".join(f"\t{line}\n" for line in block.splitlines())
                         + '\tlogin item associations = {\n\t\t"fictional.item" => fictional\n\t}\n}\n')
            return 0, block
        if command == "disable":
            self.disabled = True
        elif command == "enable":
            self.disabled = False
            if self.on_enable:
                self.on_enable()
        elif command == "bootout":
            self.loaded = False
        elif command == "bootstrap":
            if not self.bootstrap_works:
                return 5, ""
            self.loaded = True
        return 0, ""

    def mutations(self):
        return [c[0] for c in self.calls if c[0] not in ("print", "print-disabled")]


class RegistryCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.home.chmod(0o700)
        (self.home / ".config" / "freehand-scheduler").mkdir(parents=True, mode=0o700)
        (self.home / ".config").chmod(0o700)
        self.agents = self.home / "Library" / "LaunchAgents"
        self.agents.mkdir(parents=True, mode=0o755)
        self.private = self.home / "private"
        self.private.mkdir(mode=0o700)
        self.jobs = write(self.private / "jobs.toml", 'timezone = "Etc/UTC"\ncatch_up_minutes = 10\n\n[[jobs]]\n'
                          f'id = "{JOB}"\nat = "09:00"\nprompt_file = "prompt.md"\nenabled = true\n')
        self.plist = self.make_plist(LABEL, ["--config", str(self.jobs), "launchd-tick"])
        self.fake = FakeLaunchd(self.plist)
        (self.home / "Library").chmod(0o700)
        self.now = OUTSIDE
        patches = [mock.patch("pathlib.Path.home", return_value=self.home),
                   mock.patch.object(ls, "launchctl", self.fake),
                   mock.patch.object(ls, "utcnow", lambda: self.now)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.entries = [self.scheduler_entry()]
        self.save_registry()

    def scheduler_entry(self):
        return (f'[[timers]]\nid = "{JOB}"\nkind = "scheduler"\ntimezone = "Etc/UTC"\n'
                'weekdays = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]\nat = "09:00"\n'
                f'catch_up_minutes = 10\nplist_sha256 = "{digest(self.plist)}"\nconfig = "{self.jobs}"\n'
                f'config_sha256 = "{digest(self.jobs)}"\n')

    def make_plist(self, label, tail):
        return write(self.agents / f"{label}.plist", plistlib.dumps({
            "Label": label, "StartInterval": 60,
            "ProgramArguments": ["/fictional/python3", "-B", "-m", "freehand_scheduler", *tail]}), 0o644)

    def script_entry(self, suffix=None):
        """Enroll a fictional script timer; the fake launchd then reports on its label."""
        script = write(self.private / "job.sh", "exit 0\n", 0o700)
        conf = write(self.private / "script.toml", (
            f'id = "fictional-script"\nenabled = true\nallow_script = true\nscript = "{script}"\n'
            f'sha256 = "{digest(script)}"\ntimezone = "Etc/UTC"\n{ALL_DAYS}at = "09:00"\n'
            'grace_minutes = 10\ntimeout_seconds = 60\n'))
        label = ls.LABEL_PREFIX + (suffix or "fictional-script")
        plist = self.make_plist(label, ["script-tick", str(conf)])
        self.fake.label, self.fake.path = label, plist
        self.entries.append(
            '[[timers]]\nid = "fictional-script"\nkind = "script"\n'
            + (f'label_suffix = "{suffix}"\n' if suffix else "")
            + f'timezone = "Etc/UTC"\n{ALL_DAYS}at = "09:00"\ncatch_up_minutes = 10\n'
            f'plist_sha256 = "{digest(plist)}"\nconfig = "{conf}"\nconfig_sha256 = "{digest(conf)}"\n')
        self.save_registry()
        return script

    def save_registry(self):
        write(self.home / ".config" / "freehand-scheduler" / "registry.toml", "\n".join(self.entries))

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        mask, handler = os.umask(0o077), signal.getsignal(signal.SIGTERM)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli_main.main(list(argv))
        finally:
            os.umask(mask)
            signal.signal(signal.SIGTERM, handler)
        return code, out.getvalue(), err.getvalue()

    def add_ledger(self, status="failed"):
        state = self.private / ".freehand-scheduler"
        state.mkdir(mode=0o700, exist_ok=True)
        with contextlib.closing(sqlite3.connect(state / "runs.sqlite3")) as db:
            db.execute(ls.TABLE)
            db.execute("INSERT OR REPLACE INTO runs(job_id,slot,trigger,started_at,status,report,error) "
                       "VALUES (?,?,?,?,?,?,?)",
                       (JOB, "2026-12-18T09:00:00.000000+00:00", "scheduled", "x", status, "secret", "secret"))
            db.commit()

    def listing(self):
        code, out, _ = self.run_cli("list", "--json")
        self.assertEqual(code, 0)
        self.assertNotIn(str(self.home), out)
        self.assertNotIn("launchd-tick", out)
        return {row["id"]: row for row in json.loads(out)["timers"]}

    def test_unresolved_home_does_not_abort_registry_listing(self):
        missing = "~fictional-missing-user/state"
        write(self.jobs, f'state_directory = "{missing}"\n' + self.jobs.read_text())
        self.entries = [self.scheduler_entry()]
        self.script_entry()
        expand = Path.expanduser

        def expand_home(path):
            if str(path) == missing:
                raise RuntimeError(f"Cannot resolve {missing}")
            return expand(path)

        with mock.patch.object(Path, "expanduser", expand_home):
            rows = self.listing()
            self.assertEqual(rows[JOB]["state"], "unknown")
            self.assertNotIn(missing, json.dumps(rows))
            self.assertEqual(rows["fictional-script"]["state"], "active")
            self.assertEqual(self.run_cli("disable", JOB)[0], 1)
        self.assertEqual(self.fake.mutations(), [])

    def test_list_active_redacted_and_nested_state_ignored(self):
        row = self.listing()[JOB]
        self.assertEqual((row["state"], row["mode"], row["running"]), ("active", "scheduler/report", False))
        self.assertEqual(row["next_slot"], "2026-12-19T09:00+00:00")
        self.assertEqual((row["last_slot"], row["last_outcome"]), ("2026-12-18T09:00+00:00", "not-recorded"))
        self.assertEqual(self.fake.mutations(), [])

    def test_scheduler_outcome_from_ledger(self):
        self.add_ledger()
        code, out, _ = self.run_cli("list")
        self.assertIn("failed", out)
        self.assertNotIn("secret", out)
        self.add_ledger("custom secret status")
        self.assertEqual(self.listing()[JOB]["last_outcome"], "unknown")

    def test_existing_label_suffix_differs_from_job_id(self):
        label = ls.LABEL_PREFIX + "user"
        self.plist.unlink()
        self.plist = self.make_plist(label, ["--config", str(self.jobs), "launchd-tick"])
        self.fake.label, self.fake.path = label, self.plist
        self.entries = [self.scheduler_entry().replace('kind = "scheduler"\n',
                                                       'kind = "scheduler"\nlabel_suffix = "user"\n')]
        self.save_registry()
        self.add_ledger()
        row = self.listing()[JOB]
        self.assertEqual((row["state"], row["last_outcome"]), ("active", "failed"))
        self.assertEqual(self.run_cli("disable", JOB)[0], 0)
        self.assertIn(("bootout", f"gui/{os.getuid()}/{label}"), self.fake.calls)

    def test_script_label_suffix_enable(self):
        self.script_entry("nightly")
        self.fake.loaded, self.fake.disabled = False, True
        self.assertEqual(self.run_cli("enable", "fictional-script")[0], 0)
        self.assertIn(("enable", f"gui/{os.getuid()}/{ls.LABEL_PREFIX}nightly"), self.fake.calls)

    def test_duplicate_or_invalid_labels_rejected(self):
        clash = self.scheduler_entry().replace(f'id = "{JOB}"\n', f'id = "other-job"\nlabel_suffix = "{JOB}"\n')
        for extra in (clash, clash.replace(f'label_suffix = "{JOB}"', 'label_suffix = "Bad_Suffix"'),
                      '[[timers]]\nid = "fictional-timer"\nkind = "local-timer"\nlabel_suffix = "x"\n'
                      f'timezone = "Etc/UTC"\n{ALL_DAYS}at = "09:00"\ncatch_up_minutes = 30\n'
                      f'plist_sha256 = "{"0" * 64}"\nreport_directory = "{self.private}"\n'):
            self.entries = [self.scheduler_entry(), extra]
            self.save_registry()
            self.assertEqual(self.run_cli("list")[0], 1)
        self.assertEqual(self.fake.mutations(), [])

    def test_plist_change_is_drift_and_blocks_toggles(self):
        write(self.plist, self.plist.read_bytes() + b"\n", 0o644)
        self.assertEqual(self.listing()[JOB]["state"], "drift")
        self.assertEqual(self.run_cli("disable", JOB)[0], 1)
        self.assertEqual(self.fake.mutations(), [])

    def test_disabled_config_job_is_drift(self):
        write(self.jobs, self.jobs.read_text().replace("enabled = true", "enabled = false"))
        self.entries = [self.scheduler_entry()]
        self.save_registry()
        self.assertEqual(self.listing()[JOB]["state"], "drift")

    def test_disable_idle_outside_window(self):
        code, out, _ = self.run_cli("disable", JOB)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.fake.mutations(), ["disable", "bootout"])
        self.assertEqual(self.listing()[JOB]["state"], "disabled")
        self.assertNotIn("kickstart", str(self.fake.calls))

    def test_disable_refuses_running_job(self):
        self.fake.running = True
        self.assertEqual(self.run_cli("disable", JOB)[0], 1)
        self.assertEqual(self.fake.mutations(), [])

    def test_disable_refuses_due_window_and_buffer(self):
        for now in (INSIDE, BEFORE):
            self.now = now
            self.assertEqual(self.run_cli("disable", JOB)[0], 1)
        self.assertEqual(self.fake.mutations(), [])

    def test_enable_disabled_entry(self):
        self.fake.loaded, self.fake.disabled = False, True
        self.assertEqual(self.run_cli("enable", JOB)[0], 0)
        self.assertEqual(self.fake.mutations(), ["enable", "bootstrap"])
        self.assertEqual(self.fake.calls[-3][0], "bootstrap")

    def test_enable_refuses_due_window_and_reports_partial(self):
        self.fake.loaded, self.fake.disabled = False, True
        self.now = INSIDE
        self.assertEqual(self.run_cli("enable", JOB)[0], 1)
        self.assertEqual(self.fake.mutations(), [])
        self.now = OUTSIDE
        self.fake.bootstrap_works = False
        code, _, err = self.run_cli("enable", JOB)
        self.assertEqual(code, 3)
        self.assertIn("PARTIAL", err)

    def test_enable_rechecks_window_before_bootstrap_and_disable_recovers(self):
        self.fake.loaded, self.fake.disabled = False, True
        self.now = EARLY

        def wake_inside_window():
            self.now = INSIDE
        self.fake.on_enable = wake_inside_window
        code, _, err = self.run_cli("enable", JOB)
        self.assertEqual(code, 3)
        self.assertIn("PARTIAL", err)
        self.assertEqual(self.fake.mutations(), ["enable"])
        self.assertFalse(self.fake.loaded)
        # Recovery: restore the override on the verified unloaded service, even inside the window.
        self.assertEqual(self.run_cli("disable", JOB)[0], 0)
        self.assertEqual(self.fake.mutations(), ["enable", "disable"])
        self.assertEqual(self.listing()[JOB]["state"], "disabled")

    def test_disable_restores_absent_override_when_unloaded(self):
        self.fake.loaded, self.fake.disabled = False, None
        self.now = INSIDE
        self.assertEqual(self.listing()[JOB]["state"], "drift")
        self.assertEqual(self.run_cli("enable", JOB)[0], 1)
        self.assertEqual(self.run_cli("disable", JOB)[0], 0)
        self.assertEqual(self.fake.mutations(), ["disable"])

    def test_unknown_launchd_state_refuses(self):
        with mock.patch.object(ls, "launchctl", lambda *a: (1, "")):
            self.assertEqual(self.run_cli("disable", JOB)[0], 1)
            self.assertEqual(self.listing()[JOB]["state"], "unknown")

    def test_wrapped_print_disabled_is_parsed(self):
        self.fake.wrap = True
        self.assertEqual(self.listing()[JOB]["state"], "active")
        self.fake.loaded, self.fake.disabled = False, True
        self.assertEqual(self.listing()[JOB]["state"], "disabled")

    def test_incomplete_print_disabled_is_unknown_and_refused(self):
        entry = f'"{LABEL}" => enabled'
        for output in ("", "\n", "unexpected text\n", f"disabled services = {{\n\t{entry}\n",
                       "disabled services = {\n\tgarbage\n}\n", f"gui/501 = {{\n\tdisabled services = {{\n\t}}\n",
                       "disabled services = {\n}\ndisabled services = {\n}\n",
                       "other = {\n\tdisabled services = {\n\t}\n}\n"):
            self.fake.disabled_output = output
            self.assertIsNone(ls.disabled_overrides(output), output)
            self.assertEqual(self.listing()[JOB]["state"], "unknown")
            self.assertEqual(self.run_cli("disable", JOB)[0], 1)
        self.fake.loaded = False
        self.assertEqual(self.run_cli("enable", JOB)[0], 1)
        self.assertEqual(self.fake.mutations(), [])
        self.assertEqual(ls.disabled_overrides("disabled services = {\n}\n"), {})

    def test_override_garbage_prevents_toggle(self):
        block = "disabled services = {\n}\n"
        stray = f'"{LABEL}" => disabled\n'
        for text in (stray + block, block + stray, block + "extra = {\n}\n",
                     "gui/501 = {\n" + block + "} stray\n", "gui/501 = {\n}\n" + block,
                     "gui/501 = {\n" + block + stray + "}\n"):
            with self.subTest(text=text):
                self.fake.disabled_output = text
                self.assertIsNone(ls.disabled_overrides(text))
                self.assertEqual(self.listing()[JOB]["state"], "unknown")
                self.assertEqual(self.run_cli("disable", JOB)[0], 1)
                self.assertEqual(self.fake.mutations(), [])

    def test_oversized_launchctl_output_is_refused(self):
        exact = ("é" * (ls.MAX_OUTPUT // 2)).encode()
        for data in (b"x" * (ls.MAX_OUTPUT + 1), exact + b"x", b"\xff"):
            with mock.patch.object(ls.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, data)):
                self.assertEqual(REAL_LAUNCHCTL("print-disabled", "gui/501"), (-1, ""))
        with mock.patch.object(ls.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, exact)):
            self.assertEqual(REAL_LAUNCHCTL("print-disabled", "gui/501"), (0, exact.decode()))

    def test_weekly_slot_across_dst_gap(self):
        entry = ls.Entry(JOB, "draft", ZoneInfo("America/New_York"), (6,), wall_time(2, 30))
        before = datetime(2026, 3, 1, 7, 30, tzinfo=UTC)
        after = datetime(2026, 3, 15, 6, 30, tzinfo=UTC)
        self.assertEqual(ls.next_slot(entry, before), after)
        self.assertEqual(ls.last_slot(entry, after - timedelta(minutes=1)), before)

    def test_script_pin_checked_by_registry(self):
        script = self.script_entry()
        self.fake.loaded, self.fake.disabled = False, True
        self.assertEqual(self.listing()["fictional-script"]["state"], "disabled")
        write(script, "exit 1\n", 0o700)
        self.assertEqual(self.listing()["fictional-script"]["state"], "drift")
        self.assertEqual(self.run_cli("enable", "fictional-script")[0], 1)
        script.unlink()
        self.assertEqual(self.listing()["fictional-script"]["state"], "unknown")
        self.assertEqual(self.run_cli("enable", "fictional-script")[0], 1)
        self.assertEqual(self.fake.mutations(), [])

    def test_status_routing(self):
        self.assertIsNone(ls.registered_status("unregistered-job", False))
        self.add_ledger()
        for argv in (("status", JOB, "--report"), ("status", JOB, "--rep"), ("status", "--re", JOB),
                     ("status", "--report", "--", JOB)):
            code, out, err = self.run_cli(*argv)
            self.assertEqual(code, 1, argv)
            self.assertNotIn("secret", out + err)
        for argv in (("status", JOB), ("status", "--", JOB)):
            code, out, _ = self.run_cli(*argv)
            self.assertEqual(code, 0, argv)
            self.assertIn("active", out)
            self.assertNotIn("secret", out)
        # An explicit --config (abbreviated or not) keeps the existing ledger view.
        code, out, _ = self.run_cli("--conf", str(self.jobs), "status", JOB, "--rep")
        self.assertEqual(code, 0)
        self.assertIn("secret", out)
        (self.home / ".config" / "freehand-scheduler" / "registry.toml").unlink()
        self.assertIsNone(ls.registered_status(JOB, True))

    def test_help_lists_commands_and_registry_rejects_config(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as exit_info:
            cli_main.main(["--help"])
        self.assertEqual(exit_info.exception.code, 0)
        for name in ("list", "enable", "disable", "script-check", "script-tick", "status", "launch-agent"):
            self.assertIn(name, out.getvalue())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit_info:
            cli_main.main(["--config", str(self.jobs), "list"])
        self.assertEqual(exit_info.exception.code, 2)

    def test_registry_must_be_private(self):
        (self.home / ".config" / "freehand-scheduler" / "registry.toml").chmod(0o644)
        self.assertEqual(self.run_cli("list")[0], 1)

    def test_local_timer_metadata_only(self):
        reports = self.private / "reports"
        reports.mkdir(mode=0o700)
        label = "io.freehand-scheduler.fictional-timer"
        timer = write(self.agents / f"{label}.plist", plistlib.dumps(
            {"Label": label, "StartInterval": 60, "RunAtLoad": True, "ProgramArguments": ["/fictional/timer"]}), 0o644)
        self.entries.append(
            '[[timers]]\nid = "fictional-timer"\nkind = "local-timer"\ntimezone = "Etc/UTC"\n'
            'weekdays = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]\nat = "09:00"\ncatch_up_minutes = 30\n'
            f'plist_sha256 = "{digest(timer)}"\nreport_directory = "{reports}"\n')
        self.save_registry()
        self.fake.label, self.fake.path = label, timer
        self.assertEqual(self.listing()["fictional-timer"]["last_outcome"], "not-recorded")
        claim, report = reports / ".2026-12-18.claim", reports / "2026-12-18.md"
        write(report, "x", 0o000)
        self.assertEqual(self.listing()["fictional-timer"]["last_outcome"], "unknown")  # report without claim
        report.unlink()
        write(claim, "x", 0o000)
        self.assertEqual(self.listing()["fictional-timer"]["last_outcome"], "held")
        write(report, "x", 0o000)
        row = self.listing()["fictional-timer"]
        self.assertEqual((row["state"], row["last_outcome"]), ("active", "published"))
        for mode, data in ((0o644, "x"), (0o600, "")):
            report.unlink()
            write(report, data, mode)
            self.assertEqual(self.listing()["fictional-timer"]["last_outcome"], "unknown")
        report.unlink()
        write(report, "x", 0o600)
        os.link(report, reports / "extra-link")
        self.assertEqual(self.listing()["fictional-timer"]["last_outcome"], "unknown")
        (reports / "extra-link").unlink()
        claim.chmod(0o644)
        self.assertEqual(self.listing()["fictional-timer"]["last_outcome"], "unknown")

    def test_draft_is_not_activatable(self):
        self.entries.append('[[timers]]\nid = "future-script"\nkind = "draft"\ntimezone = "Etc/UTC"\n'
                            'weekdays = ["mon"]\nat = "07:00"\n')
        self.save_registry()
        self.assertEqual(self.listing()["future-script"]["state"], "draft")
        self.assertEqual(self.run_cli("enable", "future-script")[0], 1)
        self.assertEqual(self.fake.mutations(), [])

    def test_main_routes_without_config(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli_main.main(["list"]), 0)
        self.assertIn(JOB, out.getvalue())


class LocalScriptCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.home.chmod(0o700)
        patch = mock.patch("pathlib.Path.home", return_value=self.home)
        patch.start()
        self.addCleanup(patch.stop)
        self.dir = self.home / "fictional"
        self.dir.mkdir(mode=0o700)
        self.out = self.dir / "out.txt"
        self.script = write(self.dir / "job.sh", 'printf "%s\\n" "$1" >> "$2"\n', 0o700)
        self.config = self.make_config()

    def make_config(self, *, enabled="true", allow="true", timeout=60, sha=None):
        return write(self.dir / "script.toml", (
            f'id = "fictional-script"\nenabled = {enabled}\nallow_script = {allow}\nscript = "{self.script}"\n'
            f'arguments = ["$(touch injected)", "{self.out}"]\nsha256 = "{sha or digest(self.script)}"\n'
            'timezone = "Etc/UTC"\nweekdays = ["fri"]\nat = "09:00"\ngrace_minutes = 15\n'
            f'timeout_seconds = {timeout}\n'))

    def tick(self, now=datetime(2026, 12, 18, 9, 1, tzinfo=UTC)):
        with contextlib.redirect_stderr(io.StringIO()):
            return ls.tick(self.config, now=now)

    def rows(self):
        db = self.dir / ".local-script-state" / "fictional-script" / "runs.sqlite3"
        with contextlib.closing(sqlite3.connect(db)) as conn:
            return conn.execute("SELECT status, error FROM runs").fetchall()

    def test_check_never_executes(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ls.check(self.config), 0)
        self.assertFalse(self.out.exists())
        self.assertNotIn(str(self.dir), out.getvalue())

    def test_tick_runs_literal_arguments_once_per_slot(self):
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.out.read_text(), "$(touch injected)\n")
        self.assertFalse((self.home / "injected").exists())
        self.assertEqual(self.rows(), [("succeeded", None)])

    def test_failure_is_not_retried(self):
        write(self.script, 'printf "x\\n" >> "$2"\nexit 3\n', 0o700)
        self.config = self.make_config()
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.out.read_text(), "x\n")
        self.assertEqual(self.rows(), [("failed", "Exit status 3")])

    def test_not_due_or_disabled_does_nothing(self):
        self.assertEqual(self.tick(datetime(2026, 12, 18, 9, 30, tzinfo=UTC)), 0)
        self.config = self.make_config(enabled="false")
        self.assertEqual(self.tick(), 0)
        self.assertFalse(self.out.exists())
        self.assertFalse((self.dir / ".local-script-state").exists())

    def test_digest_mismatch_claims_and_fails(self):
        self.config = self.make_config(sha="0" * 64)
        self.assertEqual(self.tick(), 1)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.rows()[0][0], "failed")
        self.assertEqual(self.tick(), 0)

    def test_enabled_requires_authorization_and_private_config(self):
        self.config = self.make_config(allow="false")
        with self.assertRaises(ValueError):
            ls.read_config(self.config)
        self.config = self.make_config()
        self.config.chmod(0o644)
        with self.assertRaises(ValueError):
            ls.read_config(self.config)

    def test_local_script_timeout_bounds(self):
        for seconds in (1, 21600, 21601, 43200):
            with self.subTest(seconds=seconds):
                self.assertEqual(ls.read_config(self.make_config(timeout=seconds)).timeout_seconds, seconds)
        for invalid in (0, 43201, "true", "1.5"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "timeout_seconds"):
                ls.read_config(self.make_config(timeout=invalid))
        self.assertFalse(self.out.exists())

    def test_timeout_stops_process_group(self):
        write(self.script, "sleep 30\n", 0o700)
        self.config = self.make_config(timeout=1)
        started = time.monotonic()
        self.assertEqual(self.tick(), 1)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(self.rows(), [("failed", "Timed out; process group stopped")])

    def test_stop_during_spawn_reaps_script_before_tick_returns(self):
        write(self.script, "exec /bin/sleep 10\n", 0o700)
        self.config = self.make_config()
        spawn = subprocess.Popen
        children = []

        def spawn_and_stop(*args, **kwargs):
            child = spawn(*args, **kwargs)
            children.append(child)
            # Stop after successful exec, before Popen hands its result to the caller.
            signal.raise_signal(signal.SIGTERM)
            return child

        previous = signal.signal(signal.SIGTERM, cli_main.handle_stop)
        try:
            with mock.patch.object(ls.subprocess, "Popen", spawn_and_stop):
                with self.assertRaises(KeyboardInterrupt):
                    self.tick()
            self.assertIs(signal.getsignal(signal.SIGTERM), cli_main.handle_stop)
            child, = children
            self.assertIsNotNone(child.returncode, "child was not reaped")
            with self.assertRaises(ProcessLookupError):
                os.killpg(child.pid, 0)
            self.assertEqual(self.rows(), [("interrupted", "Tick received a stop signal")])
            self.assertEqual(self.tick(), 0)  # Never retry the claimed slot.
        finally:
            signal.signal(signal.SIGTERM, previous)
            for child in children:
                if child.poll() is None:
                    ls.kill_group(child.pid, signal.SIGKILL)
                    child.wait(timeout=3)

    def test_interrupted_timeout_grace_reaps_child_before_recording(self):
        child = mock.Mock(pid=123, returncode=None)
        child.wait.side_effect = [subprocess.TimeoutExpired("fixture", 60), KeyboardInterrupt(), -9]
        with mock.patch.object(ls.subprocess, "Popen", return_value=child), \
                mock.patch.object(ls, "kill_group") as stop:
            with self.assertRaises(KeyboardInterrupt):
                self.tick()
        self.assertEqual(stop.call_args_list, [mock.call(123, signal.SIGTERM), mock.call(123, signal.SIGKILL)])
        self.assertEqual(child.wait.call_args_list, [mock.call(timeout=60), mock.call(timeout=5), mock.call()])
        self.assertEqual(self.rows(), [("interrupted", "Tick received a stop signal")])

    def test_child_reading_stdin_cannot_consume_script(self):
        write(self.script, '/bin/cat > /dev/null\nprintf "%s\\n" "$1" >> "$2"\n', 0o700)
        self.config = self.make_config()
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.out.read_text(), "$(touch injected)\n")  # Final line executed.
        state = self.dir / ".local-script-state" / "fictional-script"
        leftovers = sorted(p.name for p in state.iterdir() if not p.name.startswith("runs.sqlite3"))
        self.assertEqual(leftovers, ["runner.lock"])  # No named script copies remain.

    def test_grace_rechecked_before_launch(self):
        times = [datetime(2026, 12, 18, 9, 1, tzinfo=UTC), datetime(2026, 12, 18, 9, 20, tzinfo=UTC)]
        with mock.patch.object(ls, "utcnow", lambda: times.pop(0)), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(ls.tick(self.config), 1)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.rows(), [("failed", "Grace window ended before launch")])
        self.assertEqual(self.tick(), 0)  # No reattempt.
        self.assertFalse(self.out.exists())

    def test_grace_rechecked_after_source_preparation(self):
        state = self.dir / ".local-script-state" / "fictional-script"
        real_temporary = ls.tempfile.TemporaryFile
        clock = []

        class Stalling:
            """Anonymous source file whose final preparation step stalls across the cutoff."""
            def __init__(self, inner, shifted):
                self.inner, self.shifted = inner, shifted

            def __enter__(self):
                self.inner.__enter__()
                return self

            def __exit__(self, *exc):
                return self.inner.__exit__(*exc)

            def __getattr__(self, name):
                return getattr(self.inner, name)

            def seek(self, *args):
                result = self.inner.seek(*args)
                clock[0] = self.shifted
                return result

        # Past the inclusive 15-minute grace, and before the slot (clock stepped backwards).
        for shifted in (datetime(2026, 12, 18, 9, 15, 1, tzinfo=UTC), datetime(2026, 12, 18, 8, 59, tzinfo=UTC)):
            with self.subTest(shifted=shifted):
                shutil.rmtree(state.parent, ignore_errors=True)
                clock[:] = [datetime(2026, 12, 18, 9, 1, tzinfo=UTC)]
                stalled = mock.Mock(side_effect=lambda *a, **k: Stalling(real_temporary(*a, **k), shifted))
                popen = mock.Mock(side_effect=AssertionError("Popen must not be called"))
                with mock.patch.object(ls, "utcnow", lambda: clock[0]), \
                        mock.patch.object(ls.tempfile, "TemporaryFile", stalled), \
                        mock.patch.object(ls.subprocess, "Popen", popen), \
                        contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(ls.tick(self.config), 1)
                    stalled.assert_called_once()
                    popen.assert_not_called()
                    self.assertEqual(self.rows(), [("failed", "Grace window ended before launch")])
                    clock[0] = datetime(2026, 12, 18, 9, 2, tzinfo=UTC)
                    self.assertEqual(ls.tick(self.config), 0)  # Claim preserved: no retry.
                    stalled.assert_called_once()
                    popen.assert_not_called()
                self.assertFalse(self.out.exists())
                self.assertEqual(self.rows(), [("failed", "Grace window ended before launch")])

    def test_group_members_removed_after_exit(self):
        write(self.script, 'sleep 30 &\nprintf "%s\\n" "$!" > "$2"\n', 0o700)
        self.config = self.make_config()
        self.assertEqual(self.tick(), 0)
        pid = int(self.out.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("background group member survived")


if __name__ == "__main__":
    unittest.main()
