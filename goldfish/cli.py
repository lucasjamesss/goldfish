"""goldfish command line: run the MCP server, or use the memory tools from a shell."""

from __future__ import annotations

import argparse
import json
import sys


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="goldfish", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="run the goldfish MCP server (stdio)")
    serve_p.add_argument("--socket", metavar="PATH",
                         help="serve every client of this user from one process, over a Unix socket (see connect.sh)")
    sub.add_parser("status", help="print health across all memory tiers")

    from memory_notes.store import MEMORY_TYPES

    remember_p = sub.add_parser("remember", help="write a curated memory note")
    remember_p.add_argument("name")
    remember_p.add_argument("description")
    remember_p.add_argument("--type", choices=MEMORY_TYPES, required=True)
    remember_p.add_argument("--content", required=True, help="note body (markdown)")

    recall_p = sub.add_parser("recall", help="read or search curated memory notes")
    recall_p.add_argument("name", nargs="?")
    recall_p.add_argument("--query")
    recall_p.add_argument("--type", choices=MEMORY_TYPES)

    reflect_p = sub.add_parser("reflect", help="gather raw cited evidence of recurring language (no synthesis)")
    reflect_p.add_argument("--focus", help="one specific angle; omit for the default battery")
    reflect_p.add_argument("--limit-per-query", type=int, default=5)

    sub.add_parser("persona", help="print the cumulative persona file (all insight notes, aggregated)")

    wiki_p = sub.add_parser("wiki", help="the compiled wiki: index, read, write, lint, log, brief")
    wiki_sub = wiki_p.add_subparsers(dest="wiki_command", required=True)
    wiki_sub.add_parser("index", help="print index.md")
    wr = wiki_sub.add_parser("read", help="print one page")
    wr.add_argument("page")
    ws = wiki_sub.add_parser("search", help="find pages")
    ws.add_argument("query")
    ww = wiki_sub.add_parser("write", help="create or replace a page (body from --file, or stdin with --file -)")
    ww.add_argument("page")
    ww.add_argument("--title", required=True)
    ww.add_argument("--category", required=True)
    ww.add_argument("--summary", required=True)
    ww.add_argument("--file", required=True, help="markdown body without the H1; '-' reads stdin")
    ww.add_argument("--source", action="append", default=[], help="repeatable: note:<name>, session:<id>, url:, file:")
    ww.add_argument("--op", default="ingest")
    wl = wiki_sub.add_parser("lint", help="health check and ingest queue (JSON)")
    wl.add_argument("--stale-days", type=int, default=30)
    wg = wiki_sub.add_parser("log", help="print the last log entries")
    wg.add_argument("-n", type=int, default=15)
    wb = wiki_sub.add_parser("brief", help="short session-start brief for a working directory")
    wb.add_argument("--cwd", default=".")
    wiki_sub.add_parser("path", help="print the wiki folder")

    args = parser.parse_args(argv)

    if args.command == "serve":
        from .server import main as serve_main
        serve_main(args.socket)
        return

    if args.command == "status":
        from .server import goldfish_status
        print(json.dumps(goldfish_status(), indent=2, default=str))
        return

    if args.command == "remember":
        from .server import goldfish_remember
        print(json.dumps(goldfish_remember(args.name, args.description, args.type, args.content), indent=2))
        return

    if args.command == "recall":
        from .server import goldfish_recall
        print(json.dumps(goldfish_recall(name=args.name, query=args.query, type=args.type), indent=2))
        return

    if args.command == "reflect":
        from .server import goldfish_reflect
        print(json.dumps(goldfish_reflect(focus=args.focus, limit_per_query=args.limit_per_query), indent=2))
        return

    if args.command == "persona":
        from .server import goldfish_persona
        result = goldfish_persona()
        print(result["content"] if result.get("available") else result.get("reason", "unavailable"))
        return

    if args.command == "wiki":
        _wiki_command(args)
        return

    parser.print_help()
    sys.exit(1)


def _wiki_command(args: argparse.Namespace) -> None:
    from pathlib import Path

    from . import config
    from .wiki import WikiStore

    cmd = args.wiki_command
    if cmd == "brief":
        # Runs in a session-start hook: no server import, no transcript DB, nothing but the pages.
        text = WikiStore(config.wiki_home()).brief(args.cwd)
        if text:
            print(text)
        return
    if cmd == "path":
        print(config.wiki_home())
        return
    from . import server

    if cmd == "index":
        out = server.goldfish_wiki()
        print(out.get("index") or out.get("empty"))
    elif cmd == "read":
        out = server.goldfish_wiki(page=args.page)
        if "error" in out:
            sys.exit(out["error"])
        print(out.get("schema") or Path(server._wiki.root / f"{out['page']}.md").read_text())
    elif cmd == "search":
        print(json.dumps(server.goldfish_wiki(query=args.query), indent=2))
    elif cmd == "write":
        body = sys.stdin.read() if args.file == "-" else Path(args.file).read_text()
        try:
            print(json.dumps(server.goldfish_wiki_write(args.page, args.title, args.category, args.summary, body,
                                                        sources=args.source, op=args.op), indent=2))
        except ValueError as e:
            sys.exit(f"error: {e}")
    elif cmd == "lint":
        print(json.dumps(server.goldfish_wiki_lint(stale_days=args.stale_days), indent=2, default=str))
    elif cmd == "log":
        print("\n".join(server._wiki.log_tail(args.n)))


if __name__ == "__main__":
    main()
