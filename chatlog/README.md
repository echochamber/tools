# chatlog

A local CLI (`chatlog`) that searches Claude Code, Codex, and Antigravity session logs using SQLite FTS5 and optional local embeddings.

Use this on macOS or Linux to search past agent conversations locally without sending transcripts off your machine.

- **You want Claude Code's built-in interactive session picker:** run `claude --resume` per the [Claude Code CLI reference](https://docs.anthropic.com/en/docs/claude-code/cli-reference).

## Install the CLI

Requires Python 3.9+, with optional `rg` for tool-output search and `uv` for local embeddings.

```bash
./install.sh               # copy app files and symlink CLI
./install.sh --in-place    # symlink ~/.local/bin/chatlog directly to this folder
./install.sh --uninstall   # remove CLI symlink and app files; keep cache
```

> [!NOTE]
> Add `~/.local/bin` to `PATH` if your shell does not find `chatlog` after installation.

## Search and read sessions

Metadata queries skip transcript parsing, while `grep` and `search` lazily tail prose turns into SQLite FTS5.

```bash
chatlog stats --since 14d                              # preview session counts, size, and embedding status
chatlog find "auth" --source codex --limit 15          # search titles, summaries, and prompts without parsing
chatlog search "token rotation" --since 30d            # run hybrid vector and FTS5 search
chatlog grep "ORD-1042" --literal                      # match exact text across indexed prose turns
chatlog grep "tool_error" --include-tools --since 7d   # scan raw JSONL including tool blocks via rg
chatlog show 9c19aad1 --seq 14 --turns 8               # display clean conversation turns around turn #14
chatlog index --since 30d                              # pre-warm the local SQLite FTS5 and vector caches
```

> [!NOTE]
> Subagents, temp-directory bot runs, and configured lead titles are hidden unless you pass `--include-leads` or `--include-subagents`.

## Toggle optional local embeddings

When enabled, an auto-idle Unix-socket daemon embeds exchanges inside an isolated `uv` virtualenv using `BAAI/bge-small-en-v1.5`.

```bash
chatlog config                       # show config path, chunk count, and daemon state
chatlog config embeddings on         # enable hybrid vector search on demand
chatlog config embeddings off        # fall back to keyword FTS5 and stop daemon
chatlog config embeddings idle 600   # set daemon idle exit timeout in seconds
chatlog config embeddings stop       # stop the running embedding daemon now
```

Set `CHATLOG_EMBEDDINGS` to `0` or `1` to override embedding mode for one command. The daemon creates `~/.cache/chatlog/embed-venv` on first sync and exits after the idle window.

## Log sources and role rules

`chatlog` scans local Claude, Codex, and Antigravity stores without following symlinked project or worktree directories.

| Source | Discovered paths | Metadata read |
| --- | --- | --- |
| Claude Code | `~/.claude/projects/` and `history.jsonl` | Titles, `cwd`, and Desktop `postTurnSummary` |
| Codex | Newest `state_*.sqlite` under `~/.codex/` | Threads, rollout paths, previews, subagent roles |
| Antigravity | `~/.gemini/antigravity` and `antigravity-cli` | `conversation_summaries.db` and `transcript.jsonl` |

Optional role patterns in `~/.config/chatlog/config.json`

```json
{
  "bot_path_patterns": ["/tmp/", "/private/tmp/", "/var/folders/"],
  "lead_title_patterns": ["^lead:"]
}
```

## Files and tests

Standard library Python powers the CLI; the embedding daemon runs in its own `uv` venv with `fastembed` and `numpy`.

| File | Purpose |
| --- | --- |
| [chatlog](chatlog) | CLI, incremental transcript parsers, and FTS5 index |
| [embed_daemon.py](embed_daemon.py) | Vector store and auto-idle Unix-socket server |
| [install.sh](install.sh) | Installs app files and `~/.local/bin/chatlog` symlink |
| [test_chatlog.py](test_chatlog.py) | Unit tests for parsing, FTS5, roles, and embeddings |

```bash
python3 -m unittest discover -s . -p 'test_*.py' -v                     # run stdlib CLI and parser tests
~/.cache/chatlog/embed-venv/bin/python -m unittest -v test_chatlog.py   # also run numpy embedding engine tests
```

<!-- Built by noslop from README.noslop.json. Edit the plan, then run: readme build README.noslop.json -->
