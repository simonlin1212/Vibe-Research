"""global-stock-data v2.1–v2.4 移植端点(sources/gstock_ported + gstock_defaults)的映射。

和 mappers_astock 同一套做法:整表先落一个 extracted_ 文件(rows / attrs / 各次请求的传输层原文路径),全部证据指向它;
时间序列附 calc_hint;单位照来源,不换算;多行表只给有限条证据,全表在文件里;不算派生量。
"""
from __future__ import annotations

import os
import sys
from datetime import date, datetime
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common import today_str  # noqa: E402
from sources.mappers import ev, out  # noqa: E402
from sources.mappers_astock import EV_CAP, _bind, _count, _d, _fields, _hint, _latest_and_series, _rk, _span, _unique_keys  # noqa: E402
from sources.mappers_global import _MONEY  # noqa: E402

#: 日更的数据最后一条比今天早这么多天,就写明来源停在哪天(长假也到不了)
STALE_DAYS = 45


def _stale(rows: list, key: str = "date") -> Optional[str]:
    """来源停更时返回说明;来源还在更新返回 None。"""
    last = max((str(r.get(key) or "")[:10] for r in rows), default="")
    try:
        age = (date.fromisoformat(today_str()) - datetime.strptime(last, "%Y-%m-%d").date()).days
    except ValueError:
        return None
    return f"来源最新一条是 {last},已 {age} 天没有更新" if age > STALE_DAYS else None


def _series(ctx: dict, rows: list, specs, key: str, *, note: Optional[str] = None, stale_check: bool = True, empty: str = "来源没有返回数据") -> dict:
    """一条时间序列:最新一行出证据,全序列落文件并附 calc_hint。"""
    if not rows:
        return out([], status="failed", reason=empty)
    res = _latest_and_series(ctx, rows, specs, record_key_of=lambda r: f"{key}:{r.get('date')}", note=note,
                             hint_cols={"date": "date", **{s[0]: s[0] for s in specs}})
    stale = _stale(rows) if stale_check and not ctx["args"].get("end") else None
    return dict(res, status="partial", degraded=stale) if stale else res


# ---------- K 线 ----------
def _bars(ctx: dict, rows: list, unit: str, currency: str, label: str, volume_unit: str) -> dict:
    if not rows:
        return out([], status="failed", reason="K 线返回 0 根")
    adj = str(ctx["args"].get("adjust") or "none")
    period = str(ctx["args"].get("interval") or "1d")
    c = _bind(ctx, rows, {"symbol": ctx["symbol"], "market": ctx["market"], "interval": period, "adjust": adj})
    last, stamp = rows[-1], str(rows[-1]["date"])
    evs = _fields(c, last, [(k, f"kline_{k}_{adj}", unit, currency) for k in ("close", "open", "high", "low")]
                  + [("volume", "kline_volume", volume_unit, "n/a"), ("amount", "kline_amount", {"点": _MONEY.get(ctx["market"], "")}.get(unit, unit),
                                                                      {"US": "USD", "HK": "HKD"}.get(ctx["market"]))],
                  stamp, record_key=f"{ctx['symbol']}:{period}:{stamp}", note=label, as_of=stamp[:10], adjustment=adj)
    evs.append(_count(c, "kline_points", len(rows), "根", _span(rows, "date"), note=label))
    cols = {"date": "date", **{k: k for k in ("open", "high", "low", "close", "volume", "amount") if k in last}}
    return out(evs, extra={"interval": period, "adjust": adj, "rows": len(rows), "last3": rows[-3:], "calc_hint": _hint(cols)})


def global_kline_map(result: list, ctx: dict) -> dict:
    adj = str(ctx["args"].get("adjust") or "")
    if not adj:
        label = "不复权:拆股、分红前后价格是断开的"
    elif ctx["market"] == "HK":
        label = f"{adj}:港股是减去历年分红的等差口径,算涨跌幅会失真"
    else:
        label = f"{adj}:含分红,和 Yahoo 的 adj_close 同口径;公司分拆没有算进去"
    return _bars(ctx, result, _MONEY[ctx["market"]], {"US": "USD", "HK": "HKD"}[ctx["market"]], label, "股")


