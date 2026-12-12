"""Read one authorized CNINFO ownership-change result from its original offline PDF."""

from datetime import date
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
from urllib.parse import urlencode

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from common import LocalInputError

from ._http import DataNotAvailable, record_raw
from ._local_sample import directory, read_regular, require_supported_platform, unique_keys
from .mappers import ev


MANIFEST = "cn-ownership-samples.json"
SECTION = "二、减持计划的实施结果"
CN_DATE = r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日"
SHARES = r"((?:[1-9]\d{0,2}(?:,\d{3})+)|[1-9]\d*)\s*股"
NAME = r"[\w（）()·& .-]+"
UNREPORTED = ("average_price", "per_trade_details")
NOT_DISCLOSED_NOTE = "本次核验的公告结果表未披露"
RESULT_FIELDS = ("股东名称", "减持数量", "减持期间", "减持方式及对应减持数量")
KNOWN_RESULT_FIELDS = (*RESULT_FIELDS, "减持计划首次披露日期", "减持价格区间", "减持总金额",
                       "减持完成情况", "减持比例", "原计划减持比例", "当前持股数量", "当前持股比例")
RESULT_INTRO = {"（一）大股东因以下事项披露减持计划实施结果：", "减持计划实施完毕"}


def _samples(inputs_fd: int) -> dict:
    try:
        manifest = json.loads(read_regular(inputs_fd, MANIFEST, 1024 * 1024), object_pairs_hook=unique_keys)
        if (not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int
                or manifest["schema_version"] != 1 or not isinstance(manifest.get("samples"), dict)):
            raise ValueError("INVALID_MANIFEST_SHAPE")
        samples = manifest["samples"]
        for code, sample in samples.items():
            if not isinstance(sample, dict) or not re.fullmatch(r"\d{6}", code):
                raise ValueError("INVALID_SAMPLE_ENTRY")
            required = ("announcementId", "orgId", "disclosure_date", "sha256")
            if any(not isinstance(sample.get(key), str) for key in required):
                raise ValueError("INVALID_SAMPLE_ENTRY")
            announcement = sample["announcementId"]
            if (not re.fullmatch(r"\d{10}", announcement) or not re.fullmatch(r"[A-Za-z0-9]+", sample["orgId"])
                    or sample.get("directory") != f"cninfo-{code}-{announcement}"
                    or sample.get("file") != f"{announcement}.PDF"
                    or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", sample["disclosure_date"])
                    or not re.fullmatch(r"[a-f0-9]{64}", sample["sha256"])
                    or type(sample.get("bytes")) is not int or sample["bytes"] <= 0):
                raise ValueError("INVALID_SAMPLE_ENTRY")
            date.fromisoformat(sample["disclosure_date"])
        return samples
    except FileNotFoundError as error:
        raise DataNotAvailable("NO_LOCAL_SAMPLE") from error
    except (OSError, ValueError, RecursionError) as error:
        raise LocalInputError("INVALID_SAMPLE_MANIFEST") from error


