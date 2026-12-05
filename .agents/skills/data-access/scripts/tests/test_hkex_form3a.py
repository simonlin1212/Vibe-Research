from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest


pytestmark = pytest.mark.skipif(os.name != "posix", reason="offline inputs use POSIX directory descriptors")
SCRIPT = Path(__file__).resolve().parents[1] / "fetch_endpoint.py"
ENDPOINT = "hkex_hk_form3a_offline"
SERIAL = "DA20240131E00499"


def html_bytes() -> bytes:
    # Standalone fixture uses different facts from the authorized snapshot.
    return f"""<!doctype html><html><body>
    <h1><span id="lblCaption">FORM 3A - Director/Chief Executive Notice - Interests in Shares of Listed Corporation</span></h1>
    <span id="lblDSerialNo">{SERIAL}</span><span id="lblDStockCode">01691</span>
    <span id="lblViewCorpName">Example Shares Ltd.</span><span id="lblDClass">Ordinary Shares</span>
    <span id="lblDIssued">9,000,000</span><span id="lblDSurname">Chan</span>
    <span id="lblDFirstname">Ada</span><span id="lblDChiName">陳女士</span>
    <span id="lblDEventDate">24/01/2024 (dd/mm/yyyy)</span><span id="lblDAwareDate">(dd/mm/yyyy)</span>
    <span id="lblDSignDate">27/01/2024 (dd/mm/yyyy)</span>
    <table><tr><td colspan="10">24. <span id="lblEvt">Details of relevant event</span> :</td></tr>
    <tr><td rowspan="2"></td><td rowspan="2">Brief description of relevant event</td>
    <td colspan="2">Capacity in which shares were/are held</td><td rowspan="2">Number of shares bought/sold or involved</td>
    <td rowspan="2">Currency of transaction</td><td colspan="2">On Exchange</td><td colspan="2">Off Exchange</td></tr>
    <tr><td>Before relevant event</td><td>After relevant event</td><td>Highest price (per share)</td>
    <td>Average price (per share)</td><td>Average consideration (per share)</td><td>Consideration code</td></tr>
    <tr><td>Long position</td><td><table><tr><td>1101</td><td>The number of shares in which you are interested has increased because: you purchased the shares</td></tr></table></td>
    <td></td><td><table><tr><td>2101</td><td>Beneficial owner</td></tr></table></td>
    <td>200</td><td>HKD</td><td>7.6000</td><td>7.5000</td><td></td><td></td></tr>
    <tr><td>Short position</td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr></table>
    <table id="grdSh_BEvt"><tr><td></td><td>Total number of shares</td><td>Percentage figure (%)</td></tr>
    <tr><td>Long position</td><td>1,000</td><td>0.10</td></tr></table>
    <table id="grdSh_AEvt"><tr><td></td><td>Total number of shares</td><td>Percentage figure (%)</td></tr>
    <tr><td>Long position</td><td>1,200</td><td>0.12</td></tr></table>
    <table id="grdCap_Dir_Sh"><tr><td>Code describing capacity</td><td>Number of shares</td></tr>
    <tr><td><table><tr><td>2101</td><td>Beneficial owner</td></tr></table></td>
    <td><table><tr><td>Long position</td><td>1,200</td></tr></table></td></tr></table>
    <table id="grdDer_Dir"><tr><td>Begins Ends Currency Price for grant Currency Exercise price Currency Price on assignment</td></tr></table>
    <table id="grdFI_Sh"><tr><td>Child/Spouse</td><td>Name of child/spouse</td><td>Number of shares</td></tr></table>
    <table id="grdCtrlCorp"><tr><td>Name of controlled corporation</td><td>Address and place of incorporation</td>
    <td>Name of controlling person</td><td>% control</td><td>Direct interest (Y/N)</td><td>Number of shares</td></tr></table>
    <table id="grdJI_Sh"><tr><td>Name of joint shareholder</td><td>Address</td><td>Number of shares</td></tr></table>
    <table id="grdTrust_Sh"><tr><td>Names of Trust</td><td>Address</td><td>Status code</td><td>Number of shares</td></tr></table>
    <table id="grdPA_Sh"><tr><td>Names of other parties</td><td>Address</td><td>Number of shares</td></tr>
    <tr><td colspan="2">Total number of shares in which a director is interested under sections 317 and 318</td><td></td></tr></table>
    <span id="lblDSuppInfo"></span><span id="lblDRevisePrevSN"></span><span id="lblDNoAttachment"></span>
    </body></html>""".encode()


