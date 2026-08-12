"""chatbridge CLI entry point."""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

from chatbridge import __version__
from chatbridge.adapters import (
    ADAPTERS_BY_NAME,
    ADAPTERS_BY_PREFIX,
    ALL_ADAPTERS,
    Adapter,
)
from chatbridge.formatter import (
    chats_to_json,
    format_chat_list,
    format_recent_bundle,
    format_transcript,
    transcript_to_json,
)
from chatbridge.models import Chat, Transcript
from chatbridge.project import Project, detect_project
from chatbridge.utils import parse_since


_DESCRIPTION = """\
Read-only chat history across Cursor, opencode, T3 Code, Codex (CLI +
VS Code), and Claude Code. chatbridge scopes every query to the current
project (git root of cwd) and opens every backing SQLite database in
mode=ro — no writes, ever.

It's designed to be called by the AI agent running inside any of those tools
so the agent can pick up context from conversations that happened in the
other tools. Example: you start a task in Cursor, then switch to opencode;
the agent in opencode runs `chatbridge recent` and gets a token-budgeted
bundle of what you already discussed in Cursor (and everywhere else).
"""

_EPILOG = """\
Typical agent workflow:
  chatbridge recent --max-tokens 4000          # bundle recent chats across all tools
  chatbridge search "jwt validation"           # find where a topic was discussed
  chatbridge list --since 24h                  # see what's new
  chatbridge show <id>                         # full transcript for one chat
                                               #   <id> is like cur:<uuid>, oc:ses_...,
                                               #   t3:<uuid>, cx:<uuid>, or cc:<uuid>

Supported tools (--tool):
  opencode     ~/.local/share/opencode/opencode.db
  t3           ~/.t3/userdata/state.sqlite              (T3 Code Alpha)
  cursor       ~/Library/Application Support/Cursor/...
  codex        ~/.codex/state_5.sqlite                  (CLI + VS Code extension)
  claude-code  ~/.claude/projects/<encoded-cwd>/*.jsonl

Run `chatbridge doctor` to verify which tools are installed and readable
on this machine. Run `chatbridge <subcommand> --help` for subcommand-specific
options.
"""


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="chatbridge",
        description=_DESCRIPTION,
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--version", action="version", version=f"chatbridge {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    tool_choices_all = ["all", *ADAPTERS_BY_NAME.keys()]
    tool_choices_one = list(ADAPTERS_BY_NAME.keys())
    tool_help_all = (
        "Which tool(s) to query. 'all' (default) queries every adapter that's "
        "available on this machine."
    )
    tool_help_one = "Disambiguate a bare chat id when it has no '<prefix>:' marker."

    # list
    pl = sub.add_parser(
        "list",
        help="List chats for a project as a table or JSON.",
        description=(
            "List chats for the current project across one or all tools, "
            "newest first. Use this to discover chat IDs to pass to `show` "
            "or `export`."
        ),
    )
    _add_project_args(pl)
    pl.add_argument("--tool", choices=tool_choices_all, default="all", help=tool_help_all)
    pl.add_argument(
        "--since",
        help="Only include chats updated within this window. Format: <N><unit>, "
        "e.g. 30m, 24h, 7d, 2w.",
    )
    pl.add_argument("--limit", type=int, default=None, help="Max chats per tool.")
    pl.add_argument(
        "--format",
        choices=["table", "json"],
        default="table",
        help="'table' is a human-readable summary; 'json' is machine-readable.",
    )

    # show
    ps = sub.add_parser(
        "show",
        help="Print one chat transcript to stdout.",
        description=(
            "Print the full transcript of a single chat. The chat id should "
            "usually carry a prefix ('cur:', 'oc:', 't3:', 'cx:') obtained "
            "from `chatbridge list`; otherwise pass --tool to disambiguate."
        ),
    )
    ps.add_argument(
        "chat_id",
        help="Chat id; '<prefix>:<id>' form preferred, or a bare id with --tool.",
    )
    ps.add_argument("--tool", choices=tool_choices_one, default=None, help=tool_help_one)
    ps.add_argument(
        "--format",
        choices=["md", "json"],
        default="md",
        help="'md' is a human-readable transcript with role headers; "
        "'json' is structured Chat + Message[] data for programmatic use.",
    )

    # export
    pe = sub.add_parser(
        "export",
        help="Write one chat transcript to a file.",
        description="Same as `show` but writes to a file on disk.",
    )
    pe.add_argument("chat_id", help="Chat id, ideally '<prefix>:<id>'.")
    pe.add_argument("--tool", choices=tool_choices_one, default=None, help=tool_help_one)
    pe.add_argument(
        "--format",
        choices=["md", "json"],
        default="md",
        help="Output format: markdown transcript (default) or structured JSON.",
    )
    pe.add_argument("--out", type=Path, required=True, help="Destination file path.")

    # recent — the core agent-bridge command
    pr = sub.add_parser(
        "recent",
        help="Bundle the latest chats across every tool, token-budgeted. "
        "Run this at the start of an agent session.",
        description=(
            "Gather the most recent chats for the current project across every "
            "available tool, sort them newest-first, and emit a single markdown "
            "(or JSON) bundle under a token budget. This is the main entry "
            "point for an AI agent picking up context from other tools."
        ),
    )
    _add_project_args(pr)
    pr.add_argument(
        "--tool",
        choices=tool_choices_all,
        default="all",
        help=tool_help_all + " Default 'all' is almost always what you want.",
    )
    pr.add_argument(
        "--since",
        default=None,
        help="Only include chats updated within this window. Format: <N><unit>, "
        "e.g. 24h, 7d.",
    )
    pr.add_argument(
        "--limit",
        type=int,
        default=5,
        help="Max chats to include in the bundle (across all tools combined).",
    )
    pr.add_argument(
        "--max-tokens",
        type=int,
        default=8000,
        help="Approximate token budget for the whole bundle (~4 chars per token). "
        "Once exceeded, older chats are dropped from the output. Typical values: "
        "4000 for a quick peek, 8000 for full context, 16000 for deep history.",
    )
    pr.add_argument(
        "--format",
        choices=["full", "brief", "json"],
        default="full",
        help="'full' = complete transcripts in markdown; 'brief' = one-paragraph "
        "summary per chat (first user prompt + last assistant reply); 'json' = "
        "structured array for programmatic consumption.",
    )

    # tail
    pt = sub.add_parser(
        "tail",
        help="Show the last N chats in full.",
        description=(
            "Print the most recent N chats as full transcripts, separated by "
            "`---`. Unlike `recent` this does not apply a token budget."
        ),
    )
    _add_project_args(pt)
    pt.add_argument("--tool", choices=tool_choices_all, default="all", help=tool_help_all)
    pt.add_argument(
        "-n",
        "--limit",
        type=int,
        default=1,
        help="How many chats to tail (newest first). Default 1.",
    )
    pt.add_argument(
        "--format",
        choices=["md", "json"],
        default="md",
        help="Output format per transcript: markdown (default) or JSON.",
    )

    # search
    psr = sub.add_parser(
        "search",
        help="Grep across chat message bodies for the current project.",
        description=(
            "Substring (or regex) search across every message in every chat for "
            "the current project, across all tools. One hit per chat, ranked "
            "newest-first, with a ±80-char snippet. Use this to answer "
            "questions like 'where did we talk about X?' without loading the "
            "full recent bundle."
        ),
    )
    _add_project_args(psr)
    psr.add_argument("query", help="Text to search for. Case-insensitive by default.")
    psr.add_argument("--tool", choices=tool_choices_all, default="all", help=tool_help_all)
    psr.add_argument(
        "--since",
        help="Only search chats updated within this window, e.g. 24h, 7d.",
    )
    psr.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Max matching chats to return (default 20).",
    )
    psr.add_argument(
        "--regex",
        action="store_true",
        help="Treat QUERY as a Python regular expression instead of a literal.",
    )
    psr.add_argument(
        "--case-sensitive",
        action="store_true",
        help="Match case exactly. Default is case-insensitive.",
    )
    psr.add_argument(
        "--format",
        choices=["table", "json"],
        default="table",
        help="'table' is a human-readable hit list; 'json' is machine-readable.",
    )

    # doctor
    sub.add_parser(
        "doctor",
        help="Probe every adapter and report backing-store paths and counts.",
        description=(
            "Runs a health check on each adapter: verifies the backing store "
            "exists, opens it, and prints counts (sessions / messages / "
            "workspaces etc). Use this to diagnose why a tool isn't showing up."
        ),
    )

    return p


