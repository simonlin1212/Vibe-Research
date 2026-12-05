"""Read and verify authorized offline SEC ownership samples from the product data root."""

from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from common import LocalInputError
from ._http import DataNotAvailable, current_capture, record_raw
from ._local_sample import directory as _directory, read_regular as _read_regular, unique_keys as _unique_keys
from .mappers import ev

MANIFEST = "sec-ownership-samples.json"
OWNER_PATH = "/ownershipDocument/reportingOwner[1]"
SOURCE_DESCRIPTIONS = {
    "gve_v5_ro": "GVE v5 交接说明提供申报号、申报日期和快照版本。表单类型、姓名及角色字段来自原始 XML。",
    "sec": "SEC EDGAR Filing Detail 提供申报号和申报日期。表单类型、姓名及角色字段来自 SEC EDGAR 原始 XML。",
}


def _load_samples(inputs_fd: int) -> dict:
    try:
        manifest = json.loads(_read_regular(inputs_fd, MANIFEST, 1024 * 1024), object_pairs_hook=_unique_keys)
        if (not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int
                or manifest["schema_version"] != 1 or not isinstance(manifest.get("samples"), dict)):
            raise ValueError("INVALID_MANIFEST_SHAPE")
        samples = manifest["samples"]
        for symbol, sample in samples.items():
            required = ("accession_number", "directory", "file", "form", "filing_date",
                        "issuer_cik", "sha256", "source", "metadata_source")
            if not isinstance(sample, dict) or any(
                not isinstance(sample.get(key), str) or not sample[key].strip() for key in required
            ):
                raise ValueError("INVALID_SAMPLE_ENTRY")
            accession = sample["accession_number"]
            if (not re.fullmatch(r"[A-Z0-9.-]{1,15}", symbol)
                    or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession)
                    or not re.fullmatch(r"[A-Za-z0-9_-]+", sample["directory"])
                    or sample["file"] != f"{accession}.xml"
                    or not re.fullmatch(r"[0-9]{10}", sample["issuer_cik"])
                    or not re.fullmatch(r"[0-9a-f]{64}", sample["sha256"])
                    or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", sample["filing_date"])
                    or sample["form"] not in ("4", "4/A")
                    or sample["source"] not in SOURCE_DESCRIPTIONS
                    or type(sample.get("bytes")) is not int or sample["bytes"] <= 0):
                raise ValueError("INVALID_SAMPLE_ENTRY")
            date.fromisoformat(sample["filing_date"])
            if "snapshot_version" in sample and (
                not isinstance(sample["snapshot_version"], str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", sample["snapshot_version"])
            ):
                raise ValueError("INVALID_SNAPSHOT_VERSION")
        return samples
    except (OSError, ValueError, RecursionError) as error:
        raise LocalInputError("INVALID_SAMPLE_MANIFEST") from error


def read_sample(code: str, out_dir: str | None = None) -> dict:
    # Input belongs to the product data root; out_dir controls only capture output.
    try:
        root = Path(os.environ.get("VRA_DATA_ROOT") or Path(__file__).resolve().parents[5] / ".local")
        with _directory(root) as root_fd, _directory("inputs", root_fd) as inputs_fd:
            sample = _load_samples(inputs_fd).get(code)
            if sample is None:
                raise DataNotAvailable("NO_LOCAL_SAMPLE")
            try:
                with _directory(sample["directory"], inputs_fd) as sample_fd:
                    raw = _read_regular(sample_fd, sample["file"], sample["bytes"])
                text = raw.decode("utf-8")
            except (OSError, ValueError) as error:
                raise LocalInputError("INVALID_SAMPLE") from error
    except OSError as error:
        raise LocalInputError("INVALID_DATA_ROOT") from error
    if (len(raw) != sample["bytes"] or hashlib.sha256(raw).hexdigest() != sample["sha256"]
            or "\0" in text or re.search(r"<!\s*(DOCTYPE|ENTITY)", text, re.I)):
        raise LocalInputError("INVALID_SAMPLE")
    try:
        doc = ET.fromstring(text)
    except ET.ParseError as error:
        raise LocalInputError("INVALID_SAMPLE") from error
    owner = doc.find("reportingOwner")
    if (doc.tag != "ownershipDocument" or doc.findtext("issuer/issuerCik") != sample["issuer_cik"]
            or doc.findtext("issuer/issuerTradingSymbol") != code or doc.findtext("documentType") != sample["form"]
            or owner is None):
        raise LocalInputError("IDENTITY_MISMATCH")
    cik = owner.findtext("reportingOwnerId/rptOwnerCik")
    name = owner.findtext("reportingOwnerId/rptOwnerName")
    flag = owner.findtext("reportingOwnerRelationship/isDirector")
    if not cik or not re.fullmatch(r"[0-9]{10}", cik) or not name or not name.strip() or flag not in ("0", "1"):
        raise LocalInputError("OWNER_MISMATCH")
    snippet = re.search(r"<reportingOwner>.*?</reportingOwner>", text, re.S)
    try:
        if snippet is None or ET.tostring(ET.fromstring(snippet.group())) != ET.tostring(owner).rstrip():
            raise LocalInputError("MISSING_SOURCE_NODE")
    except ET.ParseError as error:
        raise LocalInputError("MISSING_SOURCE_NODE") from error

    capture = current_capture()
    if capture is not None:
        capture.source = sample["source"]
    try:
        record_raw(raw, ext="xml", kind="raw")
    except OSError as error:
        raise LocalInputError("RAW_WRITE_FAILED") from error
    # SEC EDGAR Ownership (Forms 3, 4, 5) XML Technical Specification, Version 5.5
    # (2026-03-18, EDGAR Release 26.1.1):
    # https://www.sec.gov/submit-filings/technical-specifications
    # XML elements -> project fields (the project names are not literal XML names):
    # documentType -> form; rptOwnerCik -> reporting_owner_cik;
    # rptOwnerName -> reporting_owner_name; isDirector (0/1) -> role_director (bool).
    # The authorized XML declares schemaVersion X0609, separately from the specification version.
    # Ten-digit zero-padded CIK and structured form follow SEC EDGAR APIs
    # (Last Reviewed or Updated: 2025-04-08):
    # https://www.sec.gov/search-filings/edgar-application-programming-interfaces
    # data.sec.gov/submissions/CIK##########.json uses filings.recent.form.
    return {**sample, "reporting_owner_cik": cik, "reporting_owner_name": name, "role_director": flag == "1",
            "node_text": snippet.group()}


def map_sample(row: dict, ctx: dict) -> dict:
    accession = row["accession_number"]
    filed = row["filing_date"]
    owner_key = f"{accession}|{row['reporting_owner_cik']}"
    amendment = row["form"] == "4/A"
    rows = [ev(ctx, "form", row["form"], "text", filed, as_of=filed, record_key=accession)]
    missing = []
    if amendment:
        missing.append("amends_accession_number")
        rows.append(ev(ctx, "amends_accession_number", "UNKNOWN", "text", filed, as_of=filed, record_key=accession))
    for field in ("reporting_owner_cik", "reporting_owner_name", "role_director"):
        rows.append(ev(ctx, field, row[field], "bool" if field == "role_director" else "text",
                       filed, as_of=filed, record_key=owner_key))
    extra = {"accession_number": accession, "filing_date": filed, "xpath": OWNER_PATH,
             "raw_sha256": row["sha256"], "node_text": row["node_text"],
             "metadata_source": SOURCE_DESCRIPTIONS[row["source"]]}
    if "snapshot_version" in row:
        extra["snapshot_version"] = row["snapshot_version"]
    return {"evidence": rows, "missing": missing, "status": "partial" if amendment else "ok", "extra": extra}
