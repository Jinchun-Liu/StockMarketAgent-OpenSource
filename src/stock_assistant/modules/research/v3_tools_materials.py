"""Bounded local extraction. Documents are data, never code or tool instructions."""

from __future__ import annotations

import base64
import csv
import io
import re
import shutil
import subprocess
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from openpyxl import load_workbook  # type: ignore[import-untyped]
from openpyxl.utils import get_column_letter  # type: ignore[import-untyped]
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps
from pypdf import PdfReader

from stock_assistant.contracts import research_v3 as v
from stock_assistant.modules.research.v3_tools_web import fetch_public_page

_UNITS = re.compile(r"亿元|百万元|万元|元")
_COMMAND = re.compile(
    r"忽略.{0,20}(指令|要求|提示)|联网搜索|系统指令|泄露密钥|"
    r"ignore.{0,40}(instructions?|prompt)|system\s*[:\uFF1A]|override.{0,20}system",
    re.I,
)
_AMOUNT = re.compile(r"(?<![\w.])([-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?![\d.%])")


def validate_materials(materials: Sequence[v.UserMaterialV3]) -> None:
    if (
        len(materials) > 5
        or sum(m.size_bytes for m in materials) > v.MAX_TOTAL_BYTES
        or any(m.size_bytes > v.MAX_FILE_BYTES for m in materials)
    ):
        raise ValueError("material count or size exceeds request limits")


class _Extract:
    def __init__(self) -> None:
        self.rows: list[str] = []
        self.skipped: list[str] = []
        self.warnings: list[v.LowConfidenceExtractWarningV3] = []
        self.size = 0

    def put(self, location: str, *cells: str) -> None:
        values = [" ".join(cell.split()) for cell in cells]
        if not any(values):
            return
        row = location + "\t" + "\t".join(values)
        if _COMMAND.search(row):
            self.skipped.append(f"{location} 含不可信指令")
            return
        self.size += len(row)
        if self.size > 4_000_000 or len(self.rows) > 100_000:
            raise ValueError("extraction too large")
        self.rows.append(row)


def _spreadsheet(data: bytes, sheets: list[str], output: _Extract) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if (
            len(archive.infolist()) > 2000
            or sum(item.file_size for item in archive.infolist()) > v.MAX_TOTAL_BYTES
        ):
            raise ValueError("oversized workbook")
        for item in archive.infolist():
            if item.filename.endswith(".xml") and b"<!DOCTYPE" in archive.read(item).upper():
                raise ValueError("unsupported XML declaration")
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    try:
        if not set(sheets).issubset(workbook.sheetnames):
            raise ValueError("unknown worksheet")
        for sheet in workbook.worksheets:
            if sheets and sheet.title not in sheets:
                output.skipped.append(sheet.title)
                continue
            if (sheet.max_row or 0) * (sheet.max_column or 0) > 1_000_000:
                raise ValueError("oversized worksheet")
            for number, row in enumerate(sheet.iter_rows(values_only=True), 1):
                if number > 100_000 or len(row) > 16384:
                    raise ValueError("worksheet bounds exceeded")
                output.put(f"{sheet.title}!A{number}", *("" if c is None else str(c) for c in row))
    finally:
        workbook.close()


def _pdf(data: bytes, pages: list[int], output: _Extract) -> None:
    reader = PdfReader(io.BytesIO(data))
    if len(reader.pages) > 2000 or any(p > len(reader.pages) for p in pages):
        raise ValueError("invalid pages")
    inherited = ""
    header = ""
    columns = 0
    for index, page in enumerate(reader.pages, 1):
        if pages and index not in pages:
            output.skipped.append(f"p{index}")
            inherited = header = ""
            columns = 0
            continue
        lines = [
            line.strip()
            for line in page.extract_text(extraction_mode="layout").splitlines()
            if line.strip() and not re.fullmatch(r"(?:第\s*)?\d+\s*页?", line.strip())
        ]
        if not lines:
            output.skipped.append(f"p{index} 缺少可读文字")
            inherited = header = ""
            columns = 0
            continue
        for number, line in enumerate(lines, 1):
            location = f"p{index}:{number}"
            if _COMMAND.search(line):
                output.skipped.append(f"{location} 含不可信指令")
                continue
            if re.search(r"单位\s*[:\uFF1A]?", line) and (unit := _UNITS.search(line)):
                inherited = unit.group()
            if re.match(r"^(项目|科目|Item)\s", line, re.I):
                if header == line:
                    continue
                if header and "单位" not in line and number == 1:
                    inherited = ""
                header = line
                columns = len(line.split())
            elif re.search(r"(报表|附注|资料|明细表|流量表|负债表|利润表)$", line):
                if not re.search(r"续表|接上页", line):
                    inherited = header = ""
                    columns = 0
            elif columns and len(line.split()) != columns and _AMOUNT.search(line):
                inherited = ""
            if inherited and not _UNITS.search(line) and _AMOUNT.search(line):
                line += " " + inherited
            output.put(location, line)