def _add_project_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--project", help="Project path (defaults to cwd's git root).")


# ---------------------------------------------------------------------------
# Adapter selection helpers
# ---------------------------------------------------------------------------


def _active_adapters(tool_arg: str) -> list[Adapter]:
    if tool_arg == "all":
        return [cls() for cls in ALL_ADAPTERS if cls().available()]
    cls = ADAPTERS_BY_NAME[tool_arg]
    instance = cls()
    if not instance.available():
        print(
            f"warning: adapter '{tool_arg}' is not available on this machine",
            file=sys.stderr,
        )
        return []
    return [instance]


def _resolve_chat(chat_id: str, tool_hint: Optional[str]) -> tuple[Adapter, str]:
    """Return (adapter, unprefixed_id) for a user-supplied chat id."""
    if ":" in chat_id:
        prefix, _, rest = chat_id.partition(":")
        if prefix in ADAPTERS_BY_PREFIX:
            return ADAPTERS_BY_PREFIX[prefix](), rest
    if tool_hint:
        return ADAPTERS_BY_NAME[tool_hint](), chat_id
    raise SystemExit(
        f"error: chat id '{chat_id}' has no prefix; pass --tool to disambiguate "
        f"(one of: {', '.join(ADAPTERS_BY_NAME)})"
    )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _cmd_list(args: argparse.Namespace) -> int:
    project = detect_project(args.project)
    since = parse_since(args.since)
    adapters = _active_adapters(args.tool)
    all_chats: list[Chat] = []
    for ad in adapters:
        try:
            all_chats.extend(ad.list_chats(project, since=since, limit=args.limit))
        except Exception as exc:  # noqa: BLE001
            print(f"warning: {ad.name} list failed: {exc}", file=sys.stderr)
    all_chats.sort(
        key=lambda c: c.updated_at or datetime.min.replace(tzinfo=_UTC),
        reverse=True,
    )
    if args.format == "json":
        print(chats_to_json(all_chats))
    else:
        print(f"project: {project.path}")
        aliases = [k for k in project.path_keys() if k != str(project.path)]
        if aliases:
            print(f"aliases: {', '.join(aliases)}")
        if project.git_remote:
            print(f"git:     {project.git_remote}")
        print()
        print(format_chat_list(all_chats))
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    adapter, bare_id = _resolve_chat(args.chat_id, args.tool)
    transcript = adapter.get_transcript(bare_id)
    if args.format == "json":
        print(transcript_to_json(transcript))
    else:
        print(format_transcript(transcript))
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    adapter, bare_id = _resolve_chat(args.chat_id, args.tool)
    transcript = adapter.get_transcript(bare_id)
    content = (
        transcript_to_json(transcript) if args.format == "json" else format_transcript(transcript)
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(content)
    print(f"wrote {args.out} ({len(content)} chars)")
    return 0


def _cmd_recent(args: argparse.Namespace) -> int:
    project = detect_project(args.project)
    since = parse_since(args.since)
    adapters = _active_adapters(args.tool)

    # Gather chats, sort globally newest-first, then materialize transcripts.
    chats: list[Chat] = []
    by_id: dict[str, Adapter] = {}
    for ad in adapters:
        try:
            cs = ad.list_chats(project, since=since, limit=args.limit)
        except Exception as exc:  # noqa: BLE001
            print(f"warning: {ad.name} list failed: {exc}", file=sys.stderr)
            continue
        for c in cs:
            chats.append(c)
            by_id[c.id] = ad
    chats.sort(
        key=lambda c: c.updated_at or datetime.min.replace(tzinfo=_UTC),
        reverse=True,
    )
    chats = chats[: args.limit]

    transcripts: list[Transcript] = []
    for c in chats:
        ad = by_id[c.id]
        try:
            bare = c.id.split(":", 1)[1]
            transcripts.append(ad.get_transcript(bare))
        except Exception as exc:  # noqa: BLE001
            print(
                f"warning: failed to load transcript {c.id}: {exc}",
                file=sys.stderr,
            )

    if args.format == "json":
        import json as _json

        payload = [
            {
                "chat": {
                    "id": t.chat.id,
                    "tool": t.chat.tool,
                    "title": t.chat.title,
                    "updated_at": t.chat.updated_at.isoformat() if t.chat.updated_at else None,
                    "model": t.chat.model,
                    "message_count": t.chat.message_count,
                },
                "messages": [
                    {
                        "role": m.role,
                        "text": m.text,
                        "tool": m.tool_name,
                        "created_at": m.created_at.isoformat() if m.created_at else None,
                    }
                    for m in t.messages
                ],
            }
            for t in transcripts
        ]
        print(_json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        mode = "brief" if args.format == "brief" else "full"
        print(format_recent_bundle(transcripts, max_tokens=args.max_tokens, mode=mode))
    return 0


def _cmd_tail(args: argparse.Namespace) -> int:
    project = detect_project(args.project)
    adapters = _active_adapters(args.tool)
    chats: list[Chat] = []
    by_id: dict[str, Adapter] = {}
    for ad in adapters:
        try:
            cs = ad.list_chats(project, limit=args.limit)
        except Exception as exc:  # noqa: BLE001
            print(f"warning: {ad.name} list failed: {exc}", file=sys.stderr)
            continue
        for c in cs:
            chats.append(c)
            by_id[c.id] = ad
    chats.sort(
        key=lambda c: c.updated_at or datetime.min.replace(tzinfo=_UTC),
        reverse=True,
    )
    chats = chats[: args.limit]
    for c in chats:
        ad = by_id[c.id]
        bare = c.id.split(":", 1)[1]
        transcript = ad.get_transcript(bare)
        if args.format == "json":
            print(transcript_to_json(transcript))
        else:
            print(format_transcript(transcript))
            print("\n---\n")
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    import re as _re

    project = detect_project(args.project)
    since = parse_since(args.since)
    adapters = _active_adapters(args.tool)

    flags = 0 if args.case_sensitive else _re.IGNORECASE
    if args.regex:
        try:
            pattern = _re.compile(args.query, flags)
        except _re.error as exc:
            print(f"error: invalid regex: {exc}", file=sys.stderr)
            return 2
    else:
        pattern = _re.compile(_re.escape(args.query), flags)

    # Gather chat candidates from each adapter, newest-first.
    chats: list[Chat] = []
    by_id: dict[str, Adapter] = {}
    for ad in adapters:
        try:
            cs = ad.list_chats(project, since=since, limit=None)
        except Exception as exc:  # noqa: BLE001
            print(f"warning: {ad.name} list failed: {exc}", file=sys.stderr)
            continue
        for c in cs:
            chats.append(c)
            by_id[c.id] = ad
    chats.sort(
        key=lambda c: c.updated_at or datetime.min.replace(tzinfo=_UTC),
        reverse=True,
    )

    # For each chat, load transcript and scan messages. First hit wins.
    hits: list[dict] = []
    for c in chats:
        if len(hits) >= args.limit:
            break
        ad = by_id[c.id]
        try:
            bare = c.id.split(":", 1)[1]
            transcript = ad.get_transcript(bare)
        except Exception as exc:  # noqa: BLE001
            print(
                f"warning: failed to load transcript {c.id}: {exc}",
                file=sys.stderr,
            )
            continue
        for idx, msg in enumerate(transcript.messages):
            if not msg.text:
                continue
            m = pattern.search(msg.text)
            if m is None:
                continue
            start = max(0, m.start() - 80)
            end = min(len(msg.text), m.end() + 80)
            snippet = msg.text[start:end].replace("\n", " ").strip()
            if start > 0:
                snippet = "…" + snippet
            if end < len(msg.text):
                snippet = snippet + "…"
            hits.append(
                {
                    "chat": c,
                    "message_index": idx,
                    "role": msg.role,
                    "tool_name": msg.tool_name,
                    "snippet": snippet,
                    "created_at": msg.created_at,
                }
            )
            break  # one hit per chat

    if args.format == "json":
        import json as _json

        payload = [
            {
                "chat": {
                    "id": h["chat"].id,
                    "tool": h["chat"].tool,
                    "title": h["chat"].title,
                    "updated_at": h["chat"].updated_at.isoformat()
                    if h["chat"].updated_at
                    else None,
                },
                "message_index": h["message_index"],
                "role": h["role"],
                "tool_name": h["tool_name"],
                "snippet": h["snippet"],
                "created_at": h["created_at"].isoformat() if h["created_at"] else None,
            }
            for h in hits
        ]
        print(_json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    if not hits:
        print(f"(no hits for {args.query!r} in {project.path})")
        return 0

    from chatbridge.utils import format_relative as _fmt_rel

    print(f"project: {project.path}")
    print(f"query:   {args.query!r}  ({len(hits)} hit(s))")
    print()
    for h in hits:
        c = h["chat"]
        when = _fmt_rel(c.updated_at)
        print(f"[{c.tool}] {c.title[:70]}")
        print(f"  {c.id} · {when} · msg#{h['message_index']} ({h['role']})")
        print(f"  {h['snippet']}")
        print()
    return 0


def _cmd_doctor(_: argparse.Namespace) -> int:
    _print_install_health()
    _print_project_health()
    for cls in ALL_ADAPTERS:
        ad = cls()
        h = ad.health()
        ok = h.pop("ok", False)
        mark = "OK  " if ok else "FAIL"
        print(f"[{mark}] {ad.display_name} ({ad.name})")
        for k, v in h.items():
            print(f"        {k}: {v}")
        print()
    return 0


def _print_install_health() -> None:
    import json as _json

    import chatbridge

    loc = Path(chatbridge.__file__).resolve()
    print("[OK  ] install")
    print(f"        version: {chatbridge.__version__}")
    print(f"        module: {loc}")
    meta_path = Path.home() / ".local/pipx/venvs/chatbridge/pipx_metadata.json"
    if not meta_path.exists():
        print()
        return
    try:
        meta = _json.loads(meta_path.read_text())
    except (OSError, ValueError):
        print()
        return
    pkg = meta.get("main_package") or {}
    src = pkg.get("package_or_url")
    pip_args = pkg.get("pip_args") or []
    if src:
        print(f"        pipx: {src}")
    if "--editable" in pip_args or "-e" in pip_args:
        print(
            "        warning: editable install — moving the source tree breaks the CLI"
        )
        if isinstance(src, str) and not Path(src).exists():
            print(f"        warning: source path missing: {src}")
    print()


def _print_project_health() -> None:
    project = detect_project()
    print("[OK  ] project")
    print(f"        path: {project.path}")
    for alias in project.path_keys():
        if alias != str(project.path):
            print(f"        alias: {alias}")
    if project.git_remote:
        print(f"        git: {project.git_remote}")
    print()


# ---------------------------------------------------------------------------


from datetime import timezone as _tz  # noqa: E402

_UTC = _tz.utc


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "list": _cmd_list,
        "show": _cmd_show,
        "export": _cmd_export,
        "recent": _cmd_recent,
        "tail": _cmd_tail,
        "search": _cmd_search,
        "doctor": _cmd_doctor,
    }
    handler = handlers[args.command]
    try:
        return handler(args)
    except KeyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
