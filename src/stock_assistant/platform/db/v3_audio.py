"""Read recording metadata in memory without decoding audio or opening external media."""

from collections.abc import Iterator
from decimal import Decimal
from io import BytesIO
from math import ceil, isfinite
from struct import unpack

from tinytag import TinyTag, TinyTagException

from stock_assistant.common.errors import ApplicationError, ErrorCode

MAX_SECONDS = 300


def _elements(data: memoryview) -> Iterator[tuple[int, memoryview]]:
    """Iterate EBML children, preserving ID markers and stripping size markers."""
    offset = 0
    while offset < len(data):
        width = 9 - data[offset].bit_length()
        if width > 4 or offset + width >= len(data):
            return
        tag = int.from_bytes(data[offset : offset + width])
        offset += width
        width = 9 - data[offset].bit_length()
        if width > 8 or offset + width > len(data):
            return
        mask = (1 << (7 * width)) - 1
        length = int.from_bytes(data[offset : offset + width]) & mask
        offset += width
        end = len(data) if length == mask else offset + length
        if end > len(data):
            return
        yield tag, data[offset:end]
        offset = end


def _webm_seconds(data: bytes) -> float | None:
    segment = next((value for tag, value in _elements(memoryview(data)) if tag == 0x18538067), None)
    if segment is None:
        return None
    info = next((value for tag, value in _elements(segment) if tag == 0x1549A966), None)
    if info is None:
        return None
    scale = 1_000_000
    ticks = 0.0
    for tag, value in _elements(info):
        if tag == 0x2AD7B1 and 1 <= len(value) <= 8:
            scale = int.from_bytes(value)
        elif tag == 0x4489 and len(value) in (4, 8):
            ticks = unpack(">f" if len(value) == 4 else ">d", value)[0]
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
        return MAX_SECONDS
    if parsed > MAX_SECONDS:
        raise ApplicationError(ErrorCode.UNPROCESSABLE, "AUDIO_DURATION_EXCEEDED")
    return min(MAX_SECONDS, max(ceil(declared), ceil(parsed), ceil(len(data) / 1000)))