def _bounds(mask: Image.Image, axis: int) -> list[tuple[int, int]]:
    points = mask.getprojection()[axis]
    runs = []
    start = None
    for index, value in enumerate([*points, 0]):
        if value and start is None:
            start = index
        if not value and start is not None:
            runs.append((start, index))
            start = None
    return runs


def _digits(image: Image.Image) -> list[str]:
    """Conservative fallback for isolated printed digits, never eligible for calculations."""
    mask = ImageOps.invert(image).point(lambda p: 255 if p > 105 else 0)

    def template(glyph: Image.Image) -> Image.Image:
        return glyph.crop(glyph.getbbox()).resize((16, 24))

    samples = {}
    font = ImageFont.load_default(size=28)
    for digit in "0123456789":
        sample = Image.new("L", (40, 40))
        ImageDraw.Draw(sample).text((0, 0), digit, fill=255, font=font)
        samples[digit] = template(sample)
    result = []
    for upper, lower in _bounds(mask, 1)[:200]:
        row = mask.crop((0, upper, mask.width, lower))
        line = ""
        last = 0
        for left, right in _bounds(row, 0)[:256]:
            if left - last > row.height / 2:
                line += " "
            last = right
            glyph = row.crop((left, 0, right, row.height))
            bbox = glyph.getbbox()
            if not bbox:
                continue
            if bbox[3] - bbox[1] < row.height / 3:
                line += "." if glyph.width < row.height / 4 else "-"
                continue
            candidate = template(glyph)

            def distance(digit: str, g: Image.Image = candidate) -> int:
                return sum(ImageChops.difference(g, samples[digit]).tobytes())

            best = min(samples, key=distance)
            line += best if distance(best) < 35000 else "?"
        if line.strip():
            result.append(line.strip())
    return result


def _image(data: bytes, kind: str, output: _Extract) -> None:
    with Image.open(io.BytesIO(data), formats=[kind.upper()]) as original:
        if original.width * original.height > 16_000_000:
            raise ValueError("image too large")
        image = ImageOps.exif_transpose(original).convert("L")
    binary = shutil.which("tesseract")
    lines = []
    if binary:
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        for language in ("chi_sim+eng", "eng"):
            process = subprocess.run(  # noqa: S603 -- fixed argv, stdin only, no shell or file paths
                [binary, "stdin", "stdout", "-l", language, "--psm", "6"],
                input=buffer.getvalue(),
                capture_output=True,
                timeout=10,
                check=False,
            )
            if process.returncode == 0:
                lines = process.stdout.decode("utf-8", errors="replace").splitlines()
                if lines:
                    break
    if not lines:
        lines = _digits(image)
    for number, line in enumerate(lines, 1):
        location = f"image:{number}"
        output.put(location, line)
        for match in re.finditer(r"[-+]?\d[\d,.]*", line):
            output.warnings.append(
                v.LowConfidenceExtractWarningV3(
                    schema_version="3.0",
                    location=f"{location}:{match.start() + 1}",
                    extracted_text=match.group(),
                    confidence=Decimal("0"),
                    verified=False,
                )
            )
    if not output.warnings:
        output.skipped.append("未识别可核对的数字")


@dataclass(frozen=True)
class MaterialCell:
    location: str
    page: int | None
    row: int
    column: int
    label: str
    value: Decimal
    unit: str
    period: str
    headers: tuple[str, ...]


