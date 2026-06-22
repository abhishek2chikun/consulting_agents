"""Unit tests for duplicate /answers startup transition handling."""

from __future__ import annotations

import uuid

import pytest

from app.models import Run, RunStatus
from app.workers import run_worker


@pytest.mark.asyncio
async def test_lost_startup_transition_does_not_cancel_running_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cancelled: list[uuid.UUID] = []

    async def fake_mark_cancelled(run_id: uuid.UUID) -> None:
        cancelled.append(run_id)

    monkeypatch.setattr(run_worker, "_mark_cancelled", fake_mark_cancelled)

    run_id = uuid.uuid4()
    run = Run(
        id=run_id,
        user_id=uuid.uuid4(),
        task_id="market_entry",
        goal="Plan",
        status=RunStatus.running,
    )

    await run_worker._handle_lost_startup_transition(run_id, run)

    assert cancelled == []


@pytest.mark.asyncio
async def test_lost_startup_transition_finalizes_cooperative_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cancelled: list[uuid.UUID] = []

    async def fake_mark_cancelled(run_id: uuid.UUID) -> None:
        cancelled.append(run_id)

    monkeypatch.setattr(run_worker, "_mark_cancelled", fake_mark_cancelled)

    run_id = uuid.uuid4()
    run = Run(
        id=run_id,
        user_id=uuid.uuid4(),
        task_id="market_entry",
        goal="Plan",
        status=RunStatus.cancelling,
    )

    await run_worker._handle_lost_startup_transition(run_id, run)

    assert cancelled == [run_id]
