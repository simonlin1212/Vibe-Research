"""C22 离线合同测试：真实源、mapper、capture 与 fetch_endpoint，HTTP 为替身。"""
from __future__ import annotations

import copy
import csv
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fetch_endpoint
from sources import _http, baidu, mappers_global

PE = "市盈率(TTM)"


def context(script="baidu_pe_history_3y"):
    return {"script": script, "symbol": "AAPL", "market": "US", "source": "baidu", "endpoint": "valuation_history_global",
            "raw_ref": "raw/response.json", "args": {}, "as_of": None}


def payload(rows, **updates):
    result = {"period": "近三年", "requested_indicators": [PE], "series": {PE: {"rows": rows, "unit": "", "dropped_weekend": 0, "skipped_missing": 0}}, "errors": {}}
    result.update(updates)
    return result


def mapped(tmp_path, data, script="baidu_pe_history_3y"):
    original = copy.deepcopy(data)
    with _http.capture(str(tmp_path), "baidu", "valuation_history_global") as cap:
        result = mappers_global.baidu_valuation_map(data, context(script))
    assert data == original
    return result, cap.raws


def mock_http(monkeypatch, rows_by_indicator):
    calls = []

    def get(url, params=None, **kwargs):
        calls.append(params.copy())
        body = {"Result": [{"DisplayData": {"resultData": {"tplData": {"result": {"chartInfo": [{"body": rows_by_indicator[params["query"]], "unit": ""}]}}}}}]}
        return SimpleNamespace(content=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, url=url,
                               json=lambda: body, raise_for_status=lambda: None)

    monkeypatch.setattr(_http, "_session", lambda _: SimpleNamespace(get=get))
    return calls


@pytest.mark.parametrize("rows,reason", [
    ([["2026-10-09", 1], ["2026-10-09", 1]], "duplicate_date"),
    ([["2026-10-09", 1], ["2026-10-09", 2]], "duplicate_date"),
    ([["2026-10-10", 1], ["2026-10-10", 1]], "duplicate_date"),
    ([["2026-10-09", None], ["2026-10-09", 1]], "duplicate_date"),
    ([["2026-10-09T01:00", 1], ["2026-10-09T02:00", 1]], "duplicate_date"),
    ([["2026-02-30", 1]], "invalid_date"),
    ([["2026-10-9", 1]], "invalid_date"),
    ([["2026-10-09"]], "invalid_row"),
    (["bad"], "invalid_row"),
    ([["2026-10-09", True]], "invalid_value"),
    ([["2026-10-09", "bad"]], "invalid_value"),
    ([["2026-10-09", "NaN"]], "nonfinite_value"),
    ([["2026-10-09", "inf"]], "nonfinite_value"),
    ([["2026-10-09", "-inf"]], "nonfinite_value"),
])
def test_source_rejects_whole_bad_metric_before_filters_and_retains_http_raw(monkeypatch, tmp_path, rows, reason):
    mock_http(monkeypatch, {PE: rows})
    with _http.capture(str(tmp_path), "baidu", "valuation_history_global") as cap:
        result = baidu.valuation_history_global("AAPL", indicators=PE, period="近三年")
    assert PE not in result["series"]
    assert reason in result["errors"][PE]
    assert result["requested_indicators"] == [PE]
    assert len(cap.raws) == 1 and cap.raws[0]["kind"] == "raw"
    assert json.loads((tmp_path / cap.raws[0]["raw_ref"]).read_text())["Result"]


@pytest.mark.parametrize("rows,reason", [
    ([["2026-10-09", 1], ["2026-10-09", 2]], "duplicate_date"),
    ([["2026-10-10", None], ["2026-10-10", 1]], "duplicate_date"),
    ([["2026-02-30", 1]], "invalid_date"),
    ([["2026-10-09", float("inf")]], "nonfinite_value"),
    ([["2026-10-09", False]], "invalid_value"),
    ([["2026-10-09"]], "invalid_row"),
])
def test_mapper_independently_rejects_bad_metric_before_consumption_csv(tmp_path, rows, reason):
    result, raws = mapped(tmp_path, payload(rows))
    assert result["status"] == "failed" and result["evidence"] == []
    assert raws == []
    assert reason in json.dumps(result, ensure_ascii=False)


