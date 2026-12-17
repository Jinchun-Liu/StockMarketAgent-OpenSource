"""Real PostgreSQL 16/pgvector and Valkey tests. Each test owns an isolated schema."""

from __future__ import annotations

import asyncio
import os
import runpy
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from redis import Redis
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_harness import run_research
from stock_assistant.platform.db.research_v3 import Lease, PostgresResearchV3, StaleLease
from stock_assistant.platform.db.v3_service import Workbench
from stock_assistant.platform.db.v3_transactions import one, write

pytestmark = pytest.mark.integration
CUTOFF = datetime(2026, 10, 29, 12, tzinfo=UTC)


@pytest.fixture
async def repo() -> AsyncIterator[PostgresResearchV3]:
    url = os.getenv("SMA_V3_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set SMA_V3_TEST_DATABASE_URL to a pgvector-enabled test database")
    schema = "n02_" + uuid4().hex
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema + ",public"}}
    )
    try:
        async with engine.begin() as db:
            await db.execute(CreateSchema(schema))
            for name in (
                "20261215_0022_v3_research_workbench",
                "20261216_0023_v3_access_keys_and_devices",
                "20261216_0024_v3_confirmed_usage",
                "20261217_0025_v3_finance_agent",
            ):
                migration = runpy.run_path(f"infra/migrations/versions/{name}.py")
                for ddl in migration["UPGRADE_STATEMENTS"]:
                    await db.exec_driver_sql(ddl)
        yield PostgresResearchV3(engine)
    finally:
        async with engine.begin() as db:
            await db.execute(DropSchema(schema, if_exists=True, cascade=True))
        await engine.dispose()


def call[T](payload: T, owner: str = "researcher") -> v.ResearchCallV3[T]:
    return v.ResearchCallV3(
        schema_version="3.0",
        request_id=uuid4(),
        correlation_id=uuid4(),
        principal=v.V3PersonaSummary(
            schema_version="3.0",
            actor_id=owner,
            display_name="test",
            permissions=v.V3PermissionSet(
                schema_version="3.0",
                allow_raw_disclosure_text=True,
                allow_external_model_export=False,
                allow_governed_web=False,
                enabled_plugin_ids=list(v.PLUGIN_IDS),
            ),
        ),
        payload=payload,
        idempotency_key=uuid4().hex,
    )


def question() -> v.ResearchRequestCreateV3:
    return v.ResearchRequestCreateV3(
        schema_version="3.0",
        as_of=CUTOFF,
        question="远川经营现金流是多少",
        subjects=[
            v.ResearchSubjectRefV3(
                schema_version="3.0", kind="instrument", ref="XSHE:000999", display_name="远川制造"
            )
        ],
    )


async def claim(repo: PostgresResearchV3) -> Lease:
    jobs: list[v.ResearchJobV3] = []
    assert await repo.relay(jobs.append) == 1
    lease = await repo.claim(jobs[0])
    assert lease
    return lease


def operation(
    sid: UUID, version: int, op: v.SessionOperationKindV3, message: str | None = None
) -> v.ResearchCallV3[v.ResourceChangeV3[v.SessionOperationRequestV3]]:
    body = v.SessionOperationRequestV3(
        schema_version="3.0",
        expected_directive_version=version,
        operation=op,
        instruction=message,
        as_of=datetime(2026, 11, 3, tzinfo=UTC) if op == "fork_scope" else None,
    )
    return call(
        v.ResourceChangeV3[v.SessionOperationRequestV3](
            schema_version="3.0", resource_id=sid, body=body
        )
    )


async def test_at08_replays_competing_workers_and_broker(repo: PostgresResearchV3) -> None:
    url = os.getenv("SMA_V3_TEST_VALKEY_URL")
    if not url:
        pytest.skip("set SMA_V3_TEST_VALKEY_URL for real broker test")
    request = call(question())
    sessions = await asyncio.gather(*(repo.enqueue(request) for _ in range(100)))
    assert len({s.session_id for s in sessions}) == 1
    request.payload.question = "changed"
    with pytest.raises(ApplicationError) as error:
        await repo.enqueue(request)
    assert error.value.code == ErrorCode.IDEMPOTENCY_MISMATCH
    sid = sessions[0].session_id
    with Redis.from_url(url) as broker:

        def send(job: v.ResearchJobV3) -> None:
            broker.set(str(sid), job.model_dump_json(), ex=30)

        assert await repo.relay(send) == 1
        assert await repo.relay(send) == 0
        job = v.ResearchJobV3.model_validate_json(broker.getdel(str(sid)))
    a, b = await asyncio.gather(repo.claim(job), repo.claim(job))
    assert (a is None) != (b is None)
    old = a or b
    assert old
    await repo.checkpoint(old, {"tool_results": {"lookup": 1}}, "tool_completed", "verified")
    async with repo.engine.begin() as db:
        await write(db, "UPDATE v3_run_records SET lease_expires_at=now()-interval '1 second'")
    new = await claim(repo)
    assert new.checkpoint["tool_results"] == {"lookup": 1}
    with pytest.raises(StaleLease):
        await repo.fail(old, "late")
    await repo.operate_session(operation(sid, 1, "cancel"))
    with pytest.raises(StaleLease):
        await repo.checkpoint(new, {}, "tool_completed", "late")
    events = await repo.read_events(
        call(v.SessionEventsQueryV3(schema_version="3.0", session_id=sid, after=1))
    )
    assert [e.seq for e in events.items] == list(range(2, events.last_seq + 1))
    assert events.items[-1].kind == "cancelled"


