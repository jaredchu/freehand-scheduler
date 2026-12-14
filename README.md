# Freehand Scheduler

Run file-configured jobs on your Mac and review their results as ordinary
[Freehand](https://github.com/microsoft/FreeHand) chats. This independent
companion sends prompts to `freehand acp` and keeps a local SQLite run history.
The Freehand web and desktop windows can be closed while jobs run.

## Try the sample

You need Python 3.11+, Freehand 0.1.5 on your PATH, and a working Freehand
sign-in. Run this from a checkout of the repository.

```sh
python3 -m freehand_scheduler --config examples/jobs.example.toml check
python3 -m freehand_scheduler --config examples/jobs.example.toml run sample-status
python3 -m freehand_scheduler --config examples/jobs.example.toml status sample-status --report
```

The sample summarizes invented data. `run` is an explicit one-off invocation.
It uses the sample job even though that job starts disabled for timer runs.
The result is also available in the Freehand project for the job's working
directory. The job submits its prompt to the provider selected in Freehand.

## Schedule jobs

Set the IANA timezone, local time, Markdown prompt and working directory in
your own TOML file. Use the sample to see the accepted fields. Jobs run daily
unless you set weekdays. Relative paths resolve from the config directory.
A tick claims the latest due occurrence inside the catch-up window. The ledger
prevents the same occurrence from being started twice.

Generate a user LaunchAgent with the Python installation you want to run it.

```sh
python3 -m freehand_scheduler --config /absolute/path/to/jobs.toml launch-agent > freehand-scheduler.plist
plutil -lint freehand-scheduler.plist
```

For recurring use, enable the jobs you want in your TOML, install the generated
file in your user LaunchAgents directory, and load it in your macOS GUI domain.
The generator writes the plist to stdout so you can inspect it before loading.
The agent checks due jobs once a minute while the owning user is logged in.
The generated plist preserves the discovered Freehand bin directory. Regenerate
it when moving your checkout or changing the Python or Freehand installation.

## Report-only boundary

This first version is for summarization and reporting. It pins the Bash
command guard to the verified Freehand version and refuses profiles with
configured lifecycle hooks. The guard intercepts Freehand's Bash launcher.
It does not provide an operating-system sandbox. Review your prompts and job
configuration before enabling a schedule. Keep private prompts, credentials,
run history, and reports outside shared source control.

[Freehand ACP documentation](https://github.com/microsoft/FreeHand/blob/v0.1.5/docs/acp.md) ·
[Freehand security model](https://github.com/microsoft/FreeHand/blob/v0.1.5/docs/security.md)

## Tests

Run the offline regression tests from a checkout.

```sh
python3 -m unittest discover -s tests -v
```

[MIT license](LICENSE)
