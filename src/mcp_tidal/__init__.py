"""MCP server for TIDAL music streaming API."""

__version__ = "0.1.0"

from .server import serve  # noqa: E402

__all__ = ["serve"]
