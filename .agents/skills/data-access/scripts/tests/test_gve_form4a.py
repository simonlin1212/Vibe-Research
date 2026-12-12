"""Synthetic public-field fixtures; real SEC bytes are checked by the acceptance run."""
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import fetch_endpoint
from sources import gve_form4a

pytestmark = pytest.mark.skipif(
    os.open not in os.supports_dir_fd or not hasattr(os, "O_DIRECTORY") or not hasattr(os, "O_NOFOLLOW"),
    reason="offline ownership fixtures require POSIX directory descriptor and no-follow reads",
)


def write_filing(data_root, symbol):
    if symbol == "NVDA":
        form, accession, issuer, owner, name, flag, filed, source = (
            "4/A", "0002152188-26-000007", "0001045810", "0002152188",
            "Parker Nicholas P.", "0", "2026-10-13", "gve_v5_ro",
        )
        directory = f"gve-nvda-form4a-{accession}"
    else:
        form, accession, issuer, owner, name, flag, filed, source = (
            "4", "0000789019-26-000157", "0000789019", "0001513142",
            "Nadella Satya", "1", "2026-09-01", "sec",
        )
        directory = f"sec-form4-msft-{accession}"
    raw = f"""<ownershipDocument>
<schemaVersion>X0609</schemaVersion><documentType>{form}</documentType>
<issuer><issuerCik>{issuer}</issuerCik><issuerTradingSymbol>{symbol}</issuerTradingSymbol></issuer>
<reportingOwner><reportingOwnerId><rptOwnerCik>{owner}</rptOwnerCik><rptOwnerName>{name}</rptOwnerName></reportingOwnerId>
<reportingOwnerRelationship><isDirector>{flag}</isDirector></reportingOwnerRelationship></reportingOwner>
</ownershipDocument>""".encode()
    file = data_root / "inputs" / directory / f"{accession}.xml"
    file.parent.mkdir(parents=True)
    file.write_bytes(raw)
    entry = {
        "directory": directory, "file": file.name, "accession_number": accession, "form": form,
        "filing_date": filed, "issuer_cik": issuer, "source": source, "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(), "metadata_source": "Synthetic fixture.",
    }
    if symbol == "NVDA":
        entry["snapshot_version"] = "v5-2026-11-26"
    return entry, file, raw


def write_manifest(data_root, samples):
    (data_root / "inputs/sec-ownership-samples.json").write_text(
        json.dumps({"schema_version": 1, "samples": samples}), encoding="utf-8",
    )


def run_cli(monkeypatch, symbol, out_dir):
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPTS / "fetch_endpoint.py"), "--endpoint", "gve_us_form4a_offline",
        "--symbol", symbol, "--out-dir", str(out_dir),
    ])
    with pytest.raises(SystemExit) as exit_info:
        fetch_endpoint.main()
    envelope = json.loads((out_dir / "fetch/gve_us_form4a_offline.json").read_text(encoding="utf-8"))
    return exit_info.value.code, envelope


def assert_no_local_paths(envelope, temp_root):
    serialized = json.dumps(envelope, ensure_ascii=False)
    assert str(temp_root) not in serialized
    assert not re.search(r"/(?:Users|private|tmp)/", serialized)
    assert "traceback_tail" not in envelope["extra"]


