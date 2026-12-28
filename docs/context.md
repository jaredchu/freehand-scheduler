# Freehand Scheduler context

Standalone macOS companion for Freehand. Python 3.11+, no runtime package
dependencies. [README](../README.md) owns configuration, operator
procedures, limits and examples. Use synthetic data in this repository; keep
real integrations, prompts, credentials, run history and receipts private.

## Current state

[v0.5.2](https://github.com/jaredchu/freehand-scheduler/releases/tag/v0.5.2)
was published December 28, 2026 after [PR #2](https://github.com/jaredchu/freehand-scheduler/pull/2)
merged at `ac1b814`. The [command guard](../README.md#execution-boundary)
adds Freehand 0.2.0 alongside 0.1.5 and 0.1.6. Scheduler 0.5.1 rejects
Freehand 0.2.0 before ACP even when `check` succeeds. Check the CLI version
and any job-specific launchers separately. No job-file migration is needed.
See [release checks](#release-checks) for the packaged verification procedure.

[v0.5.1](https://github.com/jaredchu/freehand-scheduler/releases/tag/v0.5.1)
was published December 25, 2026 at `a36e1c4`. Both public downloads matched
the tested distributions and the SHA-256 values in the release notes. No
job-file migration is needed. Publishing does not install the package,
change timers or authorize any job.

**Freehand compatibility, December 21:** The [command guard](../README.md#execution-boundary)
accepts Freehand 0.1.6 alongside 0.1.5. A 0.1.6 document-agent rehearsal
passed configuration validation but failed at the old exact version check,
before ACP. Keep `check` non-executing. Recheck the Bash launcher and
snapshot reader before adding versions; retire the 0.1.5 entry only when
older deployments no longer need it. No change to the published 0.5.0.

Local macOS checks with 0.1.6: 185 tests passed including the opt-in
native rehearsal; one case-alias check skipped on a case-sensitive volume.
The local wheel and a loopback provider exercised the restricted reader,
summary memory and a duplicate poll. An unlisted command and a report tool
attempt both failed without creating the requested file. These were synthetic
runs, not verification of a live timer or provider delivery.

**Script timeout, December 19:** [Local scripts](../README.md#local-scripts) accept
an explicit timeout of 1–43,200 seconds (12 hours). Existing limits in job
files still apply. This does not change model job timeouts or retry policy.

[v0.5.0](https://github.com/jaredchu/freehand-scheduler/releases/tag/v0.5.0)
was published December 18, 2026 at `e6c8b4b`. Both public downloads matched
the tested wheel and source archive byte for byte and passed the SHA-256
checks in the release notes. Existing job files need no migration. Publication
does not install an upgrade, register timers or activate jobs.

The release adds the manually enrolled
[timer registry](../README.md#timer-registry) (`list`, registered `status`,
`enable`, `disable`) and [local scripts](../README.md#local-scripts)
(`script-check`, `script-tick`). Existing commands, ledger and default plist
are unchanged; the CLI parses all commands once and `--help` lists them.
Registry entries keep existing plist labels via optional `label_suffix`.
Unparseable launchd output is `unknown`, and outcomes are a fixed list.
Scripts run from an inherited descriptor with stdin at `/dev/null`. The
runner checks the claimed slot again after preparation, just before spawning.

For the [next release](#release-checks), repeat packaging and timer checks
on that exact build. Fresh-login and native timer validation remain separate.

## Decisions and constraints

- Keep scheduling independent of the GUI. A user LaunchAgent polls; SQLite
  claims a slot before dispatch. Each invocation uses a fresh ACP session.
  Failed or interrupted slots are not auto-retried. Keep state paths stable.
- Choose the [least capable mode](../README.md#freehand-scheduler). Reports
  refuse tools. [Agents](../README.md#document-agents) and [workspaces](../README.md#workspace-actions)
  expose a snapshot reader, never a model-selected command. Pinned helpers
  and ordered adapters are user-level programs. Keep authorization distinct
  from skill selection. Do not move private workflow logic into the scheduler.
  The 0.5.0 [worker handoff](../README.md#scheduled-worker-handoff) gives
  one opted-in `agents-collab` action (with `writer_recipe`) the verified
  session directory and bounded deadline on enabled scheduled ticks only.
  Trust and session config are rechecked immediately before the coordinator,
  after any earlier actions, and the deadline is computed afterwards. It
  is not a dispatch grant; the coordinator keeps its own runner policy.
- [Native jobs](../README.md#native-jobs) require a trusted canonical project,
  pinned prompt, explicit model and effort. Since 0.4.1 a disabled draft can
  explicitly withhold command permission. Running requires both permission
  and activation. [0.4.2 run metadata](../README.md#native-run-context) is not
  a grant, sandbox, evidence of effects or worker supervisor. Native and
  workspace jobs are scheduled-only. `run` is live for disabled report/agent jobs.
- All modes reject profile hooks and ACP permission requests. Agent,
  workspace, native and write-enabled jobs reject profile MCP servers.
  Native jobs and opted-in worker handoffs also check session hooks and
  MCP servers. Reverify the guard and reader on any Freehand version change.
- [Bounded updates](../README.md#write-enabled-jobs) and [journal maintenance](../README.md#review-journal-maintenance)
  are separate opt-ins. Preserve recovery markers and conflicting versions;
  reconcile interruptions manually. A matching cursor and complete review
  gate advances; only a human clears pending attachments. Keep exact standalone
  markers outside top-level fences. Weekly reviews are create-only.

## Release checks

Run the [offline tests](../README.md#tests), build both distributions from a
clean copy (include the new modules and tests), check the wheel and sample,
and compare the default generated plist. Before publishing, review the reader
boundary independently and repeat real-binary agent checks under launchd.
Do not reuse an existing registration. A synthetic CLI test is not a timer test.

For the opt-in reader and native rehearsals, review the executable fixture
from the matching trusted Freehand tag first. Use an isolated home with no
credentials, the real Freehand CLI on PATH and a loopback provider. These tests
use temporary fictional projects; the native test runs user-level commands.

```sh
FREEHAND_TEST_FAKES=/path/to/FreeHand/tests/fakes.py python3 -B -m unittest discover -s tests -k test_real_freehand -v
```

## Verification history

**0.5.2 release (December 28):** Independent reader review passed. The local
macOS check ran on the fetched PR head; the merge tree matched the tested
source. Both the PR and packaged suites passed 186 tests with one case-alias
skip. The real Freehand 0.2.0 reader fixture exposed only the Bash interface
across six simulated provider requests. All 17 wheel entries matched the
source rebuild. The default plist matched 0.5.1 except for environment paths.
A disposable LaunchAgent in an existing login ran one document read, saved
memory and skipped a duplicate slot over two automatic polls. Cleanup verified.
Both anonymous downloads matched the published SHA-256 values and tested
files byte for byte. The downloaded wheel validated the disabled sample.
This did not test fresh login, native jobs under launchd or live delivery.

**Packaged 0.5.2.dev0 rehearsal (December 28, `e02686e`):** All 17 wheel
entries matched the rebuild from the source distribution. The installed test
wheel passed 186 tests with one filesystem-specific skip. In an existing macOS
login, a disposable LaunchAgent ran Freehand 0.2.0 against a loopback provider.
Two automatic polls produced one scheduled row, one reader call and one saved
summary. The second poll made no additional provider request. Cleanup verified.
This did not test fresh login, native jobs under launchd or live delivery.
The release check above repeated this rehearsal on the final build.

**Freehand 0.2.0 rehearsal (December 28):** The new reader test reproduced
0.5.1's version refusal before the change. With the source guard updated,
186 tests passed and one case-alias check skipped on a case-sensitive volume.
The [reader rehearsal](../tests/test_agent.py) returned a full 24 KiB snapshot
after the input changed, read the new content on the next day, carried the
summary forward, skipped a duplicate tick and refused a shell command. The
[native rehearsal](../tests/test_native.py) passed. A separate synthetic report
refused a tool call without writing its target. These are local CLI checks,
not launchd, provider access or production delivery tests.

**0.5.1 checks (December 25):** 185 packaged tests passed, including the
Freehand 0.1.6 offline native rehearsal; one case-alias test skipped on a
case-sensitive volume. All 17 wheel entries matched the source rebuild.
The generated default plist matched 0.5.0 except for the installation paths.
In an existing macOS login a temporary LaunchAgent ran the document reader
with Freehand 0.1.6 and a loopback provider, then skipped the duplicate slot.
The saved summary, single ledger row and cleanup were verified. This did not
test a fresh login, a native timer or live provider delivery.

**0.5.0 final checks (December 18):** All eight review findings were addressed
and independent follow-up passed. The packaged suite passed 182 tests with
two skips (opt-in native rehearsal and case aliases on a case-sensitive volume).
All 17 wheel entries matched the rebuild from the source archive. The default
plist matched 0.4.3 except for the package path. A temporary LaunchAgent in
an existing login used Freehand 0.1.5 with a loopback provider to read a
fictional document and save memory. The second poll skipped the claimed slot.
Cleanup verified. No live worker dispatch or production writes were tested.

**0.5.0 candidate checks.** The first repair passed 180 packaged
checks (two skips: opt-in native rehearsal and case aliases on a case-sensitive
volume). A disposable GUI LaunchAgent with Freehand 0.1.5 and a loopback
provider read the snapshot, saved memory and skipped a duplicate slot. This
was not a native timer or fresh-login check. Independent follow-up confirmed
the first six repairs but identified two more cases, both reproduced locally.

The [script launcher](../freehand_scheduler/local_script.py) now defers stop
handling while obtaining the child handle, then terminates and reaps the
child before the runner lock is released. Unresolvable home directories in
registered scheduler configurations yield an `unknown` row without preventing
other timers from displaying. Both [regressions](../tests/test_local_script.py)
failed before the changes; all 41 local-script and registry tests passed after.

[v0.4.3](https://github.com/jaredchu/freehand-scheduler/releases/tag/v0.4.3)
was published on December 16, 2026 at `76d7bba`. Both public downloads matched
the reviewed wheel and source archive byte-for-byte, including the SHA-256
checksums in the release notes. Publication does not install or activate jobs.
`check` and execution share document input preparation.
[LaunchAgent generation](../README.md#schedule-jobs) accepts an
optional namespaced label without changing the default plist or TOML.
Existing configs need no migration. Verify registration ownership separately.

- December 18, 2026: the first 0.5.0 candidate passed a two-poll GUI timer
  check with Freehand 0.1.5 and a simulated provider, then independent review
  identified issues outside that scenario. The [workspace regressions](../tests/test_workspace.py)
  now check the bounded worker configuration read at session creation, not only
  after an earlier action. The [timer tests](../tests/test_local_script.py)
  cover malformed override output, the byte limit, weekly daylight-saving gaps
  and an interrupted timeout during process cleanup. These checks reproduced
  failures on the initial snapshot and passed after repair. Use a fresh build
  and registration for final verification.

- December 18, 2026: independent packet review of the local 0.5.0.dev0
  [reader](../freehand_scheduler/reader.py) found that `print` added one byte
  after the 24 KiB check and between evidence parts. Exact UTF-8 output now
  passes ASCII and multibyte boundary checks. The [agent tests](../tests/test_agent.py)
  reconstructed all three parts and verified the update; partial reads still
  failed. The follow-up passed with all 19 offline agent tests. Receipt counts
  assume one reader launch per tool start, not independent per-ID verification.
  Wheel tests: 176 passed, two skipped (opt-in real CLI and case aliases on a
  case-sensitive volume). The source archive included the sample and its
  disabled configuration passed `check`. Recheck the release candidate under
  `launchd`; neither the packaged tests nor review exercised live delivery.

- December 18, 2026: 0.5.0.dev0 passed local package checks (154 tests passed,
  two skipped), including a separate simulated clock advance during preparation.
  A disposable GUI LaunchAgent passed idle polling, disable and resume on macOS.
  This did not exercise a production script or fresh login.

- December 15, 2026: 0.1.0 sample, generated command, duplicate suppression
  and command refusal tested. The default profile ran after login. The custom
  profile ran in an existing GUI session with a simulated provider; fresh-login
  coverage remains deferred. Temporary agents were removed. Two timer tests
  updated three fictional Markdown files and left an unlisted control intact,
  including a repeat after atomic exchange changes.
- December 15–16: real CLI with simulated responses exercised agent excerpts,
  skill and multipart evidence reads, bounded updates, memory and command
  refusal. A two-day fictional maintenance run covered inserts, pending edits,
  weekly creation and a no-change day. These do not verify production writes.
- December 16: native rehearsal verified model and High effort on the wire,
  skill use, file contents, duplicate suppression and a fresh next-day session.
  No live worker authorization, publication or native LaunchAgent was tested.
- December 16: 0.4.3 (`76d7bba`) passed the document-agent timer check in an
  existing GUI session with Freehand 0.1.5 and a loopback provider. The first
  poll verified one snapshot read and saved memory. The second skipped the
  claimed slot. The temporary registration and profile were removed. This
  did not test fresh login or native jobs under launchd.

## Source map

- [Configuration and calendar rules](../freehand_scheduler/config.py)
- [Pinned evidence collection](../freehand_scheduler/evidence.py) and [packet tests](../tests/test_evidence.py)
- [Workspace actions](../freehand_scheduler/workspace.py) and [tests](../tests/test_workspace.py)
- [Agent inputs, trust and memory](../freehand_scheduler/agent.py)
- [Snapshot reader](../freehand_scheduler/reader.py) and [offline tests](../tests/test_agent.py)
- [ACP transport and process cleanup](../freehand_scheduler/acp.py)
- [Write proposal validation and file updates](../freehand_scheduler/updates.py)
- [Review journal maintenance](../freehand_scheduler/maintenance.py) and [tests](../tests/test_maintenance.py)
- [Local scripts and timer registry](../freehand_scheduler/local_script.py) and [tests](../tests/test_local_script.py)
- [Execution, history and LaunchAgents](../freehand_scheduler/__main__.py), [scheduler tests](../tests/test_scheduler.py) and [native tests](../tests/test_native.py)