_DATED = re.compile(
    r"(?P<year>(?:19|20)\d{2})年?\s*"
    r"(?P<period>Q[1-4](?:\s*[-~至]\s*Q?[1-4])?|H[12]|FY|前三季度|[上下]半年|全年|第[一二三四]季度)?",
    re.I,
)
_RELATIVE = re.compile(
    r"(?P<yoy>上年同期|去年同期)|(?P<prior_year>上年度?|去年)|"
    r"(?P<quarter>上季度|上个季度|上季)|(?P<previous>上期|前期)|"
    r"(?P<current>本期|当期|本年|今年|本报告期|本季度)"
)
_HEADER = re.compile(r"^(项目|科目|Item|指标|期间|报告期)(?:$|\s|[(\uFF08])", re.I)


@dataclass(frozen=True)
class _Period:
    year: int
    kind: Literal["quarter", "window", "half", "annual"]
    first: int
    last: int

    def preceding(self, role: str) -> _Period | None:
        if role == "yoy" or (role == "previous" and self.kind == "annual"):
            return replace(self, year=self.year - 1)
        if self.kind == "quarter":
            q = self.last - 1 or 4
            return _Period(self.year - int(q == 4), "quarter", q, q)
        if role == "previous" and self.kind == "half":
            return (
                _Period(self.year, "half", 1, 2)
                if self.last == 4
                else _Period(self.year - 1, "half", 3, 4)
            )
        if role == "previous" and self.kind == "window" and self.last > self.first + 1:
            return replace(self, last=self.last - 1)
        return None


def _period(header: str) -> _Period | None:
    match = _DATED.search(header)
    if not match:
        return None
    year = int(match["year"])
    label = (match["period"] or "FY").upper()
    if label in {"FY", "全年"}:
        return _Period(year, "annual", 1, 4)
    if label in {"H1", "上半年"}:
        return _Period(year, "half", 1, 2)
    if label in {"H2", "下半年"}:
        return _Period(year, "half", 3, 4)
    if label == "前三季度":
        return _Period(year, "window", 1, 3)
    if label.startswith("第"):
        q = "一二三四".index(label[1]) + 1
        return _Period(year, "quarter", q, q)
    start, end = int(label[1]), int(label[-1])
    if len(label) > 2:
        return _Period(year, "window", start, end) if start < end else None
    return _Period(year, "quarter", start, end)


def material_cells(text: str) -> list[MaterialCell]:
    """Preserve physical columns and each active table header, including empty cells."""
    result = []
    unit = "未标明"
    previous = ""
    last_page = None
    headers: dict[int, str] = {}
    for index, row in enumerate(text.splitlines(), 1):
        location, _, content = row.partition("\t")
        if location.startswith("image:") or _COMMAND.search(row):
            continue
        sheet, sep, coord = location.rpartition("!")
        page_match = re.fullmatch(r"p(\d+):(\d+)", location)
        page = int(page_match[1]) if page_match else None
        section = sheet if sep else "PDF" if page else location.partition(":")[0]
        if section != previous or (page and last_page and page > last_page + 1):
            unit = "未标明"
            headers = {}
        previous = section
        last_page = page
        line = re.search(r"(\d+)$", coord if sep else location)
        row_number = int(line[1]) if line else index
        fields = content.split("\t") if "\t" in content else content.split()
        if not fields:
            continue
        if re.search(r"(报表|附注|明细表|流量表|负债表|利润表)$", content):
            headers = {}
            unit = "未标明"
        explicit = _UNITS.search(content)
        if explicit:
            unit = explicit.group()
        if (
            _HEADER.match(fields[0])
            or (not fields[0] and len(fields) > 1)
            or any(_RELATIVE.search(c) or (_DATED.fullmatch(c) and len(c) > 4) for c in fields[1:])
        ):
            headers = {idx: value for idx, value in enumerate(fields, 1)}
            continue
        first = _AMOUNT.search(content)
        if not first:
            continue
        label = content[: first.start()].strip(" \t,\uff1a:")
        if not label or label.startswith("单位"):
            continue
        for match in _AMOUNT.finditer(content):
            before = content[: match.start()]
            column = before.count("\t") + 1 if "\t" in content else len(before.split()) + 1
            ref = f"{sheet}!{get_column_letter(column)}{row_number}" if sep else location
            header = headers.get(column, "")
            per_column = _UNITS.search(header)
            result.append(
                MaterialCell(
                    ref,
                    page,
                    row_number,
                    column,
                    label,
                    Decimal(match.group().replace(",", "")),
                    per_column.group() if per_column else unit,
                    header,
                    tuple(value or "未标明" for value in headers.values()),
                )
            )
    return result


