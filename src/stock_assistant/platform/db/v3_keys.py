"""Transactional access-key issuance, device rotation and session verification."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.contracts import research_v3 as v
from stock_assistant.platform.db.v3_transactions import one, rows, write

LIFETIME = timedelta(days=90)
_GRANTS = v.V3PermissionSet(
    schema_version="3.0",
    enabled_plugin_ids=list(v.PLUGIN_IDS),
    allow_raw_disclosure_text=True,
    allow_external_model_export=True,
    allow_governed_web=True,
)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _digest(secret: bytes, value: str) -> str:
    return hmac.new(secret, value.encode(), hashlib.sha256).hexdigest()


def _persona(row: RowMapping) -> v.V3PersonaSummary:
    return v.V3PersonaSummary(
        schema_version="3.0",
        actor_id=row["actor_id"],
        display_name=row["label"],
        permissions=row["permissions_json"],
    )


async def _reserve(
    db: AsyncConnection, owner: str, idem: str, fingerprint: str
) -> tuple[UUID, bool]:
    nonce = uuid4()
    result = await one(
        db,
        """INSERT INTO v3_outbox_messages
           (message_id,owner_actor_id,task_name,idempotency_key,payload_json,dispatched_at)
           VALUES(:nonce,:owner,'auth.receipt',:idem,
                  jsonb_build_object('hash',CAST(:hash AS text)),now())
           ON CONFLICT (owner_actor_id,task_name,idempotency_key)
           DO UPDATE SET dispatched_at=v3_outbox_messages.dispatched_at
           RETURNING message_id,payload_json""",
        nonce=nonce,
        owner=owner,
        idem=_hash(idem),
        hash=fingerprint,
    )
    if not hmac.compare_digest(result["payload_json"]["hash"], fingerprint):
        raise ApplicationError(ErrorCode.IDEMPOTENCY_MISMATCH, "Idempotency key already used")
    return result["message_id"], nonce == result["message_id"]


async def authenticate(engine: AsyncEngine, token: str) -> v.AuthStatusV3:
    async with engine.begin() as db:
        matches = await rows(
            db,
            """UPDATE v3_access_key_devices d SET last_seen_at=now()
               FROM v3_access_keys k WHERE d.key_id=k.key_id AND d.session_token_hash=:hash
               AND d.revoked_at IS NULL AND d.expires_at>now() AND k.status='active'
               AND (k.expires_at IS NULL OR k.expires_at>now())
               RETURNING k.actor_id,k.label,k.permissions_json,d.expires_at""",
            hash=_hash(token),
        )
    if not matches:
        raise ApplicationError(ErrorCode.UNAUTHENTICATED, "AUTH_KEY_REQUIRED")
    return v.AuthStatusV3(
        schema_version="3.0",
        auth_mode="access_key",
        authenticated=True,
        persona=_persona(matches[0]),
        device_bound_until=matches[0]["expires_at"],
    )


async def logout(engine: AsyncEngine, token: str) -> None:
    async with engine.begin() as db:
        await write(
            db,
            """UPDATE v3_access_key_devices SET revoked_at=now()
                         WHERE session_token_hash=:hash AND revoked_at IS NULL""",
            hash=_hash(token),
        )


async def login(
    engine: AsyncEngine, secret: bytes, body: v.AuthLoginRequestV3, idem: str
) -> tuple[v.AuthStatusV3, str]:
    digest = _digest(secret, body.access_key)
    device = _hash(body.device_id)
    name = (
        " ".join("".join(char for char in body.device_name if char.isprintable()).split())[:80]
        or "Browser"
    )
    async with engine.begin() as db:
        keys = await rows(
            db,
            """SELECT * FROM v3_access_keys WHERE key_hash=:hash AND status='active'
                                AND (expires_at IS NULL OR expires_at>now()) FOR UPDATE""",
            hash=digest,
        )
        if not hmac.compare_digest(keys[0]["key_hash"] if keys else "0" * 64, digest) or not keys:
            raise ApplicationError(ErrorCode.UNAUTHENTICATED, "AUTH_KEY_REQUIRED")
        key = keys[0]
        nonce, fresh = await _reserve(db, key["actor_id"], idem, _hash(device + name))
        token = _digest(secret, f"session:{nonce}")
        devices = await rows(
            db,
            """SELECT * FROM v3_access_key_devices WHERE key_id=:kid
                                  AND revoked_at IS NULL AND expires_at>now()
                                  ORDER BY bound_at,device_session_id FOR UPDATE""",
            kid=key["key_id"],
        )
        current = next((row for row in devices if row["device_id_hash"] == device), None)
        if not fresh:
            if not current or not hmac.compare_digest(current["session_token_hash"], _hash(token)):
                raise ApplicationError(ErrorCode.UNAUTHENTICATED, "AUTH_KEY_REQUIRED")
            expires = current["expires_at"]
        else:
            if current is None and len(devices) >= key["max_devices"]:
                if key["device_policy"] == "strict_lock":
                    raise ApplicationError(
                        ErrorCode.PERMISSION_DENIED,
                        "DEVICE_LIMIT_REACHED: 该密钥已绑定其他设备\uff0c"
                        "请联系管理员解绑后再在新设备登录",
                    )
                evicted = devices[: len(devices) - key["max_devices"] + 1]
                await write(
                    db,
                    """UPDATE v3_access_key_devices SET revoked_at=now()
                                 WHERE device_session_id=ANY(CAST(:ids AS uuid[]))""",
                    ids=[row["device_session_id"] for row in evicted],
                )
            session = await one(
                db,
                """INSERT INTO v3_access_key_devices
                (device_session_id,key_id,device_id_hash,session_token_hash,device_name,expires_at)
                VALUES(:sid,:kid,:device,:token,:name,now()+CAST(:lifetime AS interval))
                ON CONFLICT (device_session_id) DO UPDATE SET
                session_token_hash=excluded.session_token_hash,device_name=excluded.device_name,
                last_seen_at=now(),expires_at=excluded.expires_at RETURNING expires_at""",
                sid=current["device_session_id"] if current else uuid4(),
                kid=key["key_id"],
                device=device,
                token=_hash(token),
                name=name,
                lifetime=LIFETIME,
            )
            expires = session["expires_at"]
            await write(
                db,
                "UPDATE v3_access_keys SET last_used_at=now() WHERE key_id=:kid",
                kid=key["key_id"],
            )
        return v.AuthStatusV3(
            schema_version="3.0",
            auth_mode="access_key",
            authenticated=True,
            persona=_persona(key),
            device_bound_until=expires,
        ), token


async def _list(db: AsyncConnection) -> list[v.AccessKeySummaryV3]:
    records = await rows(
        db,
        """SELECT '3.0' AS schema_version,k.key_id,k.key_prefix,k.label,k.actor_id,k.status,
        k.max_devices,k.device_policy,k.created_at,k.expires_at,
        greatest(k.last_used_at,max(d.last_seen_at)) AS last_used_at,
        count(d.device_session_id) AS bound_device_count,
        coalesce(jsonb_agg(jsonb_build_object('schema_version','3.0',
            'device_name',d.device_name,'bound_at',d.bound_at,
            'last_seen_at',d.last_seen_at,'expires_at',d.expires_at) ORDER BY d.bound_at)
            FILTER (WHERE d.device_session_id IS NOT NULL),'[]') AS bound_devices
        FROM v3_access_keys k LEFT JOIN v3_access_key_devices d ON k.key_id=d.key_id
            AND d.revoked_at IS NULL AND d.expires_at>now() AND k.status='active'
            AND (k.expires_at IS NULL OR k.expires_at>now())
        GROUP BY k.key_id ORDER BY k.created_at DESC,k.key_id""",
    )
    return [v.AccessKeySummaryV3.model_validate(row) for row in records]


async def manage(
    engine: AsyncEngine, secret: bytes, body: v.AdminKeyOperationRequestV3, idem: str
) -> v.AdminKeyOperationResultV3:
    issued = None
    async with engine.begin() as db:
        if body.action == "list":
            return v.AdminKeyOperationResultV3(schema_version="3.0", keys=await _list(db))
        _, fresh = await _reserve(db, "auth:admin", idem, _hash(body.model_dump_json()))
        if fresh and body.action == "create":
            key_id = uuid4()
            issued = "sma-key-" + secrets.token_urlsafe(24)
            await write(
                db,
                """INSERT INTO v3_access_keys
                (key_id,key_prefix,key_hash,label,actor_id,permissions_json,max_devices,device_policy,expires_at)
                VALUES(:kid,:prefix,:hash,:label,:actor,CAST(:grants AS jsonb),:maximum,:policy,
                       now()+CAST(:duration AS interval))""",
                kid=key_id,
                prefix="sma-k-" + issued[8:14],
                hash=_digest(secret, issued),
                label=body.label,
                actor=f"key:{key_id}",
                grants=_GRANTS.model_dump_json(),
                maximum=body.max_devices,
                policy=body.device_policy,
                duration=timedelta(days=body.expires_in_days) if body.expires_in_days else None,
            )
        elif fresh:
            await one(
                db,
                "SELECT key_id FROM v3_access_keys WHERE key_id=:kid FOR UPDATE",
                kid=body.key_id,
            )
            if body.action == "delete":
                await write(db, "DELETE FROM v3_access_keys WHERE key_id=:kid", kid=body.key_id)
            if body.action in ("activate", "revoke"):
                await write(
                    db,
                    "UPDATE v3_access_keys SET status=:status WHERE key_id=:kid",
                    kid=body.key_id,
                    status="active" if body.action == "activate" else "revoked",
                )
            if body.action in ("revoke", "unbind_devices"):
                await write(
                    db,
                    """UPDATE v3_access_key_devices SET revoked_at=now()
                                WHERE key_id=:kid AND revoked_at IS NULL""",
                    kid=body.key_id,
                )
        return v.AdminKeyOperationResultV3(
            schema_version="3.0", keys=await _list(db), issued_plaintext_key=issued
        )