@pytest.fixture
def sample(tmp_path):
    data = tmp_path / "data"
    raw = data / "inputs" / "authorized" / f"{SERIAL}.html"
    raw.parent.mkdir(parents=True)
    raw.write_bytes(html_bytes())
    manifest = data / "inputs" / "hk-ownership-samples.json"
    save_manifest(manifest, raw)
    return data, manifest, raw


def save_manifest(manifest, raw):
    content = raw.read_bytes()
    entry = {"directory": "authorized", "serial_number": SERIAL, "byte_count": len(content),
             "sha256": hashlib.sha256(content).hexdigest()}
    manifest.write_text(json.dumps({"schema_version": 1, "samples": {"01691": entry}}), encoding="utf-8")


def run_cli(sample, symbol, out_dir):
    env = {**os.environ, "VRA_DATA_ROOT": str(sample[0]), "VRA_UPDATE_CHECK": "0", "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--endpoint", ENDPOINT, "--symbol", symbol, "--out-dir", str(out_dir)],
        env=env, text=True, capture_output=True, check=False, timeout=15,
    )


def assert_failure(result, sample, *errors):
    assert result.returncode == 3, result.stderr
    body = json.loads(result.stdout)
    assert (body["status"], body["evidence"]) == ("failed", [])
    assert [row["error"] for row in body["errors"]] == list(errors)
    assert "traceback_tail" not in body["extra"]
    assert str(sample[0].parent) not in result.stdout + result.stderr
    assert str(SCRIPT.parent) not in result.stdout + result.stderr


def test_hk_cli_reads_table_values_and_preserves_blank_fields_across_aliases(sample):
    data, _, raw = sample
    ids = []
    for i, symbol in enumerate(("01691.HK", "1691.HK", "hk01691")):
        out = data.parent / f"run-{i}"
        result = run_cli(sample, symbol, out)
        assert result.returncode == 0, result.stdout + result.stderr
        doc = json.loads(result.stdout)
        assert (doc["symbol"], doc["status"], doc["missing"], doc["primary_source"]) == ("01691", "ok", [], "hkex")
        evidence = {item["field"]: item for item in doc["evidence"]}
        assert {key: item["value"] for key, item in evidence.items()} == {
            "shares_involved": 200, "highest_price_per_share": "7.6000", "average_price_per_share": "7.5000",
            "long_before_shares": 1000, "long_before_percent": "0.10", "long_after_shares": 1200,
            "long_after_percent": "0.12", "beneficial_long_shares": 1200,
        }
        for field in ("highest_price_per_share", "average_price_per_share"):
            assert evidence[field]["currency"] == "HKD"
        ids.append({key: item["id"] for key, item in evidence.items()})
        meta = doc["extra"]
        assert (meta["director_name"], meta["event_date"], meta["filing_date"]) == ("Chan Ada", "2024-01-24", "2024-01-27")
        assert meta["awareness_date"] is None
        assert meta["short_position"] == {"event": None, "before": None, "after": None}
        assert meta["raw_sha256"] == hashlib.sha256(raw.read_bytes()).hexdigest()
        refs = {item["raw_ref"] for item in evidence.values()}
        assert len(refs) == 1
        assert (out / refs.pop()).read_bytes() == raw.read_bytes()
        assert "7.6000" in meta["source_excerpt"] and "On Exchange" in meta["source_excerpt"]
        assert str(data.parent) not in result.stdout + result.stderr
    assert ids[0] == ids[1] == ids[2]


@pytest.mark.parametrize("symbol", ["00700.HK", "700.HK", "hk00700"])
def test_hk_unregistered_symbol_returns_no_local_sample(sample, symbol):
    assert_failure(run_cli(sample, symbol, sample[0].parent / "empty"), sample, "DataNotAvailable: NO_LOCAL_SAMPLE")


