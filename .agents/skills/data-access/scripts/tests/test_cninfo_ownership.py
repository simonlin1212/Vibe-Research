import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys

from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject
import pytest


pytestmark = pytest.mark.skipif(os.name != "posix", reason="offline inputs use POSIX directory descriptors")
SCRIPT = Path(__file__).resolve().parents[1] / "fetch_endpoint.py"
ENDPOINT = "cninfo_cn_ownership_offline"
DIRECTORY = "cninfo-688041-1225124326"
FILENAME = "1225124326.PDF"


def pdf_bytes(shares: int = 4200, extra_rows: tuple[str, ...] = ()) -> bytes:
    pages = (
        ("证券代码：688041    证券简称：海光信息    公告编号：2026-014",),
        ("二、减持计划的实施结果", "股东名称    测试股东企业（有限合伙）",
         "减持数量    "+f"{shares:,}"+"股", "减持期间    2026年4月 8日～2026年 4月 17日",
         "减持方式及对应减持数量    大宗交易减持，"+f"{shares:,}"+"股", *extra_rows),
    )
    writer = PdfWriter()
    chars = sorted(set("".join(line for page in pages for line in page)))
    mapping = "\n".join(f"<{ord(c):04X}> <{ord(c):04X}>" for c in chars)
    cmap = DecodedStreamObject()
    cmap.set_data(f"1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n{len(chars)} beginbfchar\n{mapping}\nendbfchar".encode("ascii"))
    def names(entries):
        return DictionaryObject({NameObject(k):v for k,v in entries.items()})
    font = names({
        "/Type": NameObject("/Font"),
        "/Subtype": NameObject("/Type0"),
        "/BaseFont": NameObject("/Fixture"),
        "/Encoding": NameObject("/Identity-H"),
        "/DescendantFonts": ArrayObject([names({
            "/Type": NameObject("/Font"), "/Subtype": NameObject("/CIDFontType2"),
            "/BaseFont": NameObject("/Fixture"), "/DW": NumberObject(1000),
        })]),
        "/ToUnicode": writer._add_object(cmap),
    })
    font_ref = writer._add_object(font)
    for lines in pages:
        page = writer.add_blank_page(width=1000, height=700)
        page[NameObject("/Resources")] = names({"/Font":names({"/F1":font_ref})})
        commands = [
            f"BT /F1 12 Tf 1 0 0 1 30 {650-i*22} Tm <{line.encode('utf-16-be').hex()}> Tj ET"
            for i,line in enumerate(lines)
        ]
        stream = DecodedStreamObject()
        stream.set_data("\n".join(commands).encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@pytest.fixture
def sample(tmp_path):
    inputs = tmp_path / "data" / "inputs"
    folder = inputs / DIRECTORY
    folder.mkdir(parents=True)
    pdf = folder / FILENAME
    raw = pdf_bytes()
    pdf.write_bytes(raw)
    entry = {
        "directory": DIRECTORY, "file": FILENAME, "announcementId": "1225124326",
        "orgId": "9900048365", "disclosure_date": "2026-04-20",
        "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
    }
    manifest = inputs / "cn-ownership-samples.json"
    manifest.write_text(json.dumps({"schema_version": 1, "samples": {"688041": entry}}), encoding="utf-8")
    return tmp_path, manifest, pdf


def run_cli(sample, symbol, out_dir):
    root, _, _ = sample
    env = {**os.environ, "VRA_DATA_ROOT": str(root / "data"), "VRA_UPDATE_CHECK": "0", "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--endpoint", ENDPOINT, "--symbol", symbol, "--out-dir", str(out_dir)],
        env=env, text=True, capture_output=True, check=False, timeout=15,
    )


def assert_failure(proc, error, sample):
    assert proc.returncode == 3, {
        "exit_code": proc.returncode,
        "empty_stdout": not proc.stdout.strip(),
        "fixture_path_in_stderr": str(sample[0]) in proc.stderr,
        "raw_write_failed_in_stdout": "RAW_WRITE_FAILED" in proc.stdout,
    }
    body = json.loads(proc.stdout)
    assert body["status"] == "failed"
    assert body["evidence"] == []
    assert "本次核验的公告结果表未披露" not in proc.stdout
    assert [row["error"] for row in body["errors"]] == ([error] if isinstance(error, str) else error)
    assert "traceback_tail" not in body["extra"]
    assert str(sample[0]) not in proc.stdout + proc.stderr
    assert str(SCRIPT.parent) not in proc.stdout + proc.stderr


def test_cn_pdf_cli_extracts_fixture_rows_and_canonicalizes_alias(sample):
    root, _, pdf = sample
    ids = []
    for symbol, subdir in (("688041", "bare"), ("688041.SH", "with-exchange")):
        out = root / "run" / subdir
        proc = run_cli(sample, symbol, out)
        body = json.loads(proc.stdout)
        assert proc.returncode == 2, body
        assert (body["symbol"], body["status"], body["primary_source"], body["used_sources"]) == (
            "688041", "partial", "cninfo", ["cninfo"],
        )
        assert body["missing"] == ["average_price", "per_trade_details"]
        fields = {row["field"]: row for row in body["evidence"]}
        assert {name: row["value"] for name, row in fields.items()} == {
            "shareholder_name": "测试股东企业（有限合伙）", "change_direction": "减持",
            "change_method": "大宗交易", "change_period_start": "2026-04-08",
            "change_period_end": "2026-04-17", "change_shares": 4200,
            "average_price": "UNKNOWN", "per_trade_details": "UNKNOWN",
        }
        assert {name: row["note"] for name, row in fields.items() if "note" in row} == {
            "average_price": "本次核验的公告结果表未披露",
            "per_trade_details": "本次核验的公告结果表未披露",
        }
        assert all(row["source"] == "cninfo" for row in fields.values())
        ids.append({name: row["id"] for name, row in fields.items()})
        extra = body["extra"]
        assert (extra["stockCode"], extra["secName"], extra["announcementId"]) == ("688041", "海光信息", "1225124326")
        assert extra["issuer_announcement_number"] == "2026-014"
        assert (extra["disclosure_date"], extra["disclosure_timezone"]) == ("2026-04-20", "Asia/Shanghai")
        assert (extra["page"], extra["section"]) == (2, "二、减持计划的实施结果")
        assert "测试股东企业（有限合伙）" in extra["source_excerpt"] and "4,200股" in extra["source_excerpt"]
        assert extra["raw_sha256"] == hashlib.sha256(pdf.read_bytes()).hexdigest()
        refs = {row["raw_ref"] for row in fields.values()}
        assert len(refs) == 1
        assert (out / refs.pop()).read_bytes() == pdf.read_bytes()
        assert str(root) not in proc.stdout + proc.stderr
    assert ids[0] == ids[1]



