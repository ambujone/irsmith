"""The exception tools raise for anticipated failures.

Kept apart from models.py so the oracle, which runs once per reducer test,
does not pay for importing the MCP server package.
"""

import json

from mcp.server.mcpserver.exceptions import ToolError

from .models import ErrorCode, ErrorInfo


class IrsmithError(ToolError):
    """Clients receive the JSON form of `info`."""

    def __init__(self, code: ErrorCode, message: str, hint: str | None = None):
        self.info = ErrorInfo(code=code, message=message, hint=hint)
        super().__init__(json.dumps(self.info.model_dump(exclude_none=True)))