#: 证据的 market 只有 CN / US / HK / TW,这些指数都不属于,按默认记 US,在说明里写清是哪里的
_INDEX_PLACE = {"^STI": "新加坡", "^FTSE": "英国", "^GDAXI": "德国", "^FCHI": "法国", "FTSEMIB.MI": "意大利", "^AEX": "荷兰", "^SSMI": "瑞士", "^GSPTSE": "加拿大"}


def index_kline_map(result: list, ctx: dict) -> dict:
    sym = str(ctx["symbol"]).upper()
    if sym.startswith(("^HS", "HSTECH")):
        ctx = dict(ctx, market="HK")   # 端点同时管几个市场的指数,证据按指数所属市场记
    elif sym == "^TWII":
        ctx = dict(ctx, market="TW")
    place = f";{_INDEX_PLACE[sym]}指数,不是美股(market 没有对应的取值)" if sym in _INDEX_PLACE else ""
    return dict(_bars(ctx, result, "点", "n/a", f"{ctx['symbol']} 指数日线{place}", "来源原值"), market=ctx["market"])


# ---------- 全球利率汇率 ----------
def _latest_per(ctx: dict, rows: list, group: str, specs, note_of, *, stale: bool = False) -> dict:
    """每个分组(经济体 / 货币 / 指标)各出最新一条。"""
    if not rows:
        return out([], status="failed", reason="来源没有返回数据")
    c = _bind(ctx, rows, {})
    latest: dict[str, dict] = {}
    for r in rows:
        k = str(r.get(group))
        if k not in latest or str(r.get("date")) >= str(latest[k].get("date")):
            latest[k] = r
    evs = []
    for k, r in list(latest.items())[:EV_CAP]:
        evs += _fields(c, r, specs, str(r.get("date")), record_key=f"{k}:{r.get('date')}", note=note_of(r))
    evs.append(_count(c, "series_points", len(rows), "条", _span(rows, "date")))
    old = [f"{k}({r.get('date')})" for k, r in latest.items() if _stale([r])] if stale else []
    return out(evs, extra={"groups": sorted(latest)}, status="partial" if old else None,
               degraded="这几个的最新一条比较旧,可能不是现行值:" + "、".join(old) if old else None)


def policy_rates_map(result: list, ctx: dict) -> dict:
    return _latest_per(ctx, result, "area", [("rate", "policy_rate", "%")], lambda r: f"{r.get('name')};{r.get('source')};BIS 汇编,比各国央行晚几天",
                       stale=not ctx["args"].get("end"))


def ecb_fx_map(result: list, ctx: dict) -> dict:
    return _latest_per(ctx, result, "currency", [("rate", "ecb_reference_rate", "比价", "n/a")], lambda r: f"1 欧元 = 多少 {r.get('currency')};ECB 参考汇率")


def ecb_key_rates_map(result: list, ctx: dict) -> dict:
    # 只在调息那天有记录,几个月没有新行是正常的,不做停更判断
    return _series(ctx, result, [("deposit_facility", "ecb_deposit_facility", "%"), ("main_refinancing", "ecb_main_refinancing", "%"),
                                 ("marginal_lending", "ecb_marginal_lending", "%")], "ecb_key_rates", note="从这一天起生效,到下次调整为止", stale_check=False)


def _tenors(rows: list) -> list:
    """收益率曲线的期限列,按来源顺序。"""
    cols: list = []
    for r in rows:
        cols += [k for k in r if k != "date" and k not in cols]
    return cols


def ecb_yield_curve_map(result: list, ctx: dict) -> dict:
    curve = str(ctx["args"].get("curve") or "AAA")
    return _series(ctx, result, [(t, f"yield_{t.lower()}", "%") for t in _tenors(result)], f"ecb_curve:{curve}", note=f"欧元区国债即期收益率,{curve}")


def gov_bond_yields_map(result: list, ctx: dict) -> dict:
    return _series(ctx, result, [(t, f"yield_{t.lower()}", "%") for t in _tenors(result)], f"gov_bond:{ctx['symbol']}",
                   note=f"{ctx['symbol']} 国债收益率;各国算法不同,别直接相减当利差")


