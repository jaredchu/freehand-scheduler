# Freehand Scheduler context

Freehand Scheduler runs file-configured reporting jobs on macOS. It sends
prompts to Freehand over the Agent Client Protocol (ACP) and records the
result and session ID in SQLite. The resulting chats open in Freehand Web
or Desktop. [Setup, configuration, and operation](../README.md)

## Current state

- Version 0.1.0 packages the standalone CLI and documentation. The included
  sample uses fictional data and starts disabled for scheduled runs.
  [GitHub releases](https://github.com/jaredchu/freehand-scheduler/releases)
- On December 15, 2026, a synthetic job ran through the installed wheel using the
  generated LaunchAgent command and environment. Freehand completed the report
  with zero tool calls, saved the chat, and skipped a second tick for that
  occurrence. This check invoked the command directly.
- The generated LaunchAgent captures the resolved Freehand profile and search
  path. A December 15, 2026 check ran its command directly with the installed
  Freehand 0.1.5 binary and a local simulated provider. A synthetic report
  succeeded, a second job failed when the provider requested Bash, and the
  command's test file was absent. Both sessions were saved in the custom test
  profile.
- On December 15, 2026, macOS launchd triggered the sample once from the
  installed wheel in an existing GUI session. The rehearsal used a temporary
  Freehand profile and a simulated provider, then removed the test agents.
- After a fresh macOS login on December 15, 2026, the installed LaunchAgent
  triggered the sample once using the default Freehand profile. The 11:02 ICT
  report completed with zero tool calls. Freehand saved the chat, and the test
  cleanup disabled the sample and removed both temporary agents.
- A December 15, 2026 timer-driven sample used Freehand's ChatGPT sign-in to
  update the fictional project's context, working notes, and weekly review. The
  run finished at 11:41 ICT with zero tool calls. The control document stayed
  unchanged, and the temporary LaunchAgent was removed.
- A second timer-driven run verified the atomic exchange changes on December
  15, 2026. It updated the same three fictional documents, completed with zero
  tool calls, and left the unlisted control document unchanged.
- The offline suite covers calendar timing, duplicate dispatch, timeouts, and
  child cleanup. It verifies job isolation, cancellation on tool attempts, and
  the write allowlist. Race regressions exercise saves at file exchange and
  rollback, permission changes before rollback, and ledger reporting when
  rollback and cleanup both fail. [Tests](../tests/test_scheduler.py)

## Decisions and constraints

- Keep the scheduler independent of the Freehand GUI. ACP creates the chat,
  the user controls configuration in TOML, and launchd can trigger ticks.
- The current implementation targets Python 3.11+ and Freehand 0.1.5. Reports
  are the default. Maintenance jobs can opt in to updates of listed Markdown
  files, including project context, working notes, and weekly reviews.
  [Write-enabled jobs](../README.md#write-enabled-jobs)
- Scheduled jobs refuse lifecycle hooks and request ACP cancellation on tool
  attempts. Write-enabled jobs also refuse profiles with configured MCP servers.
  [Execution boundary](../README.md#execution-boundary)
- Keep private project integrations, prompts, credentials, reports, and run
  history in the operator's workspace. Use synthetic data in shared examples
  and tests.

## Release checks

- Repeat the real-binary tool-refusal check when changing the supported
  Freehand version.

## Deferred verification

- The custom-profile sample ran once via launchd in an existing GUI session
  against a local simulated provider. Its fresh-login run is deferred, and the
  staged test agents were removed. [Scheduling instructions](../README.md#schedule-jobs)

## Source map

- [Configuration and calendar rules](../freehand_scheduler/config.py)
- [ACP transport and process cleanup](../freehand_scheduler/acp.py)
- [Write proposal validation and file updates](../freehand_scheduler/updates.py)
- [Execution, run history, and LaunchAgent generation](../freehand_scheduler/__main__.py)
