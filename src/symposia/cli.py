"""Console entry point for the local stdio MCP server.

The process speaks MCP on stdin and stdout. Application code must not write
to stdout; the SDK owns that stream.
"""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else list(argv)
    if args and args[0] == "serve":
        from symposia.http import serve_main

        serve_main(args[1:])
        return
    from symposia.server import build_server

    build_server().run(transport="stdio")
