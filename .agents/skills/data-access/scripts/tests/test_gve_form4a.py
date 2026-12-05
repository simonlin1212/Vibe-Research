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