def nyfed_rates_map(result: list, ctx: dict) -> dict:
    rows = [dict(r, date=str(r.get("effectiveDate"))) for r in result]
    specs = [("percentRate", "rate", "%"), ("percentPercentile1", "rate_p1", "%"), ("percentPercentile99", "rate_p99", "%"), ("volumeInBillions", "volume", "十亿美元", "USD"),
             ("targetRateFrom", "target_from", "%"), ("targetRateTo", "target_to", "%"), ("average30day", "avg_30d", "%"), ("average90day", "avg_90d", "%"),
             ("average180day", "avg_180d", "%"), ("index", "index", "点", "n/a")]
    present = [s for s in specs if any(r.get(s[0]) not in (None, "") for r in rows)]
    name = str(ctx["args"].get("rate") or "sofr").lower()
    return _series(ctx, rows, [(s[0], f"{name}_{s[1]}", *s[2:]) for s in present], f"nyfed:{name}", note="纽约联储参考利率")


def fed_release_map(result: dict, ctx: dict) -> dict:
    """H10 汇率 / H6 货币存量:每个序列出最新一条。数值是来源原值,H6 还要乘 multiplier 才是美元,单位里写明。"""
    rows, series = result.get("rows") or [], result.get("series") or {}
    if not rows:
        return out([], status="failed", reason="美联储没有返回数据")
    c = _bind(ctx, rows, {"release": result.get("release"), "series": series})
    evs = []
    for code, meta in list(series.items())[:EV_CAP]:
        row = next((r for r in reversed(rows) if r.get(code) is not None), None)
        if row is None:
            continue
        if result.get("release") == "H10":
            unit, cur = "比价", "n/a"
        else:
            unit, cur = {1e9: "十亿美元", 1e6: "百万美元"}.get(meta.get("multiplier"), f"美元×{meta.get('multiplier')}"), "USD"
        evs += _fields(c, row, [(code, "fed_h10_rate" if cur == "n/a" else "fed_h6_stock", unit, cur)], str(row["date"]), record_key=f"{code}:{row['date']}",
                       note=f"{meta.get('name')}" + (f";{meta['quote']}" if meta.get("quote") else ""))
    evs.append(_count(c, "series_points", len(rows), "期", _span(rows, "date")))
    stale = _stale(rows) if result.get("release") == "H10" else None
    return out(evs, extra={"release": result.get("release"), "series": len(series)}, status="partial" if stale else None, degraded=stale)


def us_fiscal_data_map(result: list, ctx: dict) -> dict:
    rows = [dict(r, date=r.get("record_date")) for r in result]
    if str(ctx["args"].get("dataset") or "debt") == "debt":
        return _series(ctx, rows, [("tot_pub_debt_out_amt", "us_federal_debt_total", "美元", "USD"), ("debt_held_public_amt", "us_federal_debt_public", "美元", "USD"),
                                   ("intragov_hold_amt", "us_federal_debt_intragov", "美元", "USD")], "us_debt", note="财政部每日联邦债务")
    latest = max((str(r["date"]) for r in rows), default="")
    return _latest_per(ctx, [dict(r, group=_rk(r.get("security_type_desc"), r.get("security_desc"))) for r in rows if str(r["date"]) == latest], "group",
                       [("avg_interest_rate_amt", "us_treasury_avg_rate", "%")], lambda r: f"{r.get('security_type_desc')} / {r.get('security_desc')};存量加权平均利率,月末值")