@pytest.mark.parametrize("rows", [
    [["2026-10-08", 10], ["2026-10-09", 10], ["2026-10-12", 11]],
    [["2026-10-12", 11], ["2026-10-09", 10], ["2026-10-08", 10]],
    [["2026-10-09", 10], ["2026-10-12", 11], ["2026-10-08", 10]],
])
def test_mapper_one_canonical_sequence_drives_csv_latest_period_and_points(tmp_path, rows):
    result, raws = mapped(tmp_path, payload(rows))
    fields = {e["field"]: e for e in result["evidence"]}
    assert len(raws) == 1
    text = (tmp_path / raws[0]["raw_ref"]).read_text()
    assert text.splitlines()[0] == "date,pe_ttm"
    csv_rows = list(csv.DictReader(io.StringIO(text)))
    assert [r["date"] for r in csv_rows] == ["2026-10-08", "2026-10-09", "2026-10-12"]
    assert [float(r["pe_ttm"]) for r in csv_rows] == [10, 10, 11]
    assert fields["pe_ttm_latest"]["value"] == 11 and fields["pe_ttm_latest"]["period"] == "2026-10-12"
    assert fields["pe_ttm_points"]["value"] == len(csv_rows) == 3
    assert fields["pe_ttm_points"]["period"] == "2026-10-08..2026-10-12"
    assert all(e["raw_ref"] == raws[0]["raw_ref"] for e in result["evidence"])


@pytest.mark.parametrize("last", [0, -2])
def test_baidu_finite_nonpositive_last_value_is_not_replaced(tmp_path, last):
    result, _ = mapped(tmp_path, payload([["2026-10-08", 10], ["2026-10-09", last]]))
    value = next(e for e in result["evidence"] if e["field"] == "pe_ttm_latest")
    assert (value["value"], value["period"]) == (last, "2026-10-09")


def assert_missing_latest(result, day):
    assert all(e["field"] != "pe_ttm_latest" for e in result["evidence"])
    assert [(m["field"], m["period"]) for m in result["missing"]] == [("pe_ttm_latest", day)]
    assert result["missing"][0]["reason"]


def test_source_filters_are_disjoint_and_mapper_preserves_source_counters(monkeypatch, tmp_path):
    rows = [["2026-10-08", "1,010.5"], ["2026-10-09", 2], ["2026-10-10", None], ["2026-10-11", 3], ["2026-10-12", "--"]]
    mock_http(monkeypatch, {PE: rows})
    with _http.capture(str(tmp_path), "baidu", "valuation_history_global"):
        source = baidu.valuation_history_global("AAPL", indicators=PE, period="近三年")
    s = source["series"][PE]
    assert s["skipped_missing"] == 2 and s["dropped_weekend"] == 1
    result, _ = mapped(tmp_path, source)
    fields = {e["field"]: e for e in result["evidence"]}
    assert_missing_latest(result, "2026-10-12")
    assert fields["pe_ttm_points"]["value"] == 2
    assert result["extra"]["series_filters"][PE] == {"skipped_missing": 2, "dropped_weekend": 1}
    assert "缺值 2" in fields["pe_ttm_points"]["note"] and "周末 1" in fields["pe_ttm_points"]["note"]


def test_direct_mapper_missing_values_add_to_retained_counts(tmp_path):
    data = payload([["2026-10-08", 1], ["2026-10-09", "-"], ["2026-10-12", ""]])
    data["series"][PE].update(skipped_missing=3, dropped_weekend=2)
    result, _ = mapped(tmp_path, data)
    assert result["extra"]["series_filters"][PE] == {"skipped_missing": 5, "dropped_weekend": 2}
    assert_missing_latest(result, "2026-10-12")


@pytest.mark.parametrize("missing", [None, "", "-", "--"])
def test_direct_mapper_missing_friday_before_weekend_keeps_history_only(tmp_path, missing):
    rows = [["2026-10-11", 99], ["2026-10-09", missing], ["2026-10-08", 10], ["2026-10-10", None]]
    result, raws = mapped(tmp_path, payload(rows))
    assert_missing_latest(result, "2026-10-09")
    assert [(e["field"], e["value"]) for e in result["evidence"]] == [("pe_ttm_points", 1)]
    assert (tmp_path / raws[0]["raw_ref"]).read_text().splitlines() == ["date,pe_ttm", "2026-10-08,10.0"]
    assert result["extra"]["series_filters"][PE] == {"skipped_missing": 2, "dropped_weekend": 1}


