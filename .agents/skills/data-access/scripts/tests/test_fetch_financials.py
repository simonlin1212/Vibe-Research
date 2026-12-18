"""Offline CLI regressions for the A-share quarterly financial fallback."""
from __future__ import annotations

import hashlib
import io
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import akshare
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import common
import fetch_financials


PERIODS = (
    "2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31",
    "2025-09-30", "2025-06-30", "2025-03-31", "2024-12-31",
)
PREVIOUS_PERIODS = (*PERIODS[1:], "2024-09-30")
REVENUE = "revenue_cum"
PARENT = "net_profit_parent_cum"
DEDUCTED = "net_profit_deducted_cum"
EPS = "eps_basic_cum"


def abstract(periods=PERIODS):
    return pd.DataFrame({
        "指标": ["营业总收入", "归母净利润", "扣非净利润", "基本每股收益"],
        **{p.replace("-", ""): [12_000.0, 900.0, 800.0, 1.25] for p in periods},
    })


def lrb_response(eps_missing=None, *, periods=PERIODS):
    reports = {}
    for period in periods:
        reports[period.replace("-", "")] = {"data": [
            {"item_title": "营业总收入", "item_value": "12,000"},
            {"item_title": "归属于母公司所有者的净利润", "item_value": "900"},
            {"item_title": "基本每股收益", "item_value": None if period == eps_missing else "1.25"},
        ]}
    return json.dumps({"result": {"data": {"report_list": reports}}}).encode()


def eastmoney_rows(symbol="300476", market="SZ", *, periods=PERIODS):
    return [{
        "SECUCODE": f"{symbol}.{market}",
        "SECURITY_CODE": symbol,
        "REPORT_DATE": f"{period} 00:00:00",
        "NOTICE_DATE": "2026-10-30 00:00:00",
        "UPDATE_DATE": "2026-11-02 00:00:00",
        "KCFJCXSYJLR": 800.0,
        "EPSJB": 1.25,
        "TOTALOPERATEREVE": 99_999.0,
        "PARENTNETPROFIT": 99_999.0,
    } for period in periods]


def eastmoney_response(rows):
    return json.dumps({"success": True, "code": 0, "result": {"data": rows}}, indent=2).encode()


