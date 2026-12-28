# Freehand Scheduler

Run file-configured jobs on your Mac and review their results as ordinary
[Freehand](https://github.com/microsoft/FreeHand) chats. This independent
companion sends prompts to `freehand acp` and keeps a local SQLite run history.
The Freehand web and desktop windows can be closed while jobs run.

[Project context](docs/context.md)

**0.5.2 changes:** Freehand jobs now accept Freehand 0.2.0 as well as 0.1.5
and 0.1.6. No job-file migration is required. Check job-specific launchers
separately: `check` validates configuration without running Freehand.

**0.5.1 changes:** Freehand jobs now accept Freehand 0.1.6 as well as 0.1.5.
[Local scripts](#local-scripts) can request up to 12 hours instead of 6.
Existing timeout settings still apply. No job migration is required.

**0.5.0 changes:** [timer registry](#timer-registry), [pinned local scripts](#local-scripts),
[opt-in worker handoff](#scheduled-worker-handoff) and exact UTF-8 reader
output without an added newline. Existing job files need no migration. Upgrading
alone does not enroll timers, activate scripts or authorize worker dispatch.

Choose the least access your job needs:

| Mode | Model tools | Host actions | Manual `run` |
| --- | --- | --- | --- |
| `report` (default) | None | Optional [listed Markdown updates](#write-enabled-jobs) | Live, even if disabled |
| [agent](#document-agents) | Snapshot reader | Optional pinned evidence and bounded updates | Live, even if disabled |
| [workspace](#workspace-actions) | Snapshot reader | Fixed, approved adapters | Refused |
| [native](#native-jobs) | **Commands as your user** | No scheduler-managed updates | Refused |

`check` and `status` never dispatch a job. `tick` is live. Neither host
programs nor native commands run in an OS sandbox. See [execution boundary](#execution-boundary).

## Try the sample

You need Python 3.11+, a [supported Freehand version](#execution-boundary)
on your PATH and a working Freehand sign-in. Run this from a checkout or an
unpacked source distribution.

```sh
python3 -m freehand_scheduler --config examples/jobs.example.toml check
python3 -m freehand_scheduler --config examples/jobs.example.toml run sample-status
python3 -m freehand_scheduler --config examples/jobs.example.toml status sample-status --report
```

The sample summarizes invented data. `run` is an explicit one-off invocation.
It uses the sample job even though that job starts disabled for timer runs.
The result is also available in the Freehand project for the job's working
directory. The job submits its prompt to the provider selected in Freehand.
An installed package also exposes the `freehand-scheduler` command with the
same arguments.

## Schedule jobs

Set the IANA timezone, local time, Markdown prompt and working directory in
your own TOML file. Jobs run daily unless their `weekdays` list restricts them.
Use `mon` through `sun`, for example `["mon", "thu"]`. At the top level, set
`freehand` to use a specific CLI executable or `state_directory` to move run
history outside the default `.freehand-scheduler` directory beside the config.
Relative paths in the config resolve from the config directory.
A tick claims the latest due occurrence inside the catch-up window. The ledger
prevents the same occurrence from being started twice. An unavailable prompt or
working directory normally fails only that job. Before writing shared state,
the scheduler checks config and state placement against **every** workspace
and native project, including disabled entries. If it cannot establish safe
placement (for example, an unknown `~user` in a workspace path), the whole
configuration stops before dispatch, with no per-job ledger entries for that tick.

Generate a user LaunchAgent with the Python installation you want to run it.
Save it outside the checkout because it contains machine-specific paths.

```sh
python3 -m freehand_scheduler --config /absolute/path/to/jobs.toml launch-agent > /absolute/path/to/freehand-scheduler.plist
plutil -lint /absolute/path/to/freehand-scheduler.plist
```

The default label is `io.freehand-scheduler.user`. For an independent
configuration, use a separate private directory, state directory and unique
label. In 0.4.3+, append `--label io.freehand-scheduler.daily-notes` to
`launch-agent` before redirecting to a **new** staging file. The suffix follows
job ID syntax (1–64 lowercase ASCII letters, digits or hyphens, starting with
a letter or digit); it need not match a job. Only the plist `Label` changes.
Renaming a plist does not change its label, and changing a label does not
isolate history. The generator does not check registrations or install anything.
Check both the destination and the user launchd domain; never replace an
unrelated registration or load the same configuration twice.

For recurring use, enable the jobs you want in your TOML, install the generated
file in your user LaunchAgents directory, and load it in your macOS GUI domain.
The generator writes the plist to stdout so you can inspect it before loading.
The agent checks due jobs once a minute while the owning user is logged in.
The plist captures the generator's executable search path and resolved Freehand
profile. Export `FREEHAND_HOME` before generating the plist to select a custom
profile. The default is `~/.freehand`. Regenerate the plist when you change
the profile, checkout, Python, Freehand, or executable search path. Verify
the intended profile, sign-in, and provider with a synthetic scheduled report
before enabling jobs that contain private data.

## Write-enabled jobs

Add `write_files` to an individual job to let the scheduler apply updates from
Freehand. In report and document-agent modes an omitted or empty list disables these updates.

```toml
[[jobs]]
id = "project-maintenance"
at = "17:30"
working_directory = "sample-project"
prompt_file = "maintenance-prompt.md"
write_files = ["docs/context.md", "docs/working-notes.md", "docs/reviews/weekly.md"]
enabled = true
```

List up to eight UTF-8 Markdown paths relative to the working directory. Parent
directories must exist. The list can include files to create. Path traversal,
hidden paths, symlinks within the workspace, and hard-linked targets are rejected.
Each document can be up to 64 KiB, with a combined limit of 192 KiB for inputs
and another 192 KiB for proposed changes.

Freehand receives the prompt and the current content of the listed files through
the configured provider. It proposes complete replacements, and the scheduler
validates the entire proposal and checks for intervening edits before applying it.
Write-enabled jobs require a macOS filesystem that supports atomic renames. For
an existing file, the scheduler exchanges the two versions and checks the
displaced file before discarding it. If application or rollback conflicts with
another editor, the scheduler preserves any version it cannot safely restore in
a `.freehand-update-*` recovery file beside the target. Replacement files inherit
the original file's basic Unix permission bits.

`status --report` lists applied paths and any cleanup warnings or recovery
paths. A cleanup warning after successful application leaves the run marked
succeeded. If rollback fails, the ledger keeps the primary error and recovery
paths alongside any later cleanup warning. Each file is updated separately. A
forced stop during application can leave some files updated.

## Document agents

The default `mode = "report"` still refuses tools. `mode = "agent"` lets a
fresh Freehand session look up excerpts of named Markdown documents and read
selected skill instructions. It does **not** give the model a shell, SSH,
network tools or direct file writes.

```toml
timezone = "Etc/UTC"

[[jobs]]
id = "reading-notes"
at = "16:15"
mode = "agent"
working_directory = "sample-project"
prompt_file = "review.md"
read_files = ["docs/notes.md", "docs/decisions.md"]
# skills = ["example-skill"]
# model = "your-model-id"
# effort = "high"
memory = false
timeout_seconds = 300
enabled = false
```

Use an existing supported Freehand profile and a project root you have already
trusted in Freehand. Importing a project does not grant trust. `check` reads
the local inputs and checks the trust record without calling the provider.
Each run also checks the new session's project settings and requested model
and effort before prompting. An unsupported or adjusted override fails the
run. Use the installed Freehand executable with an absolute interpreter path;
the agent's command search path is intentionally restricted. As with reports,
`run` is a live manual invocation even if `enabled = false`.

- Supply `read_files`, `skills` or [fresh evidence](#fresh-evidence), or a combination. List up to 32 existing
  workspace-relative Markdown files using the same path restrictions as
  `write_files`, and up to eight user skill names. A skill exposes only
  `skills/NAME/SKILL.md` from the Freehand profile, not its scripts or
  references. These inputs must be UTF-8 regular files without links, up to
  2 MiB each and 8 MiB combined. They are copied to temporary snapshots at
  the start of a run. Do not include secrets.
- The reader accepts `cat NAME`, `lines NAME FIRST LAST` (inclusive, starting
  at 1), and `search NAME 'literal text'`. Use `@skill/NAME` for a skill.
  Search skips whitespace-only lines; use `lines` to inspect them. The reader
  returns the selected UTF-8 bytes without appending a newline. Responses
  over 24 KiB ask for a narrower range. A prompt might say:
  *Read lines 1–40 of docs/notes.md and search docs/decisions.md for
  'cutoff'. Summarize changes and explicitly flag gaps.*
- Success requires at least one nonblank project excerpt if project files
  are listed, and a nonblank read of each requested skill. This verifies
  access, not complete coverage, freshness or compliance with instructions.
  The count of tool starts must equal the count of completed reader invocations.
  This assumes Freehand starts one reader per call; the reader has no ACP call
  ID to verify individual pairings. A refused
  command, missing reader result, failed tool or permission request fails the job. With
  `write_files`, only the existing proposal and validation process can apply
  changes. Its file and size limits are unchanged.
- `memory = true` includes up to the first 8,192 characters of the previous
  successful report in the next prompt. Scheduled and manual runs share
  memory for a matching config path, job ID, project, profile, prompt path,
  input and output lists, skills, model override and helper digest. Turning it off stops
  reuse, not storage of ordinary run history or deletion of prior memory.
  Use a new job ID when changing purpose, account or provider. A report is
  not a verified source cursor. Failed runs never advance memory.

### Fresh evidence

Agent jobs can take one operator-reviewed local Python helper. The scheduler
runs it once per claimed run after validating the ACP session but **before**
sending the prompt. The agent cannot choose the helper, pass arguments to it,
rerun it or give it model output. `check` validates the file but does not
execute it. `run` **does** execute it even for a disabled job.

Add the following table to a disabled agent job only after reviewing the exact
helper and replacing the placeholder with its lowercase SHA-256 digest:

```toml
[jobs.evidence]
helper = "source.py"
sha256 = "REPLACE_WITH_64_HEX_DIGITS"
max_age_seconds = 180
timeout_seconds = 15
```

Keep the helper beside the private TOML **outside the working directory**.
The file, TOML and their directory must be owned by the scheduler user and
not group- or world-writable. Use a single regular Python file (no links,
128 KiB maximum). A changed hash blocks execution. Protect the configuration
and all parent directories: whoever controls the TOML controls the pin.

**The helper is trusted code running with the operator's permissions, not a
sandboxed plugin.** Review every dependency and destination. Use read-only
sources, no background processes, no state changes, and no secrets or unrelated
content in the output. The scheduler executes the verified bytes via its Python
interpreter (`-I -S -B -`), from the config directory. Use the standard library.
The scheduler supplies only a system PATH and `SCHEDULED_SLOT` (UTC ISO time)
in the environment. No prompt, memory or provider settings are passed. The
helper deadline is 1–60 seconds, within the ACP job budget. The scheduler
discards stderr. On timeout or excessive output it stops the helper process
group. Do not daemonize or start a separate session.

Write exactly one UTF-8 JSON object to stdout, for example:

```json
{"healthy":true,"observed_at":"2026-12-15T09:14:55+00:00","text":"No new events in the checked interval."}
```

Use the actual upstream observation time, not the helper invocation time.
Use `YYYY-MM-DDTHH:MM:SS` with optional 1–6 fractional digits followed by
`Z` or a signed `HH:MM` offset (hours 00–23, minutes 00–59). Set
`healthy` only for complete, verified coverage. A nonzero exit, malformed
packet, blank text, missing timezone, future timestamp or observation older
than `max_age_seconds` (1–86400) fails the run before prompting. The scheduler
checks the envelope, not the truth of the source. stdout is capped at 192 KiB,
including JSON overhead; `text` is capped at 128 KiB. Oversized data is not
silently truncated. The reader exposes the result as `@evidence` or consecutive
`@evidence/1`, `@evidence/2`, … parts. The job must use `cat` on every part
before success. All evidence read goes to the provider and may remain in
session history. Reading every part does not prove reconciliation or authorize
advancing a source cursor. First validate with fictional inputs and no writes.

### Review journal maintenance

An agent job with pinned evidence and **no** `write_files` can opt in to
bounded maintenance of three existing Markdown files. The scheduler, not the
model, chooses every path, cursor, heading and attachment record.

```toml
[jobs.maintenance]
notes = "docs/working-notes.md"
context = "docs/context.md"
register = "docs/partners/register.md"
weekly_prefix = "docs/partners/REVIEW_"
timezone = "Asia/Bangkok"
```

- `notes`, `context` and `register` must be distinct safe workspace paths that
  are also listed in `read_files`. `weekly_prefix` plus `YYYY-MM-DD.md` names
  weekly reviews; its directory must already exist. `timezone` is an IANA name.
- Required structure, checked by `check` (read-only; the helper is not run)
  and again at runtime: notes contain a dated `## YYYY-MM-DD — topic` heading;
  the register has one `## Current monitoring status` heading; context has one
  `## Current state` heading and exactly one `Latest reviewed cursor **N**`
  inside a table cell below it. These targets may be up to 2 MiB each (6 MiB
  combined across those three files; the weekly target is checked separately
  only when requested). Fenced examples are excluded from structural matching.
  Use top-level structural anchors and unindented standalone control lines.
  Backtick or tilde examples (0–3 leading spaces) do not count as records.
  A backtick info string cannot include backticks. This is a restricted line
  format, not a general Markdown parser: keep examples in top-level fences,
  not HTML blocks or nested containers. Apply the same rules in the helper.
  Use a pipe-delimited table with a header and a separator row. The ordinary `write_files` limits are unchanged.
- The helper text must start with one line `REVIEW_INPUT <JSON>` followed by a
  newline and any human-readable (untrusted) evidence. The JSON has exactly
  `base` (nonnegative integer), `updates` (ascending unique integers above
  `base`), `attachments` (`[update_id, message_id]` positive-integer pairs for
  **new** attachment events, one pair per attachment update in `updates`) and `weekly`
  (`null`, or the `YYYY-MM-DD` Monday of the run's week in `timezone`). Any
  other shape fails before prompting. Numeric gaps are never treated as events.
- `base` must equal the context cursor and no notes cursor may be ahead of it.
  Otherwise the run fails before prompting as stale, out of order or
  interrupted.
- The agent must read a nonblank excerpt of all three targets, every requested
  skill and every evidence part. It then returns only this JSON object:

  ```json
  {"complete": true, "reviewed_updates": [101, 103], "report": "Summary for run history",
   "evidence_note": "Facts and actions", "register_insert": null, "context_insert": null, "weekly": null}
  ```

  `complete` must be `true` and `reviewed_updates` must equal the evidence
  `updates` exactly. `evidence_note` (≤ 8 KiB) is required with new updates.
  `register_insert` (≤ 2 KiB) and `context_insert` (≤ 1 KiB) are optional single
  lines. All three must be `null` without new updates. `weekly` (≤ 32 KiB) is
  required only when a weekly review is requested and must contain the line
  `Period: START to END` for the preceding Monday–Sunday and an `Actions:` line with an action.
  Inserts cannot contain headings, pipes, less-than signs, code fences, HTML comments,
  control characters or the phrases `Pending attachment`, `Attachment reviewed`,
  `reviewed cursor` or `REVIEW_INPUT`. Unsafe or mismatched output fails the run
  with no edits.
- With new updates, the scheduler inserts a dated block before the first dated
  notes heading. It contains `Latest successfully reviewed cursor **N**` (the
  last trusted update ID) and one standalone `Pending attachment: update ID U;
  message ID M` line per new attachment (exact duplicates are skipped). The
  model's note follows under a label marking it as unverified. Optional
  inserts go below the register heading and after the context table. Only the
  cursor number inside the table changes. Pending attachments stay until a
  person adds `Attachment reviewed: update ID U` to the notes; the scheduler
  never writes that line. Your helper should read both line types and report
  still-pending attachments in its evidence.
- A requested weekly review is created only if that file does not exist. An
  existing review is never overwritten. No weekly request means no weekly
  write. With no new updates and no weekly request, the run is an ordinary
  report and nothing is written.
- Files are installed in the order notes, register, weekly review, context,
  using the write-enabled jobs' exchange, intervening-edit checks and rollback.
  A detected concurrent edit fails the run. If a forced stop interrupts installation,
  the notes cursor can be ahead of the context cursor. Later runs then fail
  closed until you reconcile the files manually. The scheduler rechecks
  previously installed documents before advancing the cursor and checks all
  targets again before cleanup. If cursor restoration is uncertain, preceding
  writes and available recovery copies are retained rather than rolling back
  the notes beneath a potentially advanced cursor.
- Before any journal installation the scheduler creates a private
  `maintenance-reconcile.json` in its state directory. It is retired only
  after success and ledger commit. An interrupted or failed install can leave
  this marker even after a successful rollback. It blocks every maintenance
  job sharing that state directory. Stop and compare the recorded base, update
  and attachment IDs, actual documents, retained stages and run history. Only
  after human reconciliation, verified backups and explicit approval may the
  operator archive the marker outside the state directory and recheck the job.
  Use a single scheduler/configuration per project. This is not a filesystem
  transaction across files or protection against edits after the final check.
- The ledger report is the model's `report` plus the list of updated files.

## Workspace actions

Use `workspace` for **fixed host actions followed by a guarded Freehand
report**. Only this mode accepts `actions`. It gives the model a snapshot
reader, not a terminal. See [Schedule jobs](#schedule-jobs) for separate
configurations and launchd labels.

```toml
timezone = "Asia/Ho_Chi_Minh"
[[jobs]]
id = "editorial-plan"
enabled = false
at = "10:00"
mode = "workspace"
working_directory = "/absolute/path/to/trusted-project"
prompt_file = "report.md"
model = "your-model"
effort = "high"
skills = ["agents-collab"]
timeout_seconds = 600

[[jobs.actions]]
skill = "agents-collab"
writer_recipe = "E-Team"
helper = "plan.py"
sha256 = "REPLACE_WITH_APPROVED_LOWERCASE_SHA256"
max_age_seconds = 300
timeout_seconds = 30
```

`check` verifies trust, documents and pins without running adapters. `run`
refuses workspace jobs, even enabled ones. Only an enabled due tick dispatches;
`tick` is live. Test a separate fictional configuration, not a production tick.
Use a named, already trusted root, explicit model and High effort. No scheduler
writes to project files, job memory, maintenance or separate `jobs.evidence` in
this mode. Scheduler logs, session history and run ledger still apply.

List one to eight actions. Each skill must be in `skills`. An action uses the
[fresh evidence](#fresh-evidence) helper file and JSON response contract. Each
helper filename and digest must be distinct. The sum of action timeouts must
be less than the job timeout (maximum 3600 seconds). All helper bytes are
verified **before any run**, outside the project, and retained in memory for
this invocation. After checking the trusted ACP session, the scheduler executes
those exact bytes once in order, without shell evaluation, before prompting.
The working directory is the config directory. Python uses `-I -S -B` and the
environment contains only a minimal PATH, `SCHEDULED_SLOT`, `SCHEDULED_JOB`,
`SCHEDULED_PROJECT`, `SCHEDULED_SKILL` and one-based `SCHEDULED_STEP`.
An optional `writer_recipe` on `agents-collab` adds `SCHEDULED_WRITER_RECIPE`
and `SCHEDULED_WRITER_EFFORT=high`. These are inputs to the adapter, not
proof of dispatch. A skill document alone never launches a skill.

For collaboration, the approved adapter must use the installed Agents Collab
`writer-plan --writer-recipe NAME --writer-effort high` with the current
validated profile. Do not hardcode the writer or silently substitute a model.
Planning does not launch a writer. Actual delegation requires an authorized
adapter that handles the record, subscription, isolation, dispatch and result
verification. Browser actions likewise require an independently approved
fixed adapter; never pass arbitrary URLs or commands from model output.

### Scheduled worker handoff

*New in 0.5.0.* An approved coordinator adapter that supervises
its own workers can opt in with `scheduled_worker = true` on **one**
`agents-collab` action that also names `writer_recipe` (strict boolean,
default `false`; anything else fails `check`). Only for an enabled scheduled
tick, and only for that action, the helper environment adds:

- `FREEHAND_SESSION`: the canonical absolute directory of this run's ACP
  session, derived from the trusted profile and the ID returned by
  `session/new`, never from an inherited `FREEHAND_SESSION`.
- `SCHEDULED_DEADLINE_MONOTONIC`: the earlier of the job deadline and this
  action's `timeout_seconds`, as finite Python monotonic seconds (positive,
  at most 3600 s remaining), computed after the final check below. Earlier
  actions use up the shared job budget. Use it as in [native run context](#native-run-context).

After `session/new` the scheduler rejects any session ID already recorded for
another run in this ledger. Then, before the first action **and again
immediately before the coordinator** (after any earlier actions), it rechecks
with the original profile, session ID, project and job: project trust and no
profile hooks or MCP servers; a session config naming the trusted project, the
requested model and effort, and no hooks or MCP servers. Each config is read
once without following links or blocking; linked, non-regular or missing
session paths are refused. Any failure stops the job before the coordinator
runs; effects of earlier actions remain. Other actions,
the Freehand process and the model never receive these values; the adapter
must not echo them into its packet. `run` and direct manual or disabled
invocation are refused.

This is a handoff to one trusted adapter, not permission to dispatch or
spend. The coordinator needs its own independent runner policy (approval,
isolation, subscription, worker deadlines, result verification). Keep the
original record; a failed or interrupted slot is not retried automatically.
Session checks are point-in-time, not attestation, and only this ledger is
consulted for reuse.

Each action must independently return a fresh, healthy, provider-safe packet.
No previous output, model text, prompt or tool argument is passed as an action
parameter. The report receives the combined JSON (up to 128 KiB) via the
existing evidence reader. Each skill, each evidence part and at least one
project excerpt if listed must be read. An error stops remaining actions or
reporting. Previously completed effects are **not rolled back**. An interrupted
or failed slot is not retried automatically; verify effects before another
slot, which may still run. Do not reset the ledger to force a retry.

**Adapter trust:** This is an explicit code allowlist, not an OS sandbox.
Adapters have your account's privileges and can read files, use the network
and cause side effects. Review exact source, dependencies, requested access,
output disclosure, subprocess lifetimes and idempotency before pinning.
Only approve bounded foreground helpers that clean up their own children.
No authorization to publish, push, deploy, change trust or spend money is
implied. A successful report is not evidence of any external effect.

## Native jobs

Use this scheduled-only mode for trusted workflows that require the
regular Freehand Bash tool. **This grants user-level command execution.**
Neither project trust nor the initial directory restricts file or network
access. Use a dedicated account or external isolation when access must be
limited. Never use this mode to automate work requiring interactive approval,
or where approval for unattended user commands has not been granted.

```toml
timezone = "Etc/UTC"
catch_up_minutes = 10

[[jobs]]
id = "fictional-native"
mode = "native"
enabled = false
at = "09:00"
working_directory = "/absolute/canonical/project"
model = "your-model-id"
effort = "high"
allow_user_commands = false  # unapproved draft, requires 0.4.1+
prompt_file = "task.md"
# Replace after reviewing the task: shasum -a 256 task.md
prompt_sha256 = "REPLACE_WITH_REVIEWED_LOWERCASE_SHA256"
timeout_seconds = 1800
```

- Since `0.4.1`, validate an unapproved draft with both `enabled = false`
  and `allow_user_commands = false`. `check` still requires trust and a valid
  prompt pin. Never change command authorization merely to pass validation.
  Only after explicit user-command approval set `allow_user_commands = true`;
  activation (`enabled = true`) is a separate decision. Existing authorized
  entries are unchanged. `0.4.0` rejects the unapproved draft format.
- Keep config and state outside the project. Use a new job ID, protected
  profile, CLI and PATH, and a previously trusted, absolute project root.
  No trust decisions are changed. Review the chosen provider, account,
  mutable project instructions, available skills and system access separately.
  Only the prompt file bytes (UTF-8, up to 64 KiB) are pinned. Re-review
  changes before updating the pin. The scheduler reads the same bytes it
  checks and normalizes line endings and surrounding whitespace for ACP.
- `check` verifies the profile, project and prompt without running the job.
  `run JOB_ID` is refused, even when enabled. Only an enabled, due `tick`
  or `launchd-tick` can start a fresh ACP session. A tick is live, including
  catch-up. Verify context, sign-in and tool availability with fictional
  inputs in isolation before separately authorizing activation.
- The session must confirm project instructions, working directory, model
  and effort before the prompt. Freehand supplies normal instructions and
  skill discovery, not a scheduler snapshot. Omit `read_files`, `skills`,
  `memory`, `evidence`, `maintenance`, `actions` and `write_files`. No
  hooks, MCP servers, automatic permission approvals or shell secrets are
  forwarded by the scheduler. The ordinary shell can access anything the
  account can, including files and login-shell settings.
- Zero or more commands may run. A failed command may be followed by a
  recovery within the same turn. A nonempty final answer with `end_turn`
  records session success, **not** proof of effects or individual command
  success. Check the session and independent receipts. On timeout or stop,
  cancellation and process cleanup are best effort. Detached work and side
  effects may persist; reconcile manually. No automatic rollback or slot retry.

### Native run context

Starting with 0.4.2, native ACP receives four environment values from the
scheduler. No extra configuration or prompt wrapper is needed:

- `SCHEDULED_JOB`: the configured job ID.
- `SCHEDULED_SLOT`: the claimed UTC timestamp in the ledger, including on
  catch-up runs (not the process start time).
- `SCHEDULED_PROJECT`: canonical starting directory, not a filesystem boundary.
- `SCHEDULED_DEADLINE_MONOTONIC`: the ACP deadline in Python monotonic seconds,
  measured from just before native ACP launch. In a local Python tool use
  `float(os.environ["SCHEDULED_DEADLINE_MONOTONIC"]) - time.monotonic()`.
  Recompute before each operation, reserve cleanup time and apply the shorter
  of remaining time and the operation's own limit. Never persist this clock
  value as a wall time or compare it on another host or across boots.

These are coordination hints for existing tools, not permissions, attestation,
or a global record key. Shell policy can filter them; a command can change them.
If required context is missing or inconsistent, stop rather than invent a slot
or budget. Scope records to the relevant project, schedule and item. Reconcile
existing attempts before proceeding. Planning a collaboration does not authorize
or supervise workers. The host still owns isolation, approval, enforcement of
worker deadlines, independent review and verification of effects.

## Timer registry

*New in 0.5.0.* Manage existing one-job LaunchAgents in place:

```sh
freehand-scheduler list [--json]
freehand-scheduler status ID     # registry view when ID is registered and no --config is given
freehand-scheduler disable ID
freehand-scheduler enable ID
```

The registry is a private TOML file that you maintain by hand at
`~/.config/freehand-scheduler/registry.toml` (file and directory owned by you,
mode `0600`/`0700`, no links). Nothing is discovered or scanned, and the CLI
cannot add entries or commands. Enroll a timer only after checking that its
installed plist matches the intended schedule. Times, weekdays, zones,
catch-up minutes and digests are trusted operator inputs.

```toml
[[timers]]                      # existing one-job ACP config
id = "daily-notes"              # must equal the config's job ID
kind = "scheduler"
label_suffix = "user"           # optional: existing label io.freehand-scheduler.user (default: id)
timezone = "Etc/UTC"
weekdays = ["mon", "tue", "wed", "thu", "fri"]
at = "17:30"
catch_up_minutes = 30
plist_sha256 = "REPLACE_WITH_64_HEX_DIGITS"
config = "/absolute/path/to/jobs.toml"
config_sha256 = "REPLACE_WITH_64_HEX_DIGITS"

[[timers]]                      # pre-approved opaque local timer (daily, RunAtLoad)
id = "fictional-timer"
kind = "local-timer"
timezone = "Etc/UTC"
weekdays = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
at = "06:00"
catch_up_minutes = 30
plist_sha256 = "REPLACE_WITH_64_HEX_DIGITS"
report_directory = "/absolute/approved/report/directory"
```

Other kinds: `script` (same fields as `scheduler`, including optional
`label_suffix`, for a [local script](#local-scripts) plist whose arguments end
`script-tick /abs/script.toml`) and `draft` (only `id`, `kind`, `timezone`,
`weekdays`, `at`; never installed or activatable).

- Every installed entry must be a GUI LaunchAgent at
  `~/Library/LaunchAgents/LABEL.plist`, where `LABEL` is
  `io.freehand-scheduler.` plus `label_suffix` (job ID syntax) or else the
  `id`. Existing plists are never renamed; enroll their current label. The
  `id` names the entry in commands and must equal the job ID in its config and
  ledger. Duplicate IDs or resulting labels are rejected. The plist must be a
  single-link regular file owned by you whose SHA-256 matches `plist_sha256`,
  with the same `Label` and `StartInterval` 60. `scheduler` configs must hold
  exactly that one job with `enabled = true` and the registered time, weekdays,
  zone and catch-up; the plist arguments must end `--config /abs/jobs.toml
  launchd-tick`. `script` entries also check the script's ownership,
  availability and pin (read, never run). Disabling never rewrites the TOML.
  `local-timer` plists are opaque and never changed.
- States are `active`, `disabled`, `drift` (identity, digest, schedule or
  launchd mismatch) and `unknown` (unavailable or unparseable). Output shows
  the ID, mode, schedule, next nominal slot and the last slot's outcome only.
  Outcomes are a fixed list: ledger `succeeded`, `failed`, `interrupted` or
  `running` (read-only SQLite; any other stored value shows `unknown`);
  `published`/`held` for a local timer; `pending` (catch-up window still
  open), `not-recorded`, `none` or `unknown`. A process exit is not an outcome.
  No paths, commands, reports or errors are printed.
- Local timer outcomes use only `lstat` metadata of `YYYY-MM-DD.md` and
  `.YYYY-MM-DD.claim` in the report directory; neither is opened. `published`
  needs a nonempty report and a claim, both single-link regular files owned by
  you with no group/other permissions. A lone such claim is `held`. Anything
  else (report without claim, links, wider modes) is `unknown`. This does not
  verify report contents.
- `status ID` (with no `--config`) shows the registry row when the registry
  exists and lists `ID`; otherwise it is the existing ledger view. Options are
  parsed once, so abbreviations such as `--rep` and `--` behave identically.
  `--report` for a registered ID is refused; pass `--config` for the ledger view.
- Launchd state is read from `launchctl print` and `print-disabled`. The
  latter must contain exactly one complete `disabled services = { … }` block,
  standalone or inside `gui/UID = { … }`; empty, malformed, unterminated or
  oversized (over 1 MiB) output is `unknown` and blocks toggles.
- `disable` requires an idle service with the exact plist. If it is loaded,
  it must also be outside the window from 2 minutes before a slot to 2 minutes
  after catch-up ends; it runs `launchctl disable`, rechecks the idle state and
  window, then `bootout`. A verified **unloaded** service only receives the
  disable override, which is allowed inside the window.
- `enable` accepts only a verified disabled entry outside that window and runs
  `launchctl enable`, then rechecks the pins and window immediately before
  `bootstrap` (which can start a `RunAtLoad` timer). Both commands verify the
  result. Exit status 1 means refused with no change; 3 means a partial or
  unconfirmed change, which is reported and never guessed. No `kickstart`, run
  or tick is issued.
- **Recovery after a partial enable** (override cleared, service not loaded,
  state `drift`): run `disable ID`, which restores the override on the
  unloaded service, then `enable ID` later outside the window.
- This assumes a single user and operator. It does not defend against
  concurrent manual edits, other launchctl use or an externally started run
  between checks, and it is not an atomic transaction.

## Local scripts

`script-check FILE` validates a pinned Bash script without running it.
`script-tick FILE` runs it once for a due slot. Neither uses a model, Freehand
profile or the `--config` job file. Install and activate the LaunchAgent
yourself (`StartInterval` 60, arguments ending `script-tick /abs/script.toml`),
then enroll it as `kind = "script"`.

```toml
id = "fictional-cleanup"
enabled = false
allow_script = false            # set true only after reviewing the script
script = "/absolute/path/to/cleanup.sh"
arguments = ["--dry-run"]       # literal strings; never evaluated
sha256 = "REPLACE_WITH_64_HEX_DIGITS"
timezone = "Etc/UTC"
weekdays = ["mon", "wed"]
at = "03:15"
grace_minutes = 10              # 1–60
timeout_seconds = 600
```

For local scripts, `timeout_seconds` accepts 1 to 43,200 seconds (12 hours)
in Scheduler 0.5.1. Scheduler 0.5.0 accepts 1 to 21,600 seconds (6 hours).
This does not change model job timeouts.

- The config (mode `0600`), script and their directories must be owned by
  you, unlinked regular files and not group/other writable. `enabled = true`
  requires `allow_script = true`. A tick does nothing unless enabled and due.
- The tick claims the slot in a private SQLite ledger at
  `.local-script-state/ID/` beside the config before verifying or running.
  A slot is attempted at most once, even after failure or interruption, and a
  lock prevents overlaps. There is no manual run or override. The grace window
  is rechecked immediately before launch; a late slot is recorded as failed.
- The verified bytes are copied to an anonymous `0600` file in that state
  directory and run as `/bin/bash /dev/fd/N` followed by the literal
  arguments; the source file is not reopened. Standard input is `/dev/null`,
  so programs the script runs see end-of-file and cannot consume the script.
  `$0` is `/dev/fd/N`; do not read or close that descriptor. The environment
  has only `HOME`, a system `PATH`, `TZ`, `LANG`, `SCHEDULED_JOB` and
  `SCHEDULED_SLOT`. Output is discarded. On timeout or stop the process group
  is terminated; remaining group members are killed after exit. The script is
  trusted code running as you; it must not start detached children.

## Execution boundary

Use only trusted scheduler files, profile, executable and working directory.
The Freehand process itself runs as your user; this integration is not an OS
sandbox. Scheduler 0.5.2 accepts exactly `freehand 0.1.5`, `freehand 0.1.6` and
`freehand 0.2.0`. Scheduler 0.5.1 accepts only 0.1.5 and 0.1.6; Scheduler 0.5.0
requires 0.1.5.
`check` does not execute the configured CLI, even for `--version`. Verify
its version separately after upgrades. Each run checks it before starting
ACP. Restricted modes intercept the Bash launcher through `PATH`.
Report jobs cancel tool attempts. For agents, only the document reader handles
model commands: tokens select entries in a snapshot, never executable code or
live paths. All modes reject lifecycle hooks in the Freehand profile and refuse
ACP permission requests. Agent, workspace, native and write-enabled jobs also
reject MCP servers in the profile. Only native jobs and opted-in worker handoffs
additionally check the created session configuration for hooks and MCP servers.

Review the active provider and project instructions before use. Freehand may
include trusted instructions and skill descriptions in context. Requested
excerpts, write targets and optional memory go to the provider and may be
retained in local session history. Keep private prompts, documents, credentials,
state directories and reports outside shared source control. A forced stop can
leave temporary snapshots in the state directory.

[Freehand 0.1.5 ACP documentation](https://github.com/microsoft/FreeHand/blob/v0.1.5/docs/acp.md) ·
[Freehand 0.1.5 security model](https://github.com/microsoft/FreeHand/blob/v0.1.5/docs/security.md)

## Tests

Run the offline regression tests from a checkout.

```sh
python3 -m unittest discover -s tests -v
```

To exercise the actual CLI against a loopback provider, see the
[opt-in reader and native rehearsals](docs/context.md#release-checks).

[MIT license](LICENSE)
