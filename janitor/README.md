# janitor

A scheduled macOS file pruner that deletes old regular files matching JSON rules.

Use janitor to prune growing caches, render folders, or logs by age while leaving directories, symlinks, and macOS bundles untouched.

- **You want Apple's built-in cache and Trash storage cleanup:** see [Optimize storage space on your Mac](https://support.apple.com/en-us/102624).

## Install and schedule on macOS

Requires macOS and Python 3.9+ from Xcode Command Line Tools (`/usr/bin/python3`), using standard library modules only.

```bash
./install.sh                            # copy app, load launchd agent, create empty config
./install.sh --in-place                 # run from this folder without copying
./install.sh --print | plutil -lint -   # print and validate the launchd plist
./install.sh --uninstall                # unload agent and remove app; keep config
```

> [!NOTE]
> When `~/.config/janitor/rules.json` is missing, `./install.sh` writes an empty `[]` array. Nothing is deleted until you add rules.

## Configure cleanup rules

Active rules come from `--rules`, `JANITOR_RULES`, or `${XDG_CONFIG_HOME:-~/.config}/janitor/rules.json`, starting from [rules.example.json](rules.example.json).

| Field | Rule setting |
| --- | --- |
| `name` | Unique label used in logs and `--only` |
| `path` | Absolute directory (`~` expands); protected system roots are rejected |
| `max_age_days` | Delete regular files whose mtime exceeds N days (minimum 1) |
| `match` | Case-insensitive basename glob list (default `["*"]`) |
| `exclude` | Case-insensitive basename globs kept even if matched (default `[]`) |
| `recursive` | Walk subdirectories while skipping bundles like `.app` (default `false`) |
| `enabled` | Set `false` to pause a rule (default `true`) |

```bash
janitor --dry-run -v                  # list candidate files without deleting anything
janitor --only example-render-cache   # run one named rule immediately
```

## Timestamps, permissions, and schedule

Understand how APFS timestamps, TCC privacy, and launchd wake behavior govern scheduled runs.

- **Last modified time (mtime):** APFS skips atime updates on normal reads, so `max_age_days` measures mtime rather than atime.
- **Full Disk Access (TCC):** Rules targeting protected folders like Desktop or Documents need Full Disk Access on `/usr/bin/python3` CLT `Python.app`.
- **Sleep vs power off:** The `05:30` StartCalendarInterval schedule runs after wake from sleep, and skips missed runs if powered off.
- **Symlink and bundle safety:** Walks open `dir_fd` handles with `O_NOFOLLOW`, skips macOS bundle directories, and never deletes symlinks or folders.

## Files and unit tests

Every component uses the Python 3.9+ standard library and macOS built-in tools.

| File | Purpose |
| --- | --- |
| [janitor.py](janitor.py) | Schema validator, `dir_fd` pruner, and CLI |
| [rules.example.json](rules.example.json) | Sample rules using `match`, `exclude`, and `recursive` |
| [com.user.janitor.plist](com.user.janitor.plist) | launchd template for daily `05:30` runs to `~/Library/Logs/janitor.log` |
| [install.sh](install.sh) | macOS launchd installer, plist renderer, and uninstaller |
| [test_janitor.py](test_janitor.py) | Standard library unit tests |

```bash
/usr/bin/python3 -m unittest discover -s . -p 'test_*.py' -v   # run the unit test suite on system Python
```

<!-- Built by noslop from README.noslop.json. Edit the plan, then run: readme build README.noslop.json -->