# ---------- 美国宏观 ----------
def us_macro_map(result: dict, ctx: dict) -> dict:
    rows = [{"indicator": k, **{x: m.get(x) for x in ("name", "unit", "seasonally_adjusted", "series_id", "release")}, **r}
            for k, m in (result.get("indicators") or {}).items() for r in m.get("rows") or []]
    if not rows:
        return out([], status="failed", reason="BLS 没有返回数据")
    c = _bind(ctx, rows, {"notes": result.get("notes"), "citation": result.get("citation")})
    evs, blank = [], []
    for k, m in (result.get("indicators") or {}).items():
        last = next((r for r in reversed(m.get("rows") or []) if r.get("value") is not None), None)
        if last is None:
            blank.append(k)
            continue
        evs.append(ev(c, f"bls_{k}", last["value"], str(m.get("unit")), str(last["date"]), currency="n/a", record_key=f"{m.get('series_id')}:{last['date']}",
                      note=f"{m.get('name')};{'季调' if m.get('seasonally_adjusted') else '未季调'}" + (";初值" if last.get("preliminary") else "")))
    return out(evs, extra={"citation": result.get("citation"), "notes": result.get("notes"),
                           "calc_hint": _hint({"date": "date", "value": "value"}, {"indicator": "<bls_ 后面的名称>"})},
               status="partial" if blank else None, degraded=f"没有取到:{'、'.join(blank)}" if blank else None)


def jobless_claims_map(result: list, ctx: dict) -> dict:
    rows = [dict(r, date=r.get("week_ended")) for r in result]
    return _series(ctx, rows, [("initial_sa", "us_initial_claims_sa", "人"), ("initial_nsa", "us_initial_claims_nsa", "人"), ("initial_sa_4wk", "us_initial_claims_sa_4wk", "人"),
                               ("continued_sa", "us_continued_claims_sa", "人"), ("iur_sa", "us_insured_unemployment_rate_sa", "%")],
                   "claims", note="截至当周周六;续请比初请晚一周公布;4 周均值是来源给的")


def inflation_nowcast_map(result: list, ctx: dict) -> dict:
    if not result:
        return out([], status="failed", reason="克利夫兰联储没有返回数据")
    c, kind = _bind(ctx, result, {}), str(ctx["args"].get("kind") or "month")
    unit = {"month": "%(环比)", "year": "%(同比)", "quarter": "%(季度年化)"}.get(kind, "%")
    evs = []
    for r in result[-EV_CAP:]:
        for k in ("cpi", "core_cpi", "pce", "core_pce"):
            evs += _fields(c, r, [(k, f"nowcast_{k}", unit)], str(r["period"]), record_key=f"{kind}:{r['period']}:{r['date']}", as_of=str(r["date"]),
                           note="官方数公布前的模型估计,不是官方数据")
            evs += _fields(c, r, [(f"actual_{k}", f"official_{k}", unit)], str(r["period"]), record_key=f"{kind}:{r['period']}:{r['date']}", as_of=str(r["date"]),
                           note="后来公布的官方数")
    return out(evs, extra={"kind": kind, "as_of": ctx["args"].get("as_of")})


def gdp_nowcast_map(result: list, ctx: dict) -> dict:
    if not result:
        return out([], status="failed", reason="纽约联储没有返回数据")
    c, evs = _bind(ctx, result, {}), []
    for r in result[-EV_CAP:]:
        evs += _fields(c, r, [("forecast", "nowcast_gdp", "%(环比折年率)")], str(r["quarter"]), record_key=f"{r['quarter']}:{r['date']}", as_of=str(r["date"]),
                       note="纽约联储模型预测,不是官方数据")
    return out(evs)


# ---------- 美国资金面 ----------
def us_repo_market_map(result: list, ctx: dict) -> dict:
    venue = str(ctx["args"].get("venue") or "triparty")
    return _series(ctx, result, [("rate", f"repo_{venue}_rate", "%"), ("volume_bn", f"repo_{venue}_volume", "十亿美元", "USD")], f"repo:{venue}",
                   note="隔夜;OFR 初值,以后可能修订")


def primary_dealer_map(result: list, ctx: dict) -> dict:
    return _series(ctx, result, [("net_position_mn", "primary_dealer_net_position", "百万美元", "USD")], str(result[-1].get("item")) if result else "",
                   note=f"{result[-1].get('item') if result else ''};正数 = 净多头,每周三,约晚一周发布")


def financial_stress_map(result: list, ctx: dict) -> dict:
    source = str(ctx["args"].get("source") or "ofr")
    return _series(ctx, result, [(k, f"stress_{''.join(ch if ch.isalnum() else '_' for ch in k.lower())}", "点") for k in _tenors(result)], f"stress:{source}",
                   note="0 = 历史平均;来源每次更新都会重算整段历史,回测时这些值当时并不知道")