@pytest.mark.parametrize("value", ["1,,2", "1e,2", ",12", "12,", "1,23", "1234,567", "1,234.5,6", "1,234e,2"])
@pytest.mark.parametrize("stage", ["source", "mapper"])
def test_malformed_comma_values_rejected_before_weekend_filtering(monkeypatch, tmp_path, value, stage):
    rows = [["2026-10-09", 10], ["2026-10-10", value]]
    if stage == "source":
        mock_http(monkeypatch, {PE: rows})
        with _http.capture(str(tmp_path), "baidu", "valuation_history_global") as cap:
            result = baidu.valuation_history_global("AAPL", indicators=PE, period="近三年")
        assert PE not in result["series"] and "invalid_value" in result["errors"][PE]
        assert len(cap.raws) == 1 and cap.raws[0]["kind"] == "raw"
        assert value in (tmp_path / cap.raws[0]["raw_ref"]).read_text()
    else:
        result, raws = mapped(tmp_path, payload(rows))
        assert result["status"] == "failed" and not result["evidence"] and not raws
        assert "invalid_value" in json.dumps(result, ensure_ascii=False)


@pytest.mark.parametrize("value,expected", [
    ("1,010.5", 1010.5), ("+1,234.50", 1234.5), ("-12,345,678.9", -12345678.9),
    ("1,234.5e-2", 12.345), ("1e2", 100), ("-1.25e+2", -125), (" 1,234 ", 1234),
])
def test_valid_grouped_and_scientific_values_survive_source_and_mapper(monkeypatch, tmp_path, value, expected):
    mock_http(monkeypatch, {PE: [["2026-10-09", value]]})
    with _http.capture(str(tmp_path), "baidu", "valuation_history_global"):
        source = baidu.valuation_history_global("AAPL", indicators=PE, period="近三年")
    assert source["series"][PE]["rows"] == [["2026-10-09", expected]]
    result, raws = mapped(tmp_path, source)
    fields = {e["field"]: e for e in result["evidence"]}
    assert fields["pe_ttm_latest"]["value"] == expected
    assert fields["pe_ttm_points"]["value"] == 1 and len(raws) == 1


def test_direct_mapper_filters_residual_weekends_and_accumulates_disjoint_counts(tmp_path):
    data = payload([["2026-10-12", None], ["2026-10-11", "--"], ["2026-10-10", 0], ["2026-10-09", 10]])
    data["series"][PE].update(skipped_missing=3, dropped_weekend=2)
    result, raws = mapped(tmp_path, data)
    fields = {e["field"]: e for e in result["evidence"]}
    csv_rows = list(csv.DictReader(io.StringIO((tmp_path / raws[0]["raw_ref"]).read_text())))
    assert csv_rows == [{"date": "2026-10-09", "pe_ttm": "10.0"}]
    assert_missing_latest(result, "2026-10-12")
    assert fields["pe_ttm_points"]["value"] == 1
    assert fields["pe_ttm_points"]["period"] == "2026-10-09..2026-10-09"
    assert result["extra"]["series_filters"][PE] == {"skipped_missing": 5, "dropped_weekend": 3}
    assert "缺值 5" in fields["pe_ttm_points"]["note"] and "周末 3" in fields["pe_ttm_points"]["note"]


def test_missing_weekday_without_history_still_fails_with_dated_gap(monkeypatch, tmp_path):
    mock_http(monkeypatch, {PE: [["2026-10-09", None], ["2026-10-10", 10]]})
    with _http.capture(str(tmp_path), "baidu", "valuation_history_global"):
        source = baidu.valuation_history_global("AAPL", indicators=PE, period="近三年")
    result, raws = mapped(tmp_path, source)
    assert result["status"] == "failed" and not result["evidence"] and not raws
    assert_missing_latest(result, "2026-10-09")


def test_direct_mapper_all_filtered_rows_fail_without_csv_and_retain_counts(tmp_path):
    data = payload([["2026-10-10", -2], ["2026-10-11", None]])
    data["series"][PE].update(skipped_missing=3, dropped_weekend=2)
    result, raws = mapped(tmp_path, data)
    assert result["status"] == "failed" and not result["evidence"] and not raws
    assert result["extra"]["series_filters"][PE] == {"skipped_missing": 4, "dropped_weekend": 3}


@pytest.mark.parametrize("change", [
    {"period": "近一年"}, {"requested_indicators": [PE, "市净率"]}, {"requested_indicators": None},
    {"requested_indicators": []}, {"series": {PE: {"rows": [["2026-10-09", 1]]}, "市净率": {"rows": [["2026-10-09", 2]]}}},
])
def test_c22_rejects_request_metadata_drift_without_writing_csv(tmp_path, change):
    result, raws = mapped(tmp_path, payload([["2026-10-09", 1]], **change))
    assert result["status"] == "failed" and result["evidence"] == [] and raws == []


