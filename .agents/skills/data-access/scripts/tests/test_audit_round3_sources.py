"""Codex 审计第三轮(2026-10-10)取数层几条的回归测试:不联网,东财那一步换成给定的原始行。

重点:源没给的数不当 0、比例的分母要和字段名一致、缺了就进缺口并标部分结果。
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from sources import eastmoney, mappers  # noqa: E402


def _ctx(**kw):
    base = {"script": "t_ep", "symbol": "688981", "market": "SH", "source": "eastmoney", "endpoint": "ep", "raw_ref": "raw/x.json", "raws": [], "as_of": None, "args": {}, "ep": {"id": "t_ep"}}
    base.update(kw)
    return base


_LIFT = [{"SECURITY_CODE": "688981", "FREE_DATE": "2027-06-23 00:00:00", "FREE_SHARES_TYPE": "定向增发机构配售股份",
          "FREE_SHARES": 254777.5982, "ABLE_FREE_SHARES": 54718.2073, "CURRENT_FREE_SHARES": 54718.2073, "FREE_RATIO": 0.2735, "TOTAL_RATIO": 0.0639056281},
         {"SECURITY_CODE": "688981", "FREE_DATE": "2022-07-18 00:00:00", "FREE_SHARES_TYPE": "首发战略配售股份",
          "FREE_SHARES": 193846.3, "ABLE_FREE_SHARES": 6742.48, "CURRENT_FREE_SHARES": 6742.48, "FREE_RATIO": 0.0348, "TOTAL_RATIO": None}]


def test_b2_old_lockup_endpoint_reports_total_share_ratio(monkeypatch):
    """🔴 旧端点把占流通股比例(FREE_RATIO 27.35%)按「占总股本」输出;正确是 TOTAL_RATIO 6.39%。源没给就进缺口。"""
    def fake(report, filter_str="", **kw):
        assert report == "RPT_LIFT_STAGE"
        assert "FREE_DATE<='2026-10-09'" in filter_str or "FREE_DATE>='2026-10-10'" in filter_str, "历史只取当天之前的批次"
        return [_LIFT[0]] if "FREE_DATE>=" in filter_str else [_LIFT[1]]
    monkeypatch.setattr(eastmoney, "eastmoney_datacenter", fake)
    monkeypatch.setattr(eastmoney, "last_raw_ref", lambda: "raw/lift.json")
    res = eastmoney.lockup_expiry("688981", trade_date="2026-10-10", forward_days=365 * 2)
    assert res["upcoming"][0]["ratio"] == 0.0639056281 and [r["date"] for r in res["history"]] == ["2022-07-18"] and res["history"][0]["ratio"] is None
    assert "shares" not in res["history"][0], "口径不清的 FREE_SHARES 不取"
    got = mappers.em_lockup(res, _ctx())
    ratios = [e for e in got["evidence"] if e["field"] == "lockup_ratio_of_total"]
    assert [e["value"] for e in ratios] == [0.0639056281], "只有待解禁这一批有占总股本比例"
    assert not any(e["field"] == "lockup_shares" for e in got["evidence"])
    assert all(e["value"] != 0.2735 for e in got["evidence"])
    assert [(m["field"], m["period"]) for m in got["missing"]] == [("lockup_ratio_of_total", "2022-07-18")]


def test_lockup_released_and_tradable_shares_are_not_mixed_up(monkeypatch):
    """辰奕智能 301578 的真实记录:公告写解除限售 7533.513 万股、实际可上市流通 4296.92 万股,占总股本 40.64% 按后者算。"""
    row = {"FREE_DATE": "2026-12-28 00:00:00", "FREE_SHARES_TYPE": "首发原股东限售股份", "ABLE_FREE_SHARES": 7533.513,
           "CURRENT_FREE_SHARES": 4296.92, "FREE_SHARES": 7309.007, "FREE_RATIO": 0.587893813756, "TOTAL_RATIO": 0.406362697234}
    monkeypatch.setattr(eastmoney, "eastmoney_datacenter", lambda report, filter_str="", **kw: [row] if "FREE_DATE>=" in filter_str else [])
    monkeypatch.setattr(eastmoney, "last_raw_ref", lambda: "raw/lift.json")
    got = mappers.em_lockup(eastmoney.lockup_expiry("301578", trade_date="2026-12-28"), _ctx(symbol="301578"))
    assert {e["field"]: e["value"] for e in got["evidence"]} == {
        "lockup_released_shares": 7533.513, "lockup_able_shares": 4296.92, "lockup_ratio_of_total": 0.406362697234, "lockup_upcoming_count": 1}


def test_b3_fund_flow_latest_dash_is_missing_not_zero(monkeypatch):
    """🔴 最新一天主力净额是 "-":以前写成 0 元、状态 ok。"""
    lines = [f"2026-10-0{d},{d}00.0,1,2,3,4,5" for d in range(1, 6)] + ["2026-10-09,-,-,-,-,-,-"]
    monkeypatch.setattr(eastmoney, "_push2his_json", lambda *a, **k: {"data": {"klines": lines}})
    rows = eastmoney.stock_fund_flow_120d("600519")
    assert rows[-1]["main_net"] is None and rows[0]["main_net"] == 100.0
    got = mappers.em_fund_flow_120d(rows, _ctx(symbol="600519"))
    assert not any(e["field"] == "main_net_inflow_daily_latest" for e in got["evidence"])
    assert got["status"] == "partial" and got["missing"][0]["field"] == "main_net_inflow_daily_latest" and got["missing"][0]["period"] == "2026-10-09"
    # 真实的 0 照常是 0
    zero = mappers.em_fund_flow_120d(eastmoney_rows_with_zero(), _ctx(symbol="600519"))
    assert next(e for e in zero["evidence"] if e["field"] == "main_net_inflow_daily_latest")["value"] == 0.0 and zero.get("status") is None


def eastmoney_rows_with_zero():
    return [{"date": f"2026-10-0{d}", "main_net": 0.0 if d == 5 else 1.0} for d in range(1, 6)]


def test_b3_stock_dragon_tiger_missing_amounts_are_not_zero(monkeypatch):
    """🔴 个股龙虎榜 BILLBOARD_NET_AMT=null 以前写成净买 0 万元;机构席位金额缺失时机构净额也不算。"""
    def fake(report, columns="ALL", filter_str="", page_size=50, sort_columns="", sort_types="-1", page=1):
        if report == "RPT_DAILYBILLBOARD_DETAILSNEW":
            return [{"TRADE_DATE": "2026-10-09 00:00:00", "EXPLANATION": "日涨幅偏离值达到7%", "BILLBOARD_NET_AMT": None, "TURNOVERRATE": None},
                    {"TRADE_DATE": "2026-10-01 00:00:00", "EXPLANATION": "连续三个交易日", "BILLBOARD_NET_AMT": 0, "TURNOVERRATE": 3.456}]
        if report == "RPT_BILLBOARD_DAILYDETAILSBUY":
            return [{"OPERATEDEPT_NAME": "机构专用", "OPERATEDEPT_CODE": "0", "BUY": None, "SELL": None, "NET": None}]
        return [{"OPERATEDEPT_NAME": "某营业部", "OPERATEDEPT_CODE": "1", "BUY": 0, "SELL": 5e6, "NET": -5e6}]
    monkeypatch.setattr(eastmoney, "eastmoney_datacenter", fake)
    monkeypatch.setattr(eastmoney, "last_raw_ref", lambda: "raw/lhb.json")
    res = eastmoney.dragon_tiger_board("600519", trade_date="2026-10-10")
    assert res["records"][0]["net_buy"] is None and res["records"][0]["turnover"] is None
    assert res["records"][1]["net_buy"] == 0.0 and res["records"][1]["turnover"] == 3.46, "真实的 0 照常是 0"
    assert res["institution"] == {"buy_amt": None, "sell_amt": None, "net_amt": None}
    assert res["seats"]["buy"][0]["buy_amt"] is None and res["seats"]["sell"][0]["sell_amt"] == 500.0
    got = mappers.em_dragon_tiger(res, _ctx(symbol="600519"))
    nets = [(e["period"], e["value"]) for e in got["evidence"] if e["field"] == "dragon_tiger_net_buy"]
    assert nets == [("2026-10-01", 0.0)]
    assert not any(e["field"] == "dragon_tiger_institution_net" for e in got["evidence"])
    assert sorted(m["field"] for m in got["missing"]) == ["dragon_tiger_institution_net", "dragon_tiger_net_buy", "dragon_tiger_turnover"]


# ---------- 2026-12-31 巡检:龙虎榜席位 / 股东户数 / 转增 ----------
def _listing(trade_id, reason, day="2026-12-30"):
    return {"TRADE_ID": trade_id, "TRADE_DATE": f"{day} 00:00:00", "EXPLANATION": reason, "BILLBOARD_NET_AMT": 1e7, "TURNOVERRATE": 10}


def _seat(buy, sell, trade_id="1", code="0", name="机构专用"):
    return {"TRADE_ID": trade_id, "OPERATEDEPT_CODE": code, "OPERATEDEPT_NAME": name, "BUY": buy * 1e4, "SELL": sell * 1e4, "NET": (buy - sell) * 1e4}


def _board(monkeypatch, listings, buys=(), sells=()):
    tables = {"RPT_DAILYBILLBOARD_DETAILSNEW": listings, "RPT_BILLBOARD_DAILYDETAILSBUY": buys, "RPT_BILLBOARD_DAILYDETAILSSELL": sells}
    monkeypatch.setattr(eastmoney, "eastmoney_datacenter", lambda report, page_size=50, **kw: list(tables[report])[:page_size])
    return eastmoney.dragon_tiger_board("002212", trade_date="2026-12-30")


def test_dragon_tiger_institution_net_counts_both_sides_of_every_seat(monkeypatch):
    """🔴 以前买入榜只加买入额、卖出榜只加卖出额:002212 2026-12-30 机构净额 6688 万写成 11282 万。"""
    reason = "日换手率达到20%的前5只证券"
    res = _board(monkeypatch, [_listing("1", reason)], [_seat(17442, 1643), _seat(5435, 3903), _seat(900, 0, code="10131609", name="某营业部")], [_seat(952, 11595)])
    assert res["institution"] == {"buy_amt": 23829, "sell_amt": 17141, "net_amt": 6688}
    inst = [e for e in mappers.em_dragon_tiger(res, _ctx(symbol="002212"))["evidence"] if e["field"] == "dragon_tiger_institution_net"]
    assert [e["value"] for e in inst] == [6688] and reason in inst[0]["note"]
    # 同一席位两张榜都上只算一次;同一张榜里金额相同的是不同席位
    assert _board(monkeypatch, [_listing("1", "原因")], [_seat(300, 200)], [_seat(300, 200)])["institution"]["net_amt"] == 100
    assert _board(monkeypatch, [_listing("1", "原因")], [_seat(300, 0), _seat(300, 0)])["institution"]["buy_amt"] == 600


def test_dragon_tiger_does_not_mix_seats_of_different_reasons(monkeypatch):
    """🔴 同一天几个上榜原因各有一套席位、统计区间也不同,以前混在一起加;现在只取一套,优先单日口径。"""
    listings = [_listing(2, "连续三个交易日内,涨幅偏离值累计达到30%的证券"), _listing(1, "日涨幅达到15%的前5只证券"), _listing(3, "较早一次", "2026-12-20")]
    buys = [_seat(n * 100 + i, 0, str(n)) for n in (2, 1) for i in range(5)]
    sells = [_seat(0, n * 10 + i, str(n)) for n in (2, 1) for i in range(5)]
    res = _board(monkeypatch, listings, buys, sells)
    assert res["seats_reason"] == "日涨幅达到15%的前5只证券" and res["institution"]["net_amt"] == 450
    assert [s["buy_amt"] for s in res["seats"]["buy"]] == [100, 101, 102, 103, 104] and len(res["seats"]["sell"]) == 5
    only = _board(monkeypatch, listings[:1], buys, sells)
    assert only["institution"]["net_amt"] == 900, "只有多日口径的那套就用它"


def test_holder_num_uses_the_history_report_and_dividend_reads_transfer(monkeypatch):
    """股东户数以前查「最新一期」那张表,只有一期、户均持股恒空;转增读的列名源里没有,恒空。"""
    seen = []

    def fake(report, **kw):
        seen.append(report)
        if report == "RPT_SHAREBONUS_DET":
            return [{"EX_DIVIDEND_DATE": "2026-06-20 00:00:00", "PRETAX_BONUS_RMB": 39.74, "IT_RATIO": 12, "BONUS_RATIO": 8, "BONUS_IT_RATIO": 20, "ASSIGN_PROGRESS": "实施分配"}]
        return [{"END_DATE": "2026-09-30 00:00:00", "HOLDER_NUM": 345117, "HOLDER_NUM_RATIO": 27.83, "AVG_HOLD_NUM": 12775.23},
                {"END_DATE": "2026-06-30 00:00:00", "HOLDER_NUM": 269979, "HOLDER_NUM_RATIO": 18.71, "AVG_HOLD_NUM": 16328.49}]
    monkeypatch.setattr(eastmoney, "eastmoney_datacenter", fake)
    got = mappers.em_holder_num(eastmoney.holder_num_change("300750"), _ctx(symbol="300750"))
    assert [e["value"] for e in got["evidence"] if e["field"] == "shareholder_avg_shares"] == [12775.23, 16328.49]
    row = eastmoney.dividend_history("002594")[0]
    assert (row["bonus_rmb"], row["transfer_ratio"], row["bonus_ratio"]) == (39.74, 12, 8)
    assert seen == ["RPT_HOLDERNUM_DET", "RPT_SHAREBONUS_DET"]