# ---------- 做空 / 波动率 ----------
def short_interest_map(result: list, ctx: dict) -> dict:
    if not result:
        return out([], status="failed", reason="FINRA 没有这只的做空余额")
    c, evs = _bind(ctx, result, {}), []
    for r in result[:EV_CAP]:
        evs += _fields(c, r, [("short_interest", "short_interest", "股"), ("previous", "short_interest_previous", "股"), ("avg_daily_volume", "avg_daily_volume", "股"),
                              ("days_to_cover", "days_to_cover", "天")], str(r["settlement_date"]), record_key=f"{r['symbol']}:{r['settlement_date']}",
                       note="每月两期,结算后约 8 个工作日才发布" + (";这期有拆股" if r.get("split") else "") + (";这期是修订值" if r.get("revised") else ""))
    return out(evs)


def fails_to_deliver_map(result: list, ctx: dict) -> dict:
    if not result:
        return out([], status="failed", reason="SEC 没有返回数据")
    c, evs = _bind(ctx, result, {}), []
    for r in result[-EV_CAP:]:
        evs += _fields(c, r, [("fails", "fails_to_deliver", "股")], str(r["date"]), record_key=f"{r['ticker']}:{r['cusip']}:{r['date']}",
                       note=f"{r['period']};截至当天还没交割的累计余额,不能按天相加;没有记录的日子余额为 0")
    evs.append(_count(c, "series_points", len(result), "条", _span(result, "date")))
    return out(evs)


def vix_term_map(result: dict, ctx: dict) -> dict:
    points = result.get("points") or []
    if not points:
        return out([], status="failed", reason="CBOE 没有返回数据")
    c, evs = _bind(ctx, points, {"dates_aligned": result.get("dates_aligned")}), []
    for r in points:
        evs += _fields(c, r, [("close", f"vol_index_{str(r['index']).lower()}", "点")], str(r["date"]), record_key=f"{r['index']}:{r['date']}", note=f"期限约 {r['days']} 天")
    aligned = bool(result.get("dates_aligned"))
    return out(evs, status=None if aligned else "partial", degraded=None if aligned else "各期限指数的最新日期不一样,比较前先对齐日期")


def vol_index_map(result: list, ctx: dict) -> dict:
    specs = [(k, f"vol_index_{k}", "点") for k in ("close", "open", "high", "low")]
    return _series(ctx, result, specs, str(ctx["symbol"]), note=f"{ctx['symbol']};VVIX / SKEW / OVX / GVZ 只有收盘")


# ---------- SEC ----------
def insider_trades_map(result: dict, ctx: dict) -> dict:
    trades = result.get("trades") or []
    meta = {k: result.get(k) for k in ("cik", "company", "days", "form4_in_window", "filings_scanned")}
    c = _bind(ctx, trades, meta)
    total, read = result.get("form4_in_window") or 0, result.get("filings_scanned") or 0
    evs = [_count(c, "form4_filing_count", total, "份", today_str(), note=f"近 {result.get('days')} 天申报的 Form 4,读了最新 {read} 份")]
    for r, key in zip(trades[:EV_CAP], _unique_keys([_rk(r.get("accession"), r.get("owner"), r.get("date"), r.get("security"), r.get("code"), r.get("shares"), r.get("price"))
                                                     for r in trades])):
        evs += _fields(c, r, [("shares", "insider_trade_shares", "股"), ("price", "insider_trade_price", "美元", "USD"), ("owned_after", "insider_owned_after", "股")],
                       str(r.get("date")), record_key=key, as_of=str(r.get("filed")),
                       note=f"{r.get('owner')}({r.get('role')});{r.get('code')} {r.get('code_label')};{'增' if r.get('acquired_disposed') == 'A' else '减'};{r.get('security')}"
                            + (";申报勾了 10b5-1 计划" if r.get("filing_10b5_1") else ""))
    short = read < total
    return out(evs, extra=meta, status="partial" if short else None, degraded=f"窗口内有 {total} 份,只读了最新 {read} 份(max_filings 可调)" if short else None)


