"""Owner-scoped templates, parsed materials and ephemeral voice inputs."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import time
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.common.time import utc_now
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_tools_materials import parse_material, validate_materials
from stock_assistant.platform.db.v3_access import current, identity, missing, require
from stock_assistant.platform.db.v3_audio import billable_seconds
from stock_assistant.platform.db.v3_budget import BudgetRepository, StandaloneCharge
from stock_assistant.platform.db.v3_history import offset
from stock_assistant.platform.db.v3_transactions import one, receipt, replay, rows, write


async def load_materials(
    engine: AsyncEngine, owner: str, ids: list[UUID]
) -> list[tuple[v.UserMaterialV3, str]]:
    if not ids:
        return []
    async with engine.connect() as db:
        data = await rows(
            db,
            """SELECT material_id,parse_result_json FROM v3_user_materials WHERE owner_actor_id=:o
          AND material_id=ANY(:ids) AND deleted_at IS NULL AND expires_at>now()""",
            o=owner,
            ids=ids,
        )
    found = {i["material_id"]: i["parse_result_json"] for i in data}
    if set(found) != set(ids):
        raise missing()
    values = [
        (v.UserMaterialV3.model_validate(found[i]["material"]), str(found[i]["text"])) for i in ids
    ]
    try:
        validate_materials([m for m, _ in values])
    except ValueError as exc:
        raise ApplicationError(ErrorCode.PAYLOAD_TOO_LARGE, "MATERIAL_LIMIT") from exc
    return values


class _OfflineRecording(v.V3Contract):
    """Only this metadata and digest participate in the mutation fingerprint."""

    duration_seconds: Decimal
    audio_sha256: str


class Inputs:
    engine: AsyncEngine

    async def list_templates(
        self, request: v.ResearchCallV3[v.PageQueryV3]
    ) -> v.ResearchTemplatePageV3:
        o, p = request.principal.actor_id, request.payload
        async with self.engine.connect() as c:
            data = await rows(
                c,
                """
                    SELECT preferences_json FROM v3_research_templates WHERE owner_actor_id=:o
                    AND template_id<>:sys ORDER BY updated_at DESC,template_id LIMIT :n OFFSET
                    :off
                    """,
                o=o,
                sys=identity(o, "access", None),
                n=p.limit + 1,
                off=offset(p),
            )
        items = [
            v.ResearchTemplateV3.model_validate(r["preferences_json"]) for r in data[: p.limit]
        ]
        for item in items:
            if (
                item.source_policy == "attachments_only"
                and "material-reader" not in request.principal.permissions.enabled_plugin_ids
            ):
                item.invalid_reasons.append("资料阅读插件已停用。")
        return v.ResearchTemplatePageV3(
            schema_version="3.0",
            items=items,
            next_cursor=str(offset(p) + p.limit) if len(data) > p.limit else None,
        )

    async def template(self, owner: str, key: UUID) -> v.ResearchTemplateV3:
        async with self.engine.connect() as c:
            row = await one(
                c,
                """
                    SELECT preferences_json FROM v3_research_templates WHERE owner_actor_id=:o
                    AND template_id=:id AND template_id<>:sys
                    """,
                o=owner,
                id=key,
                sys=identity(owner, "access", None),
            )
        return v.ResearchTemplateV3.model_validate(row["preferences_json"])

    async def create_template(
        self, request: v.ResearchCallV3[v.ResearchTemplateUpsertV3]
    ) -> v.ResearchTemplateV3:
        async with self.engine.begin() as c:
            if prior := await replay(c, request, v.ResearchTemplateV3):
                return prior
            result = v.ResearchTemplateV3(
                **request.payload.model_dump(),
                template_id=uuid4(),
                updated_at=utc_now(),
                invalid_reasons=[],
            )
            await write(
                c,
                """
                    INSERT INTO
                    v3_research_templates(template_id,owner_actor_id,name,preferences_json)
                    VALUES(:id,:o,:name,cast(:j as jsonb))
                    """,
                id=result.template_id,
                o=request.principal.actor_id,
                name=result.name,
                j=result.model_dump_json(),
            )
            return await receipt(c, request, result)

    async def update_template(
        self, request: v.ResearchCallV3[v.ResourceChangeV3[v.ResearchTemplateUpsertV3]]
    ) -> v.ResearchTemplateV3:
        o, p = request.principal.actor_id, request.payload
        async with self.engine.begin() as c:
            if prior := await replay(c, request, v.ResearchTemplateV3):
                return prior
            result = v.ResearchTemplateV3(
                **p.body.model_dump(),
                template_id=p.resource_id,
                updated_at=utc_now(),
                invalid_reasons=[],
            )
            await one(
                c,
                """
                    UPDATE v3_research_templates SET name=:name,preferences_json=cast(:j as
                    jsonb),updated_at=now() WHERE template_id=:id AND owner_actor_id=:o AND
                    template_id<>:sys RETURNING template_id
                    """,
                name=result.name,
                j=result.model_dump_json(),
                id=p.resource_id,
                o=o,
                sys=identity(o, "access", None),
            )
            return await receipt(c, request, result)

    async def delete_template(
        self, request: v.ResearchCallV3[v.ResourceQueryV3]
    ) -> v.DeletedResourceV3:
        o, key = request.principal.actor_id, request.payload.resource_id
        async with self.engine.begin() as c:
            if old := await replay(c, request, v.DeletedResourceV3):
                return old
            await one(
                c,
                """
                    DELETE FROM v3_research_templates WHERE owner_actor_id=:o AND
                    template_id=:id AND template_id<>:sys RETURNING template_id
                    """,
                o=o,
                id=key,
                sys=identity(o, "access", None),
            )
            return await receipt(
                c,
                request,
                v.DeletedResourceV3(schema_version="3.0", resource_id=key, deleted_at=utc_now()),
            )

    async def upload_material(
        self, request: v.ResearchCallV3[v.MaterialUploadRequestV3]
    ) -> v.UserMaterialV3:
        p, actor = request.payload, request.principal
        require(actor.permissions, "material-reader")
        if p.public_url:
            require(actor.permissions, "governed-web")
            if not actor.permissions.allow_governed_web:
                raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "WEB_DENIED")
        async with self.engine.begin() as db:
            if prior := await replay(db, request, v.UserMaterialV3):
                return prior
            item, content = await asyncio.to_thread(
                parse_material, p, allow_web=actor.permissions.allow_governed_web
            )
            sel = item.selection
            await write(
                db,
                """
                    INSERT INTO
                    v3_user_materials(material_id,owner_actor_id,kind,name,object_ref,logical_bytes,selected_pages,selected_sheets,parse_result_json,expires_at)
                    VALUES(:id,:o,:k,:name,:ref,:size,:pages,:sheets,cast(:j as
                    jsonb),:expiry)
                    """,
                id=item.material_id,
                o=actor.actor_id,
                k=item.kind,
                name=item.display_name,
                ref=f"parsed:{item.material_id}",
                size=item.size_bytes,
                pages=sel.selected_pages if sel else [],
                sheets=sel.selected_sheets if sel else [],
                j=json.dumps({"material": item.model_dump(mode="json"), "text": content}),
                expiry=item.expires_at,
            )
            return await receipt(db, request, item)

    async def list_materials(self, request: v.ResearchCallV3[v.PageQueryV3]) -> v.MaterialListV3:
        require(request.principal.permissions, "material-reader")
        p = request.payload
        async with self.engine.connect() as db:
            data = await rows(
                db,
                """
                    SELECT parse_result_json->'material' AS item FROM v3_user_materials WHERE
                    owner_actor_id=:o AND expires_at>now() AND deleted_at IS NULL ORDER BY
                    created_at DESC,material_id LIMIT :n OFFSET :off
                    """,
                o=request.principal.actor_id,
                n=p.limit + 1,
                off=offset(p),
            )
        return v.MaterialListV3(
            schema_version="3.0",
            items=[v.UserMaterialV3.model_validate(x["item"]) for x in data[: p.limit]],
            next_cursor=str(offset(p) + p.limit) if len(data) > p.limit else None,
        )

    async def get_material(self, request: v.ResearchCallV3[v.ResourceQueryV3]) -> v.UserMaterialV3:
        require(request.principal.permissions, "material-reader")
        return (
            await load_materials(
                self.engine, request.principal.actor_id, [request.payload.resource_id]
            )
        )[0][0]

    async def delete_material(
        self, request: v.ResearchCallV3[v.ResourceQueryV3]
    ) -> v.DeletedResourceV3:
        o, key = request.principal.actor_id, request.payload.resource_id
        async with self.engine.begin() as db:
            if prior := await replay(db, request, v.DeletedResourceV3):
                return prior
            await one(
                db,
                """
                    UPDATE v3_user_materials SET deleted_at=now(),parse_result_json=NULL WHERE
                    owner_actor_id=:o AND material_id=:id AND deleted_at IS NULL RETURNING
                    material_id
                    """,
                o=o,
                id=key,
            )
            await write(
                db,
                """
                    DELETE FROM v3_outbox_messages WHERE owner_actor_id=:o AND
                    task_name='mutation.receipt' AND
                    payload_json->'result'->>'material_id'=:id
                    """,
                o=o,
                id=str(key),
            )
            return await receipt(
                db,
                request,
                v.DeletedResourceV3(schema_version="3.0", resource_id=key, deleted_at=utc_now()),
            )

    async def transcribe(
        self, request: v.ResearchCallV3[v.TranscriptionRequestV3]
    ) -> v.TranscriptionResultV3:
        start = time.monotonic()
        p = request.payload
        sentence = p.test_frame
        token = os.getenv("OPENAI_API_KEY", "").strip() if p.audio_base64 else ""
        live_audio = (
            bool(token)
            and (
                await current(self.engine, request.principal)
            ).permissions.allow_external_model_export
        )
        recording_call: v.ResearchCallV3[_OfflineRecording] | None = None
        if p.audio_base64 and not live_audio:
            # Discard the decoded bytes immediately after hashing. The ordinary receipt
            # helper hashes the metadata and digest together, scoped by owner and key.
            recording_call = v.ResearchCallV3(
                schema_version="3.0",
                principal=request.principal,
                request_id=request.request_id,
                correlation_id=request.correlation_id,
                idempotency_key=request.idempotency_key,
                payload=_OfflineRecording(
                    schema_version="3.0",
                    duration_seconds=p.duration_seconds,
                    audio_sha256=hashlib.sha256(
                        base64.b64decode(p.audio_base64, validate=True)
                    ).hexdigest(),
                ),
            )
            sentence = "【本地离线转写示例，未识别录音内容】远川今年前三季度经营现金流是多少？"  # noqa: RUF001
        if live_audio and p.audio_base64:
            audio = base64.b64decode(p.audio_base64, validate=True)
            seconds = await asyncio.to_thread(billable_seconds, audio, p.duration_seconds)
            owner = request.principal.actor_id
            budget = BudgetRepository(self.engine)
            charge = StandaloneCharge(
                owner,
                identity(owner, "voice", request.idempotency_key),
                "voice:" + str(identity(owner, "voice-call", request.idempotency_key)),
            )
            async with self.engine.begin() as db:
                if prior := await replay(db, request, v.TranscriptionResultV3):
                    return prior
                model = (
                    os.getenv("V3_OPENAI_TRANSCRIBE_MODEL", "").strip() or "gpt-4o-mini-transcribe"
                )
                price = _audio_price()
                maximum = max(price * seconds / 60, _token_charge(model, 16_000, 0, 2_000))
                await budget.reserve_standalone(db, charge, maximum)
            sentence = await _transcript(
                budget, charge, request.principal, token, price, audio, model
            )
        if not sentence:
            raise ApplicationError(ErrorCode.UNPROCESSABLE, "NO_TRANSCRIPT")
        highlights = []
        for m in re.finditer(
            r"(?P<unit>百万元|亿元|万元|元)|(?P<period>今年前三季度|上季度|今年|去年)|(?P<ticker>\d{6})|(?P<entity>远川制造|远川|东海重工|远传)",
            sentence,
        ):
            options = (
                ["亿元", "万元", "百万元"]
                if m.lastgroup == "unit"
                else ["远川"]
                if m[0] == "远传"
                else []
            )
            highlights.append(
                v.TranscriptionHighlightV3.model_validate(
                    dict(
                        schema_version="3.0",
                        kind=m.lastgroup,
                        start=m.start(),
                        end=m.end(),
                        text=m[0],
                        alternatives=[x for x in options if x != m[0]],
                    )
                )
            )
        result = v.TranscriptionResultV3(
            schema_version="3.0",
            text=sentence,
            elapsed_ms=int((time.monotonic() - start) * 1000),
            highlights=highlights,
        )
        async with self.engine.begin() as db:
            # Offline operations do not reserve funds. Serialize their replay check and
            # receipt in this single transaction, including deterministic test frames.
            mutation = recording_call or request
            if not live_audio:
                try:
                    prior = await replay(db, mutation, v.TranscriptionResultV3)
                except ApplicationError as error:
                    if recording_call is None or error.code != ErrorCode.IDEMPOTENCY_MISMATCH:
                        raise
                    if await replay(db, request, v.TranscriptionResultV3):
                        raise ApplicationError(
                            ErrorCode.RIGHTS_BLOCKED, "AUDIO_EXPORT_DISABLED"
                        ) from None
                    raise
                if prior:
                    return prior
            return await receipt(db, mutation, result)


def _audio_price() -> Decimal:
    try:
        price = Decimal(os.getenv("V3_OPENAI_AUDIO_PER_MINUTE", "0.006"))
        if not price.is_finite() or price <= 0:
            raise ValueError
    except (InvalidOperation, ValueError) as exc:
        raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "AUDIO_PRICE_UNAVAILABLE") from exc
    return price


def _token_charge(model: str, audio: int, text: int, output: int) -> Decimal:
    if any(type(n) is not int or n < 0 for n in (audio, text, output)):
        raise ValueError("invalid transcription usage")
    units = audio * 3 + text * Decimal("1.25") + output * 5
    return units * (1 if model.startswith("gpt-4o-mini-transcribe") else 2) / 1_000_000


def _audio_file(audio: bytes) -> tuple[str, bytes, str]:
    if audio.startswith(b"ID3") or (
        len(audio) >= 2 and audio[0] == 255 and audio[1] & 0xE0 == 0xE0
    ):
        return "voice.mp3", audio, "audio/mpeg"
    if audio[4:8] == b"ftyp":
        return "voice.mp4", audio, "audio/mp4"
    if audio.startswith(b"OggS"):
        return "voice.ogg", audio, "audio/ogg"
    if audio.startswith(b"RIFF") and audio[8:12] == b"WAVE":
        return "voice.wav", audio, "audio/wav"
    return "voice.webm", audio, "audio/webm"


async def _transcript(
    budget: BudgetRepository,
    charge: StandaloneCharge,
    principal: v.V3PersonaSummary,
    token: str,
    price: Decimal,
    audio: bytes,
    model: str,
) -> str:
    # Reservation committed before the provider call. A network timeout, malformed usage
    # or cancelled request leaves the complete reservation on hold for reconciliation.
    actual: Decimal | None = Decimal(0)
    try:
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            if not (
                await current(budget.engine, principal)
            ).permissions.allow_external_model_export:
                raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "AUDIO_EXPORT_DISABLED")
            actual = None
            async with asyncio.timeout(30):
                response = await client.post(
                    "https://api.openai.com/v1/audio/transcriptions",
                    headers={"Authorization": "Bearer " + token},
                    data={"model": model, "response_format": "json"},
                    files={"file": _audio_file(audio)},
                )
            if response.status_code in {400, 401, 403, 413, 422, 429}:
                actual = Decimal(0)
            response.raise_for_status()
            result = response.json()
            usage = result["usage"]
            if usage["type"] == "tokens":
                inputs = usage["input_tokens"]
                details = usage.get("input_token_details", {})
                audio_tokens = details.get("audio_tokens", inputs)
                text_tokens = details.get("text_tokens", 0)
                cost = _token_charge(model, audio_tokens, text_tokens, usage["output_tokens"])
                if type(inputs) is not int or audio_tokens + text_tokens != inputs:
                    raise ValueError
            elif usage["type"] == "duration" and type(usage["seconds"]) in (int, float):
                seconds = Decimal(str(usage["seconds"]))
                if not seconds.is_finite() or seconds <= 0:
                    raise ValueError
                cost = price * seconds / 60
            else:
                raise ValueError
            actual = cost
            sentence = result["text"]
            if not isinstance(sentence, str) or not sentence.strip():
                raise ValueError
            if not (
                await current(budget.engine, principal)
            ).permissions.allow_external_model_export:
                raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "AUDIO_EXPORT_DISABLED")
            return sentence
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        actual = Decimal(0)
        raise ApplicationError(ErrorCode.DEPENDENCY_UNAVAILABLE, "TRANSCRIPTION_FAILED") from None
    except (
        httpx.HTTPError,
        OSError,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        InvalidOperation,
    ):
        raise ApplicationError(ErrorCode.DEPENDENCY_UNAVAILABLE, "TRANSCRIPTION_FAILED") from None
    finally:
        await asyncio.shield(budget.reconcile_standalone(charge, actual))
