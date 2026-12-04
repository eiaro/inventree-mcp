"""InvenTree MCP: a Model Context Protocol server for InvenTree.

Serves inventory tools over stdio or authenticated Streamable HTTP; write tools are opt-in.
See ``README.md`` and ``docs/tools.md``.
"""

from importlib.metadata import version as _distribution_version

__all__ = ["__version__"]

__version__: str = _distribution_version("inventree-mcp")