async def test_at19_parallel_reservation_and_ambiguous_reconciliation(
    repo: PostgresResearchV3,
) -> None:
    caps = v.BudgetTierCapsV3(
        schema_version="3.0",
        per_task_limit=Decimal(10),
        daily_limit=Decimal(12),
        monthly_limit=Decimal(15),
        tracking_limit=Decimal(14),
    )
    await repo.set_budget(call(caps))
    sid = (await repo.enqueue(call(question()))).session_id
    lease = await claim(repo)
    assert await repo.reserve_budget(lease, "paid", Decimal(6))
    await repo.settle_budget(lease, "paid", Decimal(6))
    assert await repo.reserve_budget(lease, "pending", Decimal(2))
    usage = await repo.budget("researcher", sid)
    assert usage.warning_80pct and usage.utilization_ratio == Decimal("0.8")
    wins = await asyncio.gather(
        *(repo.reserve_budget(lease, key, Decimal("1.5")) for key in ["a", "b"])
    )
    assert sum(wins) == 1
    await repo.hold_ambiguous_budget(lease, "pending")
    assert not await repo.reserve_budget(lease, "pending", Decimal("0.1"))
    assert (await repo.budget("researcher", sid)).ambiguous_hold_units == 2
    await repo.settle_budget(lease, "pending", Decimal(0))
    assert await repo.reserve_budget(lease, "ab"[wins.index(False)], Decimal("1.5"))
    await repo.operate_session(operation(sid, 1, "cancel"))
    await repo.settle_budget(lease, "a", Decimal(1))
    await repo.settle_budget(lease, "a", Decimal(1))
    usage = await repo.budget("researcher", sid)
    assert usage.settled_units == 7 and usage.reserved_units == Decimal("1.5")


@pytest.mark.parametrize("held", [False, True])
async def test_confirmed_overrun_blocks_new_reservations_without_raising_caps(
    repo: PostgresResearchV3, held: bool
) -> None:
    session_id = (await repo.enqueue(call(question()))).session_id
    lease = await claim(repo)
    original = await repo.budget("researcher", session_id)
    actual = original.caps.monthly_limit + Decimal("0.01")
    assert await repo.reserve_budget(lease, "overrun", Decimal("0.01"))
    if held:
        await repo.hold_ambiguous_budget(lease, "overrun")
    await repo.settle_budget(lease, "overrun", actual)
    await repo.settle_budget(lease, "overrun", actual)
    balance = await repo.budget("researcher", session_id)
    assert balance.limit_units == original.limit_units
    assert balance.settled_units == actual and balance.utilization_ratio > 1
    assert balance.reserved_units == balance.ambiguous_hold_units == 0
    assert (await repo.budget("researcher")).settled_units == actual
    assert not await repo.reserve_budget(lease, "next", Decimal("0.01"))
    async with repo.engine.connect() as db:
        entries = await one(
            db,
            """SELECT count(*) AS count, min(amount_units) AS charged
            FROM v3_budget_ledger_entries WHERE call_id='overrun' AND entry_kind='SETTLE'""",
        )
        assert entries["count"] == 3 and entries["charged"] == actual


async def test_at07_redirect_pause_retry_finish_and_fork(repo: PostgresResearchV3) -> None:
    sid = (await repo.enqueue(call(question()))).session_id
    lease = await claim(repo)
    await repo.checkpoint(lease, {"verified": ["item"]}, "finding_verified", "verified")
    change = operation(sid, 1, "supplement", "把票据和应收账款分开看")
    applied = await repo.operate_session(change)
    assert applied == await repo.operate_session(change)
    with pytest.raises(StaleLease):
        await repo.validate(lease)
    redirected = await claim(repo)
    assert "票据" in redirected.session.request.question
    await repo.operate_session(operation(sid, 2, "pause"))
    assert not await repo.relay(lambda _: pytest.fail("paused"))
    await repo.operate_session(operation(sid, 3, "resume"))
    resumed = await claim(repo)
    assert resumed.checkpoint["verified"] == ["item"]
    await repo.fail(resumed, "transient")
    await repo.operate_session(operation(sid, 4, "retry"))
    retry = await claim(repo)
    assert retry.checkpoint["verified"] == ["item"]
    await repo.operate_session(operation(sid, 5, "finish_with_current"))
    assert (await claim(repo)).finish
    fork = await repo.operate_session(operation(sid, 6, "fork_scope"))
    assert fork.fork
    linked = await claim(repo)
    assert linked.session.parent_session_id == sid and linked.session.as_of > CUTOFF


async def publish(repo: PostgresResearchV3) -> UUID:
    req = call(question())
    sid = (await repo.enqueue(req)).session_id
    lease = await claim(repo)
    result = await run_research(req.payload, req.principal.permissions, session_id=sid)
    assert result.evidence
    await repo.publish(lease, result.report, list(result.evidence.values()))
    with pytest.raises(StaleLease):
        await repo.publish(lease, result.report, list(result.evidence.values()))
    return sid


async def test_at22_repeat_research_dedup_and_isolation(repo: PostgresResearchV3) -> None:
    for _ in range(10):
        sid = await publish(repo)
    ledger = await repo.storage(call(v.V3Contract(schema_version="3.0")))
    assert ledger.canonical_vectors == ledger.canonical_disclosure_revisions == 1
    assert ledger.duplicate_canonical_copies == ledger.duplicate_same_encoder_vectors == 0
    assert ledger.active_session_bindings >= 10
    query = v.EvidenceQueryV3(schema_version="3.0", session_id=sid, evidence_id="yc26r1:cash")
    assert (await repo.read_evidence(call(query))).table_preview
    with pytest.raises(ApplicationError):
        await repo.read_evidence(call(query, "other"))
    async with repo.engine.begin() as db:
        counts = await one(
            db,
            """SELECT (SELECT count(*) FROM v3_canonical_disclosure_chunks) AS chunks,
                                (SELECT count(*) FROM v3_canonical_vectors) AS vectors""",
        )
        assert counts["chunks"] == counts["vectors"] == 1