@pytest.mark.skipif(getattr(os, "geteuid", lambda: -1)() == 0, reason="raw write permission fixture requires non-root")
def test_raw_write_failure_uses_a_path_free_cli_envelope(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as scratch:
        root = Path(scratch)
        data_root = root / "data"
        entry, _, _ = write_filing(data_root, "NVDA")
        write_manifest(data_root, {"NVDA": entry})
        out_dir = root / "run"
        raw_dir = out_dir / "raw"
        fetch_dir = out_dir / "fetch"
        raw_dir.mkdir(mode=0o700, parents=True)
        fetch_dir.mkdir()
        raw_dir.chmod(0o500)
        try:
            assert not os.access(raw_dir, os.W_OK)
            assert os.access(fetch_dir, os.W_OK)
            result = subprocess.run(
                [sys.executable, str(SCRIPTS / "fetch_endpoint.py"), "--endpoint", "gve_us_form4a_offline",
                 "--symbol", "NVDA", "--out-dir", str(out_dir)],
                env={**os.environ, "VRA_DATA_ROOT": str(data_root)},
                capture_output=True, encoding="utf-8", check=False,
            )
            assert result.returncode == 3, result.stdout + result.stderr
            envelope = json.loads(result.stdout)
            assert envelope == json.loads((fetch_dir / "gve_us_form4a_offline.json").read_text(encoding="utf-8"))
            assert envelope["status"] == "failed" and envelope["evidence"] == []
            assert envelope["extra"]["raw_files"] == [] and not list(raw_dir.iterdir())
            assert_no_local_paths(envelope, tmp_path)
            assert str(tmp_path) not in result.stderr
            assert not re.search(r"/(?:Users|private|tmp)/", result.stderr)
            assert [item["error"] for item in envelope["errors"]] == ["ValueError: RAW_WRITE_FAILED"]
        finally:
            raw_dir.chmod(0o700)


@pytest.mark.parametrize("explicit_root", [True, False], ids=["explicit-data-root", "default-data-root"])
@pytest.mark.parametrize(
    "symbol, exit_code, status, form, name, director, source, missing",
    [
        ("NVDA", 2, "partial", "4/A", "Parker Nicholas P.", False, "gve_v5_ro", ["amends_accession_number"]),
        ("MSFT", 0, "ok", "4", "Nadella Satya", True, "sec", []),
    ],
)
def test_input_root_is_independent_of_cli_output(
    tmp_path, monkeypatch, explicit_root, symbol, exit_code, status, form, name, director, source, missing,
):
    repo = tmp_path / "repo"
    script = repo / ".agents/skills/data-access/scripts/sources/gve_form4a.py"
    script.parent.mkdir(parents=True)
    script.touch()
    monkeypatch.setattr(gve_form4a, "__file__", str(script))
    data_root = tmp_path / "data" if explicit_root else repo / ".local"
    if explicit_root:
        monkeypatch.setenv("VRA_DATA_ROOT", str(data_root))
    else:
        monkeypatch.delenv("VRA_DATA_ROOT", raising=False)

    files = {code: write_filing(data_root, code) for code in ("NVDA", "MSFT")}
    for entry, _, _ in files.values():
        entry["metadata_source"] = "Fixture local path `/Users/example/snapshot.xml`."
    write_manifest(data_root, {code: file[0] for code, file in files.items()})
    out_dir = tmp_path / "elsewhere/runs/x"
    code, envelope = run_cli(monkeypatch, symbol, out_dir)

    assert code == exit_code, envelope["errors"]
    assert envelope["status"] == status and envelope["errors"] == []
    assert envelope["missing"] == missing
    assert envelope["primary_source"] == source
    assert envelope["used_sources"] == [source]
    assert envelope["extra"]["endpoint"]["source"] == source
    assert_no_local_paths(envelope, tmp_path)
    if symbol == "NVDA":
        assert envelope["extra"]["metadata_source"] == (
            "GVE v5 交接说明提供申报号、申报日期和快照版本。表单类型、姓名及角色字段来自原始 XML。"
        )
    else:
        assert envelope["extra"]["metadata_source"] == (
            "SEC EDGAR Filing Detail 提供申报号和申报日期。表单类型、姓名及角色字段来自 SEC EDGAR 原始 XML。"
        )
    fields = {item["field"]: item for item in envelope["evidence"]}
    assert all(item["source"] == source for item in fields.values())
    assert fields["form"]["value"] == form
    assert fields["reporting_owner_name"]["value"] == name
    assert fields["role_director"]["value"] is director
    assert (out_dir / fields["role_director"]["raw_ref"]).read_bytes() == files[symbol][2]
    assert not (data_root / "fetch").exists()
    if symbol == "NVDA":
        assert fields["amends_accession_number"]["value"] == "UNKNOWN"
        assert {field: item["id"] for field, item in fields.items()} == {
            "form": "ev-087821c4b904",
            "amends_accession_number": "ev-9e99fbad4f8a",
            "reporting_owner_cik": "ev-a3ca8c40c097",
            "reporting_owner_name": "ev-defc00b81b5e",
            "role_director": "ev-a26458153859",
        }
    else:
        assert "amends_accession_number" not in fields
        assert "snapshot_version" not in envelope["extra"]


@pytest.mark.parametrize(
    "case, error",
    [
        ("unregistered", "DataNotAvailable: NO_LOCAL_SAMPLE"),
        ("missing-xml", "ValueError: INVALID_SAMPLE"),
        ("tampered-xml", "ValueError: INVALID_SAMPLE"),
        ("wrong-symbol", "ValueError: IDENTITY_MISMATCH"),
        ("doctype", "ValueError: INVALID_SAMPLE"),
        ("traversal", "ValueError: INVALID_SAMPLE_MANIFEST"),
        ("duplicate-root-key", "ValueError: INVALID_SAMPLE_MANIFEST"),
        ("duplicate-symbol-key", "ValueError: INVALID_SAMPLE_MANIFEST"),
        ("duplicate-entry-key", "ValueError: INVALID_SAMPLE_MANIFEST"),
        ("linked-xml", "ValueError: INVALID_SAMPLE"),
        ("linked-directory", "ValueError: INVALID_SAMPLE"),
        ("linked-manifest", "ValueError: INVALID_SAMPLE_MANIFEST"),
        ("missing-manifest", "ValueError: INVALID_SAMPLE_MANIFEST"),
    ],
)
def test_invalid_or_missing_local_sample_cannot_yield_evidence(tmp_path, monkeypatch, case, error):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    entry, file, raw = write_filing(root, "NVDA")
    if case == "traversal":
        entry["directory"] = "../outside"
    if case in ("wrong-symbol", "doctype"):
        raw = raw.replace(b">NVDA<", b">AAPL<") if case == "wrong-symbol" else b"<!DOCTYPE ownershipDocument>\n" + raw
        file.write_bytes(raw)
        entry.update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    write_manifest(root, {"NVDA": entry})

    if case.startswith("duplicate-"):
        manifest = root / "inputs/sec-ownership-samples.json"
        encoded = json.dumps(entry)
        originals = {
            "duplicate-root-key": '{"schema_version":1,"samples":{"NVDA":' + encoded + '},"samples":{}}',
            "duplicate-symbol-key": '{"schema_version":1,"samples":{"NVDA":' + encoded + ',"NVDA":' + encoded + '}}',
            "duplicate-entry-key": '{"schema_version":1,"samples":{"NVDA":{"form":"4",' + encoded[1:] + '}}',
        }
        manifest.write_text(originals[case], encoding="utf-8")
    elif case == "missing-xml":
        file.unlink()
    elif case == "tampered-xml":
        file.write_bytes(raw.replace(b">0<", b">1<"))
    elif case == "linked-xml":
        other = tmp_path / file.name
        file.rename(other)
        file.symlink_to(other)
    elif case == "linked-directory":
        other = tmp_path / file.parent.name
        file.parent.rename(other)
        file.parent.symlink_to(other, target_is_directory=True)
    elif case in ("linked-manifest", "missing-manifest"):
        manifest = root / "inputs/sec-ownership-samples.json"
        if case == "linked-manifest":
            other = tmp_path / manifest.name
            manifest.rename(other)
            manifest.symlink_to(other)
        else:
            manifest.unlink()

    out_dir = tmp_path / "out"
    code, envelope = run_cli(monkeypatch, "AAPL" if case == "unregistered" else "NVDA", out_dir)
    assert code == 3 and envelope["status"] == "failed"
    assert envelope["evidence"] == [] and envelope["extra"]["raw_files"] == []
    assert [item["error"] for item in envelope["errors"]] == [error]
    assert_no_local_paths(envelope, tmp_path)


@pytest.mark.parametrize("case", ["missing-root", "missing-inputs", "inputs-is-file"])
def test_input_open_failures_have_a_fixed_diagnostic(tmp_path, monkeypatch, case):
    root = tmp_path / "private-workdir"
    if case != "missing-root":
        root.mkdir()
    if case == "inputs-is-file":
        (root / "inputs").touch()
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))

    code, envelope = run_cli(monkeypatch, "NVDA", tmp_path / "out")
    assert code == 3 and envelope["status"] == "failed"
    assert envelope["evidence"] == [] and envelope["extra"]["raw_files"] == []
    assert [item["error"] for item in envelope["errors"]] == ["ValueError: INVALID_DATA_ROOT"]
    assert_no_local_paths(envelope, tmp_path)


