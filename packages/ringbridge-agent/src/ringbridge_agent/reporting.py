"""Call events from the worker to the control plane: in order, batched, retried, exactly once.

Events get their `seq` when they happen and an `event_id` that never changes, so a batch that
timed out can be sent again: the control plane skips ids it already stored (#13). Reporting
never blocks the conversation. A failure is retried in the background, and what still cannot
be sent when the call ends is logged, not raised.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from ringbridge_core.events import (
    CallEnded,
    CallStarted,
    EndStatus,
    Handoff,
    MessageTaken,
    Metric,
    Speaker,
    ToolCall,
    ToolResult,
    Transition,
    Turn,
)

log = logging.getLogger("ringbridge.agent.events")

Sender = Callable[[str, list[dict[str, Any]]], Awaitable[object]]


class EventReporter:
    def __init__(
        self,
        call_id: str,
        send: Sender,
        *,
        flush_interval_s: float = 0.5,
        max_batch: int = 50,
        max_attempts: int = 5,
    ) -> None:
        self.call_id = call_id
        self._send = send
        self._seq = itertools.count()
        self._pending: list[dict[str, Any]] = []
        self._flush_interval_s = flush_interval_s
        self._max_batch = max_batch
        self._max_attempts = max_attempts
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._ended = False

    # ---------------------------------------------------------------- events

    def _add(self, event: Any) -> None:
        self._pending.append(event.model_dump(mode="json"))
        if len(self._pending) >= self._max_batch:
            self._wake.set()

    def _common(self) -> dict[str, Any]:
        seq = next(self._seq)
        return {"event_id": f"w{seq}", "seq": seq, "occurred_at": datetime.now(UTC)}

    def call_started(
        self, from_number: str | None, to_number: str | None, *, trace_id: str | None = None
    ) -> None:
        self._add(
            CallStarted(
                **self._common(), from_number=from_number, to_number=to_number, trace_id=trace_id
            )
        )

    def turn(
        self, speaker: Speaker, text: str, *, interrupted: bool = False, node: str | None = None
    ) -> None:
        if text.strip():
            self._add(
                Turn(
                    **self._common(), speaker=speaker, text=text, interrupted=interrupted, node=node
                )
            )

    def transition(self, from_node: str | None, to_node: str, reason: str = "") -> None:
        self._add(
            Transition(**self._common(), from_node=from_node, to_node=to_node, reason=reason[:500])
        )

    def tool_call(self, name: str, arguments: dict[str, Any], node: str | None = None) -> str:
        """Record a tool call; returns the id its result refers to."""
        common = self._common()
        call_id = f"tc{common['seq']}"
        self._add(
            ToolCall(**common, tool_call_id=call_id, name=name, arguments=arguments, node=node)
        )
        return call_id

    def tool_result(
        self,
        call_id: str,
        name: str,
        ok: bool,
        result: str,
        duration_ms: float,
        data: dict[str, Any] | None = None,
    ) -> None:
        """`result` is what the LLM was told; `data`, when the tool has it, is the structured
        result (an appointment, a contact), sent as `{"text": result, **data}`."""
        payload: Any = result[:2000] if ok else None
        if data:
            payload = {"text": result[:2000], **data}
        self._add(
            ToolResult(
                **self._common(),
                tool_call_id=call_id,
                name=name,
                ok=ok,
                result=payload,
                error=None if ok else result[:2000],
                duration_ms=round(duration_ms, 1),
            )
        )

    def metric(self, name: str, value_ms: float) -> None:
        self._add(Metric(**self._common(), name=name, value=round(value_ms, 1), unit="ms"))

    def handoff(
        self, mode: Any, to: str, outcome: Any, detail: str | None, brief: str | None
    ) -> None:
        self._add(
            Handoff(
                **self._common(),
                mode=mode,
                to=to[:64],
                outcome=outcome,
                detail=detail[:500] if detail else None,
                brief=brief[:2000] if brief else None,
            )
        )

    def message_taken(self, name: str | None, callback_number: str | None, message: str) -> None:
        self._add(
            MessageTaken(
                **self._common(),
                name=name[:200] if name else None,
                callback_number=callback_number[:32] if callback_number else None,
                message=message[:2000],
            )
        )
        self._wake.set()  # a message must not wait for the batch

    def call_ended(self, reason: str, status: EndStatus = "completed") -> bool:
        """Record the end once; later calls are ignored. Returns whether this one counted."""
        if self._ended:
            return False
        self._ended = True
        self._add(CallEnded(**self._common(), status=status, reason=reason[:64]))
        self._wake.set()
        return True

    # ---------------------------------------------------------------- delivery

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"events-{self.call_id}")

    async def _run(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._flush_interval_s)
            self._wake.clear()
            await self.flush()

    async def flush(self) -> bool:
        """Send everything pending. Returns False if some events could not be sent."""
        while self._pending:
            batch = self._pending[: self._max_batch]
            for attempt in range(self._max_attempts):
                try:
                    await self._send(self.call_id, batch)
                    break
                except Exception as e:  # network, 5xx, anything: retry, then give up loudly
                    if attempt == self._max_attempts - 1:
                        log.error(
                            "call events not delivered",
                            extra={"call_id": self.call_id, "count": len(batch), "error": repr(e)},
                        )
                        return False
                    await asyncio.sleep(min(0.2 * 2**attempt, 2.0))
            del self._pending[: len(batch)]
        return True

    async def aclose(self) -> bool:
        """Stop the background loop and send what is left."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        return await self.flush()
