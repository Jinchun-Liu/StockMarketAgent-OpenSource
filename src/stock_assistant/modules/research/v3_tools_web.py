"""Dev-only web research. Restrict outbound destinations before any network operation."""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from stock_assistant.contracts.research_v3 import MAX_FILE_BYTES
from stock_assistant.modules.research.web_fallback import enabled_web_domains

_lock = threading.Lock()
_last_fetch: dict[str, float] = {}


@dataclass(frozen=True)
class PublicPage:
    url: str
    primary_url: str
    known_at: datetime
    text: str
    body: bytes


def _allowed_host(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.username
        or parts.password
        or parts.port not in {None, 443}
        or parts.hostname not in enabled_web_domains()
        or "\\" in url
        or parts.hostname is None
    ):
        raise PermissionError("unapproved destination")
    return parts.hostname


class _ExtractPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.primary = ""
        self.content: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript", "template"}:
            self.hidden += 1
        if tag == "link" and dict(attrs).get("rel") == "canonical":
            self.primary = dict(attrs).get("href") or ""

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "template"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self.hidden and data.strip():
            self.content.append(data.strip())


def fetch_public_page(
    url: str,
    *,
    allow_web: bool,
    as_of: datetime | None = None,
    export: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> PublicPage:
    """A new fetch is never evidence for an earlier as-of. No current grant allows export."""
    if not allow_web or export:
        raise PermissionError("web or source export not granted")
    domain = _allowed_host(url)
    if as_of is not None and as_of < datetime.now(UTC):
        raise ValueError("historical research requires an archived page")
    with _lock:
        now = time.monotonic()
        if now - _last_fetch.get(domain, -1.0) < 1:
            raise ValueError("host rate limit exceeded")
        _last_fetch[domain] = now
    with httpx.Client(
        timeout=8, trust_env=False, follow_redirects=False, transport=transport
    ) as client:
        with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
            response.raise_for_status()
            if response.headers.get("Content-Encoding", "identity") != "identity":
                raise ValueError("compressed responses not accepted")
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                if len(data) + len(chunk) > MAX_FILE_BYTES or time.monotonic() - now > 12:
                    raise ValueError("response exceeds resource limits")
                data.extend(chunk)
            encoding = response.encoding or "utf-8"
    obtained = datetime.now(UTC)
    if as_of is not None and obtained > as_of:
        raise ValueError("acquired after cutoff")
    parser = _ExtractPage()
    if not data.startswith(b"%PDF"):
        parser.feed(data.decode(encoding, errors="replace"))
        parser.close()
    primary = urljoin(url, parser.primary)
    _allowed_host(primary)
    return PublicPage(url, primary, obtained, "\n".join(parser.content), bytes(data))


def primary_sources(
    pages: Iterable[PublicPage], *, as_of: datetime, allow_web: bool
) -> list[PublicPage]:
    """Prefer a retrieved primary; do not attribute a reprint to an unread source."""
    if not allow_web:
        raise PermissionError("web revoked")
    by_url = {}
    seen = set()
    for page in sorted(pages, key=lambda page: page.url != page.primary_url):
        if page.known_at > as_of:
            continue
        _allowed_host(page.url)
        _allowed_host(page.primary_url)
        digest = hashlib.sha256(page.text.encode() if page.text else page.body).digest()
        if page.primary_url in by_url or digest in seen:
            continue
        by_url[page.primary_url] = page
        seen.add(digest)
    return list(by_url.values())
