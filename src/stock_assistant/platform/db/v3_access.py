"""Owner preferences, shared by HTTP and workers using the frozen 0022 schema."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.contracts import research_v3 as v


def identity(owner: str, kind: str, key: str | None) -> UUID:
    return uuid5(NAMESPACE_URL, json.dumps(["sma-v3", owner, kind, key]))


def missing() -> ApplicationError:
    return ApplicationError(ErrorCode.NOT_FOUND, "RESOURCE_NOT_FOUND")


def require(grants: v.V3PermissionSet, plugin: v.PluginIdV3) -> None:
    if plugin not in grants.enabled_plugin_ids:
        raise ApplicationError(ErrorCode.PERMISSION_DENIED, "PLUGIN_DISABLED")


def intersection(a: v.V3PermissionSet, b: v.V3PermissionSet) -> v.V3PermissionSet:
    return v.V3PermissionSet(
        schema_version="3.0",
        allow_governed_web=a.allow_governed_web and b.allow_governed_web,
        allow_external_model_export=a.allow_external_model_export and b.allow_external_model_export,
        allow_raw_disclosure_text=a.allow_raw_disclosure_text and b.allow_raw_disclosure_text,
        enabled_plugin_ids=[p for p in a.enabled_plugin_ids if p in b.enabled_plugin_ids],
    )


async def preferences(c: AsyncConnection, owner: str) -> dict[str, Any]:
    # The reserved UUID is excluded from all user template CRUD, including direct ID lookups.
    data = await c.scalar(
        text(
            """
                SELECT preferences_json FROM v3_research_templates WHERE owner_actor_id=:owner
                AND template_id=:id
                """
        ),
        {"owner": owner, "id": identity(owner, "access", None)},
    )
    return dict(data or {})


async def current(engine: AsyncEngine, principal: v.V3PersonaSummary) -> v.V3PersonaSummary:
    async with engine.connect() as c:
        data = await preferences(c, principal.actor_id)
    if not data:
        return principal
    perms = intersection(
        principal.permissions, v.V3PermissionSet.model_validate(data["permissions"])
    )
    return principal.model_copy(update={"permissions": perms})


async def change_permissions(
    engine: AsyncEngine,
    principal: v.V3PersonaSummary,
    grants: v.V3PermissionSet,
    body: v.V3PermissionPatchRequest | v.PluginChangeV3,
    key: str,
) -> v.V3PermissionSet:
    owner = principal.actor_id
    async with engine.begin() as c:
        await c.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:owner,17))"), {"owner": owner}
        )
        data = await preferences(c, owner)
        replays = data.get("replays", {})
        digest = hashlib.sha256(key.encode()).hexdigest()
        fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
        if digest in replays:
            saved = replays[digest]
            if saved[0] != fingerprint:
                raise ApplicationError(ErrorCode.IDEMPOTENCY_MISMATCH, "PERMISSION_KEY_REUSED")
            return v.V3PermissionSet.model_validate(saved[1])
        before = (
            intersection(grants, v.V3PermissionSet.model_validate(data["permissions"]))
            if data
            else principal.permissions
        )
        if isinstance(body, v.PluginChangeV3):
            plugins = set(before.enabled_plugin_ids)
            if body.body.enabled:
                plugins.add(body.plugin_id)
            else:
                plugins.discard(body.plugin_id)
            updated = before.model_copy(update={"enabled_plugin_ids": sorted(plugins)})
        else:
            updated = v.V3PermissionSet.model_validate(
                before.model_dump() | body.model_dump(exclude_none=True)
            )
        if intersection(updated, grants) != updated:
            raise ApplicationError(ErrorCode.PERMISSION_DENIED, "PERMISSION_GRANT_DENIED")
        value = updated.model_dump(mode="json")
        replays[digest] = [fingerprint, value]
        await c.execute(
            text("""
                INSERT INTO
                v3_research_templates(template_id,owner_actor_id,name,preferences_json) VALUES
                (:id,:owner,'@permissions',cast(:value as jsonb)) ON CONFLICT(template_id) DO
                UPDATE SET preferences_json=excluded.preferences_json,updated_at=now() WHERE
                v3_research_templates.owner_actor_id=excluded.owner_actor_id
                """),
            {
                "id": identity(owner, "access", None),
                "owner": owner,
                "value": json.dumps({"permissions": value, "replays": replays}),
            },
        )
        return updated


async def session_access(
    engine: AsyncEngine, principal: v.V3PersonaSummary, sid: UUID
) -> v.V3PermissionSet:
    principal = await current(engine, principal)
    async with engine.connect() as c:
        row = (
            await c.execute(
                text("""
                    SELECT permission_snapshot_json,request_json,
                    (SELECT source_plan_json->>'market_rights' FROM v3_finance_runs r
                     WHERE r.owner_actor_id=s.owner_actor_id AND r.session_id=s.session_id)
                    AS market_rights FROM v3_research_sessions s
                    WHERE owner_actor_id=:o AND session_id=:id AND deleted_at IS NULL AND
                    expires_at>now() AND NOT EXISTS(SELECT FROM v3_deletion_tombstones t WHERE
                    t.owner_actor_id=s.owner_actor_id AND t.resource_id=s.session_id)
                    """),
                {"o": principal.actor_id, "id": sid},
            )
        ).first()
        if not row:
            raise missing()
        snapshot = row.permission_snapshot_json
        effective = intersection(
            v.V3PermissionSet.model_validate(snapshot.get("permissions", snapshot)),
            principal.permissions,
        )
        req = v.ResearchRequestCreateV3.model_validate(row.request_json)
        if row.market_rights:
            from stock_assistant.platform.sources import us_eod_market

            require(effective, "financials-market")
            if row.market_rights != us_eod_market.rights_ref():
                raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "Market rights changed")
        web_rights = await c.scalars(
            text("""SELECT DISTINCT rights_ref FROM v3_web_citations
                    WHERE owner_actor_id=:o AND session_id=:s"""),
            {"o": principal.actor_id, "s": sid},
        )
        stored = set(web_rights)
        if stored:
            from stock_assistant.platform.llm.v3_web import permitted, rights_ref

            rights = rights_ref()
            if not rights or not permitted("live_astra", req, effective) or stored != {rights}:
                raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "WEB_DENIED")
        if req.material_refs:
            require(effective, "material-reader")
            kinds = await c.scalars(
                text(
                    """
                        SELECT kind FROM v3_user_materials WHERE owner_actor_id=:o AND
                        material_id=ANY(:ids) AND deleted_at IS NULL AND expires_at>now()
                        """
                ),
                {"o": principal.actor_id, "ids": req.material_refs},
            )
            available = list(kinds)
            if len(available) != len(req.material_refs):
                raise missing()
            if "public_url" in available:
                require(effective, "governed-web")
                if not effective.allow_governed_web:
                    raise ApplicationError(ErrorCode.RIGHTS_BLOCKED, "WEB_DENIED")
        if req.source_policy == "custom" and "behavior-pressure" in req.allowed_sources:
            require(effective, "financials-market")
        market_only = req.source_policy == "custom" and set(req.allowed_sources) <= {
            "financials-market",
            "us-eod-market",
            "governed-web",
            "behavior-pressure",
        }
        if req.source_policy != "attachments_only" and not market_only:
            require(effective, "filings-disclosures")
        return effective
