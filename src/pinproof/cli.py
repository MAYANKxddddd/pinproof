"""Command line entry point."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from pinproof.errors import PinproofError
from pinproof.search import FastEmbedder, Searcher
from pinproof.service import Service


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pinproof", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("check", help="check files against pinned versions")
    check.add_argument("files", nargs="+", type=Path)
    check.add_argument("-r", "--requirements", type=Path, default=Path("requirements.txt"))
    check.add_argument("--json", action="store_true")

    search = commands.add_parser("search", help="search the docs of one version")
    search.add_argument("pin", help="for example pandas==2.2.3")
    search.add_argument("query")
    search.add_argument("--dense", action="store_true", help="also rank with embeddings")

    diff = commands.add_parser("diff", help="API changes between two versions")
    diff.add_argument("package")
    diff.add_argument("old")
    diff.add_argument("new")
    diff.add_argument("--prefix", default="")

    write = commands.add_parser("write", help="have a model write code for pinned versions")
    write.add_argument("task")
    write.add_argument("-r", "--requirements", type=Path, default=Path("requirements.txt"))

    commands.add_parser("mcp", help="run the MCP server over stdio")
    serve = commands.add_parser("serve", help="run the web page and HTTP API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    args = parser.parse_args(argv)
    try:
        return int(_run(args))
    except PinproofError as exc:
        print(f"pinproof: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"pinproof: {exc.strerror}: {exc.filename}", file=sys.stderr)
        return 2


def _run(args: argparse.Namespace) -> int:
    if args.command == "mcp":
        from pinproof.mcp_server import build_server

        build_server().run("stdio")
        return 0
    if args.command == "serve":
        import uvicorn

        from pinproof.api import create_app

        uvicorn.run(create_app(), host=args.host, port=args.port)
        return 0
    if args.command == "check":
        return _check(args)
    if args.command == "write":
        from pinproof.agent import Agent, OpenAICompatible

        result = Agent(OpenAICompatible(), Service()).run(args.task, args.requirements.read_text())
        print(result.code)
        return 0 if result.passed_check else 1
    service = Service(searcher=Searcher(FastEmbedder()) if getattr(args, "dense", False) else None)
    if args.command == "search":
        package, _, version = args.pin.partition("==")
        if not version:
            raise PinproofError("Give an exact version, for example pandas==2.2.3")
        _print(service.search(args.query, package, version))
    else:
        _print(service.compare(args.package, args.old, args.new, args.prefix))
    return 0


def _check(args: argparse.Namespace) -> int:
    service, requirements, failed = Service(), args.requirements.read_text(), False
    for path in args.files:
        report = service.check(path.read_text(), requirements)
        failed |= not report["ok"]
        if args.json:
            _print({"file": str(path), **report})
            continue
        for f in report["findings"]:
            hint = f" (did you mean {', '.join(f['suggestions'])}?)" if f["suggestions"] else ""
            print(f"{path}:{f['line']}:{f['column']}: {f['severity']}: {f['message']}{hint}")
    return 1 if failed else 0


def _print(data: dict[str, Any]) -> None:
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    sys.exit(main())
