"""Read recording metadata in memory without decoding audio or opening external media."""

from collections.abc import Iterator
from decimal import Decimal
from io import BytesIO
from math import ceil, isfinite
from struct import unpack

from tinytag import TinyTag, TinyTagException

from stock_assistant.common.errors import ApplicationError, ErrorCode

MAX_SECONDS = 300
_CLUSTER = 0x1F43B675
_FRAME_PAD_NS = 60_000_000


def _unverified() -> ApplicationError:
    return ApplicationError(ErrorCode.UNPROCESSABLE, "AUDIO_DURATION_UNVERIFIED")


def _elements(data: memoryview, *, clusters_only: bool = False) -> Iterator[tuple[int, memoryview]]:
    """Walk EBML elements, optionally entering even unknown-size MediaRecorder clusters."""
    offset = 0
    cluster_end = 0
    while offset < len(data):
        inside_cluster = offset < cluster_end
        width = 9 - data[offset].bit_length()
        if width > 4 or offset + width >= len(data):
            raise _unverified()
        tag = int.from_bytes(data[offset : offset + width])
        offset += width
        width = 9 - data[offset].bit_length()
        if width > 8 or offset + width > len(data):
            raise _unverified()
        mask = (1 << (7 * width)) - 1
        length = int.from_bytes(data[offset : offset + width]) & mask
        offset += width
        if length == mask and tag not in (0x18538067, _CLUSTER):
            raise _unverified()
        end = len(data) if length == mask else offset + length
        if end > len(data):
            raise _unverified()
        if clusters_only and tag == _CLUSTER:
            cluster_end = end
            yield tag, data[offset:end]
            continue
        if inside_cluster and end > cluster_end:
            raise _unverified()
        if not clusters_only or inside_cluster:
            yield tag, data[offset:end]
        offset = end


def _cluster_seconds(segment: memoryview, scale: int) -> float | None:
    timestamp = None
    latest = -1
    for tag, value in _elements(segment, clusters_only=True):
        if tag == _CLUSTER:
            timestamp = None
        elif tag == 0xE7:
            if not 1 <= len(value) <= 8:
                raise _unverified()
            timestamp = int.from_bytes(value)
        elif tag == 0xA3:
            if timestamp is None or not value:
                raise _unverified()
            track_width = 9 - value[0].bit_length()
            if track_width > 8 or len(value) < track_width + 4:
                raise _unverified()
            if int.from_bytes(value[:track_width]) == 1 << (7 * track_width):
                raise _unverified()
            relative = int.from_bytes(value[track_width : track_width + 2], signed=True)
            latest = max(latest, timestamp + relative)
    if latest < 0:
        return None
    return (latest * scale + _FRAME_PAD_NS) / 1_000_000_000


def _webm_seconds(data: bytes) -> float | None:
    segment = next((value for tag, value in _elements(memoryview(data)) if tag == 0x18538067), None)
    if segment is None:
        return None
    info = next((value for tag, value in _elements(segment) if tag == 0x1549A966), memoryview(b""))
    scale = 1_000_000
    ticks = 0.0
    for tag, value in _elements(info):
        if tag == 0x2AD7B1:
            if not 1 <= len(value) <= 8:
                raise _unverified()
            scale = int.from_bytes(value)
        elif tag == 0x4489 and len(value) in (4, 8):
            ticks = unpack(">f" if len(value) == 4 else ">d", value)[0]
    if not scale or not isfinite(ticks):
        return None
    if ticks <= 0:
        return _cluster_seconds(segment, scale)
    return ticks * scale / 1_000_000_000


def billable_seconds(data: bytes, declared: Decimal) -> int:
    if data.startswith(b"\x1aE\xdf\xa3"):
        parsed = _webm_seconds(data)
    else:
        try:
            parsed = TinyTag.get(file_obj=BytesIO(data), tags=False).duration
        except TinyTagException:
            parsed = None
    if parsed is None or not isfinite(parsed) or parsed <= 0:
        raise _unverified()
    if parsed > MAX_SECONDS or declared > MAX_SECONDS:
        raise ApplicationError(ErrorCode.UNPROCESSABLE, "AUDIO_DURATION_EXCEEDED")
    return max(1, ceil(declared), ceil(parsed))