@pytest.fixture
def run_financials(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(common, "EM_LOCK_PATH", str(tmp_path / "eastmoney.lock"))

    def run(primary, lrb=None, eastmoney=None, *, symbol="300476", periods=8, eastmoney_status=200):
        calls = []

        def get_abstract(*, symbol):
            calls.append(("sina_abstract", symbol))
            if primary is None:
                raise OSError("新浪摘要测试不可用")
            return primary

        def urlopen(request, *, timeout):
            url = urllib.parse.urlsplit(request.full_url)
            query = urllib.parse.parse_qs(url.query)
            if url.netloc == "quotes.sina.cn":
                calls.append(("sina_report", query["paperCode"][0]))
                content = lrb
            elif url.netloc == "datacenter.eastmoney.com":
                assert url.path == "/securities/api/data/get"
                assert query["type"] == ["RPT_F10_FINANCE_MAINFINADATA"]
                assert query["st"] == ["REPORT_DATE"]
                assert query["ps"] == [str(periods)]
                calls.append(("eastmoney", query["filter"][0]))
                content = eastmoney
            else:
                pytest.fail(f"unexpected network target {url.netloc}")
            if content is None:
                raise urllib.error.URLError("测试源不可用")
            return io.BytesIO(content)

        def em_get(url, *, params=None, headers=None, timeout=15):
            # 东财走 common.em_get;这里换成同一个假网络,代理回退另有专门用例。
            request = urllib.request.Request(f"{url}?{urllib.parse.urlencode(params or {})}", headers=headers or {})
            return SimpleNamespace(status_code=eastmoney_status, content=urlopen(request, timeout=timeout).read())

        monkeypatch.setattr(akshare, "stock_financial_abstract", get_abstract)
        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(fetch_financials, "em_get", em_get)
        monkeypatch.setattr(sys, "argv", [
            "fetch_financials.py", "--symbol", symbol, "--periods", str(periods),
            "--required-periods", "8", "--out-dir", str(tmp_path),
        ])
        with pytest.raises(SystemExit) as exit_info:
            fetch_financials.main()
        result = json.loads(capsys.readouterr().out)
        assert json.loads((tmp_path / "fetch" / "fetch_financials.json").read_bytes()) == result
        return exit_info.value.code, result, calls

    return run


def evidence_by_cell(result):
    by_cell = {(e["field"], e["period"]): e for e in result["evidence"]}
    assert len(by_cell) == len(result["evidence"])
    return by_cell


def test_full_sina_lrb_fallback_maps_cumulative_eps(run_financials):
    code, result, _ = run_financials(None, lrb_response())
    assert (code, result["status"], result["primary_source"]) == (2, "partial", "sina_report")
    assert {(e["field"], e["period"]) for e in result["evidence"]} == {
        (field, period) for field in (REVENUE, PARENT, EPS) for period in PERIODS
    }
    eps = [e for e in result["evidence"] if e["field"] == EPS]
    assert {(e["value"], e["unit"], e["source"]) for e in eps} == {(1.25, "元/股", "sina_report")}


def test_primary_missing_only_optional_eps_makes_no_fallback_request(run_financials):
    code, result, calls = run_financials(abstract().iloc[:3], lrb_response(), eastmoney_response(eastmoney_rows()))
    assert (code, result["status"], result["missing"]) == (0, "ok", [])
    assert calls == [("sina_abstract", "300476")]
    assert not any(e["field"] == EPS for e in result["evidence"])


def test_sina_lrb_partial_backfill_also_fills_eps(run_financials):
    primary = abstract()
    primary.loc[[0, 3], "20260930"] = None
    code, result, calls = run_financials(primary, lrb_response())
    cells = evidence_by_cell(result)
    assert (code, result["status"], result["missing"]) == (2, "partial", [])
    assert cells[REVENUE, PERIODS[0]]["source"] == cells[EPS, PERIODS[0]]["source"] == "sina_report"
    assert calls == [("sina_abstract", "300476"), ("sina_report", "sz300476")]



def test_sina_lrb_backfill_reports_overlapping_conflicts(run_financials, tmp_path):
    primary = abstract()
    primary.loc[0, "20260930"] = None
    payload = json.loads(lrb_response())
    report = payload["result"]["data"]["report_list"]["20260930"]["data"]
    report[1]["item_value"] = "850"
    report[2]["item_value"] = "1.10"
    content = json.dumps(payload).encode()

    code, result, calls = run_financials(primary, content)
    assert (code, result["status"], result["missing"]) == (2, "partial", [])
    assert [source for source, _ in calls] == ["sina_abstract", "sina_report"]
    cells = evidence_by_cell(result)
    assert cells[REVENUE, PERIODS[0]]["source"] == "sina_report"
    conflicts = result["extra"]["source_conflicts"]
    assert {(c["field"], c["period"], c["candidate_value"]) for c in conflicts} == {
        (PARENT, PERIODS[0], 850.0), (EPS, PERIODS[0], 1.10),
    }
    for conflict in conflicts:
        kept = cells[conflict["field"], conflict["period"]]
        assert conflict["kept_evidence_id"] == kept["id"]
        assert conflict["kept_value"] == kept["value"]
        assert conflict["kept_source"] == kept["source"] == "sina_abstract"
        assert conflict["candidate_source"] == "sina_report"
        assert (tmp_path / conflict["candidate_raw_ref"]).read_bytes() == content


@pytest.mark.parametrize("lrb_first", [True, False], ids=["lrb-then-eastmoney", "eastmoney-then-lrb"])
def test_backfill_conflicts_accumulate_across_both_source_orders(run_financials, lrb_first):
    latest, previous = PERIODS[:2]
    primary = abstract(PREVIOUS_PERIODS)
    primary.loc[2, "20260630"] = None
    if lrb_first:
        primary.loc[0, "20260630"] = None
    payload = json.loads(lrb_response())
    for period in (latest, previous):
        payload["result"]["data"]["report_list"][period.replace("-", "")]["data"][2]["item_value"] = "1.10"
    rows = eastmoney_rows()
    rows[1]["EPSJB"] = 1.40

    code, result, calls = run_financials(primary, json.dumps(payload).encode(), eastmoney_response(rows))
    assert (code, result["status"], result["missing"]) == (2, "partial", [])
    first, second = ("sina_report", "eastmoney") if lrb_first else ("eastmoney", "sina_report")
    assert [source for source, _ in calls] == ["sina_abstract", first, second]
    cells = evidence_by_cell(result)
    assert (cells[EPS, previous]["source"], cells[EPS, previous]["value"]) == ("sina_abstract", 1.25)
    latest_value, candidate_value = (1.10, 1.25) if lrb_first else (1.25, 1.10)
    assert (cells[EPS, latest]["source"], cells[EPS, latest]["value"]) == (first, latest_value)
    conflicts = result["extra"]["source_conflicts"]
    assert len(conflicts) == 3
    assert {(c["field"], c["period"], c["kept_source"], c["candidate_source"], c["candidate_value"])
            for c in conflicts} == {
        (EPS, previous, "sina_abstract", "sina_report", 1.10),
        (EPS, previous, "sina_abstract", "eastmoney", 1.40),
        (EPS, latest, first, second, candidate_value),
    }
    for conflict in conflicts:
        kept = cells[conflict["field"], conflict["period"]]
        assert (conflict["kept_evidence_id"], conflict["kept_value"]) == (kept["id"], kept["value"])


@pytest.mark.parametrize(("notice_date", "update_date", "reasons"), [
    ("2026-09-29 00:00:00", "2026-11-02 00:00:00", ["notice_date_before_report_date"]),
    ("2026-10-30 00:00:00", "2026-09-29 00:00:00", [
        "update_date_before_report_date", "update_date_before_notice_date",
    ]),
    ("2026-10-30 00:00:00", "2026-10-28 00:00:00", ["update_date_before_notice_date"]),
    ("2026-09-28 00:00:00", "2026-09-29 00:00:00", [
        "notice_date_before_report_date", "update_date_before_report_date",
    ]),
])
def test_eastmoney_rejects_inconsistent_dates_and_preserves_raw_diagnostics(
    run_financials, tmp_path, notice_date, update_date, reasons,
):
    primary = abstract()
    primary.loc[[2, 3], ["20260930", "20260630"]] = None
    rows = eastmoney_rows()
    rows[0].update(NOTICE_DATE=notice_date, UPDATE_DATE=update_date)
    content = eastmoney_response(rows)

    code, result, _ = run_financials(primary, eastmoney=content)
    assert (code, result["status"]) == (2, "partial")
    assert result["missing"] == [{"field": DEDUCTED, "period": PERIODS[0]}]
    cells = evidence_by_cell(result)
    assert (DEDUCTED, PERIODS[0]) not in cells and (EPS, PERIODS[0]) not in cells
    assert cells[DEDUCTED, PERIODS[1]]["source"] == cells[EPS, PERIODS[1]]["source"] == "eastmoney"
    assert result["extra"]["periods"] == list(PERIODS)
    assert PERIODS[0] not in result["extra"]["eastmoney_reports"]
    [issue] = result["extra"]["eastmoney_row_issues"]
    assert (issue["period"], issue["window"], issue["reasons"]) == (PERIODS[0], "inside", reasons)
    assert {name: issue[name] for name in ("REPORT_DATE", "NOTICE_DATE", "UPDATE_DATE")} == {
        name: rows[0][name] for name in ("REPORT_DATE", "NOTICE_DATE", "UPDATE_DATE")
    }
    assert (tmp_path / issue["raw_ref"]).read_bytes() == content
    assert issue["raw_sha256"] == hashlib.sha256(content).hexdigest()


@pytest.mark.parametrize("date", ["2026-09-30 00:00:00", "2026-10-30 00:00:00"])
def test_eastmoney_accepts_equal_report_notice_and_update_boundaries(run_financials, date):
    primary = abstract()
    primary.loc[2, "20260930"] = None
    rows = eastmoney_rows()
    rows[0].update(NOTICE_DATE=date, UPDATE_DATE=date)

    code, result, _ = run_financials(primary, eastmoney=eastmoney_response(rows))
    assert (code, result["status"], result["missing"]) == (2, "partial", [])
    assert evidence_by_cell(result)[DEDUCTED, PERIODS[0]]["as_of"] == date[:10]
    assert "eastmoney_row_issues" not in result["extra"]


def test_eastmoney_after_lrb_keeps_partial_and_raw_provenance(run_financials, tmp_path):
    content = eastmoney_response(eastmoney_rows())
    code, result, calls = run_financials(None, lrb_response(eps_missing=PERIODS[0]), content)
    assert (code, result["status"], result["missing"]) == (2, "partial", [])
    assert result["primary_source"] == "sina_report"
    assert result["extra"]["degraded"]
    assert calls == [
        ("sina_abstract", "300476"), ("sina_report", "sz300476"),
        ("eastmoney", '(SECUCODE="300476.SZ")'),
    ]
    cells = evidence_by_cell(result)
    eastmoney_evidence = {cell for cell, e in cells.items() if e["source"] == "eastmoney"}
    assert eastmoney_evidence == {(DEDUCTED, period) for period in PERIODS} | {(EPS, PERIODS[0])}
    for field, period in eastmoney_evidence:
        e = cells[field, period]
        report = result["extra"]["eastmoney_reports"][period]
        assert e["unit"] == ("元" if field == DEDUCTED else "元/股")
        assert report["NOTICE_DATE"] == "2026-10-30 00:00:00"
        assert report["UPDATE_DATE"] == "2026-11-02 00:00:00"
        assert (report["source"], e["as_of"]) == ("eastmoney", "2026-11-02")
        assert report["raw_ref"] == e["raw_ref"]
        assert report["raw_sha256"] == hashlib.sha256(content).hexdigest()
        assert (tmp_path / e["raw_ref"]).read_bytes() == content


def test_eastmoney_fills_missing_cells_and_records_conflicts_without_overwriting(run_financials):
    primary = abstract()
    primary.loc[[2, 3], "20260930"] = None
    primary.loc[3, "20260630"] = None  # 这一期只缺可选 EPS
    rows = eastmoney_rows("688041", "SH")
    rows[1]["KCFJCXSYJLR"] = 975.0
    code, result, calls = run_financials(primary, eastmoney=eastmoney_response(rows), symbol="688041")
    cells = evidence_by_cell(result)
    assert (code, result["status"], result["missing"]) == (2, "partial", [])
    assert calls == [("sina_abstract", "688041"), ("eastmoney", '(SECUCODE="688041.SH")')]
    assert {(f, p) for (f, p), e in cells.items() if e["source"] == "eastmoney"} == {
        (DEDUCTED, PERIODS[0]), (EPS, PERIODS[0]),
    }
    assert (cells[DEDUCTED, PERIODS[0]]["value"], cells[DEDUCTED, PERIODS[1]]["value"]) == (800.0, 800.0)
    assert (EPS, PERIODS[1]) not in cells
    [conflict] = result["extra"]["source_conflicts"]
    assert (conflict["field"], conflict["period"]) == (DEDUCTED, PERIODS[1])
    assert (conflict["kept_value"], conflict["kept_source"]) == (800.0, "sina_abstract")
    assert (conflict["candidate_value"], conflict["candidate_source"]) == (975.0, "eastmoney")


@pytest.mark.parametrize(("field", "wrong"), [
    ("SECURITY_CODE", "688041"), ("SECUCODE", "300476.SH"), ("SECURITY_CODE", None),
])
def test_eastmoney_rejects_mixed_or_missing_security_identity(run_financials, field, wrong):
    primary = abstract()
    primary.loc[2, "20260930"] = None
    rows = eastmoney_rows()
    rows[-1][field] = wrong
    code, result, calls = run_financials(primary, eastmoney=eastmoney_response(rows))
    assert (code, result["status"]) == (2, "partial")
    assert calls[-1][0] == "eastmoney"
    assert all(e["source"] != "eastmoney" for e in result["evidence"])
    assert result["missing"] == [{"field": DEDUCTED, "period": PERIODS[0]}]
    assert any(e["source"] == "eastmoney" and "证券身份" in e["error"] for e in result["errors"])


def test_eight_present_columns_with_an_entire_missing_quarter_are_incomplete(run_financials):
    absent = PERIODS[1]
    primary = abstract((PERIODS[0], *PERIODS[2:], "2024-09-30"))
    code, result, calls = run_financials(primary)
    assert (code, result["status"]) == (2, "partial")
    assert {m["field"] for m in result["missing"] if m["period"] == absent} == {REVENUE, PARENT, DEDUCTED}
    assert [source for source, _ in calls] == ["sina_abstract", "sina_report", "eastmoney"]



def test_an_entire_quarter_can_be_filled_without_extending_requested_history(run_financials):
    absent = PERIODS[1]
    older = "2024-09-30"
    primary = abstract((PERIODS[0], *PERIODS[2:], older))
    content = eastmoney_response(eastmoney_rows())
    code, result, _ = run_financials(primary, lrb_response(), content)
    assert (code, result["status"], result["missing"]) == (2, "partial", [])
    assert result["extra"]["periods"] == list(PERIODS)
    cells = evidence_by_cell(result)
    assert {e["period"] for e in cells.values()} == set(PERIODS)
    assert cells[REVENUE, absent]["source"] == cells[PARENT, absent]["source"] == "sina_report"
    assert cells[DEDUCTED, absent]["source"] == "eastmoney"


def test_invalid_numeric_values_leave_gaps_and_zero_is_preserved(run_financials):
    primary = abstract()
    primary.loc[2, ["20260930", "20260630", "20260331"]] = None
    rows = eastmoney_rows()
    rows[0]["KCFJCXSYJLR"] = 0
    rows[1]["KCFJCXSYJLR"] = "NaN"
    rows[2]["KCFJCXSYJLR"] = True
    code, result, _ = run_financials(primary, eastmoney=eastmoney_response(rows))
    cells = evidence_by_cell(result)
    assert (code, result["status"]) == (2, "partial")
    assert cells[DEDUCTED, PERIODS[0]]["value"] == 0
    assert result["missing"] == [{"field": DEDUCTED, "period": p} for p in PERIODS[1:3]]


def test_eastmoney_alone_cannot_fill_sina_required_fields(run_financials):
    code, result, _ = run_financials(None, eastmoney=eastmoney_response(eastmoney_rows()))
    assert (code, result["status"], result["primary_source"]) == (2, "partial", "eastmoney")
    assert {e["field"] for e in result["evidence"]} == {DEDUCTED, EPS}
    assert {m["field"] for m in result["missing"]} == {REVENUE, PARENT}


def test_all_sources_unavailable_keep_failed_status(run_financials):
    code, result, calls = run_financials(None)
    assert (code, result["status"], result["evidence"]) == (3, "failed", [])
    assert [source for source, _ in calls] == ["sina_abstract", "sina_report", "eastmoney"]
    assert {e["source"] for e in result["errors"]} == {"sina_abstract", "sina_report", "eastmoney"}


def eastmoney_rows_with_issue(period, issue):
    rows = eastmoney_rows(periods=(period, period) if issue == "duplicate_period" else (period,))
    if issue == "duplicate_period":
        rows[1]["KCFJCXSYJLR"] = 975.0
        rows[1]["UPDATE_DATE"] = "2026-11-03 00:00:00"
    elif issue == "invalid_notice_date":
        rows[0]["NOTICE_DATE"] = None
    elif issue == "invalid_update_date":
        rows[0]["UPDATE_DATE"] = "invalid-date"
    return rows


# A: behaviors fixed after the REVIEW-01 findings.
@pytest.mark.parametrize("keep_inner_conflict", [True, False], ids=["inner-and-outer", "outer-only"])
def test_a_conflicts_reference_only_final_evidence_after_window_trimming(run_financials, keep_inner_conflict):
    backfilled_period, inner_conflict = PERIODS[1:3]
    older = "2024-09-30"
    primary = abstract((PERIODS[0], *PERIODS[2:], older))
    eastmoney_periods = (*PERIODS[:5], *PERIODS[6:], older)
    rows = eastmoney_rows(periods=eastmoney_periods)
    assert len(primary.columns) - 1 == len(rows) == 8
    rows[-1]["KCFJCXSYJLR"] = 975.0
    if keep_inner_conflict:
        rows[2]["KCFJCXSYJLR"] = 910.0

    code, result, calls = run_financials(primary, eastmoney=eastmoney_response(rows), periods=8)
    assert (code, result["status"]) == (2, "partial")
    assert [source for source, _ in calls] == ["sina_abstract", "sina_report", "eastmoney"]
    cells = evidence_by_cell(result)
    assert result["extra"]["periods"] == list(PERIODS)
    assert all(e["period"] != older for e in cells.values())
    assert cells[DEDUCTED, backfilled_period]["source"] == "eastmoney"
    assert result["missing"] == [
        {"field": REVENUE, "period": backfilled_period},
        {"field": PARENT, "period": backfilled_period},
    ]

    if not keep_inner_conflict:
        assert "source_conflicts" not in result["extra"]
        return
    [conflict] = result["extra"]["source_conflicts"]
    kept = cells[DEDUCTED, inner_conflict]
    assert (conflict["field"], conflict["period"]) == (DEDUCTED, inner_conflict)
    assert conflict["kept_evidence_id"] == kept["id"]
    assert kept["value"] == conflict["kept_value"] == 800.0
    assert conflict["candidate_value"] == 910.0


@pytest.mark.parametrize(("period", "issue", "window"), [
    ("2024-09-30", "invalid_update_date", "outside"),
    ("2024-09-30", "duplicate_period", "outside"),
    ("2024-09-29", "non_quarter_end", "outside"),
    ("2026-06-29", "non_quarter_end", "inside"),
])
def test_a_eastmoney_row_anomalies_do_not_discard_valid_latest_quarter(run_financials, period, issue, window):
    primary = abstract()
    primary.loc[2, "20260930"] = None
    rows = eastmoney_rows(periods=(PERIODS[0],)) + eastmoney_rows_with_issue(period, issue)

    code, result, _ = run_financials(primary, eastmoney=eastmoney_response(rows), periods=8)
    assert (code, result["status"], result["missing"]) == (2, "partial", [])
    assert result["extra"]["periods"] == list(PERIODS)
    assert result["extra"]["degraded"]
    cells = evidence_by_cell(result)
    assert cells[DEDUCTED, PERIODS[0]]["source"] == "eastmoney"
    assert all(e["period"] != period for e in cells.values())
    issues = result["extra"]["eastmoney_row_issues"]
    assert len(issues) == len(rows) - 1
    assert all(i["period"] == period and i["window"] == window and issue in i["reasons"] for i in issues)


@pytest.mark.parametrize("issue", ["invalid_notice_date", "invalid_update_date", "duplicate_period"])
def test_a_rejected_standard_quarter_remains_required(run_financials, issue):
    latest, good_period = PERIODS[:2]
    older = "2024-09-30"
    primary = abstract((*PERIODS[1:], older))
    primary.loc[2, "20260630"] = None
    rows = eastmoney_rows_with_issue(latest, issue) + eastmoney_rows(periods=(good_period, older))

    code, result, _ = run_financials(primary, eastmoney=eastmoney_response(rows), periods=8)
    assert (code, result["status"]) == (2, "partial")
    cells = evidence_by_cell(result)
    assert cells[DEDUCTED, good_period]["source"] == "eastmoney"
    assert result["extra"]["periods"] == list(PERIODS)
    assert not any(e["period"] in (latest, older) for e in cells.values())
    assert result["missing"] == [{"field": f, "period": latest} for f in (REVENUE, PARENT, DEDUCTED)]
    issues = result["extra"]["eastmoney_row_issues"]
    assert len(issues) == len(rows) - 2
    assert all(i["period"] == latest and i["window"] == "inside" and issue in i["reasons"] for i in issues)
    assert latest not in result["extra"]["eastmoney_reports"]


def test_a_last_known_quarter_contributes_to_missing_even_without_eastmoney_values(run_financials):
    latest, previous = PERIODS[:2]
    older = "2024-09-30"
    primary = abstract((*PERIODS[1:], older))
    primary.loc[2, "20260630"] = None
    rows = eastmoney_rows_with_issue(latest, "invalid_update_date")

    code, result, _ = run_financials(primary, eastmoney=eastmoney_response(rows), periods=8)
    assert (code, result["status"]) == (2, "partial")
    assert result["extra"]["periods"] == list(PERIODS)
    assert result["missing"] == [
        {"field": REVENUE, "period": latest},
        {"field": PARENT, "period": latest},
        {"field": DEDUCTED, "period": latest},
        {"field": DEDUCTED, "period": previous},
    ]
    assert result["used_sources"] == ["sina_abstract"]
    [issue] = result["extra"]["eastmoney_row_issues"]
    assert issue["period"] == latest and issue["window"] == "inside"


# B: rejection and raw preservation contracts already present in r01.
def test_b_eastmoney_response_bytes_preserved_when_nothing_added(run_financials, tmp_path):
    primary = abstract()
    primary.loc[0, "20260930"] = None
    content = eastmoney_response(eastmoney_rows())

    code, result, calls = run_financials(primary, eastmoney=content, periods=8)
    assert (code, result["status"]) == (2, "partial")
    assert calls[-1][0] == "eastmoney"
    assert result["used_sources"] == ["sina_abstract"]
    assert result["extra"].get("backfilled", 0) == 0
    assert result["missing"] == [{"field": REVENUE, "period": PERIODS[0]}]
    report = result["extra"]["eastmoney_reports"][PERIODS[0]]
    assert (tmp_path / report["raw_ref"]).read_bytes() == content
    assert report["raw_sha256"] == hashlib.sha256(content).hexdigest()


@pytest.mark.parametrize(("field", "error_fragment"), [
    ("REPORT_DATE", "报告期"),
    ("SECUCODE", "证券身份"),
    ("SECURITY_CODE", "证券身份"),
])
def test_b_eastmoney_rejects_entire_response_with_unverifiable_row(run_financials, field, error_fragment):
    primary = abstract()
    primary.loc[2, "20260930"] = None
    rows = eastmoney_rows(periods=(PERIODS[0], "2024-09-30"))
    if field == "REPORT_DATE":
        rows[1][field] = "invalid-date"
    else:
        del rows[1][field]

    code, result, calls = run_financials(primary, eastmoney=eastmoney_response(rows), periods=8)
    assert (code, result["status"]) == (2, "partial")
    assert calls[-1][0] == "eastmoney"
    assert not any(e["source"] == "eastmoney" for e in result["evidence"])
    assert result["missing"] == [{"field": DEDUCTED, "period": PERIODS[0]}]
    assert any(e["source"] == "eastmoney" and error_fragment in e["error"] for e in result["errors"])


# FIX-02: a later reporting window can expose new required fields.
def test_fix02_a_after_eastmoney_lrb_fills_new_quarter_and_preserves_conflicts(run_financials):
    latest, previous, inner_conflict = PERIODS[:3]
    older = PREVIOUS_PERIODS[-1]
    primary = abstract(PREVIOUS_PERIODS)
    primary.loc[2, "20260630"] = None
    rows = eastmoney_rows(periods=(*PERIODS[:5], *PERIODS[6:], older))
    rows[2]["KCFJCXSYJLR"] = 910.0
    rows[-1]["KCFJCXSYJLR"] = 975.0
    assert len(primary.columns) - 1 == len(rows) == 8

    code, result, calls = run_financials(primary, lrb_response(), eastmoney_response(rows), periods=8)
    assert (code, result["status"], result["missing"]) == (2, "partial", [])
    assert [source for source, _ in calls] == ["sina_abstract", "eastmoney", "sina_report"]
    assert result["extra"]["periods"] == list(PERIODS)
    cells = evidence_by_cell(result)
    assert cells[DEDUCTED, latest]["source"] == cells[DEDUCTED, previous]["source"] == "eastmoney"
    assert cells[REVENUE, latest]["source"] == cells[PARENT, latest]["source"] == "sina_report"
    assert all(e["period"] != older for e in cells.values())
    [conflict] = result["extra"]["source_conflicts"]
    assert (conflict["period"], conflict["kept_evidence_id"]) == (inner_conflict, cells[DEDUCTED, inner_conflict]["id"])
    assert result["extra"]["backfilled"] == 5
    assert result["extra"]["degraded"] == "已用新浪利润表补齐 2 项;已用东方财富补齐 3 项"
    assert result["extra"]["fields"] == sorted((REVENUE, PARENT, DEDUCTED, EPS))


def test_fix02_a_final_window_reconciles_conflict_ids_counts_and_row_issues(run_financials):
    latest, inner_conflict = "2026-12-31", PERIODS[2]
    evicted = PERIODS[-1]
    issue_period = "2025-02-15"
    primary = abstract(PREVIOUS_PERIODS)
    primary.loc[2, ["20260630", "20241231"]] = None
    rows = eastmoney_rows(periods=(*PERIODS[:5], *PERIODS[6:], issue_period))
    rows[2]["KCFJCXSYJLR"] = 910.0
    rows[-2]["EPSJB"] = 1.33  # 这一期先在东财合并窗口内，利润表带回更新一期后被裁掉。
    lrb = lrb_response(periods=(latest, *PERIODS[:-1]))

    code, result, calls = run_financials(primary, lrb, eastmoney_response(rows), periods=8)
    assert (code, result["status"]) == (2, "partial")
    assert result["extra"]["periods"] == [latest, *PERIODS[:-1]]
    assert [source for source, _ in calls] == ["sina_abstract", "eastmoney", "sina_report"]
    assert result["missing"] == [{"field": DEDUCTED, "period": latest}]
    cells = evidence_by_cell(result)
    assert all(e["period"] != evicted for e in cells.values())
    [conflict] = result["extra"]["source_conflicts"]
    assert (conflict["period"], conflict["kept_evidence_id"]) == (inner_conflict, cells[DEDUCTED, inner_conflict]["id"])
    [issue] = result["extra"]["eastmoney_row_issues"]
    assert (issue["period"], issue["window"]) == (issue_period, "outside")
    assert result["extra"]["backfilled"] == 8
    assert result["extra"]["degraded"] == (
        "已用新浪利润表补齐 5 项;已用东方财富补齐 3 项;关键字段×报告期仍缺失 1 处,见 missing"
    )


def test_fix02_a_late_lrb_failure_keeps_eastmoney_evidence_and_records_error(run_financials):
    latest, previous = PERIODS[:2]
    primary = abstract(PREVIOUS_PERIODS)
    primary.loc[2, "20260630"] = None
    content = eastmoney_response(eastmoney_rows(periods=(latest, previous)))

    code, result, calls = run_financials(primary, eastmoney=content, periods=8)
    assert (code, result["status"]) == (2, "partial")
    assert [source for source, _ in calls] == ["sina_abstract", "eastmoney", "sina_report"]
    assert result["missing"] == [{"field": f, "period": latest} for f in (REVENUE, PARENT)]
    cells = evidence_by_cell(result)
    assert cells[DEDUCTED, latest]["source"] == cells[DEDUCTED, previous]["source"] == "eastmoney"
    assert any(error["source"] == "sina_report" and error["endpoint"] == "backfill" for error in result["errors"])


@pytest.mark.parametrize("first_lrb_succeeds", [True, False], ids=["succeeded", "failed"])
def test_fix02_b_lrb_already_requested_is_not_repeated_after_eastmoney(run_financials, first_lrb_succeeds):
    latest, previous = PERIODS[:2]
    primary = abstract(PREVIOUS_PERIODS)
    primary.loc[[0, 2], "20260630"] = None
    content = eastmoney_response(eastmoney_rows(periods=(latest, previous)))
    lrb = lrb_response(periods=PREVIOUS_PERIODS) if first_lrb_succeeds else None

    code, result, calls = run_financials(primary, lrb, content, periods=8)
    assert (code, result["status"]) == (2, "partial")
    assert [source for source, _ in calls] == ["sina_abstract", "sina_report", "eastmoney"]
    assert {(m["field"], m["period"]) for m in result["missing"] if m["period"] == latest} == {
        (REVENUE, latest), (PARENT, latest)
    }
    assert evidence_by_cell(result)[DEDUCTED, latest]["source"] == "eastmoney"


def test_eastmoney_backup_retries_direct_when_proxy_fails(monkeypatch, tmp_path):
    import requests

    monkeypatch.setattr(common, "EM_LOCK_PATH", str(tmp_path / "eastmoney.lock"))
    monkeypatch.setattr(common, "EM_MIN_INTERVAL", 0)
    calls = []

    class Session:
        def __init__(self, trust_env):
            self.trust_env = trust_env

        def get(self, url, *, params, headers, timeout):
            calls.append((self.trust_env, url, params["type"]))
            if self.trust_env:
                raise requests.exceptions.ProxyError("代理连不上东财")
            return SimpleNamespace(status_code=200, content=eastmoney_response(eastmoney_rows()))

    monkeypatch.setattr(common, "_em_session", Session)
    res = common.result_skeleton(fetch_financials.SCRIPT, "300476", "SZ")
    fetch_financials.src_eastmoney("300476", "SZ", str(tmp_path), 8, 15, res)
    url = "https://datacenter.eastmoney.com/securities/api/data/get"
    assert calls == [(True, url, fetch_financials.EM_REPORT), (False, url, fetch_financials.EM_REPORT)]
    assert res["used_sources"] == ["eastmoney"]
    assert {(e["field"], e["period"]) for e in res["evidence"]} == {(f, p) for f in (DEDUCTED, EPS) for p in PERIODS}


def test_eastmoney_backup_http_error_is_recorded_and_keeps_sina(run_financials):
    # 东财返回 403 但正文是合法 JSON:不能当成数据用,要在 errors 里记下来源、端点和状态码,新浪的证据保留。
    latest = PERIODS[0]
    primary = abstract()
    primary.loc[0, latest.replace("-", "")] = None  # 最新一期营收缺,逼出备源
    code, result, calls = run_financials(primary, None, eastmoney_response(eastmoney_rows()),
                                         eastmoney_status=403)
    assert [source for source, _ in calls] == ["sina_abstract", "sina_report", "eastmoney"]
    assert (code, result["status"]) == (2, "partial")
    em_errors = [e for e in result["errors"] if e["source"] == "eastmoney"]
    assert len(em_errors) == 1
    assert em_errors[0]["endpoint"] == fetch_financials.EM_REPORT
    assert "HTTP 403" in em_errors[0]["error"]
    assert "eastmoney" not in result["used_sources"]
    assert all(e["source"] != "eastmoney" for e in result["evidence"])
    assert {(e["field"], e["period"]) for e in result["evidence"] if e["period"] == latest} == {
        (PARENT, latest), (DEDUCTED, latest), (EPS, latest)
    }


def test_eastmoney_backup_rejects_http_error(monkeypatch, tmp_path):
    monkeypatch.setattr(fetch_financials, "em_get",
                        lambda *args, **kwargs: SimpleNamespace(status_code=403, content=b"forbidden"))
    res = common.result_skeleton(fetch_financials.SCRIPT, "300476", "SZ")
    with pytest.raises(ValueError, match="HTTP 403"):
        fetch_financials.src_eastmoney("300476", "SZ", str(tmp_path), 8, 15, res)
    assert res["evidence"] == []
