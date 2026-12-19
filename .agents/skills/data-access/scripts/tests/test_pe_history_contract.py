"""C21 合同：真实 main + 离线 SDK 替身，原件保留与规范消费序列。"""
from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fetch_pe_history

FIELDS = ["date", "code", "close", "peTTM", "pbMRQ", "psTTM", "turn", "tradestatus", "isST"]


def row(day, pe="10", traded="1"):
    return [day, "sz.300750", "20", pe, "2", "3", "1", traded, "0"]


def invoke(monkeypatch, capsys, tmp_path, rows, sdk_fields=FIELDS):
    class Result:
        fields = sdk_fields
        error_code, error_msg = "0", "success"

        def __init__(self):
            self.i = 0

        def next(self):
            return self.i < len(rows)

        def get_row_data(self):
            value = rows[self.i]
            self.i += 1
            return value

    calls = []

    def query(code, fields, **kwargs):
        calls.append((code, fields, kwargs))
        return Result()

    monkeypatch.setitem(sys.modules, "baostock", SimpleNamespace(
        login=lambda: SimpleNamespace(error_code="0"), logout=lambda: None,
        query_history_k_data_plus=query,
    ))
    monkeypatch.setattr(sys, "argv", ["fetch_pe_history.py", "--symbol", "300750", "--out-dir", str(tmp_path)])
    with pytest.raises(SystemExit) as ex:
        fetch_pe_history.main()
    result = json.loads(capsys.readouterr().out)
    assert (tmp_path / "fetch/fetch_pe_history.json").exists()
    assert calls[0][0] == "sz.300750" and calls[0][2]["adjustflag"] == "3"
    return result, ex.value.code


def read_rows(root, ref):
    with (root / ref).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.mark.parametrize("order", [[0, 1, 2], [2, 1, 0], [1, 2, 0]])
def test_c21_retains_original_and_only_sorts_a_separate_consumption_copy(monkeypatch, capsys, tmp_path, order):
    base = [row("2026-10-08", "10"), row("2026-10-09", "11"), row("2026-10-12", "99", "0")]
    rows = [base[i] for i in order]
    result, code = invoke(monkeypatch, capsys, tmp_path, rows)
    assert (code, result["status"]) == (0, "ok")
    extra = result["extra"]
    original, normalized = extra["original_raw_ref"], extra["normalized_raw_ref"]
    assert [r["date"] for r in read_rows(tmp_path, original)] == [r[0] for r in rows]
    assert [r["date"] for r in read_rows(tmp_path, normalized)] == [r[0] for r in base]
    assert extra["sorted_for_consumption"] is (order != [0, 1, 2])
    assert (original == normalized) is (order == [0, 1, 2])
    if original != normalized:
        assert ".valuation.ordered" in normalized
    assert len(list((tmp_path / "raw").glob("*.csv"))) == (1 if original == normalized else 2)
    fields = {e["field"]: e for e in result["evidence"]}
    assert fields["pe_ttm_latest"]["value"] == 11
    assert fields["pe_ttm_latest"]["period"] == "2026-10-09"
    assert fields["pe_ttm_traded_history_points"]["value"] == 2
    assert fields["pe_ttm_traded_history_points"]["period"] == "2026-10-08..2026-10-09"
    assert all(e["raw_ref"] == normalized for e in result["evidence"])
    assert (extra["start"], extra["end"], extra["suspended_days"]) == ("2026-10-08", "2026-10-12", 1)


@pytest.mark.parametrize("bad_rows,reason", [
    ([row("2026-10-08"), row("2026-10-08")], "duplicate_date"),
    ([row("2026-10-08"), row("2026-10-08", "11")], "duplicate_date"),
    ([row("2026-10-08"), row("2026-10-08", "11", "0")], "duplicate_date"),
    ([row("2026-10-08"), row("2026-02-30", "11", "0")], "invalid_date"),
    ([row("2026-10-8")], "invalid_date"),
])
def test_c21_rejects_bad_dates_including_suspended_rows_after_saving_original(monkeypatch, capsys, tmp_path, bad_rows, reason):
    result, code = invoke(monkeypatch, capsys, tmp_path, bad_rows)
    assert (code, result["status"], result["evidence"]) == (3, "failed", [])
    assert reason in json.dumps(result["errors"])
    assert [r["date"] for r in read_rows(tmp_path, result["extra"]["original_raw_ref"])] == [r[0] for r in bad_rows]
    assert result["extra"]["normalized_raw_ref"] is None
    assert len(list((tmp_path / "raw").glob("*.csv"))) == 1