@pytest.mark.parametrize("problem", ["missing", "sha256", "size", "symlink", "malformed", "wrong_stock_code"])
def test_hk_rejects_an_unverified_or_invalid_registered_original(sample, problem):
    data, manifest, raw = sample
    if problem == "missing":
        raw.unlink()
    elif problem == "size":
        raw.write_bytes(raw.read_bytes() + b"\n")
    elif problem == "sha256":
        raw.write_bytes(raw.read_bytes().replace(b"7.6000", b"8.6000"))
    elif problem == "symlink":
        real = raw.with_name("real.html")
        raw.rename(real)
        raw.symlink_to(real)
    else:
        changed = b"<html>not a Form 3A</html>" if problem == "malformed" else raw.read_bytes().replace(b">01691<", b">00700<")
        raw.write_bytes(changed)
        save_manifest(manifest, raw)
    assert_failure(run_cli(sample, "01691", data.parent / "run"), sample, "ValueError: INVALID_SAMPLE")


@pytest.mark.parametrize("text", [
    '{"schema_version":1,"samples":{},"samples":{}}',
    '{"schema_version":1,"samples":{"01691":{},"01691":{}}}',
])
def test_hk_manifest_rejects_duplicate_keys(sample, text):
    data, manifest, _ = sample
    manifest.write_text(text, encoding="utf-8")
    assert_failure(run_cli(sample, "01691", data.parent / "run"), sample, "ValueError: INVALID_SAMPLE_MANIFEST")


@pytest.mark.parametrize(("before", "after"), [
    (b"Direct interest (Y/N)</td><td>Number of shares</td></tr></table>",
     b"Direct interest (Y/N)</td><td>Number of shares</td></tr><tr><td>Controlled entity</td><td>100</td></tr></table>"),
    (b'id="lblDRevisePrevSN"></span>', b'id="lblDRevisePrevSN">DA20240101E00001</span>'),
])
def test_hk_rejects_complex_or_revised_forms_even_when_hash_matches(sample, before, after):
    data, manifest, raw = sample
    original = raw.read_bytes()
    assert before in original
    raw.write_bytes(original.replace(before, after))
    save_manifest(manifest, raw)
    assert_failure(run_cli(sample, "01691", data.parent / "run"), sample, "ValueError: UNSUPPORTED_FORM3A")


@pytest.mark.parametrize(("before", "after"), [
    pytest.param(
        b"<td>Before relevant event</td>",
        b'<td colspan="2">Before relevant event</td>',
        id="secondary-header-colspan",
    ),
    pytest.param(
        b"<tr><td>Long position</td><td><table>",
        b'<tr><td rowspan="2">Long position</td><td><table>',
        id="long-row-rowspan",
    ),
    pytest.param(
        b"<tr><td>Short position</td>",
        b'<tr><td colspan="2">Short position</td>',
        id="short-row-colspan",
    ),
    pytest.param(
        b'<table><tr><td colspan="10">24.',
        b'<table><tr><td colspan="10" rowspan="2"></td></tr><tr><td colspan="10">24.',
        id="blank-row-rowspan-before-filter",
    ),
])
def test_hk_rejects_box24_span_mismatch_even_when_hash_matches(sample, before, after):
    data, manifest, raw = sample
    original = raw.read_bytes()
    assert original.count(before) == 1
    raw.write_bytes(original.replace(before, after, 1))
    save_manifest(manifest, raw)

    result = run_cli(sample, "01691.HK", data.parent / "run")
    assert (json.loads(result.stdout)["status"], result.returncode) == ("failed", 3)
    assert_failure(result, sample, "ValueError: INVALID_SAMPLE")