ORIGINAL = "0002152188-26-000005"
AMENDMENT = "0002152188-26-000007"
INDEX_RECORD = {"accession_number": ORIGINAL, "filing_date": "2026-09-11",
                "period_of_report": "2026-09-09", "form": "4"}
REMARKS = ("This amendment is being filed solely to correct an administrative error in the number of acquired "
           "shares on the Reporting Person's Form 4 filed on September 11, 2026.")


def write_nvda_pair(root, *, index_records=None, original_owner="0002152188", original_code="A",
                    wrong_hash=False, swap_bytes=False):
    amendment, amended_file, stub = write_filing(root, "NVDA")
    original = {k: v for k, v in amendment.items() if k != "snapshot_version"}
    original.update(accession_number=ORIGINAL, file=ORIGINAL + ".xml", directory="sec-nvda-original",
                    form="4", filing_date="2026-09-11", source="sec")
    amendment["sec_original_filings"] = [INDEX_RECORD] if index_records is None else index_records

    def original_xml(raw, shares, code):
        transaction = f"""<nonDerivativeTransaction>
<securityTitle><value>Common Stock</value></securityTitle><transactionDate><value>2026-09-09</value></transactionDate>
<transactionCoding><transactionCode>{code}</transactionCode></transactionCoding>
<transactionAmounts><transactionShares><value>{shares}</value></transactionShares>
<transactionPricePerShare><value>0</value></transactionPricePerShare>
<transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode></transactionAmounts>
<postTransactionAmounts><sharesOwnedFollowingTransaction><value>{shares}</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
<ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
</nonDerivativeTransaction>"""
        return raw.replace(b"</ownershipDocument>", (
            "<periodOfReport>2026-09-09</periodOfReport>"
            f"<nonDerivativeTable>{transaction}</nonDerivativeTable></ownershipDocument>"
        ).encode())

    original_raw = original_xml(stub.replace(b">4/A<", b">4<").replace(
        b">0002152188<", f">{original_owner}<".encode()), 172507, original_code)
    amended_raw = original_xml(stub, 160418, "A").replace(
        b"</ownershipDocument>", (
            "<dateOfOriginalSubmission>2026-09-11</dateOfOriginalSubmission>"
            f"<remarks>{REMARKS}</remarks></ownershipDocument>"
        ).encode())
    original_file = root / "inputs" / original["directory"] / original["file"]
    original_file.parent.mkdir()
    if swap_bytes:
        original_raw, amended_raw = amended_raw, original_raw
    for entry, file, raw in ((original, original_file, original_raw), (amendment, amended_file, amended_raw)):
        file.write_bytes(raw)
        entry.update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    if wrong_hash:
        original["sha256"] = "0" * 64
    write_manifest(root, {"NVDA": [amendment, original]})
    return {ORIGINAL: (original, original_raw), AMENDMENT: (amendment, amended_raw)}


