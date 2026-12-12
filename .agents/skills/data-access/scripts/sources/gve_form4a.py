"""Read and verify authorized offline SEC ownership samples from the product data root."""

from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from common import LocalInputError
from ._http import DataNotAvailable, current_capture, record_raw
from ._local_sample import directory as _directory, read_regular as _read_regular, require_supported_platform, unique_keys as _unique_keys
from .mappers import ev

MANIFEST = "sec-ownership-samples.json"
PAIR_REQUIRED_SYMBOL = "NVDA"
MISSING_AMENDMENT = "amendment_filing"
OWNER_PATH = "/ownershipDocument/reportingOwner[1]"
TRANSACTION_PATH = "/ownershipDocument/nonDerivativeTable/nonDerivativeTransaction[1]"
ACCESSION_PATTERN = r"[0-9]{10}-[0-9]{2}-[0-9]{6}"
SOURCE_DESCRIPTIONS = {
    "gve_v5_ro": "GVE v5 交接说明提供申报号、申报日期和快照版本。表单类型、姓名及角色字段来自原始 XML。",
    "sec": "SEC EDGAR Filing Detail 提供申报号和申报日期。表单类型、姓名及角色字段来自 SEC EDGAR 原始 XML。",
}
TRANSACTION_FIELDS = {
    "security_title": "securityTitle/value",
    "transaction_date": "transactionDate/value",
    "transaction_code": "transactionCoding/transactionCode",
    "direction": "transactionAmounts/transactionAcquiredDisposedCode/value",
    "ownership": "ownershipNature/directOrIndirectOwnership/value",
    "price_per_share": "transactionAmounts/transactionPricePerShare/value",
}


