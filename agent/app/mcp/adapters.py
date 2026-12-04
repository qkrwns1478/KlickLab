"""기존 Tool Loop handler 를 MCP tool 에서 쓰는 얇은 어댑터.

handler 는 RunState(sdk_key, 예산)를 요구한다. MCP 는 호출마다 독립이므로 새 상태를 만들어 넘기고,
실패(ToolOutcome.error)는 ToolError 로 바꿔 isError 결과가 되게 한다.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from app.agent.budget import Budget
from app.agent.tools import RunState, ToolOutcome

Handler = Callable[[RunState, dict[str, Any], int], Awaitable[ToolOutcome]]


async def call_handler(handler: Handler, args: dict[str, Any], sdk_key: str) -> ToolOutcome:
    # 호출마다 새 상태라 예산이 누적되지 않는다. 호출 수 제한은 이후 단계에서 따로 둔다
    state = RunState(sdk_key=sdk_key, budget=Budget("diagnose"))
    outcome = await handler(state, args, 1)
    if outcome.error:
        raise ToolError(outcome.error)
    return outcome