def test_nvda_pair_binds_evidence_to_each_verified_original(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    originals = write_nvda_pair(root)
    output = tmp_path / "run"
    code, envelope = run_cli(monkeypatch, "NVDA", output)

    assert code == 0, envelope["errors"]
    assert envelope["status"] == "ok" and envelope["missing"] == []
    assert envelope["used_sources"] == ["sec", "gve_v5_ro"]
    filings = envelope["extra"]["filings"]
    assert [f["accession_number"] for f in filings] == [ORIGINAL, AMENDMENT]
    assert len({f["raw_ref"] for f in filings}) == 2
    assert set(envelope["extra"]["raw_files"]) == {f["raw_ref"] for f in filings}
    for filing, quantity in zip(filings, [172507, 160418]):
        access = filing["accession_number"]
        entry, raw = originals[access]
        assert filing["filing_date"] == entry["filing_date"]
        assert filing["source"] == entry["source"]
        assert filing["raw_sha256"] == entry["sha256"]
        assert (output / filing["raw_ref"]).read_bytes() == raw
        assert filing.get("verified_transaction") == {
            "security_title": "Common Stock",
            "transaction_date": "2026-09-09",
            "transaction_code": "A",
            "direction": "A",
            "ownership": "D",
            "price_per_share": "0",
            "transaction_shares": quantity,
            "shares_owned_following_transaction": quantity,
        }
        owned = {e["field"]: e for e in envelope["evidence"] if e["record_key"].split("|")[0] == access}
        assert owned["role_director"]["record_key"] == f"{access}|0002152188"
        assert owned["role_director"]["value"] is False
        assert owned["transaction_shares"]["value"] == quantity
        assert owned["transaction_shares"]["period"] == "2026-09-09"
        assert envelope["extra"]["filing_raw_bindings"][access] == {
            "raw_ref": filing["raw_ref"], "sha256": entry["sha256"], "source": entry["source"],
        }
        assert all(e["source"] == entry["source"] and e["raw_ref"] == filing["raw_ref"] for e in owned.values())
    amendment = filings[1]
    assert next(e for e in envelope["evidence"] if e["field"] == "role_director"
                and e["record_key"].startswith(AMENDMENT))["id"] == "ev-a26458153859"
    assert next(e for e in envelope["evidence"] if e["field"] == "amends_accession_number")["value"] == ORIGINAL
    proof = amendment["pairing_evidence"]
    assert proof["sec_index_url"] == "https://data.sec.gov/submissions/CIK0002152188.json"
    assert proof["original_filing"] == INDEX_RECORD
    assert proof["date_of_original_submission"] == "2026-09-11"
    assert proof["remarks"] == REMARKS
    assert proof["matching_transaction"]["transaction_code"] == "A"
    assert proof["share_correction"] == {
        "acquired": {"original": 172507, "amended": 160418},
        "following_transaction": {"original": 172507, "amended": 160418},
    }
    assert_no_local_paths(envelope, tmp_path)


@pytest.mark.parametrize("changes", [
    {"index_records": []},
    {"index_records": [INDEX_RECORD, {**INDEX_RECORD, "accession_number": "0002152188-26-000004"}]},
    {"original_code": "M"},
], ids=["no-index-proof", "non-unique-index", "different-transaction"])
def test_same_owner_filings_without_sufficient_pair_evidence_remain_partial(tmp_path, monkeypatch, changes):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    write_nvda_pair(root, **changes)
    code, envelope = run_cli(monkeypatch, "NVDA", tmp_path / "run")
    assert code == 2, envelope["errors"]
    assert envelope["status"] == "partial" and envelope["missing"] == ["amends_accession_number"]
    assert [f["accession_number"] for f in envelope["extra"]["filings"]] == [ORIGINAL, AMENDMENT]
    assert next(e for e in envelope["evidence"] if e["field"] == "amends_accession_number")["value"] == "UNKNOWN"
    assert "pairing_evidence" not in envelope["extra"]["filings"][1]


@pytest.mark.parametrize("changes,error", [
    ({"original_owner": "0002152189"}, "OWNER_MISMATCH"),
    ({"wrong_hash": True}, "INVALID_SAMPLE"),
    ({"swap_bytes": True}, "IDENTITY_MISMATCH"),
], ids=["different-owner", "wrong-hash", "opposite-document-and-hash"])
def test_pair_rejects_bad_identity_before_publishing_any_raw(tmp_path, monkeypatch, changes, error):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    write_nvda_pair(root, **changes)
    output = tmp_path / "run"
    code, envelope = run_cli(monkeypatch, "NVDA", output)
    assert code == 3 and envelope["status"] == "failed"
    assert [e["error"] for e in envelope["errors"]] == [f"ValueError: {error}"]
    assert envelope["evidence"] == [] and envelope["extra"]["raw_files"] == []
    assert not list((output / "raw").glob("*"))
    assert_no_local_paths(envelope, tmp_path)


def test_pair_rejects_a_capture_receipt_for_the_other_original(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    write_nvda_pair(root)
    record_raw = gve_form4a.record_raw

    def wrong_binding(*args, **kwargs):
        ref = record_raw(*args, **kwargs)
        cap = gve_form4a.current_capture()
        if len(cap.raws) == 2:
            cap.raws[0], cap.raws[1] = cap.raws[1], cap.raws[0]
            return cap.raws[1]["raw_ref"]
        return ref

    monkeypatch.setattr(gve_form4a, "record_raw", wrong_binding)
    code, envelope = run_cli(monkeypatch, "NVDA", tmp_path / "run")
    assert code == 3 and envelope["status"] == "failed"
    assert [e["error"] for e in envelope["errors"]] == ["ValueError: RAW_BINDING_MISMATCH"]
    assert envelope["evidence"] == []
    assert_no_local_paths(envelope, tmp_path)


@pytest.mark.parametrize("shape", ["object", "singleton-array", "multiple-originals"])
def test_nvda_form4_without_revision_reports_missing_amendment(tmp_path, monkeypatch, shape):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    original, raw = write_nvda_pair(root)[ORIGINAL]
    if shape == "multiple-originals":
        accession = "0002152188-26-000004"
        second_raw = raw.replace(b"2026-09-09", b"2026-09-08")
        second = {**original, "accession_number": accession, "file": accession + ".xml",
                  "filing_date": "2026-09-10", "sha256": hashlib.sha256(second_raw).hexdigest()}
        (root / "inputs" / second["directory"] / second["file"]).write_bytes(second_raw)
        sample = [original, second]
    else:
        sample = original if shape == "object" else [original]
    write_manifest(root, {"NVDA": sample})

    code, envelope = run_cli(monkeypatch, "NVDA", tmp_path / "run")
    assert (code, envelope["status"], envelope["missing"]) == (2, "partial", ["amendment_filing"])
    assert [row["value"] for row in envelope["evidence"] if row["field"] == "form"] == ["4"] * (
        2 if shape == "multiple-originals" else 1
    )


@pytest.mark.parametrize("bad_index_entry", [
    {"accession_number": "0002152188-26-000006", "filing_date": "2026-09-11", "period_of_report": "2026-09-09"},
    {**INDEX_RECORD, "filing_date": "2026-02-30"},
    {**INDEX_RECORD, "period_of_report": "2026-02-30", "filing_date": "2026-09-10"},
    {**INDEX_RECORD, "form": 4},
    {**INDEX_RECORD, "accession_number": ["0002152188-26-000006"], "filing_date": "2026-09-10"},
], ids=["missing-form", "bad-filing-date", "bad-report-date", "wrong-type", "bad-accession"])
def test_nvda_cannot_prove_unique_original_with_malformed_index_entry(tmp_path, monkeypatch, bad_index_entry):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    write_nvda_pair(root, index_records=[INDEX_RECORD, bad_index_entry])

    code, envelope = run_cli(monkeypatch, "NVDA", tmp_path / "run")
    assert (code, envelope["status"], envelope["missing"]) == (2, "partial", ["amends_accession_number"])
    assert next(e for e in envelope["evidence"] if e["field"] == "amends_accession_number")["value"] == "UNKNOWN"


@pytest.mark.parametrize("node,extra", [
    (b"</transactionAmounts>", b"<transactionAmounts><transactionShares><value>9</value></transactionShares></transactionAmounts>"),
    (b"</transactionShares>", b"<transactionShares><value>9</value></transactionShares>"),
    (b"</dateOfOriginalSubmission>", b"<dateOfOriginalSubmission>2026-09-10</dateOfOriginalSubmission>"),
    (b"</periodOfReport>", b"<periodOfReport>2026-09-08</periodOfReport>"),
    (b"</remarks>", b"<remarks>Unrelated correction.</remarks>"),
], ids=["duplicate-parent", "duplicate-share-field", "duplicate-original-date", "duplicate-period", "duplicate-remarks"])
def test_nvda_ambiguous_xml_does_not_confirm_pair(tmp_path, monkeypatch, node, extra):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    pair = write_nvda_pair(root)
    amended, raw = pair[AMENDMENT]
    _replace_filing_bytes(root, amended, raw.replace(node, node + extra, 1))
    write_manifest(root, {"NVDA": [pair[ORIGINAL][0], amended]})

    code, envelope = run_cli(monkeypatch, "NVDA", tmp_path / "run")
    assert (code, envelope["status"], envelope["missing"]) == (2, "partial", ["amends_accession_number"])
    assert next(e for e in envelope["evidence"] if e["field"] == "amends_accession_number")["value"] == "UNKNOWN"


def _replace_filing_bytes(root, entry, raw):
    (root / "inputs" / entry["directory"] / entry["file"]).write_bytes(raw)
    entry.update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())


@pytest.mark.parametrize("price,expected", [(b"n/a", 2), (b"-0.25", 2), (b"1e2", 2), (b"0.25", 0)])
def test_nvda_price_must_be_nonnegative_decimal_even_when_both_forms_agree(tmp_path, monkeypatch, price, expected):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    pair = write_nvda_pair(root)
    entries = []
    for entry, raw in pair.values():
        _replace_filing_bytes(root, entry, raw.replace(
            b"<transactionPricePerShare><value>0</value>", b"<transactionPricePerShare><value>" + price + b"</value>",
        ))
        entries.append(entry)
    write_manifest(root, {"NVDA": entries})

    code, envelope = run_cli(monkeypatch, "NVDA", tmp_path / "run")
    assert code == expected, envelope["errors"]
    actual = next(e for e in envelope["evidence"] if e["field"] == "amends_accession_number")["value"]
    assert actual == (ORIGINAL if expected == 0 else "UNKNOWN")


@pytest.mark.parametrize("opening,closing", [
    (b"<nonDerivativeTransaction \n\t>", b"</nonDerivativeTransaction \r\n>"),
    (b"<nonDerivativeTransaction\t>", b"</nonDerivativeTransaction>"),
])
def test_nvda_preserves_verbatim_transaction_excerpt_with_legal_tag_whitespace(tmp_path, monkeypatch, opening, closing):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    pair = write_nvda_pair(root)
    amended, raw = pair[AMENDMENT]
    _replace_filing_bytes(root, amended, raw.replace(
        b"<nonDerivativeTransaction>", opening,
    ).replace(b"</nonDerivativeTransaction>", closing))
    write_manifest(root, {"NVDA": [pair[ORIGINAL][0], amended]})

    code, envelope = run_cli(monkeypatch, "NVDA", tmp_path / "run")
    assert (code, envelope["status"], envelope["missing"]) == (0, "ok", [])
    excerpt = envelope["extra"]["filings"][1]["transaction_node_text"].encode()
    assert excerpt.startswith(opening) and excerpt.endswith(closing)
    assert b"<value>160418</value>" in excerpt


def test_nvda_uses_selected_transaction_rather_than_a_lookalike_in_a_comment(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    pair = write_nvda_pair(root)
    amended, raw = pair[AMENDMENT]
    _replace_filing_bytes(root, amended, raw.replace(b"<nonDerivativeTable>", (
        b"<!-- <nonDerivativeTransaction>not an active transaction</nonDerivativeTransaction> -->"
        b"<nonDerivativeTable>"
    )))
    write_manifest(root, {"NVDA": [pair[ORIGINAL][0], amended]})

    code, envelope = run_cli(monkeypatch, "NVDA", tmp_path / "run")
    assert (code, envelope["status"], envelope["missing"]) == (0, "ok", [])
    excerpt = envelope["extra"]["filings"][1]["transaction_node_text"]
    assert "<value>160418</value>" in excerpt
    assert "not an active transaction" not in excerpt


def test_nvda_keeps_verified_identity_when_transaction_excerpt_cannot_be_verified(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    pair = write_nvda_pair(root)
    amended, raw = pair[AMENDMENT]
    # This namespace is declared on an ancestor, so the selected XML remains valid
    # while the verbatim transaction excerpt cannot be parsed as a standalone node.
    _replace_filing_bytes(root, amended, raw.replace(
        b"<ownershipDocument>", b'<ownershipDocument xmlns:fixture="urn:fixture">',
    ).replace(b"</nonDerivativeTransaction>", b"<fixture:note/></nonDerivativeTransaction>"))
    write_manifest(root, {"NVDA": [pair[ORIGINAL][0], amended]})

    output = tmp_path / "run"
    code, envelope = run_cli(monkeypatch, "NVDA", output)
    assert (code, envelope["status"], envelope["missing"]) == (2, "partial", ["amends_accession_number"])
    assert envelope["errors"] == []
    amendment_fields = {row["field"]: row for row in envelope["evidence"] if row["record_key"].split("|")[0] == AMENDMENT}
    assert amendment_fields["amends_accession_number"]["value"] == "UNKNOWN"
    assert amendment_fields["reporting_owner_cik"]["value"] == "0002152188"
    assert amendment_fields["role_director"]["id"] == "ev-a26458153859"
    assert "transaction_shares" not in amendment_fields
    original, revision = envelope["extra"]["filings"]
    assert original["transaction_node_text"] and "transaction_node_text" not in revision
    assert original["verified_transaction"]["transaction_shares"] == 172507
    assert "verified_transaction" not in revision
    assert hashlib.sha256((output / revision["raw_ref"]).read_bytes()).hexdigest() == amended["sha256"]
    assert "pairing_evidence" not in revision


def test_nvda_rejects_an_unverifiable_owner_excerpt_even_when_the_xml_parses(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    pair = write_nvda_pair(root)
    amended, raw = pair[AMENDMENT]
    _replace_filing_bytes(root, amended, raw.replace(
        b"<ownershipDocument>", b'<ownershipDocument xmlns:fixture="urn:fixture">',
    ).replace(b"</reportingOwner>", b"<fixture:note/></reportingOwner>"))
    write_manifest(root, {"NVDA": [pair[ORIGINAL][0], amended]})

    output = tmp_path / "run"
    code, envelope = run_cli(monkeypatch, "NVDA", output)
    assert (code, envelope["status"]) == (3, "failed")
    assert [row["error"] for row in envelope["errors"]] == ["ValueError: MISSING_SOURCE_NODE"]
    assert envelope["evidence"] == [] and envelope["extra"]["raw_files"] == []
    assert not list((output / "raw").glob("*"))


@pytest.mark.parametrize("symbol,count", [("MSFT", 2), ("MSFT", 3), ("NVDA", 3)])
def test_pairing_scope_preserves_each_filing_without_confirming_a_revision(tmp_path, monkeypatch, symbol, count):
    root = tmp_path / "data"
    monkeypatch.setenv("VRA_DATA_ROOT", str(root))
    originals = write_nvda_pair(root)
    if count == 3:
        original, raw = originals[ORIGINAL]
        accession = "0002152188-26-000004"
        extra = {**original, "accession_number": accession, "file": accession + ".xml",
                 "filing_date": "2026-09-10"}
        originals[accession] = (extra, raw)
    for accession, (entry, raw) in list(originals.items()):
        if symbol != "NVDA":
            raw = raw.replace(b">NVDA<", f">{symbol}<".encode())
            entry["source"] = "sec"
            entry.pop("snapshot_version", None)
        _replace_filing_bytes(root, entry, raw)
        originals[accession] = (entry, raw)
    write_manifest(root, {symbol: [entry for entry, _ in originals.values()]})

    output = tmp_path / "run"
    code, envelope = run_cli(monkeypatch, symbol, output)
    assert (code, envelope["status"], envelope["missing"]) == (2, "partial", ["amends_accession_number"])
    assert envelope["errors"] == []
    assert next(row for row in envelope["evidence"] if row["field"] == "amends_accession_number")["value"] == "UNKNOWN"
    assert len(envelope["extra"]["filings"]) == count
    for filing in envelope["extra"]["filings"]:
        accession = filing["accession_number"]
        entry, raw = originals[accession]
        quantity = 160418 if accession == AMENDMENT else 172507
        assert "pairing_evidence" not in filing
        assert filing["verified_transaction"]["transaction_shares"] == quantity
        assert filing["raw_sha256"] == entry["sha256"]
        assert (output / filing["raw_ref"]).read_bytes() == raw
        fields = {row["field"]: row for row in envelope["evidence"] if row["record_key"].split("|")[0] == accession}
        assert fields["form"]["value"] == entry["form"]
        assert fields["role_director"]["value"] is False
        assert fields["transaction_shares"]["value"] == quantity
        assert all(row["raw_ref"] == filing["raw_ref"] and row["source"] == entry["source"] for row in fields.values())
