"""Kernel scheduler, memory allocator and tool-argument regressions.

Each test covers a bug that strict type-checking exposed:
- Scheduler.spawn raised AttributeError (TaskState is slotted).
- A timesliced task was re-queued forever and never ran again.
- cancel() never incremented tasks_cancelled.
- malloc over the hard cap raised TypeError instead of OOMInterrupt.
- _require built its error message from tuple.__name__ (AttributeError).
"""

from __future__ import annotations

import asyncio

import pytest

from noesis.kernel.allocators import MemoryAllocator, MemoryZone, OOMInterrupt, QuotaEnvelope
from noesis.kernel.scheduler import Scheduler, TaskHandle, TaskStatus
from noesis.tools import _require

TERMINAL = {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED}


async def _wait_terminal(sched: Scheduler, handle: TaskHandle, timeout_s: float = 5.0) -> TaskStatus:
    async def poll() -> TaskStatus:
        while True:
            state = sched.status_of(handle)
            assert state is not None
            if state.status in TERMINAL:
                return state.status
            await asyncio.sleep(0.01)

    return await asyncio.wait_for(poll(), timeout=timeout_s)


async def test_spawned_task_runs_to_completion() -> None:
    sched = Scheduler()
    await sched.start()
    try:

        async def add(a: int, b: int) -> int:
            return a + b

        handle = sched.spawn(add, owner_agent_id="agent-1", args=(2, 3))
        assert await _wait_terminal(sched, handle) == TaskStatus.DONE
        state = sched.status_of(handle)
        assert state is not None and state.result == 5 and state.finished_at is not None
        assert sched.stats().tasks_done == 1
    finally:
        await sched.stop()


async def test_timesliced_task_is_run_again() -> None:
    sched = Scheduler(default_timeslice_s=0.05)
    calls = 0

    async def slow_then_fast() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(1.0)  # exceeds the timeslice
        return "ok"

    await sched.start()
    try:
        handle = sched.spawn(slow_then_fast, owner_agent_id="agent-1")
        assert await _wait_terminal(sched, handle) == TaskStatus.DONE
        state = sched.status_of(handle)
        assert state is not None
        assert state.timeslice_count == 1 and state.result == "ok" and calls == 2
    finally:
        await sched.stop()


async def test_cancel_is_counted() -> None:
    sched = Scheduler()

    async def never_run() -> None:
        raise AssertionError("cancelled task must not run")

    handle = sched.spawn(never_run, owner_agent_id="agent-1")
    assert await sched.cancel(handle) is True
    assert await sched.cancel(handle) is False  # already cancelled
    assert sched.stats().tasks_cancelled == 1
    await sched.start()
    await asyncio.sleep(0.05)
    await sched.stop()
    state = sched.status_of(handle)
    assert state is not None and state.status == TaskStatus.CANCELLED


async def test_malloc_over_hard_cap_raises_oom_and_emits_irq() -> None:
    emitted = []

    async def emit(irq: object) -> None:
        emitted.append(irq)

    alloc = MemoryAllocator(emit_irq=emit)
    alloc.register_agent(QuotaEnvelope(agent_id="a", soft_tokens_by_zone={MemoryZone.WORKING: 50}, hard_tokens_by_zone={MemoryZone.WORKING: 100}))
    await alloc.malloc("a", MemoryZone.WORKING, 80)

    with pytest.raises(OOMInterrupt) as info:
        await alloc.malloc("a", MemoryZone.WORKING, 30)

    assert info.value.payload["shortfall_tokens"] == 10
    assert info.value.payload["hard_tokens"] == 100
    assert emitted == [info.value.interrupt]


def test_require_reports_tuple_types() -> None:
    assert _require({"lat": 1.5}, "lat", (int, float)) == 1.5
    with pytest.raises(ValueError, match="must be int or float, got str"):
        _require({"lat": "north"}, "lat", (int, float))
    with pytest.raises(ValueError, match="missing required arg 'lat'"):
        _require({}, "lat", float)
