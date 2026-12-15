# Freehand Scheduler

Run file-configured jobs on your Mac and review their results as ordinary
[Freehand](https://github.com/microsoft/FreeHand) chats. This independent
companion sends prompts to `freehand acp` and keeps a local SQLite run history.
The Freehand web and desktop windows can be closed while jobs run.

[Project context](docs/context.md)

## Try the sample

You need Python 3.11+, Freehand 0.1.5 on your PATH, and a working Freehand
sign-in. Run this from a checkout or an unpacked source distribution.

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
prevents the same occurrence from being started twice. If a job's prompt or
working directory is unavailable, the tick records the failure and continues
checking the remaining due jobs.

Generate a user LaunchAgent with the Python installation you want to run it.
Save it outside the checkout because it contains machine-specific paths.

```sh
python3 -m freehand_scheduler --config /absolute/path/to/jobs.toml launch-agent > /absolute/path/to/freehand-scheduler.plist
plutil -lint /absolute/path/to/freehand-scheduler.plist
```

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
Freehand. Jobs with an omitted or empty list remain report-only.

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

## Execution boundary

Scheduled jobs refuse profiles with lifecycle hooks. Write-enabled jobs also
require a profile without configured MCP servers. The scheduler fails the run
and requests ACP cancellation when Freehand reports a tool attempt or asks for
permission. The version-specific command guard intercepts Freehand's Bash
launcher. Review prompts and job configuration before enabling a schedule, and
keep private prompts, credentials, run history, and reports outside shared
source control.

[Freehand ACP documentation](https://github.com/microsoft/FreeHand/blob/v0.1.5/docs/acp.md) ·
[Freehand security model](https://github.com/microsoft/FreeHand/blob/v0.1.5/docs/security.md)

## Tests

Run the offline regression tests from a checkout.

```sh
python3 -m unittest discover -s tests -v
```

[MIT license](LICENSE)