def test_c22_requires_request_metadata_even_when_default_result_looks_right(tmp_path):
    data = payload([["2026-10-09", 1]])
    del data["requested_indicators"]
    result, raws = mapped(tmp_path, data)
    assert result["status"] == "failed" and not result["evidence"] and not raws


@pytest.mark.parametrize("bad_rows,reason", [
    ([["2026-10-09", 1], ["2026-10-09", 2]], "duplicate_date"),
    ([["2026-10-09", "1,,2"]], "invalid_value"),
])
def test_generic_multimetric_retains_partial_union_and_unit_guard(tmp_path, bad_rows, reason):
    data = {"period": "近一年", "series": {
        PE: {"rows": bad_rows},
        "市净率": {"rows": [["2026-10-09", 2], ["2026-10-08", 1], ["2026-10-10", 99]]},
        "市现率": {"rows": [["2026-10-12", 3]], "unit": "倍"},
        "总市值": {"rows": [["2026-10-08", 99]]},
    }, "errors": {}}
    result, raws = mapped(tmp_path, data, "baidu_valuation_global")
    fields = {e["field"]: e for e in result["evidence"]}
    assert "pe_ttm_latest" not in fields and "pe_ttm_points" not in fields and "market_cap_latest" not in fields
    assert fields["pb_latest"]["value"] == 2 and fields["pb_points"]["value"] == 2
    assert fields["pcf_points"]["value"] == 1
    assert any(reason in m["reason"] for m in result["missing"])
    assert any("量级不明" in m["reason"] for m in result["missing"])
    text = (tmp_path / raws[0]["raw_ref"]).read_text()
    assert [r["date"] for r in csv.DictReader(io.StringIO(text))] == ["2026-10-08", "2026-10-09", "2026-10-12"]
    assert result["extra"]["series_filters"]["市净率"] == {"skipped_missing": 0, "dropped_weekend": 1}
    assert "pe_ttm" not in text.splitlines()[0]


@pytest.mark.parametrize("endpoint,rows,extra,expected_status,exit_code", [
    ("baidu_pe_history_3y", {PE: [["2026-10-09", 1], ["2026-10-09", 1]]}, {}, "failed", 3),
    ("baidu_pe_history_3y", {PE: [["2026-10-09", 1]]}, {"period": "近一年"}, "failed", 3),
    ("baidu_pe_history_3y", {PE: [["2026-10-09", 1]], "市净率": [["2026-10-09", 2]]}, {"indicators": PE + ",市净率"}, "failed", 3),
    ("baidu_valuation_global", {PE: [["2026-10-09", 1], ["2026-10-09", 1]], "市净率": [["2026-10-09", 2]]}, {"indicators": PE + ",市净率"}, "partial", 2),
    ("baidu_pe_history_3y", {PE: [["2026-10-09", 2], ["2026-10-08", 1]]}, {}, "ok", 0),
])
def test_real_fetch_endpoint_preserves_http_raws_on_source_rejection_and_arg_override(monkeypatch, capsys, tmp_path, endpoint, rows, extra, expected_status, exit_code):
    calls = mock_http(monkeypatch, rows)
    monkeypatch.setattr(sys, "argv", ["fetch_endpoint.py", "--endpoint", endpoint, "--symbol", "AAPL", "--out-dir", str(tmp_path), "--args", json.dumps(extra)])
    with pytest.raises(SystemExit) as ex:
        fetch_endpoint.main()
    result = json.loads(capsys.readouterr().out)
    assert (result["status"], ex.value.code) == (expected_status, exit_code)
    assert len(calls) == len(rows)
    raws = result["extra"]["raw_files"]
    http_raws = [r for r in raws if not Path(r).name.startswith("extracted_")]
    assert len(http_raws) == len(rows)
    for ref in raws:
        assert (tmp_path / ref).exists()
    assert json.loads((tmp_path / "fetch" / (endpoint + ".json")).read_text()) == result
    if expected_status == "failed":
        assert result["evidence"] == [] and len(raws) == len(http_raws)
    else:
        assert len(raws) == len(http_raws) + 1
    if expected_status == "partial":
        assert {e["field"] for e in result["evidence"]} == {"pb_latest", "pb_points"}