def holdings_13f_map(result: dict, ctx: dict) -> dict:
    rows = result.get("holdings") or []
    if not rows:
        return out([], status="failed", reason="这份 13F 没有持仓表")
    meta = {k: result.get(k) for k in ("cik", "manager", "period", "filed", "accession", "positions", "reported_total")}
    c, day = _bind(ctx, rows, meta), str(result.get("period"))
    evs = _fields(c, result, [("positions", "form13f_positions", "个"), ("reported_total", "form13f_reported_total", "美元", "USD")], day,
                  record_key=str(result.get("accession")), as_of=str(result.get("filed")), note=f"{result.get('manager')};季末持仓,{result.get('filed')} 才申报")
    for r in rows[:EV_CAP]:
        evs += _fields(c, r, [("value", "form13f_value", "美元", "USD"),
                           ("shares", "form13f_principal", "美元", "USD") if r.get("share_type") == "PRN" else ("shares", "form13f_shares", "股")], day,
                       record_key=_rk(result.get("accession"), r.get("cusip"), r.get("put_call")), as_of=str(result.get("filed")),
                       note=f"{r.get('name')} {r.get('class')};CUSIP {r.get('cusip')}" + (f";{r['put_call']} 期权" if r.get("put_call") else "") + ";同一证券的多行已合并")
    return out(evs, extra=meta)


def openfigi_map(result: dict, ctx: dict) -> dict:
    rows = [{"input": k, **r} for k, v in result.items() for r in v]
    none = [k for k, v in result.items() if not v]
    c = _bind(ctx, rows, {"not_found": none})
    evs = [_count(c, "figi_match_count", len(rows), "条", today_str(), note=f"前 {EV_CAP} 条出证据,全表见 raw")]
    for r, key in zip(rows[:EV_CAP], _unique_keys([_rk(r["input"], r.get("figi")) for r in rows])):
        evs += _fields(c, r, [("ticker", "security_ticker", "text"), ("figi", "security_figi", "text")], today_str(), record_key=key,
                       note=f"{r['input']} → {r.get('name')};{r.get('securityType')};交易所 {r.get('exchCode')}")
    return out(evs, status="partial" if none else None, degraded=f"没查到:{'、'.join(none)}" if none else None)


# ---------- 台股 / 能源 / 航运 ----------
def tw_stock_map(result: dict, ctx: dict) -> dict:
    if not result:
        return out([], status="failed", reason="台湾证交所 / 柜买中心没有这只")
    c, day = _bind(ctx, [result], {}), _d(result.get("date"))
    evs = _fields(c, result, [(k, k if k != "close" else "price", "新台币元", "TWD") for k in ("close", "open", "high", "low")]
                  + [("volume", "volume", "股"), ("turnover", "turnover_amount", "新台币元", "TWD"), ("trades", "trade_count", "笔"), ("pe", "pe", "倍"), ("pb", "pb", "倍")],
                  day, record_key=f"{result.get('code')}:{day}", note=f"{result.get('name')};{'上市' if result.get('market') == 'twse' else '上柜'},官方最新一日")
    return out(evs, status=None if result.get("close") is not None else "partial", degraded=None if result.get("close") is not None else "当天没有成交,官方没给收盘价")


def energy_prices_map(result: list, ctx: dict) -> dict:
    name = str(ctx["args"].get("series") or "WTI").upper()
    unit = "美元/百万英热" if name == "HENRY_HUB" else "美元/桶"
    return _series(ctx, result, [("price", f"energy_{name.lower()}_spot", unit, "USD")], f"eia:{name}", note=f"{name} 现货,EIA 转载")


def chokepoint_transits_map(result: list, ctx: dict) -> dict:
    name = str(ctx["args"].get("name") or "hormuz")
    return _series(ctx, result, [(k, f"transit_{k}", "艘") for k in ("total", "tanker", "container", "dry_bulk", "general_cargo", "roro")]
                   + [("capacity", "transit_capacity", "公吨"), ("capacity_tanker", "transit_capacity_tanker", "公吨")],
                   f"portwatch:{name}", note=f"{name};按船舶 AIS 信号估算,约晚一周,最近几天的数还会改")