@pytest.mark.parametrize("delete", [False, True])
async def test_at17_at21_purge_and_restore_replay(repo: PostgresResearchV3, delete: bool) -> None:
    sid = await publish(repo)
    hid = uuid4()
    query = call(v.SessionQueryV3(schema_version="3.0", session_id=sid))
    async with repo.engine.begin() as db:
        await write(
            db,
            """INSERT INTO v3_hypotheses(hypothesis_id,owner_actor_id,source_session_id,
            source_report_version,rule_version,proposition,metric_expression,comparison_operator,
            threshold_value,applicability_condition,trigger_kind,target_period,ruling_sources,
            evidence_ids,established_at) VALUES(:id,'researcher',:sid,1,1,
            'cash ratio','cash/profit',
            '>=',0.9,'profit>0','manual','FY2026',ARRAY['filings'],
            ARRAY['yc26r1:cash'],now())""",
            id=hid,
            sid=sid,
        )
        backup = await one(db, "SELECT row_to_json(s)::text AS data FROM v3_research_sessions s")
    assert (await repo.deletion_preview(query)).linked_hypotheses[0].hypothesis_id == hid
    remove = call(
        v.SessionDeleteQueryV3(schema_version="3.0", session_id=sid, delete_hypotheses=delete)
    )
    result = await repo.tombstone(remove)
    assert await repo.tombstone(remove) == result
    assert (result.deleted_hypothesis_ids if delete else result.retained_hypothesis_ids) == [hid]
    async with repo.engine.begin() as db:
        saved = await one(
            db, "SELECT count(*) AS n FROM v3_hypotheses WHERE linked_session_id IS NULL"
        )
        assert saved["n"] == int(not delete)
        await write(
            db,
            """INSERT INTO v3_research_sessions SELECT *
            FROM json_populate_record(NULL::v3_research_sessions,CAST(:backup AS json))""",
            backup=backup["data"],
        )
    with pytest.raises(ApplicationError) as error:
        await repo.load_session(query)
    assert error.value.code == ErrorCode.NOT_FOUND
    assert await repo.replay_tombstones() == 1
    assert await repo.replay_tombstones() == 0
    if not delete:
        # A newer direct hypothesis tombstone must override an older backup.
        async with repo.engine.begin() as db:
            await write(
                db,
                """INSERT INTO v3_deletion_tombstones
                (owner_actor_id,resource_kind,resource_id,purge_status,purged_at)
                VALUES('researcher','hypothesis',:hid,'purged',now())""",
                hid=hid,
            )
        assert await repo.replay_tombstones() == 1
        async with repo.engine.begin() as db:
            assert (await one(db, "SELECT count(*) AS n FROM v3_hypotheses"))["n"] == 0
    async with repo.engine.begin() as db:
        assert (await one(db, "SELECT count(*) AS n FROM v3_research_sessions"))["n"] == 0


async def test_at12_continue_version_and_broker_failure(repo: PostgresResearchV3) -> None:
    from stock_assistant.platform.db.v3_worker import execute_run

    sid = await publish(repo)
    body = v.FollowUpQuestionRequestV3(
        schema_version="3.0",
        mode="continue_investigation",
        report_version=1,
        question="比较东海重工并补查应收账款与票据",
        confirmed_budget_units=Decimal(1),
    )
    req = call(
        v.ResourceChangeV3[v.FollowUpQuestionRequestV3](
            schema_version="3.0", resource_id=sid, body=body
        )
    )
    updated = question()
    updated.question += body.question
    updated.subjects.append(
        v.ResearchSubjectRefV3(
            schema_version="3.0", kind="instrument", ref="demo-donghai", display_name="东海重工"
        )
    )
    with pytest.raises(ApplicationError):
        await repo.continue_session(req, updated.model_copy(update={"material_refs": [uuid4()]}))
    blocked = req.model_copy(deep=True)
    blocked.principal.permissions.enabled_plugin_ids.remove("filings-disclosures")
    with pytest.raises(ApplicationError):
        await repo.continue_session(blocked, updated)
    accepted = await repo.continue_session(req, updated)
    assert accepted == await repo.continue_session(req, updated)

    def outage(_: v.ResearchJobV3) -> None:
        raise ConnectionError("broker unavailable")

    with pytest.raises(ConnectionError):
        await repo.relay(outage)
    jobs: list[v.ResearchJobV3] = []
    assert await repo.relay(jobs.append) == 1
    assert await execute_run(repo.engine, jobs[0]) == 1
    assert await execute_run(repo.engine, jobs[0]) == 0
    snapshot = await repo.load_session(call(v.SessionQueryV3(schema_version="3.0", session_id=sid)))
    assert snapshot.execution_status == "succeeded" and snapshot.latest_report_version == 2
    assert len(snapshot.request.subjects) == 2
    async with repo.engine.begin() as db:
        second = await one(db, "SELECT parent_version FROM v3_report_versions WHERE version=2")
        assert second["parent_version"] == 1


async def test_at19_wait_for_release_and_transfer_to_hold(repo: PostgresResearchV3) -> None:
    await repo.enqueue(call(question()))
    lease = await claim(repo)
    assert await repo.reserve_budget(lease, "reserved", Decimal(10))
    future = asyncio.create_task(repo.reserve_budget(lease, "queued", Decimal(2), wait_seconds=2))
    await asyncio.sleep(0.05)
    assert not future.done()
    await repo.settle_budget(lease, "reserved", Decimal(8))
    assert await future
    await repo.hold_ambiguous_budget(lease, "queued")
    await repo.hold_ambiguous_budget(lease, "queued")
    assert not await repo.reserve_budget(lease, "extra", Decimal(1), wait_seconds=0)
    events = await repo.read_events(
        call(
            v.SessionEventsQueryV3(
                schema_version="3.0", session_id=lease.session.session_id, after=0
            )
        )
    )
    assert sum(e.kind == "budget_warning" for e in events.items) == 1


async def test_at21_expiry_purges_unshared_private_materials(repo: PostgresResearchV3) -> None:
    mid = uuid4()
    async with repo.engine.begin() as db:
        await write(
            db,
            """INSERT INTO v3_user_materials
            (material_id,owner_actor_id,kind,name,object_ref,logical_bytes,parse_result_json)
            VALUES(:mid,'researcher','csv','user.csv','cache',10,'{}')""",
            mid=mid,
        )
    req = question()
    req.material_refs = [mid]
    sid = (await repo.enqueue(call(req))).session_id
    snapshot = await repo.load_session(call(v.SessionQueryV3(schema_version="3.0", session_id=sid)))
    assert (snapshot.expires_at - snapshot.created_at).days == 7
    async with repo.engine.begin() as db:
        await write(db, "UPDATE v3_research_sessions SET expires_at=now()-interval '1 second'")
    assert await repo.purge_expired_assets() == 1
    async with repo.engine.begin() as db:
        assert (await one(db, "SELECT count(*) AS n FROM v3_user_materials"))["n"] == 0