@pytest.mark.parametrize("pe", ["", "NaN", "inf", "-inf", "invalid"])
def test_c21_invalid_latest_pe_is_missing_without_falling_back(monkeypatch, capsys, tmp_path, pe):
    result, code = invoke(monkeypatch, capsys, tmp_path, [row("2026-10-08"), row("2026-10-09", pe)])
    assert (code, result["status"]) == (2, "partial")
    fields = {e["field"]: e for e in result["evidence"]}
    assert "pe_ttm_latest" not in fields
    assert fields["pb_mrq_latest"]["value"] == 2
    assert fields["pe_ttm_traded_history_points"]["value"] == 2
    assert any(m["field"] == "pe_ttm_latest" and m["period"] == "2026-10-09" for m in result["missing"])
    assert read_rows(tmp_path, result["extra"]["original_raw_ref"])[-1]["peTTM"] == pe
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("pe", ["0", "-2"])
def test_c21_finite_nonpositive_latest_is_retained(monkeypatch, capsys, tmp_path, pe):
    result, code = invoke(monkeypatch, capsys, tmp_path, [row("2026-10-08"), row("2026-10-09", pe)])
    assert code == 0
    value = next(e for e in result["evidence"] if e["field"] == "pe_ttm_latest")
    assert (value["value"], value["period"]) == (float(pe), "2026-10-09")


def test_c21_bad_middle_value_remains_in_original_and_consumption_csv(monkeypatch, capsys, tmp_path):
    rows = [row("2026-10-08", "bad"), row("2026-10-09", "11")]
    result, code = invoke(monkeypatch, capsys, tmp_path, rows)
    assert code == 0
    assert read_rows(tmp_path, result["extra"]["normalized_raw_ref"])[0]["peTTM"] == "bad"
    assert next(e for e in result["evidence"] if e["field"] == "pe_ttm_traded_history_points")["value"] == 2


@pytest.mark.parametrize("pe", ["99,bad", '"99"', "99\nbad", "99\rbad"])
@pytest.mark.parametrize("order", [[0, 1, 2], [2, 0, 1]], ids=["ordered", "unsorted"])
def test_c21_preserves_csv_field_boundaries_and_calc_rejects_invalid_pe(monkeypatch, capsys, tmp_path, pe, order):
    base = [row("2026-10-08"), row("2026-10-09", pe), row("2026-10-12")]
    rows = [base[i] for i in order]
    result, code = invoke(monkeypatch, capsys, tmp_path, rows)
    assert (code, result["status"]) == (0, "ok")
    extra = result["extra"]
    assert read_rows(tmp_path, extra["original_raw_ref"]) == [dict(zip(FIELDS, values)) for values in rows]
    assert read_rows(tmp_path, extra["normalized_raw_ref"]) == [dict(zip(FIELDS, values)) for values in base]
    args = {"history": {"history_csv": {"raw_ref": extra["normalized_raw_ref"], "column": "peTTM",
            "where": {"tradestatus": "1"}, "date_column": "date", "include_latest": True}}, "current": 10}
    cli = Path(__file__).resolve().parents[5] / "calc/cli.py"
    checked = subprocess.run([sys.executable, str(cli), "percentile_rank", "--args", json.dumps(args),
                              "--run-dir", str(tmp_path), "--evidence", "ev-aaaaaa"], capture_output=True, encoding="utf-8")
    assert checked.returncode == 3, checked.stdout + checked.stderr
    receipt = json.loads(checked.stdout)
    assert receipt["output"]["status"] == "error"
    assert receipt["output"]["details"]["kind"] == "bad_input"


