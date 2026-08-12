# chatbridge

**Stateless, project-scoped, token-budgeted chat context for AI coding agents.**

A tiny read-only CLI that pulls chat history from **Cursor**, **opencode**, **T3 Code (Alpha)**, **Codex** (CLI + VS Code extension), and **Claude Code**, always scoped to the current project. Designed to be called *by* the AI agent inside one of those tools — so the agent can pick up context from sessions that happened in the others.

```bash
# at the start of an agent session, inside any project:
chatbridge recent --max-tokens 4000
```

You get one markdown blob containing the most recent conversations across every tool, newest-first, under a token budget. That's the whole pitch.

---

## Why this exists

Every coding assistant stores its chat history differently — JSONL files, SQLite databases, proprietary blobs — and none of them talk to each other. If you start a task in Cursor, switch to opencode, and then open Claude Code, each new agent is starting from zero. The context you built up is locked inside whichever tool you last used.

chatbridge is a dumb pipe that flattens all of that into a single read-only view scoped to the current git project, so agents can bootstrap themselves with "what has already been said about this project."

## Is this different from [cass](https://github.com/Dicklesworthstone/coding_agent_session_search) / [CCHV](https://github.com/jhlee0409/claude-code-history-viewer)?

Yes — different niche, not "better."

| | chatbridge | cass | CCHV |
|---|---|---|---|
| Primary interface | stdout (piped into an agent) | TUI + CLI | desktop app |
| Setup | `pipx install` | `cass index --full` required | GUI install |
| State | **none**, opens source files read-only every call | normalized SQLite index + schema | local store |
| Default scope | **current git project** | global, filter optional | global |
| Search | substring / regex (grep) | BM25 + embeddings + reranking | full-text |
| Primary primitive | `recent --max-tokens N` bundle | `search` with ranked results | browse UI |
| LOC / deps | ~1200 Python, **stdlib only** | large Rust project | Electron-ish |

**Use chatbridge if** you want an agent running inside project X to instantly ingest "what the other agents said about project X" with zero setup and no index to keep fresh.

**Use cass if** you want a real search engine over months of chat history, with semantic ranking, a TUI, and cross-project analytics. It's more powerful; it's also more tool.

**Use CCHV if** you want to sit down and browse your history like a notebook.

They complement each other. chatbridge is deliberately the smallest possible thing that lets one agent read another agent's work.

## What chatbridge does *not* do

- No semantic search. `chatbridge search` is grep — substring or regex. If you want "find conversations about authentication" without having said the word "authentication," use cass.
- No cross-project timeline. Every command is scoped to the current project by design. If you want "everywhere I've discussed Kubernetes across 40 repos," use cass.
- No analytics, token usage graphs, or conversation metrics.
- No browsing UI. It prints to stdout. That's it.
- No writes, ever. Every backing store is opened `mode=ro`.

Owning that narrow scope is the point.

---

## Install

```bash
pipx install git+https://github.com/aheeb/chatbridge
```

or, from a clone (copies into the pipx venv — **do not** use `-e`):

```bash
pipx install /path/to/chatbridge
```

Editable installs die with `ModuleNotFoundError: No module named 'chatbridge'` the moment the clone moves (iCloud Desktop & Documents remapping is the usual case). Recover with `pipx uninstall chatbridge && pipx install git+https://github.com/aheeb/chatbridge`.

After install, `chatbridge` is on your PATH. Zero runtime dependencies (stdlib only), requires Python 3.10+.

> **Platform note:** adapter paths are currently hardcoded for macOS. Linux and Windows support is planned — contributions welcome. See [Platform support](#platform-support) below.

## Usage

```bash
# THE main command: token-budgeted bundle of recent chats for this project,
# across every installed tool. This is what you want an agent to call.
chatbridge recent --max-tokens 4000
chatbridge recent --format brief              # one-paragraph summary per chat
chatbridge recent --format json               # structured output

# list chats for the current project (cwd)
chatbridge list
chatbridge list --tool opencode --since 7d
chatbridge list --project /absolute/path --limit 20

# show a single transcript
chatbridge show <id>                          # oc:ses_…, cur:<uuid>, t3:<uuid>, cx:<uuid>, cc:<uuid>
chatbridge show <id> --format json

# export to a file
chatbridge export <id> --out chat.md

# grep across every message body for the current project
chatbridge search "jwt validation"
chatbridge search "TODO" --regex --case-sensitive --since 7d
chatbridge search "convex" --format json       # agent-friendly

# last N chats across tools, full transcripts, no budget
chatbridge tail -n 3
chatbridge tail --tool cursor -n 1

# probe all adapters, show what was found and any errors
chatbridge doctor
```

Run `chatbridge --help` or `chatbridge <command> --help` for every flag.

## Agent hint

Add this to your project's `CLAUDE.md` / `AGENTS.md` / `.cursor/rules` / `.opencode/instructions.md`:

> At the start of a session, run `chatbridge recent --max-tokens 4000` to load context from prior conversations across coding tools.

That's the whole integration. The agent does the rest.

## How it works

Every adapter implements the same four-method interface (`available`, `list_chats`, `get_transcript`, `health`). A top-level CLI iterates whichever adapters are installed on this machine and merges the output.

| Tool | Store | Project linkage |
|---|---|---|
| opencode | `~/.local/share/opencode/opencode.db` | `session.directory` column |
| T3 Code | `~/.t3/userdata/state.sqlite` | `projection_projects.workspace_root` → `projection_threads.project_id` |
| Cursor | `~/Library/Application Support/Cursor/User/globalStorage/state.vscdb` | substring scan of `cursorDiskKV` for `composerData:%` rows whose JSON value contains the project path |
| Codex (CLI + VS Code) | `~/.codex/state_5.sqlite` + rollout JSONL files in `~/.codex/sessions/YYYY/MM/DD/` (and `~/.codex/archived_sessions/`) | `threads.cwd` column; sub-agent threads (where `source` is a JSON object) are excluded by default |
| Claude Code | Per-session JSONL files at `~/.claude/projects/<encoded-cwd>/<session-uuid>.jsonl` (every non-alphanumeric character → `-`) | Directory name matches the encoded project path (and iCloud/symlink aliases of it); the `cwd` field inside each record is cross-checked to disambiguate lossy encodings. Task-tool sub-agent turns (`isSidechain: true`) are excluded |

All SQLite databases are opened **read-only** (`mode=ro`). JSONL files are opened read-only. chatbridge never writes to any tool's data directory — ever.

The project root is detected by walking up from `$PWD` to the nearest `.git` directory (or `--project` overrides it). Adapters also query iCloud/symlink aliases of that path so history recorded before a folder move still appears.

## Platform support

Currently macOS-only — the Cursor, opencode, T3 Code, Codex, and Claude Code paths are all `~/Library/...` or `~/.codex/` style. Porting to Linux (XDG paths) and Windows (`%APPDATA%`) is mostly a matter of updating the path constants at the top of each adapter. PRs very welcome.

## Contributing

The code is deliberately small and hackable (~1200 lines, stdlib only). A new adapter is one file under `src/chatbridge/adapters/` implementing the base `Adapter` ABC plus one line registering it in `adapters/__init__.py` — the `--tool` choice appears in argparse automatically.

Good first contributions:
- Windows / Linux path support for existing adapters
- A Cline / Continue / Aider adapter
- Tests (there are currently none — opportunity, not boast)

## License

MIT. See [LICENSE](LICENSE).
