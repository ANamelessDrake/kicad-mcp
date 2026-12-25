"""FastMCP server that runs tool functions in worker threads."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any

import anyio.to_thread
from mcp.server.fastmcp import FastMCP

from . import guard


def _with_warnings(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Call a tool and add any edit warnings to its result as "warning"."""
    with guard.collect_warnings() as warnings:
        result = fn(*args, **kwargs)
    if warnings and isinstance(result, dict):
        existing = [result["warning"]] if result.get("warning") else []
        result = {**result, "warning": " ".join(existing + warnings)}
    return result


class ThreadedFastMCP(FastMCP):
    """FastMCP whose plain (non-async) tools don't block the server.

    FastMCP calls them on its event loop, so one slow tool would stall every
    other request, pings included. Registering through add_tool, which
    @mcp.tool() uses, moves each one to a worker thread; the name, docstring
    and schemas stay those of the original function.
    """

    def add_tool(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        if not inspect.iscoroutinefunction(fn):
            fn = _in_worker_thread(fn)
        super().add_tool(fn, *args, **kwargs)


def _in_worker_thread(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    async def run(*args: Any, **kwargs: Any) -> Any:
        return await anyio.to_thread.run_sync(
            functools.partial(_with_warnings, fn, *args, **kwargs)
        )

    return run
