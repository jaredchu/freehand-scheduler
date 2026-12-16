# Freehand Scheduler context

Standalone macOS companion for Freehand 0.1.5. Python 3.11+, no runtime
package dependencies. [README](../README.md) owns configuration, operator
procedures, limits and examples. Use synthetic data in this repository; keep
real integrations, prompts, credentials, run history and receipts private.

## Current state

The 0.4.3 source candidate builds on 0.4.2; a version in source does not
imply [publication](https://github.com/jaredchu/freehand-scheduler/releases),
installation or activation. `check` and execution now share document input
preparation. [LaunchAgent generation](../README.md#schedule-jobs) accepts an
optional namespaced label without changing the default plist or TOML.
Existing configs need no migration. Verify registration ownership separately.

## Decisions and constraints

- Keep scheduling independent of the GUI. A user LaunchAgent polls; SQLite
  claims a slot before dispatch. Each invocation uses a fresh ACP session.
  Failed or interrupted slots are not auto-retried. Keep state paths stable.
- Choose the [least capable mode](../README.md#freehand-scheduler). Reports
  refuse tools. [Agents](../README.md#document-agents) and [workspaces](../README.md#workspace-actions)
  expose a snapshot reader, never a model-selected command. Pinned helpers
  and ordered adapters are user-level programs. Keep authorization distinct
  from skill selection. Do not move private workflow logic into the scheduler.
- [Native jobs](../README.md#native-jobs) require a trusted canonical project,
  pinned prompt, explicit model and effort. Since 0.4.1 a disabled draft can
  explicitly withhold command permission. Running requires both permission
  and activation. [0.4.2 run metadata](../README.md#native-run-context) is not
  a grant, sandbox, evidence of effects or worker supervisor. Native and
  workspace jobs are scheduled-only. `run` is live for disabled report/agent jobs.
- All modes reject lifecycle hooks and ACP permission requests. Agent,
  workspace, native and write-enabled jobs reject configured MCP servers.
  Reverify the command guard and reader on any Freehand version change.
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

For the opt-in native rehearsal, review the executable fixture in a trusted
matching Freehand checkout first. This uses actual user-level shell commands
with a temporary fictional project, real Freehand on PATH and a loopback provider.

```sh
FREEHAND_TEST_FAKES=/path/to/FreeHand/tests/fakes.py python3 -B -m unittest discover -s tests -p test_native.py -v
```

## Verification history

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

## Source map

- [Configuration and calendar rules](../freehand_scheduler/config.py)
- [Pinned evidence collection](../freehand_scheduler/evidence.py) and [packet tests](../tests/test_evidence.py)
- [Workspace actions](../freehand_scheduler/workspace.py) and [tests](../tests/test_workspace.py)
- [Agent inputs, trust and memory](../freehand_scheduler/agent.py)
- [Snapshot reader](../freehand_scheduler/reader.py) and [offline tests](../tests/test_agent.py)
- [ACP transport and process cleanup](../freehand_scheduler/acp.py)
- [Write proposal validation and file updates](../freehand_scheduler/updates.py)
- [Review journal maintenance](../freehand_scheduler/maintenance.py) and [tests](../tests/test_maintenance.py)
- [Execution, history and LaunchAgents](../freehand_scheduler/__main__.py), [scheduler tests](../tests/test_scheduler.py) and [native tests](../tests/test_native.py)
