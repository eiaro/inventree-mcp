"""Command-line entry point: ``python -m inventree_mcp`` or ``inventree-mcp``.

Runs the MCP server over stdio (default), or with ``--transport http`` (or
``INVENTREE_MCP_TRANSPORT=http``) as an authenticated Streamable HTTP service
(``inventree_mcp.remote``). With stdio, stdout carries only MCP protocol messages; every
diagnostic, including configuration errors, goes to stderr.

Configuration comes from the process environment. With ``--env-file PATH``, that dotenv file
is read as well; the environment takes precedence over it. No other file is searched for, in
the working directory or any parent.

Exit status:

* ``0``: the server stopped normally (stdin closed);
* ``2``: invalid command-line usage, or the ``--env-file`` path is not a readable file;
* ``3``: invalid configuration;
* ``130``: interrupted (Ctrl+C).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from inventree_mcp import __version__
from inventree_mcp.config import load_settings
from inventree_mcp.errors import ConfigurationError

EXIT_OK: Final = 0
EXIT_USAGE: Final = 2
EXIT_CONFIGURATION: Final = 3
EXIT_INTERRUPTED: Final = 130

logger = logging.getLogger("inventree_mcp")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="inventree-mcp",
        description="InvenTree MCP server (stdio transport).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        metavar="PATH",
        help="dotenv file with the INVENTREE_* settings (environment variables take precedence)",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default=None,
        help="stdio (default) or http (authenticated Streamable HTTP; see docs/remote-access.md)",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _fail(message: str, status: int) -> int:
    print(f"inventree-mcp: {message}", file=sys.stderr)
    return status


def run(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)  # exits with status 2 on usage errors (to stderr)
    env_file: Path | None = args.env_file
    if env_file is not None and not env_file.is_file():
        # pydantic-settings would silently ignore a missing file; refuse it explicitly.
        return _fail("--env-file does not point to a readable file", EXIT_USAGE)
    try:
        settings = load_settings(env_file=env_file)
    except ConfigurationError as exc:
        return _fail(f"{exc}", EXIT_CONFIGURATION)

    transport = args.transport or os.environ.get("INVENTREE_MCP_TRANSPORT", "stdio")
    if transport not in ("stdio", "http"):
        return _fail("INVENTREE_MCP_TRANSPORT must be stdio or http", EXIT_USAGE)

    from inventree_mcp.server import configure_logging, create_server

    if transport == "http":
        from inventree_mcp.remote.app import run_http
        from inventree_mcp.remote.settings import load_remote_settings

        try:
            remote = load_remote_settings(env_file=env_file)
        except ConfigurationError as exc:
            return _fail(f"{exc}", EXIT_CONFIGURATION)
        configure_logging(settings.log_level)
        logger.info("starting inventree-mcp %s (Streamable HTTP transport)", __version__)
        run_http(settings, remote)
        logger.info("stopped")
        return EXIT_OK

    configure_logging(settings.log_level)
    logger.info("starting inventree-mcp %s (stdio transport)", __version__)
    server = create_server(settings)
    try:
        server.run("stdio")
    except KeyboardInterrupt:
        logger.info("interrupted")
        return EXIT_INTERRUPTED
    logger.info("stopped")
    return EXIT_OK


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