def test_cn_pdf_unrecognized_result_rows_do_not_assert_non_disclosure(sample):
    root, manifest, pdf = sample
    raw = pdf_bytes(extra_rows=("减持均价    233.00元/股", "单笔交易明细    2026-04-08 4,200股"))
    pdf.write_bytes(raw)
    doc = json.loads(manifest.read_text())
    doc["samples"]["688041"].update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    manifest.write_text(json.dumps(doc))
    proc = run_cli(sample, "688041", root / "run")
    assert proc.returncode == 2
    assert json.loads(proc.stdout)["status"] == "partial"
    assert "本次核验的公告结果表未披露" not in proc.stdout


@pytest.mark.parametrize("symbol", ["688256", "688256.SH"])
def test_cn_unregistered_symbol_returns_no_local_sample(sample, symbol):
    assert_failure(run_cli(sample, symbol, sample[0] / "empty"), "DataNotAvailable: NO_LOCAL_SAMPLE", sample)


def test_cn_without_installed_manifest_returns_no_local_sample(sample):
    sample[1].unlink()
    assert_failure(run_cli(sample, "688041", sample[0] / "empty"), "DataNotAvailable: NO_LOCAL_SAMPLE", sample)


@pytest.mark.parametrize("manifest_text", [
    '{"schema_version":1,"samples":{},"samples":{}}',
    '{"schema_version":1,"samples":{"688041":{},"688041":{}}}',
])
def test_cn_manifest_refuses_duplicate_keys(sample, manifest_text):
    sample[1].write_text(manifest_text, encoding="utf-8")
    assert_failure(run_cli(sample, "688041", sample[0] / "run"), "ValueError: INVALID_SAMPLE_MANIFEST", sample)


@pytest.mark.parametrize("problem", ["size", "sha256", "invalid_pdf", "missing", "symlink"])
def test_cn_registered_input_failure_does_not_leak_path(sample, problem):
    root, manifest, pdf = sample
    if problem == "size":
        pdf.write_bytes(pdf.read_bytes() + b"\n")
    elif problem == "sha256":
        doc = json.loads(manifest.read_text())
        doc["samples"]["688041"]["sha256"] = "0" * 64
        manifest.write_text(json.dumps(doc))
    elif problem == "invalid_pdf":
        raw = b"%PDF-1.7\nmissing document tables"
        pdf.write_bytes(raw)
        doc = json.loads(manifest.read_text())
        doc["samples"]["688041"].update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        manifest.write_text(json.dumps(doc))
    elif problem == "missing":
        pdf.unlink()
    else:
        original = root / FILENAME
        pdf.rename(original)
        pdf.symlink_to(original)
    assert_failure(run_cli(sample, "688041", root / "run"), "ValueError: INVALID_SAMPLE", sample)


def test_cn_raw_output_failure_uses_public_error(sample):
    out = sample[0] / "run"
    out.mkdir()
    (out / "raw").write_text("occupied", encoding="ascii")
    proc = run_cli(sample, "688041", out)
    assert_failure(proc, "ValueError: RAW_WRITE_FAILED", sample)
    assert json.loads((out / "fetch" / f"{ENDPOINT}.json").read_text()) == json.loads(proc.stdout)


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="write permission fixture requires non-root POSIX")
@pytest.mark.parametrize("symbol", ["688041", "688041.SH"])
@pytest.mark.parametrize("fetch_writable", [True, False], ids=["raw-only", "raw-and-envelope"])
def test_cn_cli_reports_raw_write_error_even_when_envelope_cannot_be_saved(sample, symbol, fetch_writable):
    out = sample[0] / "run"
    raw_dir, fetch_dir = out / "raw", out / "fetch"
    raw_dir.mkdir(parents=True)
    fetch_dir.mkdir()
    errors = ["ValueError: RAW_WRITE_FAILED"]
    if not fetch_writable:
        errors.append("ValueError: ENVELOPE_WRITE_FAILED")
    try:
        raw_dir.chmod(0o500)
        if not fetch_writable:
            fetch_dir.chmod(0o500)
        assert not os.access(raw_dir, os.W_OK)
        assert os.access(fetch_dir, os.W_OK) == fetch_writable
        result = run_cli(sample, symbol, out)
        assert_failure(result, errors, sample)
        assert not list(raw_dir.iterdir())
        if fetch_writable:
            assert json.loads((fetch_dir / f"{ENDPOINT}.json").read_text()) == json.loads(result.stdout)
        else:
            assert not list(fetch_dir.iterdir())
    finally:
        raw_dir.chmod(0o700)
        fetch_dir.chmod(0o700)