def _validate_sample(sample: object) -> None:
    required = ("accession_number", "directory", "file", "form", "filing_date",
                "issuer_cik", "sha256", "source", "metadata_source")
    if not isinstance(sample, dict) or any(
        not isinstance(sample.get(key), str) or not sample[key].strip() for key in required
    ):
        raise ValueError("INVALID_SAMPLE_ENTRY")
    accession = sample["accession_number"]
    if (not re.fullmatch(ACCESSION_PATTERN, accession)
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


def _load_samples(inputs_fd: int) -> dict:
    try:
        manifest = json.loads(_read_regular(inputs_fd, MANIFEST, 1024 * 1024), object_pairs_hook=_unique_keys)
        if (not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int
                or manifest["schema_version"] != 1 or not isinstance(manifest.get("samples"), dict)):
            raise ValueError("INVALID_MANIFEST_SHAPE")
        samples = {}
        for symbol, value in manifest["samples"].items():
            filings = value if isinstance(value, list) else [value]
            if not re.fullmatch(r"[A-Z0-9.-]{1,15}", symbol) or not filings:
                raise ValueError("INVALID_SAMPLE_ENTRY")
            for sample in filings:
                _validate_sample(sample)
            if len({sample["accession_number"] for sample in filings}) != len(filings):
                raise ValueError("DUPLICATE_ACCESSION")
            samples[symbol] = sorted(filings, key=lambda sample: (sample["filing_date"], sample["accession_number"]))
        return samples
    except (OSError, ValueError, RecursionError) as error:
        raise LocalInputError("INVALID_SAMPLE_MANIFEST") from error


def _source_excerpt(text: str, tag: str, node: ET.Element) -> str | None:
    # Ignore tag-like text in comments, CDATA and processing instructions.
    tokens = (r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>|"
              fr"(<{tag}[ \t\r\n]*>)|(</{tag}[ \t\r\n]*>)")
    expected = ET.tostring(node).rstrip()
    start = None
    for token in re.finditer(tokens, text, re.S):
        if token.group(1):
            start = token.start()
        elif token.group(2) and start is not None:
            excerpt = text[start:token.end()]
            start = None
            try:
                if ET.tostring(ET.fromstring(excerpt)) == expected:
                    return excerpt
            except ET.ParseError:
                continue
    return None


def _unique_node(element: ET.Element, path: str) -> ET.Element | None:
    for tag in path.split("/"):
        children = element.findall(tag)
        if len(children) != 1:
            return None
        element = children[0]
    return element


def _unique_text(element: ET.Element, path: str) -> str | None:
    node = _unique_node(element, path)
    return node.text if node is not None and len(node) == 0 else None


def _iso_day(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _transaction(doc: ET.Element, text: str) -> dict:
    transaction = _unique_node(doc, "nonDerivativeTable/nonDerivativeTransaction")
    if transaction is None or doc.findall("derivativeTable/derivativeTransaction"):
        return {}
    descriptors = {field: _unique_text(transaction, path) for field, path in TRANSACTION_FIELDS.items()}
    shares = _unique_text(transaction, "transactionAmounts/transactionShares/value") or ""
    following = _unique_text(transaction, "postTransactionAmounts/sharesOwnedFollowingTransaction/value") or ""
    price = descriptors["price_per_share"] or ""
    if (not all(descriptors.values()) or not _iso_day(descriptors["transaction_date"])
            or not re.fullmatch(r"[+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", price)
            or not re.fullmatch(r"[0-9]{1,15}", shares)
            or not re.fullmatch(r"[0-9]{1,15}", following) or int(shares) == 0):
        return {}
    excerpt = _source_excerpt(text, "nonDerivativeTransaction", transaction)
    if excerpt is None:
        return {}
    return {"descriptors": descriptors, "shares": int(shares), "following_shares": int(following),
            "node_text": excerpt}


def _read_filing(inputs_fd: int, code: str, sample: dict, multiple: bool) -> tuple[dict, bytes]:
    try:
        with _directory(sample["directory"], inputs_fd) as sample_fd:
            raw = _read_regular(sample_fd, sample["file"], sample["bytes"])
        text = raw.decode("utf-8")
    except (OSError, ValueError) as error:
        raise LocalInputError("INVALID_SAMPLE") from error
    if (len(raw) != sample["bytes"] or hashlib.sha256(raw).hexdigest() != sample["sha256"]
            or "\0" in text or re.search(r"<!\s*(DOCTYPE|ENTITY)", text, re.I)):
        raise LocalInputError("INVALID_SAMPLE")
    try:
        doc = ET.fromstring(text)
    except ET.ParseError as error:
        raise LocalInputError("INVALID_SAMPLE") from error
    owners = doc.findall("reportingOwner")
    if (doc.tag != "ownershipDocument" or _unique_text(doc, "issuer/issuerCik") != sample["issuer_cik"]
            or _unique_text(doc, "issuer/issuerTradingSymbol") != code
            or _unique_text(doc, "documentType") != sample["form"] or not owners):
        raise LocalInputError("IDENTITY_MISMATCH")
    owner = owners[0]
    cik = _unique_text(owner, "reportingOwnerId/rptOwnerCik")
    name = _unique_text(owner, "reportingOwnerId/rptOwnerName")
    flag = _unique_text(owner, "reportingOwnerRelationship/isDirector")
    if (not cik or not re.fullmatch(r"[0-9]{10}", cik) or not name or not name.strip() or flag not in ("0", "1")
            or (multiple and len(owners) != 1)):
        raise LocalInputError("OWNER_MISMATCH")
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
    excerpt = _source_excerpt(text, "reportingOwner", owner)
    if excerpt is None:
        raise LocalInputError("MISSING_SOURCE_NODE")
    row = {**sample, "reporting_owner_cik": cik, "reporting_owner_name": name,
           "role_director": flag == "1", "node_text": excerpt}
    if multiple:
        row.update(period_of_report=_unique_text(doc, "periodOfReport"),
                   date_of_original_submission=_unique_text(doc, "dateOfOriginalSubmission"),
                   remarks=" ".join((_unique_text(doc, "remarks") or "").split()),
                   transaction=_transaction(doc, text))
    return row, raw


def _record_filing(row: dict, raw: bytes) -> dict:
    capture = current_capture()
    if capture is not None:
        capture.source = row["source"]
    count = len(capture.raws) if capture is not None else 0
    try:
        raw_ref = record_raw(raw, ext="xml", kind="raw")
    except OSError as error:
        raise LocalInputError("RAW_WRITE_FAILED") from error
    if capture is not None:
        if len(capture.raws) != count + 1:
            raise LocalInputError("RAW_BINDING_MISMATCH")
        receipt = capture.raws[-1]
        if (receipt["sha256"] != row["sha256"] or receipt["raw_ref"] != raw_ref
                or (raw_ref is not None and any(item["raw_ref"] == raw_ref for item in capture.raws[:-1]))):
            raise LocalInputError("RAW_BINDING_MISMATCH")
    return {"raw_ref": raw_ref, "sha256": row["sha256"], "source": row["source"]}


def read_sample(code: str, out_dir: str | None = None) -> dict:
    # Input belongs to the product data root; out_dir controls only capture output.
    require_supported_platform()
    try:
        root = Path(os.environ.get("VRA_DATA_ROOT") or Path(__file__).resolve().parents[5] / ".local")
        with _directory(root) as root_fd, _directory("inputs", root_fd) as inputs_fd:
            samples = _load_samples(inputs_fd).get(code)
            if samples is None:
                raise DataNotAvailable("NO_LOCAL_SAMPLE")
            documents = [_read_filing(inputs_fd, code, sample, len(samples) > 1) for sample in samples]
    except OSError as error:
        raise LocalInputError("INVALID_DATA_ROOT") from error
    if len(documents) == 1:
        row, raw = documents[0]
        _record_filing(row, raw)
        return row

    filings = [row for row, _ in documents]
    if len({row["issuer_cik"] for row in filings}) != 1:
        raise LocalInputError("IDENTITY_MISMATCH")
    if len({row["reporting_owner_cik"] for row in filings}) != 1:
        raise LocalInputError("OWNER_MISMATCH")
    bindings = {row["accession_number"]: _record_filing(row, raw) for row, raw in documents}
    capture = current_capture()
    if capture is not None:
        capture.source = filings[0]["source"]
    return {"filings": filings, "bindings": bindings}


def _valid_index_record(record: object) -> bool:
    return (isinstance(record, dict)
            and isinstance(record.get("accession_number"), str)
            and re.fullmatch(ACCESSION_PATTERN, record["accession_number"]) is not None
            and record.get("form") in ("4", "4/A")
            and _iso_day(record.get("filing_date"))
            and _iso_day(record.get("period_of_report")))


def _pairing_evidence(amendment: dict, filings: list[dict]) -> dict | None:
    # The manifest carries the matching slice of the previously verified SEC filer index.
    records = amendment.get("sec_original_filings")
    original_day = amendment["date_of_original_submission"]
    period = amendment["period_of_report"]
    if (not isinstance(records, list) or not all(_valid_index_record(record) for record in records)
            or not _iso_day(original_day) or not _iso_day(period)):
        return None
    matches = [record for record in records if record["form"] == "4" and record["filing_date"] == original_day]
    if len(matches) != 1 or matches[0].get("period_of_report") != period:
        return None
    entry = matches[0]
    original = next((row for row in filings if row["accession_number"] == entry.get("accession_number")), None)
    if (original is None or original["source"] != "sec" or original["form"] != "4"
            or original["filing_date"] != original_day or original["period_of_report"] != period
            or original_day >= amendment["filing_date"]):
        return None

    remarks = amendment["remarks"]
    correction = re.fullmatch(
        r"This amendment is being filed solely to correct an administrative error in the number of acquired "
        r"shares on the Reporting Person's Form 4 filed on ([A-Za-z]+ [0-9]{1,2}, [0-9]{4})\.", remarks, re.I,
    )
    try:
        if correction is None or datetime.strptime(correction[1], "%B %d, %Y").date().isoformat() != original_day:
            return None
    except ValueError:
        return None

    before = original["transaction"]
    after = amendment["transaction"]
    if not before or not after or before["descriptors"] != after["descriptors"]:
        return None
    transaction = before["descriptors"]
    if (transaction["security_title"] != "Common Stock" or transaction["transaction_date"] != period
            or transaction["transaction_code"] != "A" or transaction["direction"] != "A"
            or transaction["ownership"] != "D" or before["shares"] == after["shares"]
            or before["following_shares"] - after["following_shares"] != before["shares"] - after["shares"]):
        return None
    return {
        "sec_index_url": f"https://data.sec.gov/submissions/CIK{amendment['reporting_owner_cik']}.json",
        "original_filing": {key: entry[key] for key in ("accession_number", "form", "filing_date", "period_of_report")},
        "date_of_original_submission": original_day,
        "remarks": remarks,
        "matching_transaction": transaction,
        "share_correction": {
            "acquired": {"original": before["shares"], "amended": after["shares"]},
            "following_transaction": {"original": before["following_shares"], "amended": after["following_shares"]},
        },
    }


def _map_filing(row: dict, ctx: dict, proof: dict | None = None) -> dict:
    accession = row["accession_number"]
    filed = row["filing_date"]
    owner_key = f"{accession}|{row['reporting_owner_cik']}"
    rows = [ev(ctx, "form", row["form"], "text", filed, as_of=filed, record_key=accession)]
    missing = []
    if row["form"] == "4/A":
        amends = proof["original_filing"]["accession_number"] if proof is not None else "UNKNOWN"
        if amends == "UNKNOWN":
            missing.append("amends_accession_number")
        rows.append(ev(ctx, "amends_accession_number", amends, "text", filed, as_of=filed, record_key=accession))
    for field in ("reporting_owner_cik", "reporting_owner_name", "role_director"):
        rows.append(ev(ctx, field, row[field], "bool" if field == "role_director" else "text",
                       filed, as_of=filed, record_key=owner_key))
    extra = {"accession_number": accession, "filing_date": filed, "xpath": OWNER_PATH,
             "raw_sha256": row["sha256"], "node_text": row["node_text"],
             "metadata_source": SOURCE_DESCRIPTIONS[row["source"]]}
    if "snapshot_version" in row:
        extra["snapshot_version"] = row["snapshot_version"]
    transaction = row.get("transaction")
    if transaction:
        rows.append(ev(ctx, "transaction_shares", transaction["shares"], "shares",
                       transaction["descriptors"]["transaction_date"], as_of=filed, record_key=accession))
        extra.update(
            transaction_xpath=TRANSACTION_PATH,
            transaction_node_text=transaction["node_text"],
            verified_transaction={
                **transaction["descriptors"],
                "transaction_shares": transaction["shares"],
                "shares_owned_following_transaction": transaction["following_shares"],
            },
        )
    if proof is not None:
        extra["pairing_evidence"] = proof
    return {"evidence": rows, "missing": missing, "status": "partial" if missing else "ok", "extra": extra}


def map_sample(row: dict, ctx: dict) -> dict:
    requires_pair = ctx["symbol"] == PAIR_REQUIRED_SYMBOL
    if "filings" not in row:
        mapped = _map_filing(row, ctx)
        if requires_pair and row["form"] == "4":
            mapped.update(status="partial", missing=[MISSING_AMENDMENT])
        return mapped
    filings = row["filings"]
    bindings = row["bindings"]
    forms = {filing["form"] for filing in filings}
    can_pair = requires_pair and len(filings) == 2 and forms == {"4", "4/A"}
    evidence = []
    extra_filings = []
    used_sources: dict[str, None] = {}
    missing: dict[str, None] = {}
    if requires_pair and "4/A" not in forms:
        missing[MISSING_AMENDMENT] = None
    for filing in filings:
        binding = bindings[filing["accession_number"]]
        source = binding["source"]
        proof = _pairing_evidence(filing, filings) if can_pair and filing["form"] == "4/A" else None
        mapped = _map_filing(filing, {**ctx, "source": source, "raw_ref": binding["raw_ref"]}, proof)
        evidence.extend(mapped["evidence"])
        missing.update(dict.fromkeys(mapped["missing"]))
        used_sources[source] = None
        extra_filings.append({**mapped["extra"], "source": source, "raw_ref": binding["raw_ref"]})
    return {"evidence": evidence, "missing": list(missing), "status": "partial" if missing else "ok",
            "used_sources": list(used_sources), "extra": {"filings": extra_filings, "filing_raw_bindings": bindings}}
