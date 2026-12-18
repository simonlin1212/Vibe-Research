"""财务摘要里的空格子(pandas 的 NaN)不能当成有数。"""
import json
import sys
import types

import pandas as pd
import pytest

import fetch_financials
from common import to_float


@pytest.mark.parametrize("v", [None, "", "-", "--", "x", float("nan"), "nan", float("inf"), "-inf"])
def test_to_float_treats_blank_and_non_finite_as_missing(v):
    assert to_float(v) is None


def test_to_float_keeps_real_numbers_including_zero():
    assert [to_float(v) for v in (0, "0", "-1.5", 3)] == [0.0, 0.0, -1.5, 3.0]


def test_blank_deducted_profit_is_reported_missing(monkeypatch, tmp_path):
    """301682 的 2025 三季报:营收、归母有数,扣非和每股收益是空的。原来报「齐全」并写进 NaN。"""
    cols = ["20250930", "20250630"]
    table = {"营业总收入": [2113360909.34, 1.4e9], "归母净利润": [303079098.42, 2.5e8],
             "扣非净利润": [float("nan"), 2.4e8], "基本每股收益": [float("nan"), 2.7]}
    df = pd.DataFrame([{"选项": "常用指标", "指标": k, **dict(zip(cols, v))} for k, v in table.items()])
    monkeypatch.setitem(sys.modules, "akshare", types.SimpleNamespace(stock_financial_abstract=lambda symbol: df))

    def no_backup(*_args, **_kwargs):
        raise OSError("离线测试不联网")

    monkeypatch.setattr(fetch_financials.urllib.request, "urlopen", no_backup)
    monkeypatch.setattr(fetch_financials, "em_get", no_backup)
    monkeypatch.setattr(sys, "argv", ["fetch_financials.py", "--symbol", "301682", "--out-dir", str(tmp_path),
                                      "--periods", "2", "--required-periods", "2"])
    with pytest.raises(SystemExit) as done:
        fetch_financials.main()
    assert done.value.code == 2
    text = (tmp_path / "fetch" / "fetch_financials.json").read_text(encoding="utf-8")
    res = json.loads(text, parse_constant=lambda name: pytest.fail(f"结果里写进了 {name}"))
    assert res["status"] == "partial"
    assert res["missing"] == [{"field": "net_profit_deducted_cum", "period": "2025-09-30"}]
