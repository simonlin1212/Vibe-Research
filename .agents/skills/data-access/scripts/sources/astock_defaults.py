"""给 astock_ported 里「日期 / 交易所必须传」的上游函数补默认值,并按产品端点的用法做筛选。

上游这些函数要求调用方给日期;产品端点约定不带参数也能用(取「最近一个数据已发布的交易日」),
所以在这里补默认值。只有参数为 None(没传)时才补默认,显式传入的值(包括空串、0)原样转给上游校验;筛选只挑行,不改值、不算派生量。
交易日按深交所官方日历(astock_ported.trading_calendar)判断,这次请求的原文同样落盘。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common import TZ_SH  # noqa: E402
from sources import astock_ported as P  # noqa: E402

# 通达信盘后包:取不带市场前缀的代码时,指数与个股可能同号(上证指数 999999 只在沪市),所以默认清单带前缀
TDX_DEFAULT_CODES = ["sh999999", "sz399001", "sz399006", "sh000300", "sh000688", "bj899050"]


def _now() -> datetime:
    return datetime.now(TZ_SH)


def _open_days(year: int, month: int) -> list:
    frame = P.trading_calendar(year, month)
    return [d for d, is_open in zip(frame["date"], frame["is_open"]) if bool(is_open)]


def latest_trading_day(after_hour: Optional[int]) -> str:
    """最近一个数据已发布的交易日(北京时间,'YYYY-MM-DD')。
    after_hour=None:不取今天(当天数据要到下一个交易日才发布,如两融、上交所 ETF 份额);
    after_hour=h:今天是交易日且已过 h 点才取今天(交易所收盘文件一般 17 点前发布);0 = 交易日当天即可(盘中快照)。"""
    now = _now()
    today = now.strftime("%Y-%m-%d")
    days = _open_days(now.year, now.month)
    if after_hour is not None and today in days and now.hour >= after_hour:
        return today
    past = [d for d in days if d < today]
    if not past:  # 月初还没有已过的交易日 → 往上个月找
        prev = now.replace(day=1) - timedelta(days=1)
        past = [d for d in _open_days(prev.year, prev.month) if d < today]
    if not past:
        raise RuntimeError("深交所日历近两个月找不到已过的交易日,日历可能未发布")
    return past[-1]


def _codes(codes) -> list:
    if codes is None:
        return []
    if isinstance(codes, str):
        codes = [c for c in codes.replace(" ", "").split(",") if c]
    return [str(c).strip() for c in codes]


def tdx_daily_package(date=None, codes=None):
    """通达信盘后包。date 缺省 = 最近一个 17 点前已收盘的交易日;codes 缺省 = 主要指数。
    返回筛出的行,attrs 里记全市场各市场条数(全量在落盘的 zip 原文里)。codes 可带 sh/sz/bj 前缀,不带则各市场同号都算。"""
    frame = P.tdx_daily_package(date if date is not None else latest_trading_day(17))
    wanted = _codes(codes) if codes is not None else TDX_DEFAULT_CODES
    if not wanted:
        raise ValueError("codes 为空:不传则取主要指数,要全市场请直接用上游 tdx_daily_package")
    keys = frame["market"].astype(str) + frame["code"].astype(str)
    mask = keys.isin([c.lower() for c in wanted if len(c) == 8]) | frame["code"].astype(str).isin([c for c in wanted if len(c) == 6])
    picked = frame[mask].reset_index(drop=True)
    picked.attrs["market_counts"] = {str(k): int(v) for k, v in frame["market"].value_counts().items()}
    picked.attrs["total_rows"] = int(len(frame))
    picked.attrs["requested_codes"] = wanted
    picked.attrs["unmatched_codes"] = [c for c in wanted if not ((keys == c.lower()).any() or (frame["code"].astype(str) == c).any())]
    return picked


def etf_shares(date=None, exchange="SH", codes=None):
    """ETF 份额。date 缺省:上交所 = 上一个交易日(按日归档);深交所只给最新一天的快照,
    T 日晚为预估、T+1 早为确认值,快照日期何时切到当天不固定,所以先试今天(交易日)、对不上再试上一个交易日。
    显式给 date 时原样交给上游严格校验。"""
    if date is not None:
        frame = P.etf_shares(date, exchange)
    elif str(exchange).upper() == "SZ":
        first, second = latest_trading_day(0), latest_trading_day(None)
        try:
            frame = P.etf_shares(first, exchange)
        except ValueError:
            if second == first:
                raise
            frame = P.etf_shares(second, exchange)
    else:
        frame = P.etf_shares(latest_trading_day(None), exchange)
    wanted = _codes(codes) if codes is not None else []
    if wanted:
        picked = frame[frame["code"].astype(str).isin(wanted)].reset_index(drop=True)
        picked.attrs["total_rows"] = int(len(frame))
        picked.attrs["unmatched_codes"] = [c for c in wanted if c not in set(frame["code"].astype(str))]
        return picked
    return frame


def futures_daily(date=None, exchange="SHFE"):
    return P.futures_daily(date if date is not None else latest_trading_day(17), exchange)


def options_daily(date=None, exchange="SHFE"):
    return P.options_daily(date if date is not None else latest_trading_day(17), exchange)


def futures_position_rank(date=None, exchange="SHFE", symbol=None):
    return P.futures_position_rank(date if date is not None else latest_trading_day(17), exchange, symbol)


def margin_trading_backup(code, market=None, trade_date=None, exchange=None):
    """两融官方备胎(单只):交易所缺省按代码所属市场;日期缺省 = 上一个交易日(两融数据次日发布)。"""
    return P.margin_trading_backup(trade_date if trade_date is not None else latest_trading_day(None),
                                   exchange if exchange is not None else market, code)


def bse_quote_backup(code, trade_date=None):
    """北交所行情官方备胎(单只):日期缺省 = 今天(交易日)或最近一个交易日;上游会拒绝用当前快照冒充别的日子。"""
    return P.bse_quote_backup(trade_date if trade_date is not None else latest_trading_day(0), code)


def cctv_news(date=None, with_content=True):
    """新闻联播每天都播(含节假日):date 缺省 = 北京时间 20 点后取今天,否则取昨天。"""
    if date is None:
        now = _now()
        date = (now if now.hour >= 20 else now - timedelta(days=1)).strftime("%Y-%m-%d")
    return P.cctv_news(date, with_content)


def chinabond_yield_curve(start=None, end=None, curve="all"):
    """中债收益率曲线:start 缺省 = 30 天前。"""
    return P.chinabond_yield_curve(start if start is not None else (_now() - timedelta(days=30)).strftime("%Y-%m-%d"), end, curve)


def macro_calendar(start=None, end=None, country=None, min_importance=1):
    """宏观日历:start 缺省 = 今天(上游默认看 7 天)。"""
    return P.macro_calendar(start if start is not None else _now().strftime("%Y-%m-%d"), end, country, min_importance)


def convertible_bonds(include_delisted=False, stock_code=None):
    """可转债全表;给 stock_code(正股 6 位代码)只留该公司的转债。"""
    frame = P.convertible_bonds(include_delisted)
    if stock_code is not None:
        frame = frame[frame["stock_code"].astype(str) == str(stock_code).strip()].reset_index(drop=True)
    return frame


# ---------- a-stock-data v3.11.0 ----------
def _days_ago(days: int) -> str:
    return (_now() - timedelta(days=days)).strftime("%Y-%m-%d")


def market_snapshot(board="all", codes=None):
    """全市场快照;给 codes(逗号串或列表,带不带 sh/sz/bj 前缀都行)只留这几只。"""
    frame = P.market_snapshot(board)
    total, wanted = int(len(frame)), _codes(codes)
    if codes is not None and not wanted:
        raise ValueError("codes 为空:不传则返回整个板块")
    if wanted:
        keys = frame["code"].astype(str)
        hit = {c: (keys == c.lower()) | (keys.str[2:] == c) for c in wanted}
        mask = keys.isin([])
        for m in hit.values():
            mask = mask | m
        frame = frame[mask].reset_index(drop=True)
        frame.attrs["unmatched_codes"] = [c for c, m in hit.items() if not m.any()]
    frame.attrs["total_rows"] = total
    return frame


def ths_kline(code, period="day", adjust="", start=None, end=None):
    """同花顺 K 线:start 缺省 = 日线近一年、周 / 月线近十年、分钟线近 10 天(上游缺省是来源有的全部历史)。"""
    if start is None:
        start = _days_ago(365 if period == "day" else 3650 if period in ("week", "month") else 10)
    return P.ths_kline(code, period, adjust, start, end)


def sse_daily_kline(code, start=None, end=None):
    """上交所行情站日 K:start 缺省 = 近一年。"""
    return P.sse_daily_kline(code, start if start is not None else _days_ago(365), end)


def nbs_data(indicator="cpi", start=None, end=None, freq=None):
    """国家统计局:start 缺省 = 去年(月度 / 季度)或十年前(年度);gdp / gdp_growth 是季度表。"""
    if start is None:
        year = _now().year
        quarterly = freq == "quarter" or (freq is None and indicator in ("gdp", "gdp_growth"))
        start = f"{year - 10}" if freq == "year" else f"{year - 1}Q1" if quarterly else f"{year - 1}-01"
    return P.nbs_data(indicator, start, end, freq)


def cny_central_parity(start=None, end=None, pairs=("USD/CNY", "EUR/CNY", "100JPY/CNY", "HKD/CNY")):
    """人民币中间价:start 缺省 = 近 90 天。pairs=["ALL"] 取全部货币对。"""
    pairs = [pairs] if isinstance(pairs, str) else list(pairs)
    return P.cny_central_parity(start if start is not None else _days_ago(90), end, None if pairs == ["ALL"] else tuple(pairs))


def shibor_rates(start=None, end=None):
    return P.shibor_rates(start if start is not None else _days_ago(90), end)


def index_daily(index_code, start=None, end=None, provider=None):
    """官方指数日线:start 缺省 = 近一年;provider 缺省按代码分:399 / 980 开头走国证,其余走中证。"""
    if provider is None:
        provider = "cni" if str(index_code).startswith(("399", "980")) else "csi"
    return P.index_daily(index_code, start if start is not None else _days_ago(365), end, provider)


def fund_list(keyword=None):
    """全部公募基金;给 keyword 只留代码相同或简称里含这个词的(不给则约 3 万条)。"""
    frame = P.fund_list()
    total = int(len(frame))
    if keyword is not None:
        word = str(keyword).strip()
        if not word:
            raise ValueError("keyword 为空:不传则返回全部基金")
        frame = frame[(frame["code"].astype(str) == word) | frame["name"].astype(str).str.contains(word, regex=False)].reset_index(drop=True)
    frame.attrs["total_rows"] = total
    return frame


def fund_holdings(code, year=None):
    """基金前十大重仓:year 缺省 = 今年;今年的季报一期都还没披露时退到去年。"""
    if year is not None:
        return P.fund_holdings(code, year)
    frame = P.fund_holdings(code, _now().year)
    return frame if len(frame) else P.fund_holdings(code, _now().year - 1)


def dragon_tiger_tdx(code, start=None, end=None):
    return P.dragon_tiger_tdx(code, start if start is not None else _days_ago(90), end)
