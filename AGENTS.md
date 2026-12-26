# Working on WriteWatch

WriteWatch is a macOS menu bar utility for spotting sustained disk writes. It runs locally without a cloud account or an LLM. Read [README.md](README.md) for user-facing setup, alert defaults and API examples.

## Where changes belong

- `WriteWatch.swift` owns the AppKit menu, notifications and worker lifetime. Match Swift's decoded state to the JSON emitted by `service.py`. The worker reads commands from stdin and writes one JSON object per line to stdout. Send diagnostics to stderr.
- `History.swift` displays daily and monthly summaries in Swift Charts. Request history through the worker on open, app selection or refresh. Encode app names as JSON strings on a single command line. Keep the window independent of the REST API.
- `Settings.swift` edits rules through the worker's `settings` command. Keep drafts local until Save, use the loaded revision and send previews, changes and undo through `Monitor.change`.
- `sampler.py` reads macOS process counters through libproc. Keep the first reading as a baseline and key deltas by PID and process start time. Group helpers under their outer app. These are logical write counts across volumes. They cannot establish physical SSD wear or identify files.
- `service.py` owns sampling, the single-instance lock and the API lifecycle. `monitor.py` owns aggregation, SQLite history, rule evaluation, preview and undo. Use the monitor lock for shared state.
- `api.py` serves JSON and server-sent events. Keep the root `_links`, rule `_actions`, validation, tests and README examples consistent when changing the API.
- `Makefile` builds and signs the bundle. Add new worker modules to `PY` so the installed app includes them. Edit sources in the repository, never generated copies under `build/`. The icon source is in `Assets/`. `install.swift` handles staged installs and updates.

## Preserve the monitoring guarantees

- Keep idle overhead low. Sample in memory every five seconds, aggregate completed minutes, and batch five minutes of history per save. Flush pending history on alerts and clean shutdown. Treat long sampling gaps as missing data. Avoid per-sample disk logging.
- Start with the API off. Only the local menu controls the listener. Keep it on IPv4 loopback, require authentication, rotate the credential on enable and close streams on disable. Keep credentials, process data and local databases out of source control and logs.
- Treat observed app and process names as untrusted data. Keep file paths, command lines and browsing activity out of persisted history. Use synthetic samples and temporary homes for tests.
- Preview rules without modifying live state. Validate bounds and the current revision on edits. Preserve per-app overrides and undo. Use the temporary test monitor for changes unless the user specifically requests live tuning.
- Keep daily comparisons separate from rule alerts and cooldowns. Rebuild their baseline on startup and UTC day changes. Only register a login item in response to the user's menu action.

## Build and verify

Use macOS with Apple developer tools, Swift and `/usr/bin/python3` (3.9 or later). The worker uses the standard library. Run commands from the repository root.

| Command | Purpose |
| --- | --- |
| `make help` | List build, run and installation targets. |
| `make test` | Run the Python unit and API tests on temporary data and ephemeral ports. |
| `make build` | Build and locally sign `build/WriteWatch.app`. |
| `make check` | Build, run tests, verify the signature and exercise the packaged service in a temporary home. |
| `make run` | Launch the development app using the current user's real profile. |
| `make install INSTALL_DIR="$(mktemp -d)"` | Test installation without replacing the user's installed app. |

The packaged smoke test uses `127.0.0.1:8765`. If a running instance owns that port, leave it alone. Run `make test`, `make build` and `codesign --verify --strict build/WriteWatch.app` separately. Report whether you ran the smoke test and any test-only changes.

Add focused coverage in `test_writewatch.py` for changes to sampling, thresholds, persistence or HTTP behaviour. For menu changes, check the default, alert and error states and the API toggle. For installer changes, test first install and upgrade in the same temporary folder. Run `git diff --check` and inspect the staged files before committing.
