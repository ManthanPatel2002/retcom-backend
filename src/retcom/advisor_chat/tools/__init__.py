"""Read-only financial tools for the advisor chat. Importing this package registers every tool."""

from retcom.advisor_chat.tools import analysis, calcs, knowledge, market, strategies, workflows
from retcom.advisor_chat.tools.base import REGISTRY, ToolContext, ToolResult, execute, specs

__all__ = [
    "REGISTRY",
    "ToolContext",
    "ToolResult",
    "analysis",
    "calcs",
    "execute",
    "knowledge",
    "market",
    "specs",
    "strategies",
    "workflows",
]