def _ownership_result(raw: bytes, code: str, disclosed: str) -> dict:
    if not raw.startswith(b"%PDF-"):
        raise ValueError("INVALID_PDF")
    pdf = PdfReader(BytesIO(raw))
    header = pdf.pages[0].extract_text(extraction_mode="layout") or ""
    identity = re.search(r"证券代码[：:]\s*(\d{6})\s+证券简称[：:]\s*(\S+)\s+公告编号[：:]\s*(\d{4}-\d+)", header)
    if identity is None or identity[1] != code or not re.fullmatch(NAME, identity[2]):
        raise ValueError("IDENTITY_MISMATCH")

    page = pdf.pages[1].extract_text(extraction_mode="layout") or ""
    _, heading, section = page.partition(SECTION)
    if not heading:
        raise ValueError("MISSING_RESULT_SECTION")
    rows = section.split("（二）", 1)[0]
    excerpt = [heading]
    values = {}
    for label in RESULT_FIELDS:
        matches = re.findall(rf"(?m)^[ \t]*{re.escape(label)}[ \t]+[^\r\n]+$", rows)
        if len(matches) != 1:
            raise ValueError("INCOMPLETE_RESULT_TABLE")
        excerpt.append(matches[0].strip())
        values[label] = matches[0].strip()[len(label):].strip()

    quantity = re.fullmatch(SHARES, values["减持数量"])
    method = re.fullmatch(rf"(大宗交易|集中竞价(?:交易)?)(减持)[，,]\s*{SHARES}", values["减持方式及对应减持数量"])
    period = re.fullmatch(rf"{CN_DATE}\s*[～~至]\s*{CN_DATE}", values["减持期间"])
    shareholder = values["股东名称"]
    if not quantity or not method or not period or not re.fullmatch(NAME, shareholder):
        raise ValueError("INVALID_RESULT_ROW")
    shares = int(quantity[1].replace(",", ""))
    if shares != int(method[3].replace(",", "")):
        raise ValueError("INCONSISTENT_SHARE_COUNT")
    start = date(*map(int, period.groups()[:3])).isoformat()
    end = date(*map(int, period.groups()[3:])).isoformat()
    if not start <= end <= disclosed:
        raise ValueError("INVALID_CHANGE_PERIOD")

    # An unrecognized row leaves the two values UNKNOWN without an absence claim.
    known_layout = all(
        line in RESULT_INTRO or re.split(r"[ \t]+", line, maxsplit=1)[0] in KNOWN_RESULT_FIELDS
        for line in map(str.strip, rows.splitlines()) if line
    )
    return {
        "_known_result_layout": known_layout,
        "secName": identity[2], "issuer_announcement_number": identity[3],
        "shareholder_name": shareholder, "change_direction": method[2], "change_method": method[1],
        "change_period_start": start, "change_period_end": end, "change_shares": shares,
        "source_excerpt": "\n".join(excerpt),
    }


def read_sample(code: str) -> dict:
    require_supported_platform()
    root = Path(os.environ.get("VRA_DATA_ROOT") or Path(__file__).resolve().parents[5] / ".local")
    try:
        with directory(root) as root_fd, directory("inputs", root_fd) as inputs_fd:
            sample = _samples(inputs_fd).get(code)
            if sample is None:
                raise DataNotAvailable("NO_LOCAL_SAMPLE")
            try:
                with directory(sample["directory"], inputs_fd) as sample_fd:
                    raw = read_regular(sample_fd, sample["file"], sample["bytes"])
            except (OSError, ValueError) as error:
                raise LocalInputError("INVALID_SAMPLE") from error
    except FileNotFoundError as error:
        raise DataNotAvailable("NO_LOCAL_SAMPLE") from error
    except OSError as error:
        raise LocalInputError("INVALID_DATA_ROOT") from error

    digest = hashlib.sha256(raw).hexdigest()
    if len(raw) != sample["bytes"] or digest != sample["sha256"]:
        raise LocalInputError("INVALID_SAMPLE")
    try:
        result = _ownership_result(raw, code, sample["disclosure_date"])
    except (PdfReadError, ValueError, TypeError, KeyError, IndexError, RecursionError, OSError) as error:
        raise LocalInputError("INVALID_SAMPLE") from error
    try:
        record_raw(raw, ext="pdf", kind="raw")
    except OSError as error:
        raise LocalInputError("RAW_WRITE_FAILED") from error

    query = urlencode({"stockCode": code, "announcementId": sample["announcementId"],
                       "orgId": sample["orgId"], "announcementTime": sample["disclosure_date"]})
    return {
        **result, "stockCode": code, "announcementId": sample["announcementId"],
        "disclosure_date": sample["disclosure_date"], "disclosure_timezone": "Asia/Shanghai",
        "page": 2, "section": SECTION, "raw_sha256": digest,
        "official_disclosure_url": f"https://www.cninfo.com.cn/new/disclosure/detail?{query}",
    }


def map_sample(row: dict, ctx: dict) -> dict:
    # Field anchors are the literal CNINFO PDF result table labels in _ownership_result.
    values = {key: row[key] for key in (
        "shareholder_name", "change_direction", "change_method",
        "change_period_start", "change_period_end", "change_shares",
    )}
    values.update(dict.fromkeys(UNREPORTED, "UNKNOWN"))
    return {
        "evidence": [
            ev(ctx, key, value, "股" if key == "change_shares" else "text",
               row["disclosure_date"], as_of=row["disclosure_date"], record_key=row["announcementId"],
               note=NOT_DISCLOSED_NOTE if key in UNREPORTED and row.get("_known_result_layout") else None)
            for key, value in values.items()
        ],
        "missing": list(UNREPORTED),
        "extra": {key: value for key, value in row.items() if key not in values and key != "_known_result_layout"},
    }