@pytest.mark.parametrize("code", ["sh.600000", "sh.300750", "sz.600000", ""])
@pytest.mark.parametrize("position,traded", [(0, "1"), (1, "1"), (1, "0")])
def test_c21_rejects_mismatched_row_identity_after_saving_original(monkeypatch, capsys, tmp_path, code, position, traded):
    rows = [row("2026-10-08"), row("2026-10-09", "77")]
    rows[position][1], rows[position][7] = code, traded
    result, exit_code = invoke(monkeypatch, capsys, tmp_path, rows)
    assert (exit_code, result["status"], result["evidence"]) == (3, "failed", [])
    assert "code_mismatch" in json.dumps(result["errors"])
    assert read_rows(tmp_path, result["extra"]["original_raw_ref"]) == [dict(zip(FIELDS, values)) for values in rows]
    assert result["extra"]["normalized_raw_ref"] is None
    assert len(list((tmp_path / "raw").glob("*.csv"))) == 1


def test_c21_rejects_missing_identity_column_after_saving_original(monkeypatch, capsys, tmp_path):
    fields = [field for field in FIELDS if field != "code"]
    rows = [[value for field, value in zip(FIELDS, row("2026-10-09")) if field != "code"]]
    result, code = invoke(monkeypatch, capsys, tmp_path, rows, fields)
    assert (code, result["status"], result["evidence"]) == (3, "failed", [])
    assert "code_mismatch" in json.dumps(result["errors"])
    assert read_rows(tmp_path, result["extra"]["original_raw_ref"]) == [dict(zip(fields, rows[0]))]
    assert result["extra"]["normalized_raw_ref"] is None


@pytest.mark.parametrize("omission", ["column", "last_cell"])
def test_c21_missing_latest_pe_preserves_valid_pb_close_and_history(monkeypatch, capsys, tmp_path, omission):
    fields = [field for field in FIELDS if field != "peTTM"]
    if omission == "last_cell":
        fields.append("peTTM")
    base = [dict(zip(FIELDS, row("2026-10-08"))), dict(zip(FIELDS, row("2026-10-09")))]
    rows = [[values[field] for field in fields] for values in base]
    if omission == "last_cell":
        rows[-1].pop()
    result, code = invoke(monkeypatch, capsys, tmp_path, rows, fields)
    assert (code, result["status"]) == (2, "partial")
    evidence = {item["field"]: item for item in result["evidence"]}
    assert "pe_ttm_latest" not in evidence
    assert evidence["pb_mrq_latest"]["value"] == 2
    assert evidence["close_unadjusted"]["value"] == 20
    assert evidence["pb_mrq_latest"]["period"] == evidence["close_unadjusted"]["period"] == "2026-10-09"
    assert evidence["pe_ttm_traded_history_points"]["value"] == 2
    assert result["missing"] == [{"field": "pe_ttm_latest", "period": "2026-10-09"}]
    assert all(item["raw_ref"] == result["extra"]["normalized_raw_ref"] for item in evidence.values())
    assert not result["errors"]


def test_c21_extra_bounds_cover_normalized_csv_when_both_edges_are_suspended(monkeypatch, capsys, tmp_path):
    rows = [row("2026-10-12", traded="0"), row("2026-10-09"), row("2026-10-08", traded="0")]
    result, code = invoke(monkeypatch, capsys, tmp_path, rows)
    assert (code, result["status"]) == (0, "ok")
    assert (result["extra"]["start"], result["extra"]["end"]) == ("2026-10-08", "2026-10-12")
    evidence = {item["field"]: item for item in result["evidence"]}
    assert evidence["pe_ttm_latest"]["period"] == "2026-10-09"
    assert evidence["pe_ttm_traded_history_points"]["period"] == "2026-10-09..2026-10-09"


