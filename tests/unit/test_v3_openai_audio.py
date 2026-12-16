"""Voice billing and export checks with a mock HTTP transport and an in-memory ledger."""

import asyncio
import base64
import wave
from decimal import Decimal
from io import BytesIO
from struct import pack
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
            audio_base64=base64.b64encode(mp4_recording()).decode(),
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


def mp4_recording() -> bytes:
    header = pack(">I4s4sI4s", 20, b"ftyp", b"M4A ", 0, b"isom")
    return header + pack(">I4sI4s12xII", 36, b"moov", 28, b"mvhd", 1000, 300_000)


def recording(seconds: int, rate: int = 8000) -> bytes:
    buffer = BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setparams((1, 1, rate, 0, "NONE", ""))
        stream.writeframes(bytes(seconds * rate))
    return buffer.getvalue()


def webm(seconds: float) -> bytes:
    return (
        bytes.fromhex("1a45dfa380 18538067ff 1549a96692 448988")
        + pack(">d", seconds * 500)
        + bytes.fromhex("2ad7b1831e8480")
    )


def cluster(timestamp: int, *relative: int, unknown_size: bool = False) -> bytes:
    payload = b"\xe7\x84" + pack(">I", timestamp)
    for ticks in relative:
        payload += b"\xa3\x86\x40\x81" + pack(">h", ticks) + b"\x80\xf8"
    size = 0xFF if unknown_size else 0x80 | len(payload)
    return bytes.fromhex("1f43b675") + bytes([size]) + payload


def browser_webm(*clusters: bytes) -> bytes:
    return bytes.fromhex("1a45dfa380 18538067ff 1549a96680") + b"".join(clusters)


def test_verified_duration_uses_media_time_and_declaration_not_file_size():
    assert voice.billable_seconds(recording(2), Decimal(1)) == 2
    assert voice.billable_seconds(webm(87.4), Decimal(1)) == 88
    assert voice.billable_seconds(webm(10), Decimal("91.2")) == 92
    assert voice.billable_seconds(webm(300), Decimal(1)) == 300
    assert voice.billable_seconds(browser_webm(cluster(0, 0)), Decimal(1)) == 1
    assert voice.billable_seconds(browser_webm(cluster(300_000, -60)), Decimal(1)) == 300
    assert voice.billable_seconds(webm(0) + cluster(1000, 0), Decimal(1)) == 3


async def test_browser_blocks_without_duration_use_latest_timestamp_and_frame_pad(
    audio, monkeypatch
):
    service, request, ledger, send = audio
    data = browser_webm(cluster(0, 0, unknown_size=True), cluster(12_000, -40, -1000))
    request.payload.audio_base64 = base64.b64encode(data).decode()
    monkeypatch.setenv("V3_OPENAI_AUDIO_PER_MINUTE", "0.60")
    send.return_value = httpx.Response(
        200, json={"text": "verified", "usage": {"type": "duration", "seconds": 12}}
    )
    assert (await service.transcribe(request)).text == "verified"
    assert ledger.reserve_standalone.await_args.args[2] == Decimal("0.13")
    send.assert_awaited_once()


@pytest.mark.parametrize(
    "data",
    [
        b"unknown",
        b"RIFF\x00\x00\x00\x00WAVE",
        webm(float("nan")),
        webm(0),
        browser_webm(cluster(1000)),
        browser_webm(cluster(1000, 0)[5:]),
        browser_webm(cluster(1000, 0)[:-1]),
        browser_webm(cluster(1000, 0), cluster(5000, 0)[:-1]),
    ],
)
async def test_unverified_live_audio_is_rejected_before_reservation_or_dispatch(audio, data):
    service, request, ledger, send = audio
    request.payload.audio_base64 = base64.b64encode(data).decode()
    with pytest.raises(ApplicationError, match="AUDIO_DURATION_UNVERIFIED") as error:
        await service.transcribe(request)
    assert error.value.code == ErrorCode.UNPROCESSABLE
    ledger.reserve_standalone.assert_not_awaited()
    send.assert_not_awaited()


def ogg_opus(seconds: int) -> bytes:
    def page(flags: int, granule: int, index: int, data: bytes) -> bytes:
        header = pack("<BBQIIIBB", 0, flags, granule, 1, index, 0, 1, len(data))
        return b"OggS" + header + data

    head = b"OpusHead" + pack("<BBHIhB", 1, 1, 0, 48000, 0, 0)
    return (
        page(2, 0, 0, head)
        + page(0, 0, 1, b"OpusTags" + bytes(8))
        + page(4, 48000 * seconds, 2, b"x")
    )


def mp3_xing(frames: int) -> bytes:
    frame = bytes.fromhex("fffb9000") + bytes(32)
    return frame + b"Xing" + pack(">III", 3, frames, frames * 417) + bytes(365)


@pytest.mark.parametrize(
    "data",
    [
        webm(300.1),
        browser_webm(cluster(299_000, 941)),
        recording(301, 800),
        ogg_opus(301),
        mp3_xing(12000),
    ],
    ids=["webm", "browser-webm", "wav", "ogg", "mp3"],
)
async def test_long_audio_is_rejected_before_reservation_or_dispatch(audio, data):
    service, request, ledger, send = audio
    request.payload.audio_base64 = base64.b64encode(data).decode()
    with pytest.raises(ApplicationError, match="AUDIO_DURATION_EXCEEDED") as error:
        await service.transcribe(request)
    assert error.value.code == ErrorCode.UNPROCESSABLE
    ledger.reserve_standalone.assert_not_awaited()
    send.assert_not_awaited()


async def test_low_declaration_cannot_reduce_reservation_and_confirmed_overrun_settles(
    audio, monkeypatch
):
    service, request, ledger, send = audio
    monkeypatch.setenv("V3_OPENAI_AUDIO_PER_MINUTE", "0.60")
    request.payload.audio_base64 = base64.b64encode(webm(78.1)).decode()
    send.return_value = httpx.Response(
        200, json={"text": "confirmed", "usage": {"type": "duration", "seconds": 310}}
    )
    await service.transcribe(request)
    _, charge, reserved = ledger.reserve_standalone.await_args.args
    assert reserved == Decimal("0.79")
    ledger.reconcile_standalone.assert_awaited_once_with(charge, Decimal("3.10"))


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
    assert mp4_recording() in post.content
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
    request.payload.audio_base64 = base64.b64encode(b"unverified").decode()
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
        (
            httpx.Response(200, json={"usage": {"type": "duration", "seconds": 301}}),
            Decimal(".0301"),
        ),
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
