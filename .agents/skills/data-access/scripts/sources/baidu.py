"""百度股市通源:港股 / 美股估值历史(市盈率 TTM / 市净率 / 总市值等)。零鉴权。"""
from __future__ import annotations

import math
import os
import re
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sources._http import http_json  # noqa: E402


VALUATION_INDICATORS = ("市盈率(TTM)", "市盈率(静)", "市净率", "市现率", "总市值")
VALUATION_PERIODS = ("近一年", "近三年", "全部")


def _canonical_valuation_rows(rows, *, drop_weekends: bool) -> tuple[list[list], dict[str, int], str | None, bool]:
    """先校验全部日期/数值，按周末规则确定末日及其缺值状态，历史序列只保留有效点。"""
    if not isinstance(rows, list):
        raise ValueError("invalid_row: rows 必须是列表")
    seen: set[str] = set()
    parsed: list[tuple[str, float | None]] = []
    for pt in rows:
        if not isinstance(pt, list) or len(pt) < 2:
            raise ValueError("invalid_row: 每个点须含日期和值")
        day = str(pt[0])[:10]
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
            raise ValueError(f"invalid_date: {day!r}")
        try:
            date.fromisoformat(day)
        except ValueError as e:
            raise ValueError(f"invalid_date: {day!r}") from e
        if day in seen:
            raise ValueError(f"duplicate_date: {day}")
        seen.add(day)
        value = pt[1]
        if isinstance(value, bool):
            raise ValueError(f"invalid_value: {day} 布尔值")
        if value in (None, "", "-", "--"):
            parsed.append((day, None))
            continue
        value_text = str(value).strip()
        if "," in value_text and not re.fullmatch(r"[+-]?[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?", value_text):
            raise ValueError(f"invalid_value: {day}")
        try:
            number = float(value_text.replace(",", ""))
        except (TypeError, ValueError, OverflowError) as e:
            raise ValueError(f"invalid_value: {day}") from e
        if not math.isfinite(number):
            raise ValueError(f"nonfinite_value: {day}")
        parsed.append((day, number))
    kept = []
    counts = {"skipped_missing": 0, "dropped_weekend": 0}
    latest_weekday = None
    latest_missing = False
    for day, parsed_value in sorted(parsed, key=lambda r: r[0]):
        weekend = drop_weekends and date.fromisoformat(day).weekday() >= 5
        if not weekend:
            latest_weekday, latest_missing = day, parsed_value is None
        # 周末的缺值仍只计入 skipped_missing，避免重复计数。
        if parsed_value is None:
            counts["skipped_missing"] += 1
        elif weekend:
            counts["dropped_weekend"] += 1
        else:
            kept.append([day, parsed_value])
    return kept, counts, latest_weekday, latest_missing


def valuation_history_global(symbol: str, market: str = "US", indicators: str = "市盈率(TTM),市净率,总市值", period: str = "近一年") -> dict:
    """百度股市通港股 / 美股估值历史(opendata resource_id=51171,零鉴权):每个指标一次请求。
    🔴 港股序列按自然日给点、周六日沿用前一个值 —— 这里去掉周六日;港股公众假期没有日历可查,仍会出现沿用前值的点(note 里写明)。
    市盈率(TTM) 另存 latest_weekday 和 latest_missing，末日缺值时不能用历史末行替代。
    {market, symbol, period, requested_indicators, series: {指标: {unit, rows, dropped_weekend, skipped_missing}}, series_filters: {指标: 过滤计数}, errors: {指标: 原因}}"""
    from sources._http import assert_us_ticker, norm_hk
    if period not in VALUATION_PERIODS:
        raise ValueError(f"period 只能是 {' / '.join(VALUATION_PERIODS)}")
    wanted = [x.strip() for x in str(indicators).split(",") if x.strip()]
    bad = [x for x in wanted if x not in VALUATION_INDICATORS]
    if bad or not wanted:
        raise ValueError(f"indicators 只能取 {' / '.join(VALUATION_INDICATORS)}(逗号分隔),收到 {bad or indicators!r}")
    code, mkt = (norm_hk(symbol), "hk") if market == "HK" else (assert_us_ticker(symbol), "us")
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://gushitong.baidu.com/"}
    series, errors, filters = {}, {}, {}
    for ind in dict.fromkeys(wanted):
        params = {"openapi": "1", "dspName": "iphone", "tn": "tangram", "client": "app", "query": ind, "code": code, "word": "", "resource_id": "51171", "market": mkt,
                  "tag": ind, "chart_select": period, "industry_select": "", "skip_industry": "1", "finClientType": "pc"}
        try:
            d = http_json("https://gushitong.baidu.com/opendata", params=params, headers=headers, timeout=15)
            info = ((((d.get("Result") or [{}])[0].get("DisplayData") or {}).get("resultData") or {}).get("tplData") or {}).get("result", {}).get("chartInfo") or [{}]
            body = info[0].get("body") or []
        except Exception as e:  # noqa: BLE001 — 单个指标失败记原因,其余照常
            errors[ind] = f"{type(e).__name__}: {str(e)[:120]}"
            continue
        try:
            rows, counts, latest_weekday, latest_missing = _canonical_valuation_rows(body, drop_weekends=True)
        except ValueError as e:
            errors[ind] = str(e)
            continue
        filters[ind] = counts
        if rows or (ind == "市盈率(TTM)" and latest_missing):
            series[ind] = {"unit": info[0].get("unit") or "", "rows": rows, **counts}
            if ind == "市盈率(TTM)":
                series[ind].update(latest_weekday=latest_weekday, latest_missing=latest_missing)
        else:
            errors[ind] = "过滤后无可用序列" if body else "源返回空序列"
    return {"market": market, "symbol": code, "period": period, "requested_indicators": wanted, "series": series, "series_filters": filters, "errors": errors}