@pytest.mark.parametrize("with_sibling", [False, True])
@pytest.mark.parametrize("rows,counts,reason", [
    ([["2026-10-10", -2], ["2026-10-11", None]], {"skipped_missing": 1, "dropped_weekend": 1}, "过滤后无可用序列"),
    ([], {"skipped_missing": 0, "dropped_weekend": 0}, "源返回空序列"),
])
def test_source_to_mapper_empty_result_preserves_filter_counts_and_reason(monkeypatch, tmp_path, with_sibling, rows, counts, reason):
    requested = {PE: rows}
    if with_sibling:
        requested["市净率"] = [["2026-10-09", 2]]
    mock_http(monkeypatch, requested)
    with _http.capture(str(tmp_path), "baidu", "valuation_history_global") as cap:
        source = baidu.valuation_history_global("AAPL", indicators=",".join(requested), period="近三年")
    assert len(cap.raws) == len(requested)
    assert PE not in source["series"]
    result, raws = mapped(tmp_path, source, "baidu_valuation_global")
    if not with_sibling:
        assert result["status"] == "failed"
    assert result["extra"]["series_filters"][PE] == counts
    assert any(reason in item["reason"] for item in result["missing"])
    assert {e["field"] for e in result["evidence"]} == ({"pb_latest", "pb_points"} if with_sibling else set())
    assert len(raws) == int(with_sibling)


@pytest.mark.parametrize("first_bad", [False, True])
def test_source_fetches_repeated_indicator_once_and_keeps_request_metadata(monkeypatch, tmp_path, first_bad):
    calls = []
    good, bad = [["2026-10-09", 10]], [["2026-10-09", 10], ["2026-10-09", 11]]

    def get(url, params=None, **kwargs):
        ind = params["query"]
        number = calls.count(ind)
        calls.append(ind)
        rows = (bad if first_bad == (number == 0) else good) if ind == PE else [["2026-10-09", 2]]
        body = {"Result": [{"DisplayData": {"resultData": {"tplData": {"result": {"chartInfo": [{"body": rows, "unit": ""}]}}}}}]}
        return SimpleNamespace(content=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, url=url,
                               json=lambda: body, raise_for_status=lambda: None)

    monkeypatch.setattr(_http, "_session", lambda _: SimpleNamespace(get=get))
    with _http.capture(str(tmp_path), "baidu", "valuation_history_global") as cap:
        source = baidu.valuation_history_global("AAPL", indicators=f"{PE},{PE},市净率", period="近三年")
    assert calls == [PE, "市净率"]
    assert len(cap.raws) == 2
    assert source["requested_indicators"] == [PE, PE, "市净率"]
    assert not (set(source["series"]) & set(source["errors"]))
    result, _ = mapped(tmp_path, source, "baidu_valuation_global")
    assert bool(result["missing"]) is first_bad
    expected = {"pb_latest", "pb_points"} | (set() if first_bad else {"pe_ttm_latest", "pe_ttm_points"})
    assert {e["field"] for e in result["evidence"]} == expected


@pytest.mark.parametrize("with_sibling", [False, True])
def test_mapper_rejects_metric_with_conflicting_success_and_error(tmp_path, with_sibling):
    data = payload([["2026-10-09", 10]], errors={PE: "duplicate_date: 2026-10-09"})
    if with_sibling:
        data["series"]["市净率"] = {"rows": [["2026-10-09", 2]]}
    result, raws = mapped(tmp_path, data, "baidu_valuation_global")
    if not with_sibling:
        assert result["status"] == "failed"
    assert {e["field"] for e in result["evidence"]} == ({"pb_latest", "pb_points"} if with_sibling else set())
    assert any("duplicate_date" in item["reason"] for item in result["missing"])
    assert len(raws) == int(with_sibling)
    if raws:
        assert (tmp_path / raws[0]["raw_ref"]).read_text().splitlines()[0] == "date,pb"


def test_c22_rejects_duplicate_requested_indicator_even_after_single_source_fetch(monkeypatch, tmp_path):
    calls = mock_http(monkeypatch, {PE: [["2026-10-09", 10]]})
    with _http.capture(str(tmp_path), "baidu", "valuation_history_global"):
        source = baidu.valuation_history_global("AAPL", indicators=f"{PE},{PE}", period="近三年")
    assert len(calls) == 1
    assert source["requested_indicators"] == [PE, PE]
    result, raws = mapped(tmp_path, source)
    assert result["status"] == "failed" and not result["evidence"] and not raws
