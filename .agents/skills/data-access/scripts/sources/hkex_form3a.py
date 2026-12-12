"""Read verified HKEX Form 3A snapshots for a direct on-exchange purchase."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
from urllib.parse import urlencode

from common import LocalInputError
from ._http import DataNotAvailable, record_raw
from ._local_sample import directory, read_regular, require_supported_platform, unique_keys
from .mappers import ev


MANIFEST = "hk-ownership-samples.json"
LIMIT = 256 * 1024
SERIAL = re.compile(r"DA[0-9]{8}[EZ][0-9]{5}")
DISCLOSURE = "https://di.hkex.com.hk/di/NSForm3A.aspx"
RELATED_INTERESTS = "第 28–33 栏本表未列相关权益"
_ELEMENTS = {"table", "thead", "tbody", "tfoot", "tr", "td", "th", "span"}
_ROW_GROUP_BOUNDARY = "row_group_boundary"
_TABLE_BOUNDARY_TAGS = {"caption", "colgroup", "col"}
_ROW_GROUP_TAGS = {"thead", "tbody", "tfoot"}
_TABLE_CELL_TAGS = {"td", "th"}
_TABLE_STRUCTURE_START_TAGS = _TABLE_BOUNDARY_TAGS | _ROW_GROUP_TAGS | _TABLE_CELL_TAGS | {"table", "tr"}
_TABLE_SCOPED_END_TAGS = _ROW_GROUP_TAGS | _TABLE_CELL_TAGS | {"tr"}
_HOLDINGS_HEADER = ["", "Total number of shares", "Percentage figure (%)"]
_EVENT_HEADER = [
    "", "Brief description of relevant event", "Capacity in which shares were/are held",
    "Number of shares bought/sold or involved", "Currency of transaction", "On Exchange", "Off Exchange",
]
_EVENT_COLUMNS = [
    "Before relevant event", "After relevant event", "Highest price (per share)", "Average price (per share)",
    "Average consideration (per share)", "Consideration code",
]
_EMPTY_SECTIONS = {
    "grdDer_Dir": "Begins Ends Currency Price for grant Currency Exercise price Currency Price on assignment",
    "grdFI_Sh": "Child/Spouse Name of child/spouse Number of shares",
    "grdCtrlCorp": "Name of controlled corporation Address and place of incorporation Name of controlling person % control Direct interest (Y/N) Number of shares",
    "grdJI_Sh": "Name of joint shareholder Address Number of shares",
    "grdTrust_Sh": "Names of Trust Address Status code Number of shares",
    "grdPA_Sh": "Names of other parties Address Number of shares Total number of shares in which a director is interested under sections 317 and 318",
    "lblDSuppInfo": "",
    "lblDRevisePrevSN": "",
    "lblDNoAttachment": "",
}
_EVIDENCE_UNITS = {
    "shares_involved": "股", "highest_price_per_share": "港元/股", "average_price_per_share": "港元/股",
    "long_before_shares": "股", "long_before_percent": "%", "long_after_shares": "股",
    "long_after_percent": "%", "beneficial_long_shares": "股",
}


@dataclass
class _Element:
    tag: str
    children: list[_Element | str] = field(default_factory=list)
    colspan: str = "1"
    rowspan: str = "1"
    parent: _Element | None = field(default=None, compare=False, repr=False)
    outer_table: _Element | None = field(default=None, compare=False, repr=False)

    def elements(self, *tags: str) -> list[_Element]:
        return [child for child in self.children if isinstance(child, _Element) and child.tag in tags]

    def text(self) -> str:
        return " ".join(" ".join(child.text() if isinstance(child, _Element) else child
                                 for child in self.children).split())


class _Form(HTMLParser):
    """Keep label text and table row/cell boundaries, including nested code rows."""

    def __init__(self, raw: bytes):
        super().__init__()
        self._stack: list[_Element] = []
        self._ignored: str | None = None
        self._ids: dict[str, list[_Element]] = {}
        self.event_tables: list[_Element] = []
        self.feed(raw.decode("utf-8-sig"))
        self.close()

    def _table_index(self) -> int:
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i].tag == "table":
                return i
        return -1

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._ignored:
            return
        if tag in {"script", "style", "title", "textarea", "xmp", "iframe", "noembed", "noframes"}:
            if self._stack and self._stack[-1].tag in _TABLE_CELL_TAGS:
                self._stack[-1].children.append(_Element(tag))
            self._ignored = tag
            # HTMLParser skips entering text mode when the tag ends with />.
            self.set_cdata_mode(tag)
            return
        if tag in {"template", "plaintext"}:
            raise ValueError("unsupported container")
        table_index = self._table_index() if tag in _TABLE_STRUCTURE_START_TAGS else -1
        if tag == "tr" and table_index == -1:
            raise ValueError("row outside table")
        if table_index != -1:
            if tag in _TABLE_BOUNDARY_TAGS:
                del self._stack[table_index + 1:]
                self._stack[table_index].children.append(_Element(_ROW_GROUP_BOUNDARY))
                return
            if tag in _ROW_GROUP_TAGS:
                del self._stack[table_index + 1:]
            elif tag == "table" and not any(node.tag in _TABLE_CELL_TAGS for node in self._stack[table_index + 1:]):
                del self._stack[table_index:]
            elif tag == "tr" or tag in _TABLE_CELL_TAGS:
                for row_index in range(len(self._stack) - 1, table_index, -1):
                    if self._stack[row_index].tag != "tr":
                        continue
                    if tag == "tr":
                        del self._stack[row_index:]
                    else:
                        del self._stack[row_index + 1:]
                    break
                else:
                    if tag in _TABLE_CELL_TAGS:
                        raise ValueError("cell outside row")
        if tag == "tr":
            parent_index = len(self._stack) - 1
            if parent_index != table_index and not (
                parent_index == table_index + 1 and self._stack[-1].tag in _ROW_GROUP_TAGS
            ):
                raise ValueError("row outside table")
        if tag not in _ELEMENTS:
            if self._stack and self._stack[-1].tag in _TABLE_CELL_TAGS:
                self._stack[-1].children.append(_Element(tag))
            return
        identifiers = [value for name, value in attrs if name == "id"]
        if len(identifiers) > 1:
            raise ValueError("duplicate id attribute")
        # Span checks must see the first attribute, which is the one HTML uses.
        spans = {name: value for name, value in reversed(attrs) if name in {"colspan", "rowspan"}}
        node = _Element(tag, colspan=spans.get("colspan", "1") or "", rowspan=spans.get("rowspan", "1") or "")
        node.parent = self._stack[-1] if self._stack else None
        node.outer_table = next((item for item in reversed(self._stack) if item.tag == "table"), None)
        identifier = identifiers[0] if identifiers else None
        if identifier:
            self._ids.setdefault(identifier, []).append(node)
            if identifier == "lblEvt":
                self.event_tables.append(next(node for node in reversed(self._stack) if node.tag == "table"))
        if self._stack:
            self._stack[-1].children.append(node)
        self._stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        if self._ignored:
            if tag == self._ignored:
                self._ignored = None
            return
        table_index = -1
        if tag in _TABLE_SCOPED_END_TAGS:
            table_index = self._table_index()
            if table_index == -1:
                return
        for i in range(len(self._stack) - 1, table_index, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                return
        if tag == "tbody":
            # An unmatched tbody close can end an implicit group of this table.
            if any(node.tag in {"thead", "tfoot"} for node in self._stack[table_index + 1:]):
                return
            del self._stack[table_index + 1:]
            self._stack[table_index].children.append(_Element(_ROW_GROUP_BOUNDARY))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._ignored:
            return
        if tag in _ELEMENTS:
            raise ValueError("self-closing element")
        self.handle_starttag(tag, attrs)

    def handle_data(self, data: str) -> None:
        if not self._ignored and self._stack:
            self._stack[-1].children.append(data)

    def label(self, name: str) -> _Element:
        elements = self._ids.get(name)
        if elements is None or len(elements) != 1:
            raise ValueError("missing or duplicate form label")
        return elements[0]

    def table(self, name: str) -> _Element:
        node = self.label(name)
        if node.tag != "table":
            raise ValueError("expected table")
        return node


def _row_groups(table: _Element) -> Iterator[list[_Element]]:
    if table.tag != "table":
        raise ValueError("expected table")
    implicit_rows: list[_Element] = []
    for child in table.elements("tr", "thead", "tbody", "tfoot", _ROW_GROUP_BOUNDARY):
        if child.tag == "tr":
            implicit_rows.append(child)
            continue
        if implicit_rows:
            yield implicit_rows
            implicit_rows = []
        if child.tag != _ROW_GROUP_BOUNDARY:
            yield child.elements("tr")
    if implicit_rows:
        yield implicit_rows


def _rows(table: _Element) -> list[list[_Element]]:
    rows = []
    for group in _row_groups(table):
        for row in group:
            cells = row.elements("td", "th")
            if any(cell.text() for cell in cells):
                if any((cell.colspan, cell.rowspan) != ("1", "1") for cell in cells):
                    raise ValueError("table spans")
                rows.append(cells)
            elif any(cell.rowspan != "1" for cell in cells):
                raise ValueError("table spans")
    return rows


def _text(cells: list[_Element]) -> list[str]:
    return [cell.text() for cell in cells]


def _shares(value: str) -> int:
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,2}(?:,[0-9]{3})*)", value):
        raise ValueError("shares")
    return int(value.replace(",", ""))


def _holdings(table: _Element) -> tuple[int, str]:
    header, position = map(_text, _rows(table))
    label, shares, percent = position
    if header != _HOLDINGS_HEADER or label != "Long position" or not re.fullmatch(r"[0-9]{1,3}\.[0-9]{2}", percent):
        raise ValueError("holdings")
    return _shares(shares), percent


def _event(table: _Element) -> tuple[int, str, str, str]:
    rows: list[tuple[tuple[int, int], list[_Element]]] = []
    for group_id, group in enumerate(_row_groups(table)):
        for row_index, row in enumerate(group):
            cells = row.elements("td", "th")
            if any(cell.text() for cell in cells):
                rows.append(((group_id, row_index), cells))
            elif any(cell.rowspan != "1" for cell in cells):
                raise ValueError("event columns")

    (_, caption), (groups_position, groups), (columns_position, columns), (_, long_row), (_, short_row) = rows
    header_group, header_row = groups_position
    if (columns_position != (header_group, header_row + 1)
            or _text(caption) != ["24. Details of relevant event :"]
            or (caption[0].colspan, caption[0].rowspan) != ("10", "1")
            or _text(groups) != _EVENT_HEADER
            or _text(columns) != _EVENT_COLUMNS
            or [(cell.colspan, cell.rowspan) for cell in groups] != [
                ("1", "2"), ("1", "2"), ("2", "1"), ("1", "2"), ("1", "2"), ("2", "1"), ("2", "1"),
            ]
            or len(long_row) != 10 or len(short_row) != 10
            or any((cell.colspan, cell.rowspan) != ("1", "1")
                   for row in (columns, long_row, short_row) for cell in row)):
        raise ValueError("event columns")
    position, reason, before, after, shares, currency, high, average, off, consideration = _text(long_row)
    purchase = "1101 The number of shares in which you are interested has increased because: you purchased the shares"
    if (position != "Long position" or reason != purchase
            or before or after != "2101 Beneficial owner" or currency != "HKD" or off or consideration
            or _text(short_row) != ["Short position", *([""] * 9)]):
        raise LocalInputError("UNSUPPORTED_FORM3A")
    if any(not re.fullmatch(r"[0-9]+\.[0-9]{4}", price) for price in (high, average)):
        raise ValueError("event price")
    return _shares(shares), high, average, reason


def _date(value: str) -> str:
    return datetime.strptime(value.removesuffix("(dd/mm/yyyy)").strip(), "%d/%m/%Y").date().isoformat()


def _parse_form(raw: bytes, code: str, serial: str) -> dict:
    # Field mappings follow the published HKEX Form 3A and its numbered boxes:
    # https://di.hkex.com.hk/di/notes/NSForm3A.htm
    form = _Form(raw)

    def label(name: str) -> str:
        return form.label(name).text()

    if (not label("lblCaption").startswith("FORM 3A - ") or label("lblDSerialNo") != serial
            or label("lblDStockCode") != code or label("lblDClass") != "Ordinary Shares"):
        raise ValueError("identity")
    if label("lblDAwareDate").removesuffix("(dd/mm/yyyy)").strip():
        raise LocalInputError("UNSUPPORTED_FORM3A")

    (event_table,) = form.event_tables
    holdings = tuple(form.table(name) for name in ("grdSh_BEvt", "grdSh_AEvt", "grdCap_Dir_Sh"))
    empty_tables = {name: form.table(name) for name in _EMPTY_SECTIONS if name.startswith("grd")}
    targets = (event_table, *holdings, *empty_tables.values())
    outer_table = event_table.outer_table
    if (any(table.outer_table is not outer_table for table in targets)
            or any(outer_table is table for table in targets)):
        raise ValueError("nested target table")
    if outer_table is not None:
        for table in holdings:
            cell = table.parent
            if (cell is None or cell.tag not in _TABLE_CELL_TAGS or cell.outer_table is not outer_table
                    or any(child is not table and (not isinstance(child, str) or child.strip())
                           for child in cell.children)):
                raise ValueError("nested target table")

    if any((empty_tables[name].text() if name.startswith("grd") else label(name)) != headings
           for name, headings in _EMPTY_SECTIONS.items()):
        raise LocalInputError("UNSUPPORTED_FORM3A")

    shares, high, average, reason = _event(event_table)
    before, before_percent = _holdings(holdings[0])
    after, after_percent = _holdings(holdings[1])
    header, capacity_row = map(_text, _rows(holdings[2]))
    capacity, owned = capacity_row
    if (header != ["Code describing capacity", "Number of shares"] or capacity != "2101 Beneficial owner"
            or not owned.startswith("Long position ")):
        raise LocalInputError("UNSUPPORTED_FORM3A")
    beneficial = _shares(owned.removeprefix("Long position "))
    issued = _shares(label("lblDIssued"))
    issuer, surname, first_name, chinese_name = (label(name) for name in (
        "lblViewCorpName", "lblDSurname", "lblDFirstname", "lblDChiName",
    ))
    event_date, filing_date = _date(label("lblDEventDate")), _date(label("lblDSignDate"))
    if (not shares or before + shares != after or beneficial != after or after > issued
            or not all((issuer, surname, first_name, chinese_name)) or filing_date < event_date):
        raise ValueError("inconsistent filing")

    return {
        "stock_code": code, "serial_number": serial, "form_type": "3A",
        "issuer_name": issuer, "share_class": "Ordinary Shares", "issued_shares_in_class": issued,
        "director_name": f"{surname} {first_name}", "director_name_zh": chinese_name,
        "event_date": event_date, "filing_date": filing_date, "awareness_date": None,
        "disclosure_timezone": "Asia/Hong_Kong", "event_code": "1101", "capacity_code": "2101",
        "shares_involved": shares, "currency": "HKD", "highest_price_per_share": high,
        "average_price_per_share": average, "long_before_shares": before, "long_before_percent": before_percent,
        "long_after_shares": after, "long_after_percent": after_percent, "beneficial_long_shares": beneficial,
        "short_position": {"event": None, "before": None, "after": None},
        "related_interests_note": RELATED_INTERESTS, "boxes": [24, 25, 26, 27],
        "source_excerpt": "\n".join((
            f"Box 24 | Long position | {reason} | {capacity} | {shares:,} | HKD | On Exchange | {high} | {average}",
            f"Box 25 | Long position | {before:,} | {before_percent}%",
            f"Box 26 | Long position | {after:,} | {after_percent}%",
            f"Box 27 | {capacity} | {owned}",
        )),
    }


def _samples(inputs_fd: int) -> dict:
    try:
        manifest = json.loads(read_regular(inputs_fd, MANIFEST, LIMIT), object_pairs_hook=unique_keys)
        if (not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int
                or manifest["schema_version"] != 1 or not isinstance(manifest.get("samples"), dict)):
            raise ValueError("manifest shape")
        samples = manifest["samples"]
        for code, sample in samples.items():
            if not re.fullmatch(r"[0-9]{5}", code) or not isinstance(sample, dict):
                raise ValueError("sample entry")
            folder, serial, size, digest = (sample.get(key) for key in ("directory", "serial_number", "byte_count", "sha256"))
            if (not isinstance(folder, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", folder)
                    or not isinstance(serial, str) or not SERIAL.fullmatch(serial)
                    or type(size) is not int or not 0 < size <= LIMIT
                    or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
                raise ValueError("sample entry")
        return samples
    except FileNotFoundError as error:
        raise DataNotAvailable("NO_LOCAL_SAMPLE") from error
    except (OSError, ValueError, RecursionError) as error:
        raise LocalInputError("INVALID_SAMPLE_MANIFEST") from error


def read_sample(code: str) -> dict:
    require_supported_platform()
    root = Path(os.environ.get("VRA_DATA_ROOT") or Path(__file__).resolve().parents[5] / ".local")
    try:
        with directory(root) as root_fd, directory("inputs", root_fd) as inputs_fd:
            sample = _samples(inputs_fd).get(code)
            if sample is None:
                raise DataNotAvailable("NO_LOCAL_SAMPLE")
            serial = sample["serial_number"]
            try:
                with directory(sample["directory"], inputs_fd) as sample_fd:
                    raw = read_regular(sample_fd, serial + ".html", sample["byte_count"])
            except (OSError, ValueError) as error:
                raise LocalInputError("INVALID_SAMPLE") from error
    except FileNotFoundError as error:
        raise DataNotAvailable("NO_LOCAL_SAMPLE") from error
    except OSError as error:
        raise LocalInputError("INVALID_DATA_ROOT") from error

    digest = hashlib.sha256(raw).hexdigest()
    if len(raw) != sample["byte_count"] or digest != sample["sha256"]:
        raise LocalInputError("INVALID_SAMPLE")
    try:
        result = _parse_form(raw, code, serial)
    except LocalInputError:
        raise
    except (ValueError, StopIteration, RecursionError) as error:
        raise LocalInputError("INVALID_SAMPLE") from error

    try:
        record_raw(raw, ext="html", kind="raw")
    except OSError as error:
        raise LocalInputError("RAW_WRITE_FAILED") from error
    result["official_disclosure_url"] = DISCLOSURE + "?" + urlencode({"fn": serial, "lang": "EN"})
    result["raw_sha256"] = digest
    return result


def map_sample(row: dict, ctx: dict) -> dict:
    return {
        "evidence": [
            ev(ctx, name, row[name], unit, row["event_date"], as_of=row["filing_date"],
               currency="HKD" if unit == "港元/股" else None, record_key=row["serial_number"])
            for name, unit in _EVIDENCE_UNITS.items()
        ],
        "missing": [],
        "extra": {key: value for key, value in row.items() if key not in _EVIDENCE_UNITS},
    }