@pytest.mark.parametrize("replacements", [
    pytest.param([
        (
            b"<tr><td>Before relevant event</td>",
            b'<tr><td rowspan="1"></td></tr><tr><td>Before relevant event</td>',
        ),
    ], id="blank-row-between-headers"),
    pytest.param([
        (b'<table><tr><td colspan="10">24.', b'<table><tbody><tr><td colspan="10">24.'),
        (b"<tr><td>Before relevant event</td>", b"</tbody><tbody><tr><td>Before relevant event</td>"),
        (b'</tr></table>\n    <table id="grdSh_BEvt">', b'</tr></tbody></table>\n    <table id="grdSh_BEvt">'),
    ], id="headers-in-separate-tbodies"),
    pytest.param([
        (b"<tr><td>Before relevant event</td>", b"<colgroup></colgroup><tr><td>Before relevant event</td>"),
    ], id="colgroup-between-headers"),
    pytest.param([
        (b"<tr><td>Before relevant event</td>", b"</tbody><tr><td>Before relevant event</td>"),
    ], id="implicit-tbody-end-between-headers"),
    pytest.param([
        (b'<table><tr><td colspan="10">24.', b'<table><tbody><tr><td colspan="10">24.'),
        (b"<tr><td>Before relevant event</td>", b"<colgroup></colgroup><tr><td>Before relevant event</td>"),
        (b'</tr></table>\n    <table id="grdSh_BEvt">', b'</tr></tbody></table>\n    <table id="grdSh_BEvt">'),
    ], id="explicit-tbody-colgroup-between-headers"),
    pytest.param([
        (b'<table><tr><td colspan="10">24.', b'<table><tbody><tr><td colspan="10">24.'),
        (b"<tr><td>Before relevant event</td>", b"<tbody></tbody><tr><td>Before relevant event</td>"),
        (b'</tr></table>\n    <table id="grdSh_BEvt">', b'</tr></tbody></table>\n    <table id="grdSh_BEvt">'),
    ], id="unclosed-tbody-empty-tbody-between-headers"),
])
def test_hk_rejects_box24_misaligned_headers_even_when_hash_matches(sample, replacements):
    data, manifest, raw = sample
    content = raw.read_bytes()
    for before, after in replacements:
        assert content.count(before) == 1
        content = content.replace(before, after, 1)
    raw.write_bytes(content)
    save_manifest(manifest, raw)

    result = run_cli(sample, "01691.HK", data.parent / "run")
    assert (json.loads(result.stdout)["status"], result.returncode) == ("failed", 3)
    assert_failure(result, sample, "ValueError: INVALID_SAMPLE")
    assert "traceback_tail" not in result.stdout + result.stderr


@pytest.mark.parametrize("replacements", [
    pytest.param([
        (b"<tr><td>Before relevant event</td>", b"<td></td><tr><td>Before relevant event</td>"),
    ], id="out-of-row-td-implicit-group"),
    pytest.param([
        (b'<table><tr><td colspan="10">24.', b'<table><tbody><tr><td colspan="10">24.'),
        (b"<tr><td>Before relevant event</td>", b"<td></td><tr><td>Before relevant event</td>"),
        (b'</tr></table>\n    <table id="grdSh_BEvt">', b'</tr></tbody></table>\n    <table id="grdSh_BEvt">'),
    ], id="out-of-row-td-explicit-tbody"),
    pytest.param([
        (b'<table id="grdSh_BEvt"><tr><td>', b'<table id="grdSh_BEvt"><tr><td rowspan="2">'),
    ], id="box25-header-rowspan"),
    pytest.param([
        (b'<table id="grdCap_Dir_Sh"><tr><td>', b'<table id="grdCap_Dir_Sh"><tr><td rowspan="2">'),
    ], id="box27-header-rowspan"),
    pytest.param([
        (
            b"<tr><td>Long position</td><td>1,000</td><td>0.10</td></tr>",
            b"<template><tr><td>Long position</td><td>1,000</td><td>0.10</td></tr></template>",
        ),
    ], id="box25-row-in-template"),
    pytest.param([
        (b'<table id="grdSh_BEvt">', b'<plaintext /><table id="grdSh_BEvt">'),
    ], id="plaintext-solidus-before-box25"),
    pytest.param([
        (b'<table id="grdSh_BEvt">', b'<table id="other" id="grdSh_BEvt">'),
    ], id="box25-duplicate-id-attr"),
    pytest.param([
        (
            b"<tr><td>Long position</td><td>1,000</td><td>0.10</td></tr></table>",
            b"<tr><td>Long position</td><td>1,000</td><td>0.10</td></tr>"
            b"<span><tr><td>Short position</td><td>500</td><td>0.05</td></tr></span></table>",
        ),
    ], id="box25-extra-row-in-span"),
    pytest.param([
        (
            b"<td>7.5000</td><td></td><td></td></tr>",
            b"<td>7.5000</td><td />9.0000<td></td></tr>",
        ),
    ], id="box24-self-closing-td-off-exchange"),
    pytest.param([
        (b'<table id="grdSh_BEvt">', b'<table><tbody id="grdSh_BEvt">'),
        (
            b"<tr><td>Long position</td><td>1,000</td><td>0.10</td></tr></table>",
            b"<tr><td>Long position</td><td>1,000</td><td>0.10</td></tr></tbody>"
            b"<tbody><tr><td>Short position</td><td>500</td><td>0.05</td></tr></tbody></table>",
        ),
    ], id="box25-id-on-first-tbody-hides-short-row"),
    pytest.param([
        (b'<table id="grdSh_BEvt">', b'<table><tbody><tr><td><table id="grdSh_BEvt">'),
        (
            b"<tr><td>Long position</td><td>1,000</td><td>0.10</td></tr></table>",
            b"<tr><td>Long position</td><td>1,000</td><td>0.10</td></tr></table></td></tr>"
            b"<tr><td>Short position</td><td>500</td><td>0.05</td></tr></tbody></table>",
        ),
    ], id="box25-nested-in-outer-table-hides-short-row"),
])
def test_hk_rejects_box24_27_cell_layout_even_when_hash_matches(sample, replacements):
    data, manifest, raw = sample
    content = raw.read_bytes()
    for before, after in replacements:
        assert content.count(before) == 1
        content = content.replace(before, after, 1)
    raw.write_bytes(content)
    save_manifest(manifest, raw)

    result = run_cli(sample, "01691.HK", data.parent / "run")
    assert (json.loads(result.stdout)["status"], result.returncode) == ("failed", 3)
    assert_failure(result, sample, "ValueError: INVALID_SAMPLE")
    assert "traceback_tail" not in result.stdout + result.stderr
    assert json.loads(result.stdout)["extra"]["raw_files"] == []
    assert not any(path.is_file() for path in (data.parent / "run" / "raw").rglob("*"))


