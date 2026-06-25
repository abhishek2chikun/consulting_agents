"""Integration tests for run lifecycle APIs (M5.5 + M6.11).

The worker now drives the full LangGraph pipeline (framing → stages →
synthesis → audit) instead of writing a hard-coded questionnaire, so we
override `get_run_model_factory_builder` with a `FakeChatModel`-backed factory
to keep the test self-contained (no API keys, no network).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import httpx
import pytest
from sqlalchemy import delete, select

from app.api.runs import get_run_model_factory_builder
from app.core.db import AsyncSessionLocal
from app.main import create_app
from app.models import (
    SINGLETON_USER_ID,
    Artifact,
    Event,
    Evidence,
    EvidenceKind,
    Gate,
    Message,
    MessageRole,
    Run,
    RunStatus,
)
from app.testing.fake_chat_model import FakeChatModel
from app.workers.run_worker import ModelFactory, _reconstruct_retry_state
from app.agents._engine.registry import get_profile
from tests.integration.v16_smoke_helpers import ScriptedResearchModel


def _stage_payload(agent_id: str, src_id: str) -> dict:
    _stage_slug, worker_slug = agent_id.split(".", 1)
    return {
        "artifacts": [
            {
                "path": "findings.md",
                "content": f"{agent_id} finding [^{src_id}].",
                "kind": "markdown",
            }
        ],
        "evidence": [
            {
                "src_id": src_id,
                "title": f"{worker_slug} source",
                "url": f"https://example.com/{src_id}",
                "snippet": "snippet",
                "kind": "web",
                "provider": "tavily",
            }
        ],
        "summary": f"{agent_id} summary",
    }


def _gate(stage: str, verdict: str) -> dict:
    return {
        "verdict": verdict,
        "stage": stage,
        "attempt": 1,
        "gaps": [],
        "target_agents": [],
        "rationale": "ok",
    }


def _fresh_factory() -> ModelFactory:
    """Return a fresh per-role factory; each call to the dep gives new queues.

    The lifecycle test creates two runs (one per test), and FastAPI
    resolves the dependency once per request — so we need a factory
    that hands out new `FakeChatModel`s populated with enough scripted
    responses for one full run.
    """

    framing_response = {
        "brief": {
            "objective": "Plan",
            "target_market": "EU",
            "constraints": [],
            "questionnaire_answers": {},
        },
        "questionnaire": {
            "items": [
                {
                    "id": "time_horizon",
                    "label": "Time horizon",
                    "type": "text",
                    "required": True,
                }
            ]
        },
    }

    framing_model = FakeChatModel(structured_responses=[framing_response])
    stage_workers = {
        "stage1_foundation": ("market_sizing", "customer", "regulatory"),
        "stage2_competitive": ("competitor", "channel", "pricing"),
        "stage3_risk": ("risk", "regulatory_risk", "operational_risk"),
        "stage4_demand": ("demand_drivers", "willingness_to_pay", "segment_priority"),
        "stage5_strategy": ("go_to_market", "partnerships", "milestones"),
    }
    structured_by_agent: dict[str, dict] = {}
    index = 1
    for stage_slug, worker_slugs in stage_workers.items():
        for worker_slug in worker_slugs:
            agent_id = f"{stage_slug}.{worker_slug}"
            structured_by_agent[agent_id] = _stage_payload(agent_id, f"s{index}")
            index += 1
    research_model = ScriptedResearchModel(
        tool_calls_by_agent={},
        structured_responses_by_agent=structured_by_agent,
    )
    reviewer_model = FakeChatModel(
        structured_responses=[
            _gate("stage1_foundation", "advance"),
            _gate("stage2_competitive", "advance"),
            _gate("stage3_risk", "advance"),
            _gate("stage4_demand", "advance"),
            _gate("stage5_strategy", "advance"),
        ]
    )
    synthesis_model = FakeChatModel(
        responses=[
            "# Final Report\n\n## Executive Summary\n"
            "- s1 [^s1] s2 [^s2] s3 [^s3] s4 [^s4] s5 [^s5].\n"
        ]
    )
    audit_model = FakeChatModel(
        responses=["## Weak Claims\n- none\n## Contradictions\n- none\n## Residual Gaps\n- none\n"]
    )

    cache: dict[str, FakeChatModel] = {
        "framing": framing_model,
        "research": research_model,
        "reviewer": reviewer_model,
        "synthesis": synthesis_model,
        "audit": audit_model,
    }

    def factory(role: str) -> object:
        return cache[role]

    return factory


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    app = create_app()

    async def _override() -> Callable[[uuid.UUID], Awaitable[ModelFactory]]:
        async def _build(_run_id: uuid.UUID) -> ModelFactory:
            return _fresh_factory()

        return _build

    app.dependency_overrides[get_run_model_factory_builder] = _override

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c

    app.dependency_overrides.clear()


async def _cleanup_run(run_id: uuid.UUID) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(delete(Run).where(Run.id == run_id))
        await session.commit()


async def _create_failed_run_ready_for_stage3_retry() -> uuid.UUID:
    async with AsyncSessionLocal() as session:
        run = Run(
            user_id=SINGLETON_USER_ID,
            task_id="market_entry",
            goal="Retry from stage three",
            status=RunStatus.failed,
            model_snapshot={"settings": {}, "document_ids": []},
        )
        session.add(run)
        await session.flush()
        session.add(
            Message(
                run_id=run.id,
                role=MessageRole.user,
                content=json.dumps({"target_market": "Germany", "budget": "medium"}),
            )
        )
        session.add_all(
            [
                Artifact(
                    run_id=run.id,
                    path="stage1_foundation/market_sizing/findings.md",
                    kind="markdown",
                    content="Stage 1 sizing [^s1].",
                ),
                Artifact(
                    run_id=run.id,
                    path="stage2_competitive/pricing/findings.md",
                    kind="markdown",
                    content="Stage 2 pricing [^s4].",
                ),
            ]
        )
        for index in range(1, 7):
            session.add(
                Evidence(
                    run_id=run.id,
                    src_id=f"s{index}",
                    title=f"Prior source {index}",
                    url=f"https://example.com/s{index}",
                    snippet="snippet",
                    kind=EvidenceKind.web,
                    provider="test",
                )
            )
        session.add_all(
            [
                Gate(
                    run_id=run.id,
                    stage="stage1_foundation",
                    attempt=2,
                    verdict="advance",
                    gaps=[],
                    target_agents=[],
                    rationale="ok",
                ),
                Gate(
                    run_id=run.id,
                    stage="stage2_competitive",
                    attempt=2,
                    verdict="advance",
                    gaps=[],
                    target_agents=[],
                    rationale="ok",
                ),
            ]
        )
        await session.commit()
        return run.id


async def _read_one_sse_event(response: httpx.Response, timeout: float = 5.0) -> dict[str, object]:
    event_id: int | None = None
    data: str | None = None
    line_iter = response.aiter_lines()
    deadline = asyncio.get_event_loop().time() + timeout

    while True:
        remaining = deadline - asyncio.get_event_loop().time()
        if remaining <= 0:
            break
        try:
            line = await asyncio.wait_for(anext(line_iter), timeout=remaining)
        except (StopAsyncIteration, TimeoutError):
            break

        if line.startswith("id: "):
            event_id = int(line.removeprefix("id: ").strip())
        elif line.startswith("data: "):
            data = line.removeprefix("data: ")
        elif line == "" and event_id is not None and data is not None:
            break

    assert event_id is not None
    assert data is not None
    payload = json.loads(data)
    assert isinstance(payload, dict)
    return payload


async def _wait_for_artifact_path(
    client: httpx.AsyncClient,
    run_id: uuid.UUID,
    path: str,
    timeout: float = 5.0,
) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        meta = await client.get(f"/runs/{run_id}")
        if meta.status_code == 200 and path in meta.json()["artifact_paths"]:
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"Artifact {path!r} not ready within {timeout}s")


async def _wait_for_run_status(
    run_id: uuid.UUID,
    expected: RunStatus,
    timeout: float = 10.0,
) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        async with AsyncSessionLocal() as session:
            run = await session.get(Run, run_id)
            if run is not None and run.status == expected:
                return
        await asyncio.sleep(0.1)
    raise AssertionError(f"Run {run_id} did not reach status {expected!r} within {timeout}s")


@pytest.mark.asyncio
async def test_post_runs_creates_questioning_run_and_emits_questionnaire_event(
    client: httpx.AsyncClient,
) -> None:
    resp = await client.post(
        "/runs",
        json={
            "task_type": "market_entry",
            "goal": "Evaluate expansion into a new region",
            "document_ids": [],
        },
    )
    assert resp.status_code == 201, resp.text
    run_id = uuid.UUID(resp.json()["run_id"])

    try:
        async with AsyncSessionLocal() as session:
            run = await session.get(Run, run_id)
            assert run is not None
            assert run.status == RunStatus.questioning

        async with client.stream("GET", f"/runs/{run_id}/stream?max_events=1") as stream_resp:
            assert stream_resp.status_code == 200
            event = await _read_one_sse_event(stream_resp)

        assert event["type"] == "artifact_update"
        event_payload = event["payload"]
        assert isinstance(event_payload, dict)
        assert event_payload["path"] == "framing/questionnaire.json"

        meta = await client.get(f"/runs/{run_id}")
        assert meta.status_code == 200
        assert "framing/questionnaire.json" in meta.json()["artifact_paths"]
    finally:
        await _cleanup_run(run_id)


@pytest.mark.asyncio
async def test_answers_drive_full_pipeline_and_persist_artifacts(
    client: httpx.AsyncClient,
) -> None:
    create = await client.post(
        "/runs",
        json={
            "task_type": "market_entry",
            "goal": "Plan market entry",
            "document_ids": [],
        },
    )
    assert create.status_code == 201, create.text
    run_id = uuid.UUID(create.json()["run_id"])

    try:
        await _wait_for_artifact_path(client, run_id, "framing/questionnaire.json")

        submit = await client.post(
            f"/runs/{run_id}/answers",
            json={"answers": {"time_horizon": "12 months", "budget": "medium"}},
        )
        assert submit.status_code == 204, submit.text

        async with AsyncSessionLocal() as session:
            run = await session.get(Run, run_id)
            assert run is not None
            assert run.status == RunStatus.running

        # Worker now drives the full pipeline; wait for completion.
        await _wait_for_run_status(run_id, RunStatus.completed)

        artifact = await client.get(f"/runs/{run_id}/artifacts/framing/questionnaire.json")
        assert artifact.status_code == 200
        parsed = artifact.json()
        assert isinstance(parsed, dict)
        assert parsed["path"] == "framing/questionnaire.json"
        assert parsed["kind"] == "json"
        content = json.loads(parsed["content"])
        assert "items" in content

        async with AsyncSessionLocal() as session:
            messages = (
                (await session.execute(select(Message).where(Message.run_id == run_id)))
                .scalars()
                .all()
            )
            assert len(messages) == 1

            artifact_paths = {
                a.path
                for a in (await session.execute(select(Artifact).where(Artifact.run_id == run_id)))
                .scalars()
                .all()
            }
        assert any(path.startswith("stage1_foundation/") for path in artifact_paths)
        assert any(path.startswith("stage2_competitive/") for path in artifact_paths)
        assert any(path.startswith("stage3_risk/") for path in artifact_paths)
        assert any(path.startswith("stage4_demand/") for path in artifact_paths)
        assert any(path.startswith("stage5_strategy/") for path in artifact_paths)
        assert "final_report.md" in artifact_paths
        assert "audit.md" in artifact_paths
    finally:
        await _cleanup_run(run_id)


@pytest.mark.asyncio
async def test_retry_failed_run_resumes_after_last_advanced_stage(
    client: httpx.AsyncClient,
) -> None:
    run_id = await _create_failed_run_ready_for_stage3_retry()
    try:
        async with AsyncSessionLocal() as session:
            stage1_count_before = len(
                (
                    await session.execute(
                        select(Artifact).where(
                            Artifact.run_id == run_id,
                            Artifact.path.like("stage1_foundation/%"),
                        )
                    )
                )
                .scalars()
                .all()
            )

        retry = await client.post(f"/runs/{run_id}/retry")
        assert retry.status_code == 204, retry.text

        await _wait_for_run_status(run_id, RunStatus.completed)

        async with AsyncSessionLocal() as session:
            run = await session.get(Run, run_id)
            assert run is not None
            assert run.completed_at is not None
            artifacts = list(
                (
                    await session.execute(
                        select(Artifact).where(Artifact.run_id == run_id).order_by(Artifact.path)
                    )
                )
                .scalars()
                .all()
            )
            retry_event = (
                await session.execute(
                    select(Event)
                    .where(Event.run_id == run_id, Event.type == "run_retry_started")
                    .order_by(Event.id.desc())
                    .limit(1)
                )
            ).scalar_one()

        paths = {artifact.path for artifact in artifacts}
        assert retry_event.payload == {"resume_from": "stage3_risk"}
        assert any(path.startswith("stage3_risk/") for path in paths)
        assert any(path.startswith("stage4_demand/") for path in paths)
        assert any(path.startswith("stage5_strategy/") for path in paths)
        assert "final_report.md" in paths
        assert "audit.md" in paths
        stage1_count_after = sum(1 for path in paths if path.startswith("stage1_foundation/"))
        assert stage1_count_after == stage1_count_before
    finally:
        await _cleanup_run(run_id)


@pytest.mark.asyncio
async def test_retry_cancelled_run_resumes_after_last_advanced_stage(
    client: httpx.AsyncClient,
) -> None:
    run_id = await _create_failed_run_ready_for_stage3_retry()
    try:
        async with AsyncSessionLocal() as session:
            run = await session.get(Run, run_id)
            assert run is not None
            run.status = RunStatus.cancelled
            session.add(
                Event(
                    run_id=run_id,
                    type="run_cancelled",
                    payload={"reason": "user_request"},
                    agent="system",
                )
            )
            await session.commit()

        retry = await client.post(f"/runs/{run_id}/retry")
        assert retry.status_code == 204, retry.text

        await _wait_for_run_status(run_id, RunStatus.completed)

        async with AsyncSessionLocal() as session:
            run = await session.get(Run, run_id)
            assert run is not None
            assert run.completed_at is not None
            retry_event = (
                await session.execute(
                    select(Event)
                    .where(Event.run_id == run_id, Event.type == "run_retry_started")
                    .order_by(Event.id.desc())
                    .limit(1)
                )
            ).scalar_one()
            paths = {
                artifact.path
                for artifact in (
                    await session.execute(select(Artifact).where(Artifact.run_id == run_id))
                )
                .scalars()
                .all()
            }

        assert retry_event.payload == {"resume_from": "stage3_risk"}
        assert any(path.startswith("stage3_risk/") for path in paths)
        assert any(path.startswith("stage4_demand/") for path in paths)
        assert any(path.startswith("stage5_strategy/") for path in paths)
        assert "final_report.md" in paths
        assert "audit.md" in paths
    finally:
        await _cleanup_run(run_id)


@pytest.mark.asyncio
async def test_cancel_without_active_worker_marks_run_cancelled(
    client: httpx.AsyncClient,
) -> None:
    async with AsyncSessionLocal() as session:
        run = Run(
            user_id=SINGLETON_USER_ID,
            task_id="market_entry",
            goal="Cancel orphaned run",
            status=RunStatus.running,
            model_snapshot={"settings": {}, "document_ids": []},
        )
        session.add(run)
        await session.commit()
        run_id = run.id

    try:
        cancel = await client.post(f"/runs/{run_id}/cancel")
        assert cancel.status_code == 204, cancel.text

        async with AsyncSessionLocal() as session:
            run = await session.get(Run, run_id)
            assert run is not None
            events = (
                (
                    await session.execute(
                        select(Event)
                        .where(
                            Event.run_id == run_id,
                            Event.type.in_(("cancel_ack", "run_cancelled")),
                        )
                        .order_by(Event.id)
                    )
                )
                .scalars()
                .all()
            )

        assert run.status == RunStatus.cancelled
        assert run.completed_at is not None
        assert [(event.type, event.payload) for event in events] == [
            ("cancel_ack", {"status": "cancelled", "reason": "no_active_task"}),
            ("run_cancelled", {"reason": "no_active_task"}),
        ]
    finally:
        await _cleanup_run(run_id)


@pytest.mark.asyncio
async def test_retry_rejects_non_terminal_resume_status(client: httpx.AsyncClient) -> None:
    create = await client.post(
        "/runs",
        json={
            "task_type": "market_entry",
            "goal": "Plan market entry",
            "document_ids": [],
        },
    )
    assert create.status_code == 201, create.text
    run_id = uuid.UUID(create.json()["run_id"])
    try:
        retry = await client.post(f"/runs/{run_id}/retry")
        assert retry.status_code == 409
        assert retry.json()["detail"] == "only failed or cancelled runs can be retried"
    finally:
        await _cleanup_run(run_id)


@pytest.mark.asyncio
async def test_retry_rejects_failed_run_without_saved_answers(
    client: httpx.AsyncClient,
) -> None:
    async with AsyncSessionLocal() as session:
        run = Run(
            user_id=SINGLETON_USER_ID,
            task_id="market_entry",
            goal="No answers",
            status=RunStatus.failed,
            model_snapshot={"settings": {}, "document_ids": []},
        )
        session.add(run)
        await session.commit()
        run_id = run.id

    try:
        retry = await client.post(f"/runs/{run_id}/retry")
        assert retry.status_code == 409
        assert retry.json()["detail"] == "run has no saved questionnaire answers"
    finally:
        await _cleanup_run(run_id)


async def _create_failed_run_mid_reiterate() -> uuid.UUID:
    async with AsyncSessionLocal() as session:
        run = Run(
            user_id=SINGLETON_USER_ID,
            task_id="market_entry",
            goal="Retry scoped reiterate",
            status=RunStatus.failed,
            model_snapshot={"settings": {}, "document_ids": []},
        )
        session.add(run)
        await session.flush()
        session.add(
            Message(
                run_id=run.id,
                role=MessageRole.user,
                content=json.dumps({"target_market": "Germany", "budget": "medium"}),
            )
        )
        session.add_all(
            [
                Artifact(
                    run_id=run.id,
                    path="stage1_foundation/market_sizing/findings.md",
                    kind="markdown",
                    content="Stage 1 sizing [^s1].",
                ),
                Artifact(
                    run_id=run.id,
                    path="stage2_competitive/competitor/findings.md",
                    kind="markdown",
                    content="Stage 2 competitor [^s2].",
                ),
            ]
        )
        session.add(
            Evidence(
                run_id=run.id,
                src_id="s1",
                title="Prior source",
                url="https://example.com/s1",
                snippet="snippet",
                kind=EvidenceKind.web,
                provider="test",
            )
        )
        session.add_all(
            [
                Gate(
                    run_id=run.id,
                    stage="stage1_foundation",
                    attempt=1,
                    verdict="advance",
                    gaps=[],
                    target_agents=[],
                    rationale="ok",
                ),
                Gate(
                    run_id=run.id,
                    stage="stage2_competitive",
                    attempt=1,
                    verdict="reiterate",
                    gaps=["pricing gap"],
                    target_agents=["pricing"],
                    rationale="fix pricing",
                ),
            ]
        )
        await session.commit()
        return run.id


@pytest.mark.asyncio
async def test_retry_concurrent_requests_only_one_starts(client: httpx.AsyncClient) -> None:
    run_id = await _create_failed_run_ready_for_stage3_retry()
    try:
        first, second = await asyncio.gather(
            client.post(f"/runs/{run_id}/retry"),
            client.post(f"/runs/{run_id}/retry"),
        )
        statuses = sorted([first.status_code, second.status_code])
        assert statuses == [204, 409]
        conflict = first if first.status_code == 409 else second
        assert conflict.json()["detail"] == "only failed or cancelled runs can be retried"
    finally:
        await _cleanup_run(run_id)


@pytest.mark.asyncio
async def test_reconstruct_retry_state_restores_reiterate_target_agents() -> None:
    run_id = await _create_failed_run_mid_reiterate()
    try:
        profile = get_profile("market_entry")
        retry_state = await _reconstruct_retry_state(run_id, profile=profile)
        assert retry_state.entry_node == "stage2_competitive"
        assert retry_state.initial["target_agents"] == ["pricing"]
    finally:
        await _cleanup_run(run_id)


@pytest.mark.asyncio
async def test_submit_answers_rejects_before_questionnaire_ready(
    client: httpx.AsyncClient,
) -> None:
    create = await client.post(
        "/runs",
        json={
            "task_type": "market_entry",
            "goal": "Plan market entry",
            "document_ids": [],
        },
    )
    assert create.status_code == 201, create.text
    run_id = uuid.UUID(create.json()["run_id"])
    try:
        submit = await client.post(
            f"/runs/{run_id}/answers",
            json={"answers": {"time_horizon": "12 months", "budget": "medium"}},
        )
        assert submit.status_code == 409
        assert submit.json()["detail"] == "questionnaire is not ready yet"
    finally:
        await _cleanup_run(run_id)


@pytest.mark.asyncio
async def test_submit_answers_concurrent_requests_only_one_starts(
    client: httpx.AsyncClient,
) -> None:
    create = await client.post(
        "/runs",
        json={
            "task_type": "market_entry",
            "goal": "Plan market entry",
            "document_ids": [],
        },
    )
    assert create.status_code == 201, create.text
    run_id = uuid.UUID(create.json()["run_id"])
    try:
        await _wait_for_artifact_path(client, run_id, "framing/questionnaire.json")

        first, second = await asyncio.gather(
            client.post(
                f"/runs/{run_id}/answers",
                json={"answers": {"time_horizon": "12 months", "budget": "medium"}},
            ),
            client.post(
                f"/runs/{run_id}/answers",
                json={"answers": {"time_horizon": "12 months", "budget": "medium"}},
            ),
        )
        statuses = sorted([first.status_code, second.status_code])
        assert statuses == [204, 409]
        conflict = first if first.status_code == 409 else second
        assert conflict.json()["detail"] == "run is not accepting questionnaire answers"

        await _wait_for_run_status(run_id, RunStatus.completed)

        async with AsyncSessionLocal() as session:
            run = await session.get(Run, run_id)
            assert run is not None
            assert run.status == RunStatus.completed
    finally:
        await _cleanup_run(run_id)
