"""Voice billing and export checks with a mock HTTP transport and an in-memory ledger."""

import asyncio
import base64
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from stock_assistant.common.errors import ApplicationError, ErrorCode
from stock_assistant.contracts import research_v3 as v
from stock_assistant.platform.db import v3_inputs as voice


@pytest.fixture
def audio(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    monkeypatch.setenv("V3_AUTH_MODE", "access_key")
    monkeypatch.setenv("ENABLE_V3_LOCAL_WORKBENCH", "false")
    for name in (
        "V3_ENABLE_AUDIO_EXPORT",
        "V3_ENABLE_PAID_AUDIO",
        "V3_OPENAI_AUDIO_PER_MINUTE",
        "V3_OPENAI_TRANSCRIBE_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    principal = v.V3PersonaSummary(
        schema_version="3.0",
        actor_id="user",
        display_name="User",
        permissions=v.V3PermissionSet(
            schema_version="3.0",
            allow_external_model_export=True,
            allow_raw_disclosure_text=False,
            allow_governed_web=False,
            enabled_plugin_ids=[],
        ),
    )
    request = v.ResearchCallV3(
        schema_version="3.0",
        principal=principal,
        request_id=uuid4(),
        correlation_id=uuid4(),
        idempotency_key="recording",
        payload=v.TranscriptionRequestV3(
            schema_version="3.0",
            audio_base64=base64.b64encode(b"0000ftypaudio").decode(),
            duration_seconds=Decimal(1),
        ),
    )
    service = voice.Inputs()
    service.engine = MagicMock()
    ledger = MagicMock(spec=voice.BudgetRepository)
    ledger.engine = service.engine
    monkeypatch.setattr(voice, "BudgetRepository", lambda engine: ledger)
    monkeypatch.setattr(voice, "current", AsyncMock(return_value=principal))
    monkeypatch.setattr(voice, "replay", AsyncMock(return_value=None))
    monkeypatch.setattr(voice, "receipt", AsyncMock(side_effect=lambda db, req, result: result))
    client = httpx.AsyncClient
    send = AsyncMock()

    def mocked_client(**kwargs):
        assert kwargs["trust_env"] is False
        return client(transport=httpx.MockTransport(send), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mocked_client)
    return service, request, ledger, send


async def test_access_key_audio_uses_default_model_and_provider_tokens(audio):
    service, request, ledger, send = audio
    usage = {
        "type": "tokens",
        "input_tokens": 102,
        "input_token_details": {"audio_tokens": 100, "text_tokens": 2},
        "output_tokens": 4,
        "total_tokens": 106,
    }
    send.return_value = httpx.Response(200, json={"text": "远川今年", "usage": usage})
    result = await service.transcribe(request)
    assert result.text == "远川今年" and result.highlights[0].text == "远川"
    send.assert_awaited_once()
    post = send.await_args.args[0]
    assert str(post.url) == "https://api.openai.com/v1/audio/transcriptions"
    assert b"gpt-4o-mini-transcribe" in post.content and b"audio/mp4" in post.content
    assert b"0000ftypaudio" in post.content
    _, charge, amount = ledger.reserve_standalone.await_args.args
    assert amount >= Decimal("0.0003225")
    ledger.reconcile_standalone.assert_awaited_once_with(charge, Decimal("0.0003225"))


async def test_audio_reserves_cap_then_settles_provider_duration(audio, monkeypatch):
    service, request, ledger, send = audio
    monkeypatch.setenv("V3_OPENAI_TRANSCRIBE_MODEL", "whisper-1")
    monkeypatch.setenv("V3_OPENAI_AUDIO_PER_MINUTE", "0.06")
    send.return_value = httpx.Response(
        200, json={"text": "远川今年", "usage": {"type": "duration", "seconds": 30.5}}
    )
    result = await service.transcribe(request)
    assert result.text == "远川今年"
    assert b"whisper-1" in send.await_args.args[0].content
    _, charge, amount = ledger.reserve_standalone.await_args.args
    assert amount == Decimal("0.30")
    ledger.reconcile_standalone.assert_awaited_once_with(charge, Decimal("0.0305"))


@pytest.mark.parametrize("key", [None, " ", "denied"])
async def test_missing_key_or_denied_grant_is_labeled_offline(audio, monkeypatch, key):
    service, request, ledger, send = audio
    if key is None:
        monkeypatch.delenv("OPENAI_API_KEY")
    elif key == "denied":
        request.principal.permissions.allow_external_model_export = False
    else:
        monkeypatch.setenv("OPENAI_API_KEY", key)
    result = await service.transcribe(request)
    assert "离线" in result.text and "未识别录音内容" in result.text
    ledger.reserve_standalone.assert_not_awaited()
    send.assert_not_awaited()


@pytest.mark.parametrize("value", ["", "NaN", "0"])
async def test_invalid_rate_does_not_substitute_demo_text(audio, monkeypatch, value):
    service, request, ledger, send = audio
    monkeypatch.setenv("V3_OPENAI_AUDIO_PER_MINUTE", value)
    with pytest.raises(ApplicationError) as error:
        await service.transcribe(request)
    assert error.value.code == ErrorCode.RIGHTS_BLOCKED
    ledger.reserve_standalone.assert_not_awaited()
    send.assert_not_awaited()


@pytest.mark.parametrize(
    ("response", "actual"),
    [
        (httpx.Response(429), Decimal(0)),
        (httpx.ConnectTimeout("unsent"), Decimal(0)),
        (httpx.ReadTimeout("unknown"), None),
        (httpx.Response(503), None),
        (httpx.Response(200, json={"text": "missing usage"}), None),
        (httpx.Response(200, json={"usage": {"type": "duration", "seconds": True}}), None),
        (httpx.Response(200, json={"usage": {"type": "duration", "seconds": 301}}), None),
        (httpx.Response(200, json={"usage": {"type": "duration", "seconds": 20}}), Decimal(".002")),
    ],
)
async def test_audio_reconciles_once_without_retry(audio, response, actual):
    service, request, ledger, send = audio
    if isinstance(response, Exception):
        send.side_effect = response
    else:
        send.return_value = response
    with pytest.raises(ApplicationError, match="TRANSCRIPTION_FAILED"):
        await service.transcribe(request)
    send.assert_awaited_once()
    charge = ledger.reserve_standalone.await_args.args[1]
    ledger.reconcile_standalone.assert_awaited_once_with(charge, actual)


async def test_cancelled_audio_holds_and_propagates(audio):
    service, request, ledger, send = audio
    send.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await service.transcribe(request)
    charge = ledger.reserve_standalone.await_args.args[1]
    ledger.reconcile_standalone.assert_awaited_once_with(charge, None)


async def test_revocation_before_upload_releases_reservation(audio):
    service, request, ledger, send = audio
    revoked = request.principal.model_copy(deep=True)
    revoked.permissions.allow_external_model_export = False
    voice.current.side_effect = [request.principal, revoked]
    with pytest.raises(ApplicationError, match="AUDIO_EXPORT_DISABLED"):
        await service.transcribe(request)
    send.assert_not_awaited()
    charge = ledger.reserve_standalone.await_args.args[1]
    ledger.reconcile_standalone.assert_awaited_once_with(charge, Decimal(0))


@pytest.mark.parametrize("same_recording", [True, False])
async def test_revoked_replay_distinguishes_paid_receipt_from_key_collision(audio, same_recording):
    service, request, ledger, send = audio
    request.principal.permissions.allow_external_model_export = False
    mismatch = ApplicationError(ErrorCode.IDEMPOTENCY_MISMATCH, "used")
    voice.replay.side_effect = [mismatch, MagicMock() if same_recording else mismatch]
    with pytest.raises(ApplicationError) as error:
        await service.transcribe(request)
    assert error.value.code == (
        ErrorCode.RIGHTS_BLOCKED if same_recording else ErrorCode.IDEMPOTENCY_MISMATCH
    )
    assert voice.replay.await_args.args[1] is request
    voice.receipt.assert_not_awaited()
    ledger.reserve_standalone.assert_not_awaited()
    send.assert_not_awaited()
