"""Policy and metadata for provider-hosted search. Never fetch a cited URL."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from stock_assistant.config.yaml_config import load_versioned_config
from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.finance_math import key

HISTORICAL = "历史截点回放未启用实时网页搜索\uff0c以防引入截点后未来信息"


def historical(request: v.ResearchRequestCreateV3) -> bool:
    return request.as_of is not None and request.as_of < datetime.now(UTC) - timedelta(minutes=5)


def permitted(mode: str, request: v.ResearchRequestCreateV3, p: v.V3PermissionSet) -> bool:
    return (
        mode == "live_astra"
        and p.allow_external_model_export
        and p.allow_governed_web
        and "governed-web" in p.enabled_plugin_ids
        and (
            request.source_policy == "authorized_all"
            or (request.source_policy == "custom" and "governed-web" in request.allowed_sources)
        )
    )


def rights_ref() -> str:
    rows = load_versioned_config("configs/sources.yaml").data["sources"]
    row = next(x for x in rows if x["id"] == "governed-web")
    rights = row["data_rights"]
    if not (
        row["enabled"]
        and row["dev_live"]["release_tier"] == "dev_only"
        and rights["cache_allowed"] == "allowlisted_metadata_only"
        and not rights["expiry"]
        and {"fetch", "retain", "display", "ai_use"} <= set(rights["permitted_operations"])
    ):
        return ""
    return sha256(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest()


@dataclass(frozen=True)
class Citation:
    url: str
    title: str
    call: str
    number: int
    start: int
    end: int
    excerpt: str = ""

    @property
    def id(self) -> UUID:
        return UUID(key("governed-web", self.url, self.title))


def citation(annotation: object, text: str, call: str, number: int) -> Citation | None:
    if not isinstance(annotation, dict) or annotation.get("type") != "url_citation":
        return None
    url, title = annotation.get("url"), annotation.get("title")
    start, end = annotation.get("start_index"), annotation.get("end_index")
    if (
        not isinstance(url, str)
        or not isinstance(title, str)
        or not title.strip()
        or len(url) > 2048
        or not url.startswith("https://")
        or re.search(r"[\s\\\x00-\x1f\x7f]", url)
        or re.search(r"[\x00-\x1f\x7f]", title)
        or type(start) is not int
        or type(end) is not int
        or not 0 <= start <= end <= len(text)
    ):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.username is not None or parts.port not in (None, 443):
            return None
    except ValueError:
        return None
    if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host):
        return None
    if any(
        host == suffix or host.endswith("." + suffix)
        for suffix in (
            "localhost",
            "local",
            "internal",
            "lan",
            "home",
            "corp",
            "onion",
            "invalid",
            "test",
            "example",
            "localdomain",
            "nip.io",
            "sslip.io",
            "lvh.me",
            "localtest.me",
            "metadata.google.internal",
            "eastmoney.com",
            "xueqiu.com",
            "reddit.com",
            "weibo.com",
            "twitter.com",
            "x.com",
        )
    ):
        return None
    clean_url = urlunsplit(("https", host, parts.path, "", ""))
    return Citation(clean_url, title.strip()[:512], call, number, start, end)
