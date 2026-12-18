"""Console entry point for the local stdio MCP server.

The process speaks MCP on stdin and stdout. Application code must not write
to stdout; the SDK owns that stream.
"""

from __future__ import annotations


def main() -> None:
    from symposium.server import build_server

    build_server().run(transport="stdio")