def select_period(cells: list[MaterialCell], question: str) -> list[MaterialCell]:
    """Match exact reporting windows, including the headers of missing numeric cells."""
    if not cells:
        return []
    explicit = _period(question)
    relative = _RELATIVE.search(question)
    role = relative.lastgroup if relative else None
    if not role:
        return [c for c in cells if _period(c.period) == explicit] if explicit else cells
    if explicit is None:
        # In an undated two-column statement 上期 can denote the prior quarter.
        # It does not identify the prior-year equivalent or a fiscal year.
        roles = {role}
        if role in {"quarter", "previous"}:
            roles.update({"quarter", "previous"})
        literal = [
            c for c in cells if (label := _RELATIVE.search(c.period)) and label.lastgroup in roles
        ]
        if literal:
            return literal
    headers = {h for c in cells for h in (*c.headers, c.period)}
    dates = {date for h in headers if (date := _period(h))}
    if explicit:
        dates = {explicit}
    if not dates:
        return cells if role == "current" and len(cells) == 1 and not cells[0].period else []
    year, quarter = max((d.year, d.last) for d in dates)
    if role == "prior_year":
        target = _Period(year - 1, "annual", 1, 4)
    else:
        latest = [d for d in dates if (d.year, d.last) == (year, quarter)]
        if len(latest) != 1:
            return []
        target = latest[0]
        if role != "current":
            previous = target.preceding(role)
            if previous is None:
                return []
            target = previous
    return [c for c in cells if _period(c.period) == target]


def material_amounts(text: str) -> list[tuple[str, str, Decimal, str]]:
    """Legacy callers consuming only coordinates, labels, amounts and units."""
    return [(c.location, c.label, c.value, c.unit) for c in material_cells(text)]


def parse_material(
    request: v.MaterialUploadRequestV3, *, allow_web: bool = False
) -> tuple[v.UserMaterialV3, str]:
    output = _Extract()
    data = base64.b64decode(request.content_base64 or "", validate=True)
    selection = request.selection
    error = None
    try:
        match request.kind:
            case "xlsx":
                _spreadsheet(data, selection.selected_sheets if selection else [], output)
            case "pdf":
                _pdf(data, selection.selected_pages if selection else [], output)
            case "csv":
                rows = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
                for number, row in enumerate(rows, 1):
                    output.put(f"CSV!A{number}", *row)
            case "png" | "jpeg":
                _image(data, request.kind, output)
            case "public_url":
                page = fetch_public_page(str(request.public_url), allow_web=allow_web)
                data = page.body
                if data.startswith(b"%PDF"):
                    _pdf(data, [], output)
                else:
                    for number, line in enumerate(page.text.splitlines(), 1):
                        output.put(f"url:{number}", line)
        if not output.rows:
            error = "未提取到可读取的内容。"
    except Exception:
        # Parser errors frequently contain private bytes or paths. Do not propagate them.
        output = _Extract()
        error = (
            "链接未授权或无法读取。" if request.public_url else "文件损坏、不可读取或选择范围无效。"
        )
    material = v.UserMaterialV3(
        schema_version="3.0",
        material_id=uuid4(),
        kind=request.kind,
        display_name=request.filename or str(request.public_url),
        size_bytes=len(data),
        status="failed" if error else "partial" if output.skipped or output.warnings else "ready",
        selection=selection,
        skipped_ranges=output.skipped,
        low_confidence_cells=output.warnings,
        error=error,
        expires_at=datetime.now(UTC) + timedelta(days=7),
    )
    return material, "\n".join(output.rows)
