"""gstock_ported(global-stock-data v2.1–v2.4 原样移植)的产品入口:补默认区间、把产品的代码写法换成上游写法。

只有参数为 None(没传)时才补默认,显式传入的值原样转给上游校验;只挑行、挑列,不改值、不算派生量。
BLS 官网的发布日程要把用户的姓名邮箱发给 BLS 才给,而页面承诺只发给 SEC,所以没有接。
上游顺手算的合计 / 权重 / 价差 / 同比(insider summary、13F weight、VIX 期限价差、us_macro_latest)这里一律不取,留给 calc 读 raw 算。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sources import gstock_ported as P  # noqa: E402
from sources.yahoo import yahoo_symbol  # noqa: E402

#: 政策利率默认取哪些经济体(XM = 欧元区);areas="ALL" 取 BIS 全部
POLICY_AREAS = ["US", "XM", "JP", "GB", "CN", "CA", "AU", "CH", "KR", "IN", "HK", "BR"]
ECB_CURRENCIES = ["USD", "CNY", "JPY", "GBP", "HKD", "CHF"]
#: 腾讯认得的指数;别的海外股指走 sina_world_index
TENCENT_INDEXES = ("^HSI", "^HSCE", "HSTECH.HK", "^GSPC", "^IXIC", "^DJI")


def _ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


def _list(value: Any) -> Optional[list]:
    """逗号串 / 列表 → 列表;None → None(用默认)。空串、空列表报错,不悄悄换成默认。"""
    if value is None:
        return None
    parts = [str(x).strip() for x in (value.split(",") if isinstance(value, str) else value)]
    parts = [x for x in parts if x]
    if not parts:
        raise ValueError("列表参数为空:不传则用默认")
    return parts


# ---------- K 线 ----------
def tx_global_kline(symbol, market="US", start=None, end=None, num=250, adjust=""):
    return P.stock_kline_tencent(yahoo_symbol(symbol, market), start, end, num, adjust)


def ths_global_kline(symbol, market="US", interval="1d", start=None, end=None, num=250, adjust=""):
    return P.stock_kline_ths(yahoo_symbol(symbol, market), interval, start, end, num, adjust)


def tx_global_index(symbol, start=None, end=None, num=250):
    """腾讯港美股指数日 K。只收 TENCENT_INDEXES:个股走 tx_global_kline,单位和量的口径都不同。"""
    name = str(symbol).strip().upper()
    if name not in TENCENT_INDEXES:
        raise ValueError(f"只支持 {' / '.join(TENCENT_INDEXES)};欧洲、台湾、新加坡等指数用 sina_world_index,收到 {symbol!r}")
    return P.stock_kline_tencent(name, start, end, num, "")


# ---------- 全球利率汇率 ----------
def bis_policy_rates(areas=None, last=1, start=None, end=None):
    wanted = _list(areas)
    if wanted is None:
        wanted = POLICY_AREAS
    return P.policy_rates(None if [a.upper() for a in wanted] == ["ALL"] else wanted, last, start, end)


def ecb_fx(currencies=None, last=5, start=None, end=None):
    wanted = _list(currencies)
    return P.ecb_fx(ECB_CURRENCIES if wanted is None else wanted, last, start, end)


def us_fiscal_data(dataset="debt", limit=200):
    """财政部联邦债务(debt)/ 国债平均利率(avg_rates)。别的数据集口径各不相同,没有核对过单位,不接。"""
    if dataset not in ("debt", "avg_rates"):
        raise ValueError(f"dataset 只支持 debt / avg_rates,收到 {dataset!r}")
    return P.fiscal_data(dataset, limit=limit)


# ---------- 美国宏观 ----------
def bls_us_macro(indicators=None, start_year=None, end_year=None):
    return P.us_macro(_list(indicators), start_year, end_year)


# ---------- 做空 / 波动率 / SEC ----------
def sec_fails_to_deliver(ticker, period=None):
    return P.fails_to_deliver(ticker, period)


def vix_term_structure():
    """只给各期限指数的收盘点位;期限价差、形态是派生量,不在取数层给。"""
    r = P.vix_term_structure()
    return {"points": r["points"], "dates_aligned": r["dates_aligned"]}


def cboe_vol_index(index="VIX", start=None, end=None):
    return P.vol_index_history(index, start if start is not None else _ago(365), end)


def sec_insider_trades(ticker, days=90, max_filings=30, codes=None):
    r = P.insider_trades(ticker, days=days, max_filings=max_filings, codes=_list(codes))
    return {k: v for k, v in r.items() if k != "summary"}


def sec_13f_holdings(cik, period=None):
    r = P.holdings_13f(cik, period)
    return dict(r, holdings=[{k: v for k, v in h.items() if k != "weight"} for h in r["holdings"]])


def openfigi_map(values, id_type="TICKER", exchange="US"):
    """证券代码换算。exchange 缺省 US(美股合并代码);查港股传 HK,传空串则返回全球每个上市地。"""
    wanted = _list(values)
    return P.map_security_ids(wanted, id_type, exchange or None)  # type: ignore[arg-type]  # 上游标注写成 str,实际收 None


# ---------- 能源 ----------
def eia_energy_prices(series="WTI", start=None, end=None):
    return P.energy_prices(series, start if start is not None else _ago(365), end)