@pytest.mark.parametrize("fault", ["column", "last_cell", "provenance"])
@pytest.mark.parametrize("pe", ["12", "", None, "  "])
def test_c21_late_metadata_failure_retains_original_without_consumable_evidence(monkeypatch, capsys, tmp_path, fault, pe):
    fields = FIELDS[:-1] if fault == "column" else FIELDS
    rows = [row("2026-10-08"), row("2026-10-09", pe)]
    if fault == "column":
        rows = [values[:-1] for values in rows]
    elif fault == "last_cell":
        rows[-1].pop()
    else:
        def fail_versions(*names):
            raise RuntimeError("metadata unavailable")

        monkeypatch.setattr(fetch_pe_history, "lib_versions", fail_versions)
    result, code = invoke(monkeypatch, capsys, tmp_path, rows, fields)
    assert (code, result["status"], result["evidence"]) == (3, "failed", [])
    assert result["errors"]
    assert "degraded" not in result["extra"]
    expected = [] if pe and pe.strip() else [{"field": "pe_ttm_latest", "period": "2026-10-09"}]
    assert result["missing"] == expected
    with (tmp_path / result["extra"]["original_raw_ref"]).open(encoding="utf-8", newline="") as stream:
        expected_rows = [["" if v is None else v for v in r] for r in rows]
        assert list(csv.reader(stream)) == [fields, *expected_rows]
    assert json.loads((tmp_path / "fetch/fetch_pe_history.json").read_text(encoding="utf-8")) == result


@pytest.mark.parametrize("pe", [None, "", "  "])
def test_blank_pe_with_close_explains_latest_traded_day(monkeypatch, capsys, tmp_path, pe):
    history = [row(f"2026-09-{i:02d}") for i in range(1, 29) if i % 7 not in (5, 6)]
    assert len(history) == 20
    rows = [row("2026-09-30", traded="0"), row("2026-09-29", pe), *history]
    result, code = invoke(monkeypatch, capsys, tmp_path, rows)
    assert (code, result["status"]) == (2, "partial")
    fields = {e["field"]: e for e in result["evidence"]}
    assert fields["pe_ttm_traded_history_points"]["value"] == 21
    assert fields["close_unadjusted"]["period"] == "2026-09-29"
    assert fields["close_unadjusted"]["value"] == 20
    assert not result["errors"]
    assert "pe_ttm_latest" not in fields
    gap, = result["missing"]
    assert (gap["field"], gap["period"]) == ("pe_ttm_latest", "2026-09-29")
    assert "baostock 已返回 2026-09-29 的收盘价" in gap["reason"]
    assert "PE 暂缺" in gap["reason"] and "可能" in gap["reason"]
    assert result["extra"]["degraded"] == gap["reason"]
    assert json.loads((tmp_path / "fetch/fetch_pe_history.json").read_text(encoding="utf-8")) == result


@pytest.mark.parametrize("pe,close", [("bad", "20"), ("inf", "20"), ("--", "20"), ("", ""),
                                     ("", "NaN"), ("", "0"), ("", "-2"), ("", True)])
def test_pe_hint_needs_empty_cell_and_valid_close(monkeypatch, capsys, tmp_path, pe, close):
    latest = row("2026-10-09", pe)
    latest[2] = close
    result, code = invoke(monkeypatch, capsys, tmp_path, [row("2026-10-08"), latest])
    assert (code, result["status"]) == (2, "partial")
    assert {"field": "pe_ttm_latest", "period": "2026-10-09"} in result["missing"]
    assert "degraded" not in result["extra"]


def test_missing_pb_alone_does_not_hide_latest_pe(monkeypatch, capsys, tmp_path):
    latest = row("2026-10-09", "12")
    latest[FIELDS.index("pbMRQ")] = ""
    result, code = invoke(monkeypatch, capsys, tmp_path, [row("2026-10-08"), latest])
    assert (code, result["status"]) == (2, "partial")
    assert result["missing"] == [{"field": "pb_mrq_latest", "period": "2026-10-09"}]
    assert "degraded" not in result["extra"]
    pe = next(e for e in result["evidence"] if e["field"] == "pe_ttm_latest")
    assert (pe["value"], pe["period"]) == (12, "2026-10-09")