async def test_celery_valkey_outbox_worker_publication(
    repo: PostgresResearchV3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise real broker serialization and Celery's synchronous entry point."""
    from apps.worker.tasks import research_v3_execute_run
    from celery import Celery
    from celery.contrib.testing.worker import start_worker

    from stock_assistant.platform.db import v3_worker

    url = os.getenv("SMA_V3_TEST_VALKEY_URL")
    if not url:
        pytest.skip("set SMA_V3_TEST_VALKEY_URL for real broker test")
    async with repo.engine.connect() as db:
        schema = (await one(db, "SELECT current_schema() AS name"))["name"]
    monkeypatch.setattr(
        v3_worker,
        "create_async_engine",
        lambda _: create_async_engine(
            repo.engine.url, connect_args={"server_settings": {"search_path": schema + ",public"}}
        ),
    )
    sid = (await repo.enqueue(call(question()))).session_id
    queue = f"n02-{sid}"
    with Celery("n02", broker=url, backend=url, set_as_current=False) as app:
        app.conf.update(task_default_queue=queue, worker_hijack_root_logger=False)
        task = app.task(name=research_v3_execute_run.name, shared=False)(
            research_v3_execute_run.run
        )
        handles = []

        def send(job: v.ResearchJobV3) -> None:
            handles.append(task.apply_async(args=(job.model_dump(mode="json"),), queue=queue))

        assert await repo.relay(send) == 1

        def consume() -> int:
            with start_worker(app, pool="solo", perform_ping_check=False, queues=[queue]):
                result = handles[0].get(timeout=20)
                handles[0].forget()
                return int(result["processed_count"])

        assert await asyncio.to_thread(consume) == 1
    snapshot = await repo.load_session(call(v.SessionQueryV3(schema_version="3.0", session_id=sid)))
    assert snapshot.latest_report_version == 1 and snapshot.execution_status == "succeeded"


async def test_at19_audio_gate_uses_provider_usage_and_holds_unknown_charges(
    repo: PostgresResearchV3, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    from struct import pack

    import httpx

    from stock_assistant.platform.db.v3_access import change_permissions
    from stock_assistant.platform.db.v3_inputs import Inputs

    service = Inputs()
    service.engine = repo.engine
    recording = bytes.fromhex("1a45dfa380 18538067ff 1549a9668b 448988") + pack(">d", 300_000)
    encoded = base64.b64encode(recording).decode()
    body = v.TranscriptionRequestV3(
        schema_version="3.0", audio_base64=encoded, duration_seconds=Decimal(1)
    )
    req = call(body)
    req.principal.permissions.allow_external_model_export = True
    monkeypatch.setenv("OPENAI_API_KEY", "local-fixture")
    monkeypatch.setenv("V3_ENABLE_AUDIO_EXPORT", "1")
    monkeypatch.setenv("V3_ENABLE_PAID_AUDIO", "1")
    calls = []

    async def provider(client: httpx.AsyncClient, url: str, **kwargs: object) -> httpx.Response:
        calls.append(url)
        usage = await repo.budget(req.principal.actor_id)
        assert usage.reserved_units == 5
        if len(calls) == 2:
            raise httpx.ReadTimeout("ambiguous")
        data = {"text": "远川今年前三季度"}
        if len(calls) == 1:
            data["usage"] = {"type": "duration", "seconds": 30}
        return httpx.Response(200, request=httpx.Request("POST", url), json=data)

    monkeypatch.setattr(httpx.AsyncClient, "post", provider)
    for price in ("NaN", "0", "-1", "Infinity", "not-a-rate", "3"):
        monkeypatch.setenv("V3_OPENAI_AUDIO_PER_MINUTE", price)
        with pytest.raises(ApplicationError):
            await service.transcribe(req)
    assert not calls
    monkeypatch.setenv("V3_OPENAI_AUDIO_PER_MINUTE", "1")
    result = await service.transcribe(req)
    assert result == await service.transcribe(req)
    assert len(calls) == 1 and result.text == "远川今年前三季度"
    assert (await repo.budget(req.principal.actor_id)).settled_units == Decimal("0.5")
    for _ in range(2):
        fault = req.model_copy(update={"idempotency_key": uuid4().hex})
        with pytest.raises(ApplicationError):
            await service.transcribe(fault)
        with pytest.raises(ApplicationError):
            await service.transcribe(fault)
    assert (
        len(calls) == 3 and (await repo.budget(req.principal.actor_id)).ambiguous_hold_units == 10
    )
    await change_permissions(
        repo.engine,
        req.principal,
        req.principal.permissions,
        v.V3PermissionPatchRequest(schema_version="3.0", allow_external_model_export=False),
        uuid4().hex,
    )
    with pytest.raises(ApplicationError) as revoked:
        await service.transcribe(req)
    assert revoked.value.code == ErrorCode.RIGHTS_BLOCKED
    async with repo.engine.begin() as db:
        assert (await one(db, "SELECT count(*) AS n FROM v3_research_sessions"))["n"] == 0
        assert (
            await one(
                db,
                """SELECT count(*) AS n FROM v3_outbox_messages
            WHERE strpos(payload_json::text, :recording) > 0""",
                recording=encoded,
            )
        )["n"] == 0
        await write(db, "UPDATE v3_outbox_messages SET created_at=now()-interval '8 days'")
    assert await repo.purge_expired_assets() == 1


def caps(task: int = 10, tracking: int = 0) -> v.BudgetTierCapsV3:
    return v.BudgetTierCapsV3(
        schema_version="3.0",
        per_task_limit=Decimal(task),
        daily_limit=Decimal(100),
        monthly_limit=Decimal(1000),
        tracking_limit=Decimal(tracking),
    )


async def test_n04a02_tracking_independent_of_research_and_audio(repo: PostgresResearchV3) -> None:
    from stock_assistant.platform.db.v3_budget import StandaloneCharge
    from stock_assistant.platform.db.v3_transactions import rows

    await repo.set_budget(call(caps()))
    await repo.enqueue(call(question()))
    lease = await claim(repo)
    assert await repo.reserve_budget(lease, "research", Decimal(1), wait_seconds=0)
    audio = StandaloneCharge("researcher", uuid4(), "audio")
    async with repo.engine.begin() as db:
        await repo.reserve_standalone(db, audio, Decimal(1))
    tracking = StandaloneCharge("researcher", None, "tracking", kind="tracking")
    with pytest.raises(ApplicationError) as error:
        async with repo.engine.begin() as db:
            await repo.reserve_standalone(db, tracking, Decimal(1))
    assert error.value.code == ErrorCode.BUDGET_EXHAUSTED
    await repo.set_budget(call(caps(tracking=2)))
    async with repo.engine.begin() as db:
        await repo.reserve_standalone(db, tracking, Decimal(1))
    # Historical reservations may contain all four tiers.
    tracked_task = StandaloneCharge("researcher", uuid4(), "review-task", kind="tracking")
    async with repo.engine.begin() as db:
        await repo.reserve_standalone(db, tracked_task, Decimal(1))
    for _ in range(2):
        await repo.settle_budget(lease, "research", Decimal("0.5"))
        for charge in [audio, tracking, tracked_task]:
            await repo.reconcile_standalone(charge, Decimal("0.5"))
    assert (await repo.budget("researcher")).settled_units == Decimal(2)
    async with repo.engine.begin() as db:
        result = await rows(
            db,
            """SELECT call_id,array_agg(tier ORDER BY tier) AS tiers
            FROM v3_budget_ledger_entries JOIN v3_budget_accounts USING(account_id,owner_actor_id)
            WHERE entry_kind='SETTLE' GROUP BY call_id""",
        )
    assert {r["call_id"]: r["tiers"] for r in result} == {
        "research": ["daily", "monthly", "per_task"],
        "audio": ["daily", "monthly", "per_task"],
        "tracking": ["daily", "monthly", "tracking"],
        "review-task": ["daily", "monthly", "per_task", "tracking"],
    }


async def test_n04a03_retry_obeys_lowered_cap_and_preserves_exposure(
    repo: PostgresResearchV3,
) -> None:
    sid = (await repo.enqueue(call(question()))).session_id
    lease = await claim(repo)
    for key in ("settled", "open", "hold"):
        assert await repo.reserve_budget(lease, key, Decimal(1))
    await repo.settle_budget(lease, "settled", Decimal(1))
    await repo.hold_ambiguous_budget(lease, "hold")
    await repo.fail(lease, "interrupted")
    await repo.set_budget(call(caps(task=3, tracking=100)))
    await repo.operate_session(operation(sid, 1, "retry"))
    retry = await claim(repo)
    assert not await repo.reserve_budget(retry, "denied", Decimal("0.1"), wait_seconds=0)
    budget = await repo.budget("researcher", sid)
    assert budget.limit_units == 3
    assert budget.settled_units == budget.reserved_units == budget.ambiguous_hold_units == 1
    await repo.settle_budget(lease, "open", Decimal("0.5"))
    assert await repo.reserve_budget(retry, "available", Decimal("0.5"), wait_seconds=0)


async def test_n04a03_continuation_obeys_lowered_user_limit(repo: PostgresResearchV3) -> None:
    sid = await publish(repo)
    await repo.set_budget(call(caps(task=1, tracking=100)))
    updated = question()
    updated.question = "补查经营现金流"
    body = v.FollowUpQuestionRequestV3(
        schema_version="3.0",
        mode="continue_investigation",
        report_version=1,
        question=updated.question,
        confirmed_budget_units=Decimal(1),
    )
    req = call(
        v.ResourceChangeV3[v.FollowUpQuestionRequestV3](
            schema_version="3.0", resource_id=sid, body=body
        )
    )
    await repo.continue_session(req, updated)
    continued = await claim(repo)
    assert not await repo.reserve_budget(continued, "denied", Decimal("1.01"), wait_seconds=0)
    assert await repo.reserve_budget(continued, "allowed", Decimal(1), wait_seconds=0)


async def test_n04a15_paused_inflight_tracks_distinct_unresolved_calls(
    repo: PostgresResearchV3,
) -> None:
    sid = (await repo.enqueue(call(question()))).session_id
    lease = await claim(repo)
    query = call(v.SessionQueryV3(schema_version="3.0", session_id=sid))
    for key in ("request", "ambiguous"):
        assert await repo.reserve_budget(lease, key, Decimal(1))
    await repo.checkpoint(lease, {"in_flight_count": 1}, "tool_started", "active")
    paused = await repo.operate_session(operation(sid, 1, "pause"))
    assert paused.session.in_flight_count == 2
    await repo.hold_ambiguous_budget(lease, "ambiguous")
    await repo.settle_budget(lease, "request", Decimal("0.5"))
    assert (await repo.load_session(query)).in_flight_count == 1
    await repo.settle_budget(lease, "ambiguous", Decimal("0.25"))
    snapshot = await repo.load_session(query)
    assert snapshot.in_flight_count == 0 and snapshot.execution_status == "paused"
    assert snapshot.budget.settled_units == Decimal("0.75")


async def test_n04a01_worker_lost_response_preserves_sql_hold(
    repo: PostgresResearchV3, monkeypatch: pytest.MonkeyPatch
) -> None:
    from time import monotonic
    from unittest.mock import AsyncMock

    import httpx

    from stock_assistant.platform.db import v3_worker
    from stock_assistant.platform.llm.openai_responses import (
        OpenAIResponsesAdapter,
        ProviderFailure,
    )

    monkeypatch.setenv("OPENAI_API_KEY", "test-no-network")
    monkeypatch.setenv("V3_OPENAI_PRICE_TABLE_VERSION", "test")
    monkeypatch.setenv("V3_OPENAI_INPUT_PER_MILLION", "1")
    monkeypatch.setenv("V3_OPENAI_OUTPUT_PER_MILLION", "2")
    live = v3_worker.configured_repository(repo.engine)
    request = call(question())
    request.principal.permissions.allow_external_model_export = True
    request.payload.execution_mode_preference = "live_astra"
    sid = (await live.enqueue(request)).session_id
    lease = await claim(live)
    planner = await v3_worker._planner(live, lease, request.principal.permissions)
    assert isinstance(planner, OpenAIResponsesAdapter)
    accepted = []

    def lost_response(req: httpx.Request) -> httpx.Response:
        accepted.append(req.content)
        raise httpx.RemoteProtocolError("provider closed stream after accepting body")

    async with httpx.AsyncClient(transport=httpx.MockTransport(lost_response)) as client:
        with pytest.raises(ProviderFailure, match="AMBIGUOUS_HOLD"):
            await planner._send(client, AsyncMock(), {"input": "test"}, monotonic() + 5)
    assert len(accepted) == 1
    account = await live.budget("researcher", sid)
    assert account.settled_units == account.reserved_units == 0
    assert account.ambiguous_hold_units > 0
    assert await v3_worker._unreconciled(live, lease)
    async with live.engine.connect() as db:
        ledger = await one(
            db,
            """SELECT count(DISTINCT call_id) AS calls,
            array_agg(DISTINCT entry_kind ORDER BY entry_kind) AS kinds
            FROM v3_budget_ledger_entries WHERE session_id=:sid""",
            sid=sid,
        )
        assert ledger["calls"] == 1 and ledger["kinds"] == ["AMBIGUOUS_HOLD", "RESERVE"]


async def test_n04a03_active_cap_changes_preserve_original_and_paid_usage(
    repo: PostgresResearchV3,
) -> None:
    request = call(question())
    request.payload.budget_limit_units = Decimal(4)
    sid = (await repo.enqueue(request)).session_id
    lease = await claim(repo)
    assert await repo.reserve_budget(lease, "paid", Decimal(3))
    await repo.settle_budget(lease, "paid", Decimal(3))
    await repo.set_budget(call(caps(task=2)))
    lowered = await repo.budget("researcher", sid)
    assert lowered.settled_units == 3 and lowered.limit_units == 2
    assert not await repo.reserve_budget(lease, "denied", Decimal("0.01"), wait_seconds=0)
    await repo.set_budget(call(caps(task=8)))
    assert (await repo.budget("researcher", sid)).limit_units == 4
    assert not await repo.reserve_budget(lease, "over-original", Decimal("1.01"), wait_seconds=0)
    assert await repo.reserve_budget(lease, "room", Decimal(1), wait_seconds=0)


async def test_analyses_and_evidence_are_version_and_owner_scoped(repo: PostgresResearchV3):
    from stock_assistant.contracts.finance_v3 import AnalysisQueryV3, AnalysisViewV3

    sid = await publish(repo)
    q = AnalysisQueryV3(schema_version="3.1", session_id=sid, version=1, view=AnalysisViewV3.MEMO)
    page = await Workbench(repo.engine).analyses(call(q))
    assert page.sources and page.as_of == CUTOFF
    assert page == await Workbench(repo.engine).analyses(call(q))
    evidence = v.EvidenceQueryV3(
        schema_version="3.0", session_id=sid, version=1, evidence_id=page.sources[0].evidence_id
    )
    assert (await repo.read_evidence(call(evidence))).as_of == CUTOFF
    with pytest.raises(ApplicationError):
        await repo.read_evidence(call(evidence.model_copy(update={"version": 2})))
    with pytest.raises(ApplicationError):
        await Workbench(repo.engine).analyses(call(q.model_copy(update={"version": 2})))
    with pytest.raises(ApplicationError):
        await Workbench(repo.engine).analyses(call(q, "other"))


async def test_search_seals_once_before_report_and_binds_web_only(repo: PostgresResearchV3):
    from stock_assistant.contracts.finance_v3 import AnalysisQueryV3, AnalysisViewV3
    from stock_assistant.platform.db.v3_acquisition import freeze
    from stock_assistant.platform.llm.v3_web import Citation

    repo.live = True
    req = call(question().model_copy(update={"as_of": None, "source_policy": "authorized_all"}))
    req.principal.permissions.allow_external_model_export = True
    req.principal.permissions.allow_governed_web = True
    sid = (await repo.enqueue(req)).session_id
    lease = await claim(repo)
    calls = []

    async def search(facts):
        calls.append(1)
        return [Citation("https://www.reuters.com/a", "行业动态", "ws_1", 0, 0, 2)]

    lease, _, _, web = await freeze(repo.engine, lease, search)
    assert len(web) == 1 and web[0].evidence_id.startswith("web:")
    assert (await freeze(repo.engine, lease, search))[3] == web and calls == [1]
    result = await run_research(
        req.payload.model_copy(update={"as_of": lease.session.as_of}),
        req.principal.permissions,
        session_id=sid,
        finance_evidence=web,
    )
    await repo.publish(lease, result.report, list(result.evidence.values()))
    query = call(
        AnalysisQueryV3(schema_version="3.1", session_id=sid, version=1, view=AnalysisViewV3.MEMO)
    )
    query.principal = req.principal
    memo = await Workbench(repo.engine).analyses(query)
    assert memo.sources[0].kind == "governed_web" and memo.sources[0].retrieved_at <= memo.as_of
    drill = call(
        v.EvidenceQueryV3(
            schema_version="3.0", session_id=sid, version=1, evidence_id=web[0].evidence_id
        )
    )
    drill.principal = req.principal
    assert (await repo.read_evidence(drill)).excerpt == "行业动态"
    query.principal.permissions.allow_governed_web = False
    with pytest.raises(ApplicationError):
        await Workbench(repo.engine).analyses(query)


async def test_worker_freezes_sec_and_web_before_live_synthesis(repo, monkeypatch):
    import json
    from unittest.mock import AsyncMock

    import httpx

    from stock_assistant.contracts.finance_v3 import AnalysisQueryV3, AnalysisViewV3
    from stock_assistant.platform.db import v3_worker
    from stock_assistant.platform.llm.openai_responses import OpenAIResponsesAdapter, PriceTable
    from stock_assistant.platform.sources.sec_edgar import (
        SecEdgar,
        parse_companyfacts,
        resolve_issuer,
    )

    repo.live = True
    request = question().model_copy(
        update={"as_of": None, "source_policy": "authorized_all", "question": "英伟达经营趋势如何"}
    )
    request.subjects[0].ref = "XNAS:NVDA"
    request.subjects[0].display_name = "英伟达"
    req = call(request)
    req.principal.permissions.allow_external_model_export = True
    req.principal.permissions.allow_governed_web = True
    monkeypatch.setenv("SEC_EDGAR_USER_AGENT", "synthetic-test")
    seen = datetime.now(UTC)
    issuer = resolve_issuer("NVDA", seen)
    acc = "0001045810-25-000001"
    doc = dict(form="10-K", filingDate="2025-02-20", primaryDocument="report.htm")
    gaap = {}
    for name, amount in (
        ("Revenues", 300),
        ("GrossProfit", 100),
        ("NetIncomeLoss", 50),
        ("NetCashProvidedByUsedInOperatingActivities", 60),
    ):
        entry = dict(
            start="2024-01-29", end="2025-01-26", form="10-K", accn=acc, val=amount * 1000000
        )
        gaap[name] = {"units": {"USD": [entry]}}
    facts = parse_companyfacts(
        issuer, {acc: doc}, {"cik": issuer.cik, "facts": {"us-gaap": gaap}}, seen
    )
    monkeypatch.setattr(SecEdgar, "directory", AsyncMock(return_value=()))
    monkeypatch.setattr(SecEdgar, "collect", AsyncMock(return_value=facts))
    sid = (await repo.enqueue(req)).session_id
    lease = await claim(repo)
    turns = []

    def respond(http_request):
        body = json.loads(http_request.content)
        turns.append(body)
        if "max_tool_calls" in body:
            assert json.loads(body["input"])["finance_context"]
            annotation = dict(
                type="url_citation",
                url="https://www.reuters.com/news",
                title="产业动态",
                start_index=0,
                end_index=2,
            )
            output = [
                dict(type="web_search_call", id="ws_1"),
                dict(
                    type="message",
                    content=[dict(type="output_text", text="背景", annotations=[annotation])],
                ),
            ]
        else:
            context = json.loads(body["input"][0]["content"])["finance_context"]
            ref = next(row["id"] for row in context if row["kind"] == "governed_web")
            draft = dict(
                headline="需求仍待验证",
                core_thesis="增长取决于订单兑现。",
                gaps=[],
                hypothesis_suggestions=[],
                chart_intents=[],
                claims=[
                    dict(
                        section="bear_risks",
                        category="inference",
                        plain_text="行业需求可能放缓。",
                        professional_text="行业订单增速仍需跟踪。",
                        citations=[ref],
                        calculation_id=None,
                        direction="negative",
                        alternative_explanation="也可能来自交付节奏。",
                    )
                ],
            )
            output = [
                dict(type="message", content=[dict(type="output_text", text=json.dumps(draft))])
            ]
        return httpx.Response(
            200, json=dict(output=output, usage=dict(input_tokens=100, output_tokens=100))
        )

    adapter = OpenAIResponsesAdapter(
        api_key="dummy-test-key",
        reserve=AsyncMock(return_value="test"),
        settle=AsyncMock(),
        hold=AsyncMock(),
        prices=PriceTable("test", Decimal(1), Decimal(1), Decimal(1)),
        transport=httpx.MockTransport(respond),
    )
    monkeypatch.setattr(v3_worker, "_planner", AsyncMock(return_value=adapter))
    await v3_worker._investigate(repo, lease)
    assert len(turns) == 5 and "max_tool_calls" not in turns[-1]
    assert all(body["max_tool_calls"] == 3 for body in turns[:-1])
    assert adapter.web_search_calls == 4
    service = Workbench(repo.engine)
    report = await service._report(req.principal, sid, 1)
    assert report.summary_30s.core_answer == "增长取决于订单兑现。"
    assert report.summary_30s.metrics[1].label.endswith("毛利率")
    query = call(
        AnalysisQueryV3(schema_version="3.1", session_id=sid, version=1, view=AnalysisViewV3.MEMO)
    )
    query.principal = req.principal
    memo = await service.analyses(query)
    assert {s.kind for s in memo.sources} == {"official_filing", "governed_web"}
    assert all(s.retrieved_at <= report.as_of for s in memo.sources)


async def test_historical_backfill_and_fork_replay(repo, monkeypatch):
    from unittest.mock import AsyncMock

    from stock_assistant.platform.db.v3_acquisition import freeze
    from stock_assistant.platform.db.v3_service import subjects
    from stock_assistant.platform.sources.sec_edgar import (
        SecEdgar,
        parse_companyfacts,
        resolve_issuer,
    )

    issuer = resolve_issuer("NVDA", CUTOFF)
    docs = {}
    entries = []
    for i, day in enumerate(("2025-02-20", "2026-11-10")):
        acc = f"0001045810-25-00000{i}"
        docs[acc] = dict(
            form="10-K",
            filingDate=day,
            acceptanceDateTime=day + "T16:30:00",
            primaryDocument="a.htm",
        )
        entries.append(
            dict(form="10-K", start="2024-01-01", end="2024-12-31", val=100 + i, accn=acc)
        )
    payload = {"cik": issuer.cik, "facts": {"us-gaap": {"Revenues": {"units": {"USD": entries}}}}}
    facts = parse_companyfacts(issuer, docs, payload, datetime(2026, 12, 1, tzinfo=UTC))
    monkeypatch.setenv("SEC_EDGAR_USER_AGENT", "fixture")
    collect = AsyncMock(return_value=facts)
    monkeypatch.setattr(SecEdgar, "collect", collect)
    request = question()
    request.subjects = subjects("英伟达", request)
    request.question = "英伟达季度表现"
    request.source_policy = "authorized_all"
    assert subjects("也看看 AMD", request)[0].ref == "XNAS:AMD"
    sid = (await repo.enqueue(call(request))).session_id
    search = AsyncMock()
    lease, data, gaps, web = await freeze(repo.engine, await claim(repo), search)
    assert lease.session.as_of == CUTOFF and data == facts[:1] and not gaps and not web
    assert (await freeze(repo.engine, lease, search))[1] == data
    await repo.operate_session(operation(sid, 1, "fork_scope"))
    fork, replayed, _, _ = await freeze(repo.engine, await claim(repo), search)
    assert fork.session.as_of == datetime(2026, 11, 3, tzinfo=UTC) and replayed == data
    collect.assert_awaited_once()
    search.assert_not_awaited()

    # The first fetch already contained the November filing, even though the parent cannot see it.
    monkeypatch.delenv("SEC_EDGAR_USER_AGENT")
    later = operation(sid, 1, "fork_scope")
    later.payload.body.as_of = datetime(2026, 11, 15, tzinfo=UTC)
    await repo.operate_session(later)
    _, advanced, _, _ = await freeze(repo.engine, await claim(repo), search)
    assert {f.evidence_id for f in advanced} == {f.evidence_id for f in facts}
    assert (await freeze(repo.engine, lease, search))[1] == data
    search.assert_not_awaited()


async def test_warehouse_daily_pit_display_and_calendar(repo):
    import json
    from datetime import timedelta

    from stock_assistant.contracts.finance_v3 import AnalysisQueryV3, AnalysisViewV3
    from stock_assistant.platform.db.v3_market_bars import daily
    from stock_assistant.platform.sources.r1_free_live import FREE_SOURCE_RIGHTS_HASH

    body = question()
    body.source_policy = "authorized_all"
    body.subjects[0].ref = "XSHG:603986"
    body.subjects[0].display_name = "兆易创新"
    body.question = "查看日线行情"
    req = call(body)
    sid = (await repo.enqueue(req)).session_id
    lease = await claim(repo)
    closed = datetime(2025, 2, 21, 7, tzinfo=UTC)
    instrument = dict(instrument_id="XSHG:603986", exchange="XSHG", market="CN", symbol="603986")
    source = "research_preview_market"
    async with repo.engine.begin() as db:
        await db.exec_driver_sql("""CREATE TABLE market_data_revisions(instrument_id text,kind text,
            effective_at timestamptz,available_at timestamptz,revision_known_at timestamptz,
            revision_id uuid,payload jsonb)""")
        assert (await daily(db, lease, CUTOFF))[2] == "source_unavailable"
        for i in range(5):
            rights = "0" * 64 if i == 0 else FREE_SOURCE_RIGHTS_HASH
            # Different close timestamps on the same Shanghai day. The later correction
            # wins, then the larger revision ID breaks ties independently of row order.
            effective = closed - timedelta(seconds=i)
            known = (
                closed + timedelta(minutes=min(i + 1, 3)) if i < 4 else CUTOFF + timedelta(days=1)
            )
            revision = UUID(int=i + 1)
            payload = dict(
                kind="bar",
                instrument=instrument,
                effective_at=effective,
                available_at=closed,
                first_seen_at=closed,
                revision_known_at=known,
                revision_id=revision,
                source_id=source,
                rights_snapshot_hash=rights,
                content_hash="a" * 64,
                bar=dict(
                    instrument=instrument,
                    interval="1d",
                    opened_at=closed - timedelta(hours=5),
                    closed_at=effective,
                    received_at=closed,
                    open_price="11",
                    high_price="15",
                    low_price="8",
                    close_price=str(10 + i),
                    volume="150",
                    adjusted=False,
                    source_id=source,
                    data_version="fixture",
                    adjustment_version="raw.v1",
                    rights_snapshot_hash=rights,
                ),
            )
            await write(
                db,
                """INSERT INTO market_data_revisions VALUES('XSHG:603986','bar',:at,
                :at,:known,:id,CAST(:j AS jsonb))""",
                at=effective,
                known=known,
                id=revision,
                j=json.dumps(payload, default=str),
            )
            if not i:
                assert (await daily(db, lease, CUTOFF))[2] == "market_display_not_granted"
        template, calendar, _ = await daily(db, lease, CUTOFF)
        assert template and closed.date() in calendar
        assert [b.close for b in template.bars] == [13]
        assert template.bars[0].evidence_ids == ["bar:" + UUID(int=4).hex]
    result = await run_research(body, req.principal.permissions, session_id=sid)
    await repo.publish(lease, result.report, list(result.evidence.values()))
    query = AnalysisQueryV3(
        schema_version="3.1", session_id=sid, version=1, view=AnalysisViewV3.MARKET
    )
    market = await Workbench(repo.engine).analyses(call(query))
    assert market.market.source_id == source and market.market.bars[0].close == 13
    assert market.sources[0].kind == "market_data"


async def test_round2_partial_canonical_cache_does_not_hide_new_filings(repo, monkeypatch):
    from unittest.mock import AsyncMock

    from stock_assistant.platform.db.v3_acquisition import _store, freeze
    from stock_assistant.platform.sources.sec_edgar import (
        SecEdgar,
        SecPolicy,
        parse_companyfacts,
        resolve_issuer,
    )

    issuer = resolve_issuer("NVDA", CUTOFF)
    docs = {}
    entries = []
    for year in (2024, 2025):
        acc = f"0001045810-{year % 100}-000001"
        docs[acc] = dict(
            form="10-K",
            filingDate=f"{year}-02-01",
            acceptanceDateTime=f"{year}-02-01T16:00:00Z",
            primaryDocument="a.htm",
        )
        entries.append(
            dict(
                form="10-K", start=f"{year - 1}-01-01", end=f"{year - 1}-12-31", val=year, accn=acc
            )
        )
    payload = {"cik": issuer.cik, "facts": {"us-gaap": {"Revenues": {"units": {"USD": entries}}}}}
    facts = parse_companyfacts(issuer, docs, payload, CUTOFF)
    async with repo.engine.begin() as db:
        await _store(db, facts[:1], SecPolicy().digest)
    monkeypatch.setenv("SEC_EDGAR_USER_AGENT", "fixture")
    collect = AsyncMock(return_value=facts)
    monkeypatch.setattr(SecEdgar, "collect", collect)
    body = question()
    body.as_of = datetime(2025, 10, 1, tzinfo=UTC)
    body.subjects[0].ref = issuer.ref
    await repo.enqueue(call(body))
    lease, visible, gaps, _ = await freeze(repo.engine, await claim(repo))
    assert not gaps and lease.session.as_of == body.as_of
    assert sorted(f.value for f in visible) == [2024, 2025]
    collect.assert_awaited_once_with(issuer)