def layout_html_bytes() -> bytes:
    content = html_bytes()
    ranges = []
    depth = 0
    for token in re.finditer(rb"<table\b[^>]*>|</table>", content):
        if token.group().startswith(b"<table"):
            if depth == 0:
                start = token.start()
            depth += 1
        else:
            depth -= 1
            if depth == 0:
                ranges.append((start, token.end()))
    assert depth == 0 and len(ranges) == 10
    assert all(not content[end:begin].strip() for (_, end), (begin, _) in zip(ranges, ranges[1:]))
    cells = b"".join(b"<tr><td>" + content[begin:end] + b"</td></tr>" for begin, end in ranges)
    wrapped = content[:ranges[0][0]] + b"<table><tbody>" + cells + b"</tbody></table>" + content[ranges[-1][1]:]
    identifiers = Counter(re.findall(rb'\bid="([^"]+)"', wrapped))
    assert identifiers == Counter(re.findall(rb'\bid="([^"]+)"', content))
    assert all(count == 1 for count in identifiers.values())
    return wrapped


@pytest.mark.parametrize("before, after", [
    pytest.param(b"<div>", b"</div>", id="box25-layout-cell-wraps-target-in-div"),
    pytest.param(b"", b'<input readonly value="Short position 500 0.05">', id="box25-layout-cell-sibling-input"),
])
def test_hk_rejects_box24_27_cell_layout_extra_elements_even_when_hash_matches(sample, before, after):
    data, manifest, raw = sample
    content = layout_html_bytes()
    opening = b'<table id="grdSh_BEvt">'
    ending = b"<tr><td>Long position</td><td>1,000</td><td>0.10</td></tr></table>"
    assert content.count(opening) == content.count(ending) == 1
    content = content.replace(opening, before + opening, 1).replace(ending, ending + after, 1)
    assert Counter(re.findall(rb'\bid="([^"]+)"', content)) == Counter(re.findall(rb'\bid="([^"]+)"', html_bytes()))
    raw.write_bytes(content)
    save_manifest(manifest, raw)

    result = run_cli(sample, "01691.HK", data.parent / "run")
    assert (json.loads(result.stdout)["status"], result.returncode) == ("failed", 3)
    assert_failure(result, sample, "ValueError: INVALID_SAMPLE")
    assert "traceback_tail" not in result.stdout + result.stderr
    assert json.loads(result.stdout)["extra"]["raw_files"] == []
    assert not any(path.is_file() for path in (data.parent / "run" / "raw").rglob("*"))


def test_hk_raw_output_failure_keeps_public_error_and_empty_evidence(sample):
    out = sample[0].parent / "run"
    out.mkdir()
    (out / "raw").write_text("occupied", encoding="ascii")
    result = run_cli(sample, "01691.HK", out)
    assert_failure(result, sample, "ValueError: RAW_WRITE_FAILED")
    assert json.loads((out / "fetch" / f"{ENDPOINT}.json").read_text()) == json.loads(result.stdout)
