# publish-tool

A terminal TUI and CLI that publishes opt-in tool folders from a source repository to a public GitHub monorepo.

Use this when you maintain tools in a private repository and want per-tool manifests, diff previews, and rolling release zips.

- **You only want the GitHub Actions workflow that zips tool folders:** open [templates/release.yml](templates/release.yml) directly; you do not need this CLI.

## Install and configure

Requires Python 3.9 or newer and git; install into ~/.local/bin, then configure source and target paths.

```bash
./install.sh                                                # copy files and link ~/.local/bin/publish-tool
./install.sh --in-place                                     # symlink directly to this checkout instead
cp config.example.json ~/.config/publish-tool/config.json   # create your config from the example
```

- **Target README sync:** Updates target `README.noslop.json` via `noslop_readme_script` (or `NOSLOP_README_SCRIPT`), or table markers in `README.md`.
- **Catalog tracking:** Updates `catalog_path` after pushes and auto-commits it when `commit_catalog` is true and no other files are staged.

> [!NOTE]
> CLI flags override environment variables, which override `~/.config/publish-tool/config.json`. Copy [templates/release.yml](templates/release.yml) and [templates/README.md](templates/README.md) into a new target repository.

## Stage, diff, and publish tools

Run with no arguments for the interactive TUI, or pass flags and tool names on the command line.

```bash
publish-tool                     # pick tools and inspect diffs in the TUI
publish-tool --list              # print discovered tools and change counts
publish-tool --diff my-tool      # print the unified diff for one tool
publish-tool --dry-run my-tool   # preview additions, edits, and deletions without writing
publish-tool my-tool             # pull, confirm, commit, and push selected tools
```

- **Up / Down or j / k:** Move the cursor across discovered tools.
- **Space or a:** Toggle one tool or toggle all changed tools.
- **d:** View the unified diff for the highlighted tool in your pager.
- **Enter or q / Esc:** Confirm selection to publish, or quit without changes.

> [!NOTE]
> Real publishes require a clean target tree on the configured branch, pull with `--ff-only`, and strip macOS `uchg` flags on copy.

## Opt a tool into publishing

Add a `publish.json` manifest inside each tool directory that you want discovered and staged.

Example publish.json manifest inside a tool directory.

```json
{
  "name": "my-tool",
  "group": "Workflows",
  "description": "Short summary shown in the TUI and root README table.",
  "include": ["bin/my-tool", "README.md", "LICENSE"],
  "overlay": "publish",
  "exclude": ["*.log"]
}
```

- **name:** Target folder name in the public repository (defaults to the directory name).
- **group:** Optional category heading used for grouped tables in the target README.
- **description:** Summary printed in lists, the TUI, and the target README table.
- **include:** Relative files or folders copied from the tool directory into staging.
- **overlay:** Optional subfolder overlaid on top of staged files and excluded from include copies.
- **exclude:** Extra glob patterns to skip alongside `.DS_Store`, `__pycache__`, `*.pyc`, and `publish.json`.

## Files and tests

Scripts, templates, and standard library tests run directly from this folder.

| File | Purpose |
| --- | --- |
| `publish-tool` | CLI and curses TUI executable |
| [install.sh](install.sh) | Portable macOS and Linux installer |
| [config.example.json](config.example.json) | Starter JSON config template |
| [templates/release.yml](templates/release.yml) | GitHub Actions workflow for tool zips |
| [templates/README.md](templates/README.md) | Starter target README with table markers |
| [test_publish_tool.py](test_publish_tool.py) | Standard library unit and git integration tests |
| [LICENSE](LICENSE) | MIT license text |

```bash
python3 -m unittest discover -p 'test_*.py' -v   # run the unit and local git tests
```

<!-- Built by noslop from README.noslop.json. Edit the plan, then run: readme build README.noslop.json -->
