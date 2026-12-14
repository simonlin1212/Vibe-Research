"""global-stock-data v2.4.0(e4f8fbc)v2.1–v2.4 端点原样移植:腾讯 / 同花顺港美股 K 线、新浪海外指数、各国国债收益率与政策利率、
欧洲央行 / 纽约联储 / 美联储 / 财政部、OFR 回购与金融压力、通胀与 GDP 即时预测、BLS 与失业金、FINRA 做空余额、SEC 交割失败 / Form 4 / 13F、
VIX 期限结构、台股、EIA 能源、航道通行量、证券代码换算。

🔴 本文件由 datasources/port_gstock.py 从上游 SKILL.md 生成,勿手改;要改先改生成脚本再重跑。
与上游代码块的差别只有三处(业务逻辑一字未动):
1. 直接发请求的地方换成 _vra_requests:响应原文落盘(与 sources._http 同一套 raw/ 契约);
2. SEC_CONTACT 从产品的 VRA_SEC_CONTACT 读,只发给 sec.gov(上游也发给 bls.gov),且不进任何错误消息;
3. DataNotAvailable 继承产品的同名异常,取数器据此区分「没数据」和「出错」。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common import UA  # noqa: E402,F401
from sources._http import DataNotAvailable as _VraDataNotAvailable, _guess_ext as _vra_guess_ext, current_capture as _vra_capture  # noqa: E402
from sources._http import sec_contact as _vra_sec_contact, send_to_sec as _vra_send_to_sec  # noqa: E402

UPSTREAM_VERSION = "2.4.0"
UPSTREAM_COMMIT = "e4f8fbc"


def _vra_requests(method, *args, **kwargs):
    """requests.get / post + 响应原文落盘到当前捕获上下文。"""
    import requests
    send = getattr(requests, method)
    contact = _vra_sec_contact()
    if contact and (kwargs.get("headers") or {}).get("User-Agent") == contact:
        response = _vra_send_to_sec(send, *args, **kwargs)
    else:
        response = send(*args, **kwargs)
    cap = _vra_capture()
    if cap is not None:
        body = response.content
        ext = "zip" if body[:2] == b"PK" else _vra_guess_ext(response.headers.get("Content-Type", ""), response.url, body)
        response._vra_raw_ref = cap.record(body, ext, response.url)
    return response


# ===== 上游代码块:official_get =====
import requests, re, time, threading

# ⚠️⚠️ 必改：SEC 要求 UA 含真实联系方式，格式 "Company Name AdminContact@domain.com"
#          V2.3 起 BLS（Layer 16）也用这一行
SEC_CONTACT = _vra_sec_contact() or "your-name your-email@example.com"


class DataNotAvailable(_VraDataNotAvailable):
    """该日/该标的确实没有数据（如非交易日、文件尚未发布）——可安全回退到下一个候选日。

    与配置错误、网络错误区分开：后者必须立刻抛给调用方，
    否则「SEC_CONTACT 没配」会被日期回退循环吞掉，最后伪装成「没找到数据」。
    """


class _RateLimiter:
    """线程安全的最小间隔节流器（用锁，避免并发下被击穿）"""

    def __init__(self, max_per_sec: float):
        self._interval = 1.0 / float(max_per_sec)
        self._last = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            gap = self._interval - (time.monotonic() - self._last)
            if gap > 0:
                time.sleep(gap)
            self._last = time.monotonic()


# 各源限速：SEC 官方硬上限 10/s，此处取 8/s 留余量；其余为自律保护值
_LIMITS = {
    "sec.gov": _RateLimiter(8),
    "finra.org": _RateLimiter(4),
    "cboe.com": _RateLimiter(4),
    "nasdaq.com": _RateLimiter(2),
    "bls.gov": _RateLimiter(2),       # BLS 官方上限 50 次 / 10 秒；免 key 版另有每天 25 次（见 Layer 16）
    "doleta.gov": _RateLimiter(2),
    "riksbank.se": _RateLimiter(1 / 12.5),    # 瑞典央行免 key 每分钟 5 次
    "openfigi.com": _RateLimiter(1 / 2.5),    # OpenFIGI 免 key 每分钟 25 次
    "10jqka.com.cn": _RateLimiter(2),         # 以下几家是网站前端接口，没有公开的频率上限，取保守值
    "qq.com": _RateLimiter(4),
    "gtimg.cn": _RateLimiter(4),
    "sina.com.cn": _RateLimiter(2),
    "arcgis.com": _RateLimiter(1),
    "_default": _RateLimiter(5),
}


def _limiter_for(url: str) -> _RateLimiter:
    for host, lim in _LIMITS.items():
        if host != "_default" and host in url:
            return lim
    return _LIMITS["_default"]


def _is_object_missing(resp) -> bool:
    """
    正向识别「资源确实不存在」。

    ⚠️ SEC Archives 与 FINRA CDN 都托管在 S3 上，而 S3 在调用方没有
    ListBucket 权限时，对**不存在的对象**返回 `403 AccessDenied`（XML）
    而不是 404 NoSuchKey。实测 2026-07-24 两个源行为一致。

    真正的拒绝长得完全不同（SEC 的 UA 未声明返回 ~4.8KB HTML 页面），
    所以这里按 Content-Type + XML 错误码正向判定，
    而不是用「排除法」——否则限流/封禁会被伪装成「没数据」。
    """
    if resp.status_code == 404:
        return True
    if resp.status_code != 403:
        return False
    ctype = (resp.headers.get("Content-Type") or "").lower()
    head = (resp.text or "")[:500]
    return "xml" in ctype and "<Code>AccessDenied</Code>" in head


def official_get(url: str, params: dict = None, headers: dict = None,
                 timeout: int = 30, as_json: bool = False, raw: bool = False,
                 data: dict = None, json_body=None, fixed: bool = False):
    """
    V2.0 官方源统一出口：自动节流 + UA 处理 + 友好错误。
    as_json=True 返回 dict，raw=True 返回 bytes（XML 不声明字符集时用），否则返回 str。
    data / json_body：给了任一个就改发 POST（表单 / JSON），V2.3 新增。
    fixed=True：地址是固定的（不按日期或代码拼），404 说明接口迁走了，报 RuntimeError 而不是「没数据」，V2.4 新增。

    异常语义：资源不存在 → DataNotAvailable（调用方可回退到下一个候选日）；
             配置/限流/网络 → RuntimeError（必须冒泡）。
    """
    if "sec.gov" in url:
        if "your-email@example.com" in SEC_CONTACT:
            raise RuntimeError(
                "请先在「接入 AI」页填 SEC 联系方式（或设环境变量 VRA_SEC_CONTACT）—— SEC 要求程序在 "
                "User-Agent 里留联系方式，不留返回 Undeclared Automated Tool 错误。")
        h = {"User-Agent": SEC_CONTACT, "Accept-Encoding": "gzip, deflate"}
    else:
        h = {"User-Agent": UA}
    h.update(headers or {})

    _limiter_for(url).wait()
    try:
        if data is not None or json_body is not None:
            r = _vra_requests("post", url, params=params, data=data, json=json_body, headers=h, timeout=timeout)
        else:
            r = _vra_requests("get", url, params=params, headers=h, timeout=timeout)
        r.raise_for_status()
    except requests.HTTPError as e:
        resp = e.response
        code = resp.status_code
        low = (resp.text or "")[:4000].lower()
        # ① 正向识别：资源确实不存在（404，或 S3 风格的 403 AccessDenied）
        if _is_object_missing(resp) and not fixed:
            raise DataNotAvailable(
                f"HTTP {code} {url[:80]} — 资源不存在（该日无数据/尚未发布）") from e
        # ② SEC 的 UA 未声明（返回 HTML 页，含 Undeclared Automated Tool）
        if code == 403 and "undeclared" in low:
            raise RuntimeError(
                f"SEC 拒绝请求：User-Agent 未被识别为已声明。"
                f"请检查「接入 AI」页填的 SEC 联系方式（英文姓名 邮箱）") from e
        # ②b BLS 拦截不带联系方式的程序，也会临时封请求过快的地址
        if code == 403 and "bls.gov" in url:
            raise RuntimeError(
                f"BLS 拒绝请求（HTTP 403）："
                f"多半是请求太频繁被临时封，稍后再试") from e
        # ③ 其余一律视为真错误，必须冒泡（限流/封禁/权限/接口变更）
        body = re.sub(r"\s+", " ", re.sub(r"(?s)<(script|style).*?</\1>|<[^>]+>", " ", resp.text or "")).strip()
        hint = {400: "参数错误：" + (body[:200] or "（官方未给原因）"),
                403: "被拒绝：限流、封禁或权限问题（已排除「资源不存在」）",
                404: "端点不存在：接口可能已变更",
                429: "请求过快：已内置节流，若仍触发请调低 _LIMITS"}.get(code, "")
        raise RuntimeError(f"HTTP {code} {url[:80]} — {hint}") from e
    except requests.RequestException as e:
        raise RuntimeError(f"请求失败 {url[:80]} — {type(e).__name__}: {e}") from e
    if not as_json:
        return r.content if raw else r.text
    try:
        return r.json()
    except ValueError as e:
        raise RuntimeError(f"{url[:80]} 返回的不是 JSON：{(r.text or '')[:100]!r}") from e


# ── 异常约定（V2.0）──
#   DataNotAvailable : 该日/该标的确实没有数据（非交易日、文件未发布、标的无期权…）
#                      → 调用方可安全回退到下一个候选日
#   RuntimeError     : 配置错误（SEC_CONTACT 未改）、限流、网络故障
#                      → 必须冒泡给使用者，不可伪装成「没数据」
#   ValueError       : 参数错误（如把港股代码传给仅支持美股的层）


def assert_us_ticker(ticker: str) -> str:
    """Layer 6.1 / 9 / 10 / 11 仅支持美股；传入港股代码时给出明确提示"""
    t = str(ticker).upper()
    if t.endswith(".HK") or (t.isdigit() and len(t) in (4, 5)):
        raise ValueError(f"'{ticker}' 看起来是港股代码；该层仅支持美股。"
                         f"港股请用 Layer 1-5 的港股端点。")
    if not t.replace(".", "").replace("-", "").isalnum():
        raise ValueError(f"无效的 ticker: '{ticker}'")
    return t


# ===== 上游代码块:_et_today =====
import re
from datetime import datetime, timezone, timedelta
try:
    from zoneinfo import ZoneInfo
    _ET_TZ = ZoneInfo("America/New_York")
except Exception:      # Windows 上 zoneinfo 可能缺 tzdata
    _ET_TZ = None


def _et_today() -> str:
    """
    美东今日 YYYY-MM-DD，用于 0DTE 判定。

    ⚠️ 必须区分 EDT(UTC-4) 与 EST(UTC-5)：硬编码 UTC-4 会让冬令时
    UTC 04:00–05:00 这一小时算成次日，导致 0DTE 选错到期日。
    """
    now = datetime.now(timezone.utc)
    if _ET_TZ is not None:
        return now.astimezone(_ET_TZ).strftime("%Y-%m-%d")
    # 无 tzdata 时的回退：按美国 DST 规则（3月第2个周日 ~ 11月第1个周日）自算
    y = now.year
    # 美国 DST 在**当地时间 2:00** 切换，换算成 UTC：
    #   开始 = 3月第2个周日 02:00 EST = 07:00 UTC
    #   结束 = 11月第1个周日 02:00 EDT = 06:00 UTC
    # 用 00:00 UTC 当切换点会在切换日凌晨那几小时取错偏移。
    mar8 = datetime(y, 3, 8, tzinfo=timezone.utc)
    dst_start = (mar8 + timedelta(days=(6 - mar8.weekday()) % 7)
                 ).replace(hour=7)
    nov1 = datetime(y, 11, 1, tzinfo=timezone.utc)
    dst_end = (nov1 + timedelta(days=(6 - nov1.weekday()) % 7)
               ).replace(hour=6)
    offset = 4 if dst_start <= now < dst_end else 5
    return (now - timedelta(hours=offset)).strftime("%Y-%m-%d")


# ===== 上游代码块:short_interest =====
import calendar
from datetime import date as _date, datetime, timedelta
# 依赖「官方源统一出口」的 official_get / assert_us_ticker


def _int_in(v, name: str, lo: int, hi: int) -> int:
    """整数参数检查：不是整数或越界 → ValueError（10.3 / 10.4 也用）"""
    try:
        n = int(v)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} 要是 {lo}–{hi} 的整数，收到 {v!r}") from None
    if isinstance(v, bool) or not lo <= n <= hi or (isinstance(v, float) and v != n):
        raise ValueError(f"{name} 要是 {lo}–{hi} 的整数，收到 {v!r}")
    return n


def _si_anchor_dates(n: int) -> list:
    """最近 n 个结算锚点（每月 15 日、月末），新的在前"""
    t = _date.today()
    out, y, m = [], t.year, t.month
    while len(out) < n:
        for day in (calendar.monthrange(y, m)[1], 15):
            d = _date(y, m, day)
            if d <= t:
                out.append(d)
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out[:n]


def _si_parse(raw: str, d: str, only: str = None) -> dict:
    lines = raw.splitlines()
    if not lines:
        raise DataNotAvailable(f"FINRA 做空余额 {d} 文件为空")
    head = [h.strip().strip('"') for h in lines[0].split("|")]
    idx = {h: i for i, h in enumerate(head)}
    need = ("symbolCode", "currentShortPositionQuantity", "settlementDate")
    if any(k not in idx for k in need):
        raise RuntimeError(f"FINRA 做空余额 {d} 表头变了：{head[:6]}…")

    def col(p, k):
        i = idx.get(k)
        return p[i].strip().strip('"') if i is not None and i < len(p) else ""

    def num(s):
        try:
            return float(s) if s != "" else None
        except ValueError:
            return None

    rows, settle = {}, ""
    for line in lines[1:]:
        if only and only not in line:             # 只查一只时先粗筛，省去逐行拆分
            continue
        p = line.split("|")
        sym = col(p, "symbolCode")
        if only and sym != only:
            continue
        if not sym or sym in rows:                 # 实测同一文件无重复代码；万一有，保留第一条
            continue
        cur = num(col(p, "currentShortPositionQuantity"))
        if cur is None:
            continue
        settle = settle or col(p, "settlementDate")
        rows[sym] = {
            "name": col(p, "issueName"),
            "market": col(p, "marketClassCode"),   # 实测 7 种：NYSE / NNM（纳斯达克全球市场）/ SC（纳斯达克资本市场）/ ARCA / BZX / AMEX / OTC
            "short_interest": cur,
            "previous": num(col(p, "previousShortPositionQuantity")),
            "change": num(col(p, "changePreviousNumber")),
            "change_pct": num(col(p, "changePercent")),
            "avg_daily_volume": num(col(p, "averageDailyVolumeQuantity")),
            "days_to_cover": num(col(p, "daysToCoverQuantity")),
            "split": col(p, "stockSplitFlag") == "S",
            "revised": col(p, "revisionFlag") != "",
        }
    if not rows and not only:
        raise DataNotAvailable(f"FINRA 做空余额 {d} 文件没有可解析的行")
    return {"settlement_date": settle or f"{d[:4]}-{d[4:6]}-{d[6:]}",
            "count": len(rows), "data": rows}


def _si_fetch(d: str, only: str = None) -> dict:
    raw = official_get(f"https://cdn.finra.org/equity/otcmarket/biweekly/shrt{d}.csv")
    return _si_parse(raw, d, only)


def _si_resolve(anchor, only: str = None) -> dict:
    """从锚点日往前试 3 个工作日，找到实际结算日的文件（如 2024-01-15 马丁路德金日 → 01-12）"""
    d, tried = anchor, 0
    while tried < 3:
        if d.weekday() < 5:
            tried += 1
            try:
                return _si_fetch(d.strftime("%Y%m%d"), only)
            except DataNotAvailable:
                pass
        d -= timedelta(days=1)
    raise DataNotAvailable(f"{anchor} 前一周内没有 FINRA 做空余额文件（可能还没发布）")


def short_interest_all(date: str = None) -> dict:
    """
    FINRA 全美做空余额（未平仓空头存量），每月两期，覆盖交易所上市 + OTC。
    date: 结算日 YYYYMMDD；不传则自动找最近已发布的一期（结算后约 8 个工作日才发布）
    data 的键是 FINRA 写法：去掉点和横线（BRK.B → BRKB，优先股如 BFHPRA）
    返回 {"settlement_date","count","data":{SYMBOL:{name,market,short_interest,previous,
          change,change_pct,avg_daily_volume,days_to_cover,split,revised}}}
    """
    if date:
        try:
            datetime.strptime(date, "%Y%m%d")
            ok = len(date) == 8
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise ValueError(f"date 要写成 YYYYMMDD 且是真实日期，如 20260915，收到 {date!r}")
        return _si_fetch(date)
    for anchor in _si_anchor_dates(3):
        try:
            return _si_resolve(anchor)
        except DataNotAvailable:
            continue
    raise DataNotAvailable("最近三个结算期都没找到 FINRA 做空余额文件")


def short_interest(symbol: str, periods: int = 1) -> list:
    """
    单只股票最近 N 期做空余额（新的在前）。每期要下载一个约 2.7MB 的全市场文件。
    symbol: BRK.B / BRK-B 都行（FINRA 文件里写成 BRKB）；优先股请按 FINRA 写法传，如 BAC-PL 写成 BACPRL
    periods: 1–24
    文件里查不到这个代码 → DataNotAvailable
    """
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError(f"symbol 要是股票代码字符串，收到 {symbol!r}")
    sym = assert_us_ticker(symbol.strip())
    code = sym.replace(".", "").replace("-", "")
    n = _int_in(periods, "periods", 1, 24)
    out = []
    for anchor in _si_anchor_dates(n + 2):
        if len(out) >= n:
            break
        try:
            snap = _si_resolve(anchor, only=code)
        except DataNotAvailable:
            continue            # 最新一期常常还没发布，跳过
        rec = snap["data"].get(code)
        if rec:
            out.append({"settlement_date": snap["settlement_date"], "symbol": sym, **rec})
    if not out:
        raise DataNotAvailable(f"FINRA 做空余额文件里没有 {code}（优先股要按 FINRA 写法传，如 BAC-PL 写成 BACPRL）")
    return out


def short_interest_ranking(snapshot: dict, by: str = "days_to_cover",
                           min_avg_volume: float = 500_000, top: int = 20,
                           include_otc: bool = False) -> list:
    """
    做空余额排行。by: days_to_cover（回补天数）/ short_interest（空头股数）/ change_pct（较上期变化%）
    min_avg_volume: 日均成交量下限，过滤成交稀少、回补天数畸高的小票
    include_otc: 默认去掉 OTC 场外股票（含早年文件里的 OTCBB；外国公司的场外代码常有极端值，会占满榜单）
    """
    if by not in ("days_to_cover", "short_interest", "change_pct"):
        raise ValueError("by 取 days_to_cover / short_interest / change_pct")
    top = _int_in(top, "top", 1, 100000)
    if not isinstance(snapshot, dict) or "data" not in snapshot:
        raise ValueError("snapshot 要传 short_interest_all() 的返回值")
    rows = [{"symbol": s, **v} for s, v in snapshot["data"].items()
            if (include_otc or not str(v["market"] or "").upper().startswith("OTC"))
            and (v["avg_daily_volume"] or 0) >= min_avg_volume and v[by] is not None]
    return sorted(rows, key=lambda x: -x[by])[:top]


# ===== 上游代码块:vol_index_history =====
import csv, io, re
from datetime import datetime
# 依赖「官方源统一出口」的 official_get；日期检查用 Layer 13 的 _check_range

_YMD = re.compile(r"\d{4}-\d{2}-\d{2}")
# 期限类指数 → 对应天数
_VOL_DAYS = {"VIX1D": 1, "VIX9D": 9, "VIX": 30, "VIX3M": 93, "VIX6M": 183, "VIX1Y": 365}


def vol_index_history(index: str = "VIX", start: str = None, end: str = None) -> list:
    """
    CBOE 波动率指数日线历史。
    index: VIX / VIX1D / VIX9D / VIX3M / VIX6M / VIX1Y / VVIX / SKEW / OVX / GVZ / VXN / RVX …
    start/end: YYYY-MM-DD（含）
    返回 [{date, open, high, low, close}]，旧的在前；
    VVIX / SKEW / OVX / GVZ 的文件只有收盘值，open/high/low 为 None
    代码不存在 → DataNotAvailable
    """
    idx = index.strip().upper() if isinstance(index, str) else ""
    if not re.fullmatch(r"[A-Z0-9]{2,8}", idx):
        raise ValueError(f"无效的指数代码: {index!r}")
    start, end = _check_range(start, end, _YMD)
    raw = official_get(f"https://cdn.cboe.com/api/global/us_indices/daily_prices/{idx}_History.csv")
    reader = csv.reader(io.StringIO(raw))
    head = [h.strip().upper() for h in next(reader, [])]
    if not head or head[0] != "DATE":
        raise RuntimeError(f"CBOE {idx} 历史文件格式变了：{head[:5]}")
    ci = head.index("CLOSE") if "CLOSE" in head else (head.index(idx) if idx in head else len(head) - 1)
    oi, hi, li = (head.index(k) if k in head else None for k in ("OPEN", "HIGH", "LOW"))

    def f(p, i):
        if i is None or i >= len(p) or p[i].strip() == "":
            return None
        try:
            return float(p[i])
        except ValueError:
            return None

    out = []
    for p in reader:
        if not p or not p[0].strip():
            continue
        try:
            d = datetime.strptime(p[0].strip(), "%m/%d/%Y").strftime("%Y-%m-%d")
        except ValueError:
            continue
        if (start and d < start) or (end and d > end):
            continue
        c = f(p, ci)
        if c is None:
            continue
        out.append({"date": d, "open": f(p, oi), "high": f(p, hi), "low": f(p, li), "close": c})
    if not out:
        raise DataNotAvailable(f"CBOE {idx} 在所选区间没有数据")
    return out


def vix_term_structure(indices=("VIX9D", "VIX", "VIX3M", "VIX6M", "VIX1Y")) -> dict:
    """
    VIX 期限结构（各期限指数的最新收盘）。
    shape: contango = 期限越长越高（常态）；backwardation = 短端高于长端（恐慌时）；mixed = 其他
    返回 {"date","dates_aligned","points":[{index,days,date,close}],"shape","front_back_spread"}
    dates_aligned=False 表示各指数最新日期不一致（CBOE 各文件更新时间不同），比较时留意
    """
    if isinstance(indices, str):
        indices = [indices]
    names = []
    for ix in indices:
        ix = str(ix).strip().upper()
        if ix not in _VOL_DAYS:
            raise ValueError(f"{ix} 不是期限类指数，可选 {list(_VOL_DAYS)}")
        if ix not in names:
            names.append(ix)
    if len(names) < 2:
        raise ValueError("indices 至少给两个不同的期限")
    pts = []
    for ix in names:            # 先检查完参数再下载
        last = vol_index_history(ix)[-1]
        pts.append({"index": ix, "days": _VOL_DAYS[ix], "date": last["date"], "close": last["close"]})
    pts.sort(key=lambda x: x["days"])
    closes = [p["close"] for p in pts]
    if all(a < b for a, b in zip(closes, closes[1:])):
        shape = "contango"
    elif all(a > b for a, b in zip(closes, closes[1:])):
        shape = "backwardation"
    else:
        shape = "mixed"
    dates = {p["date"] for p in pts}
    return {"date": max(dates), "dates_aligned": len(dates) == 1, "points": pts, "shape": shape,
            "front_back_spread": round(closes[-1] - closes[0], 2)}


# ===== 上游代码块:policy_rates =====
import csv, io, re
from datetime import date as _date, timedelta


def _num(x):
    """SDMX / 美联储 CSV 的空值有 ''、'NaN'、'ND'（No Data）几种写法，统一成 None"""
    if x is None:
        return None
    x = str(x).strip()
    if x in ("", "NaN", "ND", "NA", "null"):
        return None
    try:
        return float(x)
    except ValueError:
        return None


_PERIOD_D = re.compile(r"\d{4}(-\d{2}(-\d{2})?)?")          # 2026 / 2026-09 / 2026-09-30
_PERIOD = re.compile(r"\d{4}(-\d{2}(-\d{2})?|-Q[1-4])?")      # 另认季度写法 2026-Q3（季度数据集用）
_YMD_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")
_FMT = {_PERIOD_D: "YYYY / YYYY-MM / YYYY-MM-DD", _YMD_ONLY: "YYYY-MM-DD",
        _PERIOD: "YYYY / YYYY-MM / YYYY-MM-DD（季度数据也认 YYYY-Q1）"}


def _check_range(start, end, pattern=_PERIOD):
    """
    校验 start / end，返回规整后的 (start, end)。可传字符串或 datetime.date。
    粒度可以不同（start="2024-12-20", end="2024" 合法），先后只比两者共同的前缀；
    季度先换成月份再比（start 的 Q3 按 7 月、end 的 Q3 按 9 月）。
    """
    out = []
    for name, v in (("start", start), ("end", end)):
        if isinstance(v, _date):                 # datetime 也是 date 的子类
            v = v.isoformat()[:10]
        if v is not None:
            if not (isinstance(v, str) and pattern.fullmatch(v)):
                raise ValueError(f"{name} 要写成 {_FMT.get(pattern, 'YYYY-MM-DD')}，收到 {v!r}")
            try:
                if len(v) == 10:
                    _date.fromisoformat(v)
                elif len(v) == 7 and "Q" not in v and not 1 <= int(v[5:]) <= 12:
                    raise ValueError
            except ValueError:
                raise ValueError(f"{name} 不是真实存在的日期：{v!r}") from None
        out.append(v)
    s, e = out
    if s and e:
        def _key(v, last):
            if "Q" not in v:
                return v
            q = int(v[-1])
            return f"{v[:4]}-{3 * q if last else 3 * q - 2:02d}"
        ks, ke = _key(s, False), _key(e, True)
        k = min(len(ks), len(ke))
        if ks[:k] > ke[:k]:
            raise ValueError(f"start {s} 晚于 end {e}")
    return s, e


def _period_params(last, start, end):
    """SDMX 接口：给了 start/end 就按区间取，否则取每个序列最近 last 个观测"""
    start, end = _check_range(start, end)
    if start or end:
        p = {}
        if start:
            p["startPeriod"] = start
        if end:
            p["endPeriod"] = end
        return p
    if int(last) < 1:
        raise ValueError("last 必须 ≥ 1")
    return {"lastNObservations": int(last)}


def _sdmx_csv(url: str, params: dict) -> list[dict]:
    rows = list(csv.DictReader(io.StringIO(official_get(url, params=params))))
    if not rows:     # 代码不存在时 BIS / ECB 都回 404（已转成 DataNotAvailable）；这里兜底 200 + 只有表头
        raise DataNotAvailable(f"{url[:90]} — 该代码或区间没有数据")
    return rows


_SDMX_PART = re.compile(r"^[A-Za-z0-9_.+\-]*$")


# ── 13.1 全球央行政策利率 — BIS ──

def policy_rates(areas=None, last: int = 1, start: str = None, end: str = None) -> list[dict]:
    """
    全球央行政策利率（BIS 国际清算银行，S 级，转载须注明来源 BIS）。

    areas: ISO 两位代码，如 "US" 或 ["US", "JP", "CN", "XM"]（XM = 欧元区）；
           None = 全部（2026-10 实测返回 48 个经济体，其中 38 个仍在更新；德法意等欧元区
           成员国的本国利率停在 1998 年、阿根廷停在 2025-07，欧元区统一看 XM；
           克罗地亚 2023 年改用欧元后 BIS 只剩空值，不返回）
    last : 每个经济体取最近 N 个观测（日频，含周末）；与 start/end（YYYY-MM-DD）二选一
    返回 [{area, name, date, rate, source}]，按经济体、日期升序

    ⚠️ 各国更新有滞后：实测 2026-10-11 澳洲仍是 09-24 的 4.35，而澳洲央行 09-30 起已是 4.60。
       一定要看 date，需要当天准确值请查该国央行。
    """
    if isinstance(areas, str):
        areas = [areas]
    for a in areas or []:
        if not (isinstance(a, str) and len(a) == 2 and a.isascii() and a.isalpha()):
            raise ValueError(f"经济体代码应为两位字母，如 'US' / 'XM'，收到 {a!r}")
    key = "D." + "+".join(a.upper() for a in (areas or []))
    params = _period_params(last, start, end)
    if "lastNObservations" in params:      # 部分国家周末/假日记为空值（菲律宾），多取几天再截
        params["lastNObservations"] += 10
    rows = _sdmx_csv(f"https://stats.bis.org/api/v1/data/WS_CBPOL/{key}/all",
                     dict(params, format="csv"))
    by_area = {}
    for r in rows:
        rate = _num(r.get("OBS_VALUE"))
        if rate is None:
            continue
        parts = (r.get("TITLE") or "").split(" - ")   # "Central bank policy rates - Japan - Daily - …"
        by_area.setdefault(r["REF_AREA"], []).append({
            "area": r["REF_AREA"], "name": parts[1].strip() if len(parts) > 2 else r["REF_AREA"],
            "date": r["TIME_PERIOD"], "rate": rate, "source": (r.get("SOURCE_REF") or "").strip()})
    out = []
    for a in sorted(by_area):
        obs = sorted(by_area[a], key=lambda x: x["date"])
        out.extend(obs if (start or end) else obs[-int(last):])
    if not out:
        raise DataNotAvailable(f"BIS 政策利率：{areas or '全部'} 在该区间没有数值")
    return out


# ── 13.2 欧洲央行 — 汇率 / 关键利率 / 收益率曲线 ──

def ecb_series(flow: str, key: str, last: int = 1, start: str = None,
               end: str = None) -> list[dict]:
    """
    ECB 通用取数（S 级：须注明 "Source: ECB statistics." 且不得改动数据）。
    flow / key 在 data.ecb.europa.eu 上查，如 flow="EXR", key="D.USD.EUR.SP00.A"。
    返回 [{key, date, value, title}]，按序列、日期升序
    """
    if not (flow.isalnum() and _SDMX_PART.match(key)):
        raise ValueError(f"非法的 ECB 数据集或序列代码：{flow!r} / {key!r}")
    rows = _sdmx_csv(f"https://data-api.ecb.europa.eu/service/data/{flow}/{key}",
                     dict(_period_params(last, start, end), format="csvdata"))
    return [{"key": r["KEY"], "date": r["TIME_PERIOD"], "value": _num(r.get("OBS_VALUE")),
             "title": r.get("TITLE")} for r in rows]


# 默认币种。不传币种时 ECB 会连带返回已停发的货币（如 2022 年停的 RUB、HRK），所以给个默认清单
_ECB_FX_DEFAULT = ["USD", "JPY", "GBP", "CHF", "CNY", "HKD", "AUD", "CAD", "SGD", "KRW",
                   "INR", "SEK", "NOK", "DKK", "NZD", "BRL", "MXN", "ZAR", "TRY", "PLN"]


def ecb_fx(currencies=None, last: int = 1, start: str = None, end: str = None) -> list[dict]:
    """
    欧元参考汇率：1 欧元 = rate 单位外币（每个工作日 16:00 CET 前后公布）。
    currencies: "USD" 或 ["USD", "JPY"]；None = 20 种常用货币
    返回 [{currency, date, rate}]
    """
    if isinstance(currencies, str):
        currencies = [currencies]
    cur = [c.upper() for c in (currencies or _ECB_FX_DEFAULT)]
    if not all(len(c) == 3 and c.isascii() and c.isalpha() for c in cur):
        raise ValueError(f"币种应为三位字母代码，收到 {currencies!r}")
    rows = ecb_series("EXR", f"D.{'+'.join(cur)}.EUR.SP00.A", last, start, end)
    return [{"currency": r["key"].split(".")[2], "date": r["date"], "rate": r["value"]}
            for r in rows if r["value"] is not None]


def _pivot_by_date(rows: list[dict], name_of) -> list[dict]:
    table = {}
    for r in rows:
        if r["value"] is not None:
            table.setdefault(r["date"], {"date": r["date"]})[name_of(r["key"])] = r["value"]
    return [table[d] for d in sorted(table)]


def ecb_key_rates(last: int = 1, start: str = None, end: str = None) -> list[dict]:
    """
    ECB 三大政策利率（%）：deposit_facility 存款便利（现行主导利率）、
    main_refinancing 主要再融资、marginal_lending 边际贷款。

    ⚠️ 这组数据只在调息那天有记录，不是每天一条：每行 = 从 date 起生效的三个利率。
    last=N 是最近 N 次调整（只给 end 时是 end 之前的最近 N 次）；给 start 时，第一行是
    start 当天仍在生效的那次调整（所以它的 date 可能早于 start），之后是区间内的每次调整。
    返回日期升序
    """
    names = {"DFR": "deposit_facility", "MRR_FR": "main_refinancing", "MLFR": "marginal_lending"}
    url = "https://data-api.ecb.europa.eu/service/data/FM/B.U2.EUR.4F.KR.DFR+MRR_FR+MLFR.LEV"
    start, end = _check_range(start, end, _PERIOD_D)
    if int(last) < 1:
        raise ValueError("last 必须 ≥ 1")

    def _get(params):
        try:
            return _sdmx_csv(url, dict(params, format="csvdata"))
        except DataNotAvailable:
            return []

    if start:
        first = start + ("-01-01" if len(start) == 4 else "-01" if len(start) == 7 else "")
        before = (_date.fromisoformat(first) - timedelta(days=1)).isoformat()
        rows = _get({"endPeriod": before, "lastNObservations": 1})   # start 前各自最后一次
        rows += _get(dict({"startPeriod": start}, **({"endPeriod": end} if end else {})))
    else:
        # 多取几条：三个利率不一定同一天调，合并后最早几行可能缺项，裁掉
        rows = _get(dict({"lastNObservations": int(last) + 3}, **({"endPeriod": end} if end else {})))
    # 三个利率不一定同一天调（如 2019-09-18 只调了存款便利），按日期合并后向前填充
    by_date = {}
    for r in rows:
        v = _num(r.get("OBS_VALUE"))
        if v is not None:
            by_date.setdefault(r["TIME_PERIOD"], {})[names[r["KEY"].split(".")[6]]] = v
    out, cur = [], {}
    for d in sorted(by_date):
        cur.update(by_date[d])
        if len(cur) == len(names):         # 三项齐了才输出
            out.append(dict({"date": d}, **cur))
    if start:     # 从 start 当天仍在生效的那次开始（start 当天正好调息，就从这次开始）
        pre = [i for i, r in enumerate(out) if r["date"] <= first]
        out = out[pre[-1]:] if pre else out
    else:
        out = out[-int(last):]
    if not out:
        raise DataNotAvailable("ECB 关键利率：所选区间之前和之内都没有记录")
    return out


def ecb_yield_curve(curve: str = "AAA", tenors=("3M", "1Y", "2Y", "5Y", "10Y", "30Y"),
                    last: int = 1, start: str = None, end: str = None) -> list[dict]:
    """
    欧元区国债即期收益率曲线（%）。
    curve="AAA" 只含 AAA 评级国家（ECB 主口径）；curve="all" 含全部欧元区国家（收益率更高）
    tenors: 期限，如 "3M" "6M" "1Y" … "30Y"
    返回 [{date, "3M": …, "10Y": …}]，日期升序
    """
    code = {"AAA": "G_N_A", "ALL": "G_N_C"}.get(curve.upper())
    if not code:
        raise ValueError('curve 只能是 "AAA" 或 "all"')
    if isinstance(tenors, str):
        tenors = [tenors]
    tenors = [str(t).upper() for t in tenors]
    if not all(re.fullmatch(r"\d{1,2}[MY]", t) for t in tenors):
        raise ValueError(f"期限格式应为 3M / 10Y 这类，收到 {tenors!r}")
    key = f"B.U2.EUR.4F.{code}.SV_C_YM." + "+".join(f"SR_{t}" for t in tenors)
    rows = ecb_series("YC", key, last, start, end)
    pivot = _pivot_by_date(rows, lambda k: k.split(".")[-1][3:])
    return [dict({"date": p["date"]}, **{t: p[t] for t in tenors if t in p}) for p in pivot]


# ── 13.3 纽约联储 — 美元货币市场参考利率 ──

_NYFED_RATES = {"sofr": "secured", "tgcr": "secured", "bgcr": "secured", "sofrai": "secured",
                "effr": "unsecured", "obfr": "unsecured"}


def nyfed_rates(rate: str = "sofr", last: int = 5, start: str = None,
                end: str = None) -> list[dict]:
    """
    纽约联储参考利率（S 级；对外展示或分发须附纽约联储规定的声明，见合规分级）。
    rate: sofr 担保隔夜融资利率 / effr 有效联邦基金利率 / obfr 隔夜银行融资利率 /
          tgcr、bgcr 三方 / 广义回购利率 / sofrai SOFR 30·90·180 天平均与指数
    last 取最近 N 个工作日（1–999）；或给 start/end（YYYY-MM-DD）。返回原始字段，按日期升序：
      effectiveDate, percentRate, percentPercentile1/25/75/99, volumeInBillions
      （effr 另有 targetRateFrom/To 目标区间；sofrai 为 average30day/90day/180day, index）
    """
    kind = _NYFED_RATES.get(str(rate).lower())
    if not kind:
        raise ValueError(f"rate 只能是 {sorted(_NYFED_RATES)}，收到 {rate!r}")
    base = f"https://markets.newyorkfed.org/api/rates/{kind}/{rate.lower()}"
    start, end = _check_range(start, end, _YMD_ONLY)
    if start or end:
        params = {"startDate": start or "2000-01-01", "endDate": end or _date.today().isoformat()}
        j = official_get(f"{base}/search.json", params=params, as_json=True)
    else:
        if not 1 <= int(last) <= 999:
            raise ValueError("last 范围 1–999（纽约联储上限；更长请用 start/end）")
        j = official_get(f"{base}/last/{int(last)}.json", as_json=True)
    rows = j.get("refRates") or []
    if not rows:
        raise DataNotAvailable(f"纽约联储 {rate} 在该区间没有数据（SOFR 2018-04-02 起）")
    return sorted(rows, key=lambda r: r["effectiveDate"])


# ── 13.4 美联储 — H.10 汇率 / H.6 货币存量 ──

# 美联储数据下载页的整包地址（官网没写成文档，下载页生成的固定链接）
_FED_PACKAGES = {
    "H10": "60f32914ab61dfab590e0e470153e3ae",   # 美元对 23 种货币，日频，每周一发布上一周
    "H6": "798e2796917702a5f8423426ba7e6b42",    # M1 / M2 及其组成，月频
}


def fed_data(release: str = "H10", last: int = 10) -> dict:
    """
    美联储理事会公开数据（S 级，公有领域，须注明来源 Federal Reserve Board）。
    release: "H10" 汇率 / "H6" 货币存量；last: 最近 N 个观测（1–5000）
    返回 {"release", "series": {代码: {name, unit, multiplier, currency, quote?}},
          "rows": [{date, 代码: 数值或 None}]}，日期升序

    ⚠️ H10 的报价方向不统一：澳元、欧元、新西兰元、英镑是「1 单位外币 = 多少美元」
       （代码含 $US，quote 字段已标出），其余是「1 美元 = 多少外币」。
    ⚠️ H6 数值要乘 multiplier 才是美元（多数是 1e9，即十亿美元）。
    """
    rel = str(release).upper().replace(".", "")
    if rel not in _FED_PACKAGES:
        raise ValueError(f"release 只能是 {list(_FED_PACKAGES)}，收到 {release!r}")
    if not 1 <= int(last) <= 5000:
        raise ValueError("last 范围 1–5000（超过 5000 时美联储返回空文件）")
    text = official_get("https://www.federalreserve.gov/datadownload/Output.aspx", params={
        "rel": rel, "series": _FED_PACKAGES[rel], "lastobs": str(int(last)), "from": "", "to": "",
        "filetype": "csv", "label": "include", "layout": "seriescolumn", "type": "package"})
    lines = list(csv.reader(io.StringIO(text)))
    head = {r[0].strip().rstrip(":"): r[1:] for r in lines if r and not r[0][:1].isdigit()}
    if "Time Period" not in head:
        raise RuntimeError("美联储下载接口没有返回 CSV（地址规则可能已变，请到官网数据下载页核对）")
    codes = head["Time Period"]
    series = {}
    for i, c in enumerate(codes):
        meta = {"name": head.get("Series Description", [""] * len(codes))[i],
                "unit": head.get("Unit", [""] * len(codes))[i],
                "multiplier": _num(head.get("Multiplier", [""] * len(codes))[i]),
                "currency": head.get("Currency", [""] * len(codes))[i]}
        if rel == "H10":
            meta["quote"] = ("USD per 1 " + meta["currency"]) if "$US" in c \
                else (meta["currency"] + " per 1 USD")
        series[c] = meta
    rows = [dict({"date": r[0]}, **{c: _num(v) for c, v in zip(codes, r[1:])})
            for r in lines if r and r[0][:1].isdigit()]
    if not rows:
        raise DataNotAvailable(f"美联储 {rel} 没有返回数据行")
    return {"release": rel, "series": series, "rows": rows}


# ── 13.5 美国财政部 FiscalData — 国债拍卖 / 债务 / 平均利率 / 记账汇率 ──

_FISCAL = {
    # 名称: (路径, 默认排序, 默认字段；None = 全部字段)
    "debt": ("/v2/accounting/od/debt_to_penny", "-record_date",
             "record_date,tot_pub_debt_out_amt,debt_held_public_amt,intragov_hold_amt"),
    "avg_rates": ("/v2/accounting/od/avg_interest_rates", "-record_date",
                  "record_date,security_type_desc,security_desc,avg_interest_rate_amt"),
    "auctions": ("/v1/accounting/od/auctions_query", "-auction_date",
                 "auction_date,issue_date,maturity_date,cusip,security_type,security_term,"
                 "reopening,offering_amt,high_yield,high_investment_rate,high_discnt_rate,int_rate,"
                 "bid_to_cover_ratio,total_tendered,total_accepted"),
    "upcoming": ("/v1/accounting/od/upcoming_auctions", "auction_date", None),
    "fx": ("/v1/accounting/od/rates_of_exchange", "-record_date",
           "record_date,country_currency_desc,exchange_rate,effective_date"),
}


def fiscal_data(dataset: str = "debt", filters: str = None, limit: int = 20,
                fields: str = None) -> list[dict]:
    """
    美国财政部 FiscalData 开放接口（S 级，官方明示无需注册或 token）。
    dataset:
      "debt"      每日联邦债务总额（tot_pub_debt_out_amt，美元）及公众 / 政府内部持有
      "avg_rates" 各类国债的月度平均利率（%）
      "auctions"  国债拍卖：中标利率、投标倍数。中长期国债（Note/Bond）看 high_yield；
                  短期国库券（Bill）看 high_investment_rate（等价收益率）和 high_discnt_rate
                  （贴现率），它的 high_yield 恒为 None。已公告未拍卖的结果字段全为 None
      "upcoming"  未来拍卖日程（自动只保留今天及以后）
      "fx"        财政部季度记账汇率（政府会计用，1 美元 = 多少外币，不是市场价）
    filters: 官方过滤语法，如 "security_type:eq:Note" 或
             "country_currency_desc:in:(Japan-Yen,Euro Zone-Euro)"；多个条件用逗号连接
    limit  : 返回条数（1–10000）；fields: 逗号分隔的字段名，覆盖默认字段
    返回 [dict]；数值保持官方的字符串格式（自己 float()），官方写 "null" 的转成 None
    """
    if dataset not in _FISCAL:
        raise ValueError(f"dataset 只能是 {list(_FISCAL)}，收到 {dataset!r}")
    path, sort, default_fields = _FISCAL[dataset]
    if not 1 <= int(limit) <= 10000:
        raise ValueError("limit 范围 1–10000")
    flt = [filters] if filters else []
    if dataset == "upcoming":
        flt.append(f"auction_date:gte:{_date.today().isoformat()}")
    params = {"sort": sort, "page[size]": int(limit)}
    if flt:
        params["filter"] = ",".join(flt)
    if fields or default_fields:
        params["fields"] = fields or default_fields
    j = official_get("https://api.fiscaldata.treasury.gov/services/api/fiscal_service" + path,
                     params=params, as_json=True)
    rows = j.get("data") or []
    if not rows:
        raise DataNotAvailable(f"FiscalData {dataset} 没有符合条件的数据")
    return [{k: (None if v == "null" else v) for k, v in r.items()} for r in rows]


# ===== 上游代码块:gov_bond_yields =====
import csv, io, re
from datetime import date as _date, datetime, timedelta
# 依赖「官方源统一出口」的 official_get、Layer 13 开头的 _check_range / _PERIOD_D

# 瑞典央行转载的他国基准国债收益率（路孚特数据）：国家 → 有的期限
_RIKS_BONDS = {"SE": ("2Y", "5Y", "7Y", "10Y"), "FR": ("5Y", "10Y"), "NL": ("5Y", "10Y"),
               "NO": ("10Y",), "DK": ("10Y",), "FI": ("10Y",)}


def _cell(x):
    """数字；各来源表示「没有」的写法给 None；别的内容说明文件变了，报错而不是悄悄当成空"""
    x = "" if x is None else str(x).strip()
    if x in ("", "NaN", "nan", "ND", "NA", "null", ".", "-", "*"):
        return None
    try:
        v = float(x)
    except ValueError:
        v = float("inf")
    if not abs(v) < 1e300:
        raise RuntimeError(f"来源里有认不出的数：{x[:40]!r}")
    return v


def _day(text: str, fmt: str) -> str:
    try:
        return datetime.strptime(str(text).strip(), fmt).strftime("%Y-%m-%d")
    except ValueError:
        raise RuntimeError(f"来源的日期写法变了：{str(text)[:40]!r}") from None


def _csv_rows(url: str, params: dict = None, delimiter: str = ",", need: tuple = ()) -> list[dict]:
    """取一份官方 CSV，need 里的列缺了就报错。按 UTF-8 解码并去掉开头的 BOM：有的来源不声明字符集，
    直接用 text 第一列的列名会变乱码"""
    text = official_get(url, params=params, raw=True, timeout=90, fixed=True).decode("utf-8-sig", "replace")
    table = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    miss = sorted(set(need) - set(table.fieldnames or []))
    if miss:
        raise RuntimeError(f"{url[:70]} 的文件缺列 {miss}（没准备好或改版了）")
    return list(table)


def _keep_rows(rows: list, last: int, start, end) -> list:
    """按 start / end 或最近 last 行裁剪；start / end 可以只写到年或月。日期不是真实的一天、或同一天出现两次就报错"""
    seen = {_day(r["date"], "%Y-%m-%d") for r in rows}
    if len(seen) != len(rows):
        raise RuntimeError(f"来源里有重复的日期（{len(rows)} 行只有 {len(seen)} 天），结果不可信")
    rows = sorted((r for r in rows if any(v is not None for k, v in r.items() if k not in ("date", "name"))),
                  key=lambda r: r["date"])
    if not rows and not (start or end):
        raise RuntimeError("来源没有给出任何数，接口可能变了")
    if start or end:
        rows = [r for r in rows if (not start or r["date"] >= start) and (not end or r["date"][:len(end)] <= end)]
    else:
        rows = rows[-int(last):]
        if rows and rows[-1]["date"] < (_date.today() - timedelta(days=30)).isoformat():   # 换了地址的旧文件照样能下载
            raise RuntimeError(f"来源最新只到 {rows[-1]['date']}，可能已停更或换了地址；要看历史请给 start / end")
    if not rows:
        raise DataNotAvailable("该区间没有数据")
    return rows


def _jgb_rows(text: str) -> list:
    lines = list(csv.reader(io.StringIO(text)))
    head = next((i for i, x in enumerate(lines) if x and x[0] == "Date"), None)
    if head is None or "10Y" not in lines[head]:
        raise RuntimeError("日本财务省的文件格式变了（找不到 Date / 10Y 表头）")
    out = []
    for r in lines[head + 1:]:
        if r and re.fullmatch(r"\d{4}/\d{1,2}/\d{1,2}", r[0]):
            y, m, d = r[0].split("/")
            if len(r) != len(lines[head]):
                raise RuntimeError(f"日本财务省 {r[0]} 这一行有 {len(r)} 列，表头是 {len(lines[head])} 列")
            out.append(dict({"date": f"{y}-{int(m):02d}-{int(d):02d}"},
                            **{t: _cell(v) for t, v in zip(lines[head][1:], r[1:])}))
    return out


def gov_bond_yields(country: str, last: int = 5, start: str = None, end: str = None) -> list[dict]:
    """
    各国国债收益率（%），日频。country:
      JP 日本  日本财务省，1–40 年共 15 个期限，1974-09 起只有 1–9 年，10 年 1986-07 起，更长的更晚（S 级）
      UK 英国  英国央行，5 / 10 / 20 年名义平价收益率，1993-11 起（20 年 2000 起，S 级）
      DE 德国  德国央行，1 / 2 / 5 / 10 / 20 / 30 年，Svensson 曲线，1997-08 起日频（S 级）
      CA 加拿大 加拿大央行，2 / 3 / 5 / 7 / 10 年和长期，2001 起（C 级：数据归 CanDeal，商用要另行授权）
      SE FR NL NO DK FI 瑞典央行转载的基准国债（C 级：数据来自路孚特）；每个期限一次请求、免 key 每分钟 5 次，会慢
    last 取最近 N 个有数的交易日；给 start / end（YYYY / YYYY-MM / YYYY-MM-DD）就按区间取
    返回 [{date, "10Y": …}]，升序，没有报价的期限是 None。各国算法不同（平价、零息曲线、基准券），别直接拿来算精确利差。
    美国用 Layer 12 的 treasury_yield_curve()，欧元区整体用 13.2 的 ecb_yield_curve()
    """
    c = {"GB": "UK"}.get(str(country).upper(), str(country).upper())
    if c not in ("JP", "UK", "DE", "CA") and c not in _RIKS_BONDS:
        raise ValueError(f"country 只能是 JP / UK / DE / CA / {' / '.join(_RIKS_BONDS)}，收到 {country!r}")
    start, end = _check_range(start, end, _PERIOD_D)
    if not 1 <= int(last) <= 20000:
        raise ValueError("last 范围 1–20000")
    today = _date.today()
    pad = lambda s, tail: s + tail[len(s) - 10:] if len(s) < 10 else s
    lo = pad(start, "0000-01-01") if start else (None if end else (today - timedelta(days=int(last) * 2 + 15)).isoformat())
    if lo:                                 # 整段都没有数时，有的央行回空白、有的回网页，所以至少带上最近 20 天，再自己裁
        lo = min(lo, (today - timedelta(days=20)).isoformat())
    if c == "JP":
        base = "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/"
        rows = _jgb_rows(official_get(base + "jgbcme.csv", fixed=True))                      # 当月
        first = min((r["date"] for r in rows), default="9999")
        if (lo is None or lo < first) if (start or end) else len(rows) < int(last):
            rows += _jgb_rows(official_get(base + "historical/jgbcme_all.csv", timeout=60, fixed=True))      # 到上月底，1.2 MB
        rows = list({r["date"]: r for r in rows}.values())
    elif c == "UK":
        fmt = lambda s: datetime.strptime(s, "%Y-%m-%d").strftime("%d/%b/%Y")
        codes = {"IUDSNPY": "5Y", "IUDMNPY": "10Y", "IUDLNPY": "20Y"}
        got = _csv_rows("https://www.bankofengland.co.uk/boeapps/database/_iadb-fromshowcolumns.asp", {
            "csv.x": "yes", "Datefrom": fmt(lo or "1993-01-01"), "Dateto": "now", "SeriesCodes": ",".join(codes),
            "CSVF": "TN", "UsingCodes": "Y", "VPD": "Y", "VFD": "N"}, need=("DATE", *codes))
        rows = [dict({"date": _day(r["DATE"], "%d %b %Y")}, **{t: _cell(r[k]) for k, t in codes.items()}) for r in got]
    elif c == "DE":
        tenors = ("01", "02", "05", "10", "20", "30")
        pivot = {}
        for r in _csv_rows("https://api.statistiken.bundesbank.de/rest/data/BBSIS/D.I.ZST.ZI.EUR.S1311.B.A604."
                           + "+".join(f"R{t}XX" for t in tenors) + ".R.A.A._Z._Z.A",
                           dict({"format": "sdmx_csv"}, **({"startPeriod": lo} if lo else {})), ";",
                           need=("TIME_PERIOD", "OBS_VALUE", "BBK_SEIS_MATURITY")):
            if r.get("TIME_PERIOD"):         # 休市日写 "."
                row = pivot.setdefault(r["TIME_PERIOD"], dict({"date": r["TIME_PERIOD"]},
                                                              **{f"{int(t)}Y": None for t in tenors}))
                row[f"{int(r['BBK_SEIS_MATURITY'][1:3])}Y"] = _cell(r["OBS_VALUE"])
        rows = list(pivot.values())
    elif c == "CA":
        j = official_get("https://www.bankofcanada.ca/valet/observations/group/bond_yields_benchmark/json",
                         params={"start_date": lo or "2001-01-01"}, as_json=True, timeout=60, fixed=True)
        names = {"2YR": "2Y", "3YR": "3Y", "5YR": "5Y", "7YR": "7Y", "10YR": "10Y", "LONG": "Long"}
        obs = j.get("observations") or []
        miss = [k for k in names if not any(f"BD.CDN.{k}.DQ.YLD" in o for o in obs)]
        if miss:
            raise RuntimeError(f"加拿大央行没有返回 {miss} 这些期限（序列编号可能变了）")
        rows = [dict({"date": o["d"]}, **{t: _cell((o.get(f"BD.CDN.{k}.DQ.YLD") or {}).get("v")) for k, t in names.items()})
                for o in obs]
    else:
        pivot = {}
        for t in _RIKS_BONDS[c]:
            sid = f"SEGVB{t}C" if c == "SE" else f"{c}GVB{t}"
            for o in official_get(f"https://api.riksbank.se/swea/v1/Observations/{sid}/{lo or '1980-01-01'}/{today}",
                                  as_json=True, fixed=True):
                pivot.setdefault(o["date"], dict({"date": o["date"]}, **{x: None for x in _RIKS_BONDS[c]}))[t] = _cell(o["value"])
        rows = list(pivot.values())
    return _keep_rows(rows, last, start, end)


# ===== 上游代码块:stock_kline_tencent =====
import re, requests
from datetime import date as _date, datetime, timedelta, timezone

# Yahoo 写法的指数 → (腾讯代码, 同花顺代码)；同花顺没有美股指数
_CN_INDEX = {"^HSI": ("hkHSI", "HSI"), "^HSCE": ("hkHSCEI", "HSCEI"), "HSTECH.HK": ("hkHSTECH", "HS2083"),
             "^GSPC": ("us.INX", None), "^IXIC": ("us.IXIC", None), "^DJI": ("us.DJI", None)}
# 腾讯给指数补的假行（休市日照抄前收）。2010 年以前的指数真数据也常没有成交量、四个价相同，不能靠样子认，
# 下面是 2026-12-14 拿全历史和 Yahoo、同花顺逐日核对出来的港股休市日
_HK_SHUT = frozenset("""
    1989-01-02 1989-02-06 1989-02-07 1989-02-08 1989-03-24 1989-03-27 1989-04-05 1989-06-08 1989-06-19
    1989-08-28 1989-09-15 1989-10-09 1989-12-25 1989-12-26 1990-06-18 1990-08-27 1991-08-26 1992-06-15
    1992-07-22 1992-08-31 1993-06-24 1994-08-29 1995-06-19 1995-08-28 1996-06-17 1996-08-26 1997-08-18
    1998-08-17""".split())
_TENCENT_BARS = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/"
_THS_BARS = "https://quota-h.10jqka.com.cn/fuyao/common_hq_aggr/quote/v1/single_kline"
_THS_INTERVALS = {"1d": "day_1", "1m": "min_1", "5m": "min_5", "15m": "min_15", "30m": "min_30", "60m": "min_60"}


def _cn_symbol(symbol: str) -> tuple:
    """代码写法和 stock_kline_yahoo() 一致：0700.HK / 9988.HK / AAPL / BRK-B / ^HSI。返回 (类别, 代码)"""
    s = str(symbol).strip().upper()
    if s in _CN_INDEX:
        return "index", s
    m = re.fullmatch(r"(?:HK)?0*(\d{1,5})(?:\.HK)?", s)
    if m:
        return "hk", m.group(1).zfill(5)
    if re.fullmatch(r"[A-Z]{1,6}(?:[.\-][A-Z]{1,2})?", s) and not s.endswith(".HK"):
        return "us", s.replace("-", ".")
    raise ValueError(f"{symbol!r} 不认识：港股写 0700.HK，美股写 AAPL / BRK-B，指数只有 {list(_CN_INDEX)}")


def _cn_days(start, end) -> tuple:
    out = []
    for name, v in (("start", start), ("end", end)):
        try:
            out.append(datetime.strptime(str(v), "%Y-%m-%d").date() if v is not None else None)
        except ValueError:
            raise ValueError(f"{name} 要写成 YYYY-MM-DD，收到 {v!r}") from None
    if out[0] and out[1] and out[0] > out[1]:
        raise ValueError(f"start {start} 晚于 end {end}")
    return out[0], out[1]


def _cn_call(url: str, params: dict = None, body: dict = None) -> dict:
    """腾讯 / 同花顺前端接口：HTTP 出错、返回的不是 JSON 都抛 RuntimeError，不当成「没数据」"""
    _limiter_for(url).wait()
    h = {"User-Agent": UA, "Referer": "https://stock.10jqka.com.cn/" if body else "https://gu.qq.com/"}
    try:
        r = _vra_requests("post", url, json=body, headers=h, timeout=30) if body \
            else _vra_requests("get", url, params=params, headers=h, timeout=30)
        r.raise_for_status()
        j = r.json()
    except (requests.RequestException, ValueError) as e:
        raise RuntimeError(f"请求失败 {url[:70]} — {type(e).__name__}: {str(e)[:120]}") from e
    if not isinstance(j, dict):
        raise RuntimeError(f"{url[:70]} 返回格式变了：{str(j)[:120]}")
    return j


def _cn_bar(day: str, o, h, l, c, v, amount=None) -> dict:
    """来源没给的开高低量保留 None，不拿 0 顶替；没有收盘价、不是有限的数、最高价低于最低价就报错"""
    try:
        o, h, l, c, v = (None if x is None or x == "" else float(x) for x in (o, h, l, c, v))
    except (TypeError, ValueError):
        raise RuntimeError(f"{day} 的 K 线字段不是数字：{(o, h, l, c, v)}") from None
    if c is None or not all(abs(x) < 1e15 for x in (o, h, l, c, v) if x is not None) \
            or (h is not None and l is not None and h < l):                          # nan / inf 也过不了
        raise RuntimeError(f"{day} 的 K 线价格不合理：{(o, h, l, c)}")
    row = {"date": day, "open": o, "high": h, "low": l, "close": c, "volume": None if v is None else int(v)}
    if amount is not None:
        row["amount"] = float(amount)
    return row


def _cn_check_positive(out: list, hint: str) -> list:
    if any(x[k] is not None and x[k] <= 0 for x in out for k in ("open", "high", "low", "close")):
        raise RuntimeError(hint)
    return out


def _tencent_us_code(ticker: str) -> str:
    """美股要带交易所后缀（AAPL.OQ / JPM.N / SPY.AM）。不带后缀时腾讯不报错，只回两根不相干的 K 线，所以先查行情拿全称"""
    _limiter_for("qt.gtimg.cn").wait()
    try:
        r = _vra_requests("get", "https://qt.gtimg.cn/q=us" + ticker, headers={"User-Agent": UA}, timeout=15)
        r.raise_for_status()
    except requests.RequestException as e:
        raise RuntimeError(f"腾讯行情请求失败 — {type(e).__name__}: {str(e)[:120]}") from e
    text = r.content.decode("gbk", "replace").strip()
    if not text.startswith("v_"):
        raise RuntimeError(f"腾讯行情返回了认不出的内容：{text[:80]!r}")
    f = text.split("~")
    code = f[2].strip() if len(f) > 3 else ""
    if not re.fullmatch(re.escape(ticker) + r"\.[A-Z]{1,3}", code):
        raise DataNotAvailable(f"腾讯没有美股 {ticker}（代码不对或已退市）")
    return code


def stock_kline_tencent(symbol: str, start: str = None, end: str = None, num: int = 120,
                        adjust: str = "") -> list[dict]:
    """
    腾讯港股 / 美股 / 指数日 K（C 级）。symbol 写法同 stock_kline_yahoo()：0700.HK / AAPL / BRK-B / ^HSI / ^GSPC
    给 start 就取 [start, end] 全部；不给 start 取 end（默认最新）往前 num 根
    adjust: "" 不复权（默认，拆股前后价格是断开的）/ "qfq" 前复权；指数只能用 ""
    返回 [{date, open, high, low, close, volume}]，升序，volume 是股；指数的 volume 一律是 None：
      来源这一列恒生系前些年是成交量、后来变成成交额，标普和纳指的口径也变过，要成交额用 stock_kline_ths()

    最早日期：汇丰 1988 年，多数美股只到 2007-03-19，标普 500 到 1982 年。没有成交的日子不返回。
    前复权两地口径不同：美股是等比，和 Yahoo 的 adj_close 对得上，但公司分拆（如 AT&T 2022 年分拆华纳）没算进去；
    港股是「减去历年分红」的等差口径，老股早年会被减成负数——区间里出现 ≤0 的价格直接报错。算收益率优先用 Yahoo 的 adj_close。
    美股 2009–2016 年有几十天收盘价和另外两家差 0.2%–2%，看那几年优先用同花顺或新浪。
    个别交易日来源没有行：多数美股缺 2012-06-29、2014-07-16，港股老股缺 2008-08-06、2008-08-22，道指 2009 年缺二十来天，
    国企指数 2006-09-26 的价是错的、不返回，另有个别标的零星缺几天。
    """
    if adjust not in ("", "qfq"):
        raise ValueError('adjust 只能是 "" 或 "qfq"（美股后复权腾讯会悄悄给不复权的数，所以不提供）')
    if not 1 <= int(num) <= 2000:
        raise ValueError("num 范围 1–2000，更长请给 start")
    kind, code = _cn_symbol(symbol)
    if kind == "index" and adjust:
        raise ValueError("指数没有复权，adjust 请留空")
    d0, d1 = _cn_days(start, end)
    d1 = d1 or _date.today() + timedelta(days=1)
    tcode = _CN_INDEX[code][0] if kind == "index" else ("hk" + code if kind == "hk" else "us" + _tencent_us_code(code))

    def page(a, b, n):
        path = "kline/kline" if not adjust else f"{kind}fqkline/get"
        j = _cn_call(_TENCENT_BARS + path, {"param": f"{tcode},day,{a or ''},{b},{n}" + (",qfq" if adjust else "")})
        data = j.get("data")
        if j.get("code") != 0:
            raise RuntimeError(f"腾讯 K 线返回错误：{str(j)[:150]}")
        box = data.get(tcode) if isinstance(data, dict) else None
        if not isinstance(box, dict):
            return []
        bars = box.get("qfqday") if adjust else box.get("day")
        if bars is None and adjust:
            if box.get("day"):     # 有的标的从没分红拆股，也可能是没给复权价：分不清就不冒充
                raise RuntimeError(f"腾讯没有给 {symbol} 的前复权价（只回了不复权的），请用 adjust=\"\"")
            bars = []
        return [_cn_bar(str(x[0]), x[1], x[3], x[4], x[2], x[5]) for x in bars or []]   # 来源顺序是 开 收 高 低 量

    def traded(rows):
        """去掉腾讯在休市日补的假行：零成交、开高低收全相同（港股台风停市 2023-07-17 等）。
        指数 2010 年以前只认 _HK_SHUT 里核对过的日子，以后的再加一条「和前一天收盘一样」"""
        out, prev, us = [], None, kind == "us" or code in ("^GSPC", "^IXIC", "^DJI")
        for day in sorted(rows):
            x = rows[day]
            fake = not x["volume"] and x["high"] == x["low"]
            if kind == "index":
                fake = (fake and day >= "2010-01-01" and x["close"] == prev) or (not us and day in _HK_SHUT)
            # 两行单看认不出：美国劳动节那天给了成交量；国企指数 2006-09-26 开了市，来源却停在前一天收盘（实际跌了 1.9%）
            if not fake and not (us and day == "2009-09-07") and not (code == "^HSCE" and day == "2006-09-26"):
                out.append(x)
            prev = x["close"]
        return out

    rows = {}
    if d0 and not adjust:                  # 一次最多 2000 根，按 5 年一段取；提前 15 天，第一天才有前收可比
        a = d0 - timedelta(days=15)
        while a <= d1:
            b = min(_date(a.year + 4, 12, 31), d1)
            rows.update({x["date"]: x for x in page(a, b, 2000) if str(a) <= x["date"] <= str(b)})
            a = b + timedelta(days=1)
    else:                                  # 从 end 往回翻，去掉假行后还不够就接着翻。复权接口不理 start，一次 640 根
        b, step = d1, 640 if adjust else min(int(num) + 10, 2000)
        while True:
            raw = page(None, b, step)          # 是不是翻到头了，看来源给了几根，不看裁剪后剩几根
            got = [x for x in raw if x["date"] <= str(b)]
            rows.update({x["date"]: x for x in got})
            first = min((x["date"] for x in got), default=None)
            if len(raw) < step or first is None or (d0 and first <= str(d0)) or (not d0 and len(traded(rows)) > int(num)):
                break
            b = datetime.strptime(first, "%Y-%m-%d").date() - timedelta(days=1)
    out = [x for x in traded(rows) if not d0 or x["date"] >= str(d0)]
    if d0 is None:
        out = out[-int(num):]
    if kind == "index":
        out = [dict(x, volume=None) for x in out]
    if not out:
        raise DataNotAvailable(f"腾讯没有 {symbol} 在该区间的日 K（代码不对、未上市，或早于来源起点）")
    return _cn_check_positive(out, f"{symbol} 的价格出现 ≤0（前复权是等差口径的副作用），请改用 adjust=\"\" 或 Yahoo 的 adj_close")


_THS_MARKETS = {"hk": ("177", "180", "178", "179"), "us": ("185", "169", "170"), "index": ("176",)}
_THS_MARKET_CACHE = {}
_THS_FIELDS = ["1", "7", "8", "9", "11", "13", "19"]           # 时间 开 高 低 收 量 额


def stock_kline_ths(symbol: str, interval: str = "1d", start: str = None, end: str = None,
                    num: int = 120, adjust: str = "") -> list[dict]:
    """
    同花顺港股 / 美股 / 恒生系指数 K 线，带成交额（C 级）。symbol 写法同 stock_kline_yahoo()
    interval: 1d（全历史）/ 1m / 5m / 15m / 30m / 60m（近期，实测最近 30 天都有；第一根晚于 start 时会再取一次日线核对，
      那几天其实有成交就报错并写明最早到哪天，没有成交（休市、还没上市、停牌）就照常返回）
    adjust: "" 不复权 / "qfq" / "hfq"，复权只支持港股个股日线——美股「前复权」没处理拆股、
      港股 ETF / REIT 漏算分红，这两种直接报错
    给 start 取 [start, end] 全部，不给取最后 num 根（分钟线只在最近 30 天里取）
    返回 [{date, open, high, low, close, volume, amount?}]，升序；分钟线 date 是交易所当地时间
      来源偶尔缺某一天的收盘价（盈富基金 2015-03-19），那天不返回；它的几台服务器里还有的缺 2024-06-12、06-13 两天，
      同一个请求这次有、下次可能没有。要一天不差，拿腾讯或 Yahoo 的日期核对一遍
    最早：腾讯 2004-06-16 上市首日起，AAPL 1980-12-12、JPM 1980 起，恒指 1986-12-31 起
    """
    if interval not in _THS_INTERVALS:
        raise ValueError(f"interval 只能是 {list(_THS_INTERVALS)}（周 / 月线请用日线合并）")
    kind, code = _cn_symbol(symbol)
    if adjust not in ("", "qfq", "hfq") or (adjust and (kind != "hk" or interval != "1d")):
        raise ValueError('adjust 只能是 "" / "qfq" / "hfq"，且只有港股日线能复权')
    if kind == "hk" and code[0] != "0":
        raise ValueError("同花顺不认 5 位的港股人民币柜台代码（80700 会被截成 8070，返回另一只股票），请用腾讯或 Yahoo")
    tcode = _CN_INDEX[code][1] if kind == "index" else ("HK" + code[1:] if kind == "hk" else code)
    if tcode is None:
        raise ValueError(f"同花顺没有 {symbol}，请用 stock_kline_tencent()")
    if not 1 <= int(num) <= 20000:
        raise ValueError("num 范围 1–20000")
    intraday = interval != "1d"
    if intraday:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo("America/New_York" if kind == "us" else "Asia/Hong_Kong")
        except Exception as e:
            raise RuntimeError("分钟线要按交易所时区换算，请先装 tzdata：pip install tzdata") from e
    d0, d1 = _cn_days(start, end)
    d1 = d1 or _date.today() + timedelta(days=1)
    if d0 is None and intraday:
        a = d1 - timedelta(days=30)
    else:
        a = d0 or _date(1970, 1, 1)

    def ms(d):                                 # 港美股的交易时段都落在同一个 UTC 日期里
        return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000)

    key = (kind, tcode)
    markets = (_THS_MARKET_CACHE[key],) if key in _THS_MARKET_CACHE else _THS_MARKETS[kind]
    bars = None
    for market in markets:                     # 一次只能查一个市场：两个市场写进同一个请求会什么都不回
        j = _cn_call(_THS_BARS, body={
            "code_list": [{"codes": [tcode], "market": market}],
            "data_fields": _THS_FIELDS, "trade_class": "intraday",
            "time_period": _THS_INTERVALS[interval], "trade_date": -1, "begin_time": ms(a),
            "end_time": ms(d1 + timedelta(days=1)) - 1,
            "adjust_type": {"": "actual", "qfq": "forward", "hfq": "backward"}[adjust]})
        data = j.get("data")
        if j.get("status_code") != 0 or not isinstance(data, dict):
            raise RuntimeError(f"同花顺 K 线返回错误：{str(j)[:150]}")
        q = next((x for x in data.get("quote_data") or [] if isinstance(x, dict) and x.get("value")), None)
        if q:
            if (str(q.get("code")), str(q.get("market"))) != (tcode, market):    # 认不出的代码会被截短成另一只
                raise RuntimeError(f"同花顺返回的是 {q.get('market')}:{q.get('code')}，不是 {market}:{tcode}")
            if q.get("data_fields") != _THS_FIELDS:
                raise RuntimeError(f"同花顺 K 线的列变了：{q.get('data_fields')}")
            _THS_MARKET_CACHE[key], bars = market, q["value"]
            break
    if bars and adjust and market == "180":    # 实测盈富基金、领展的分红没算全，前复权价偏高
        raise ValueError(f"{symbol} 是 ETF / REIT，同花顺的复权漏算分红，请用 stock_kline_tencent(adjust=\"qfq\")")
    if not bars:
        raise DataNotAvailable(f"同花顺没有 {symbol} 在该区间的 {interval} K 线（代码不对、未上市或超出可取范围）")
    out = []
    for x in bars:
        if x[4] is None:                       # 来源偶尔有缺收盘价的一天，和 Yahoo 一样跳过
            continue
        t = datetime.fromtimestamp(x[0] / 1000, timezone.utc)
        day = t.astimezone(tz).strftime("%Y-%m-%d %H:%M") if intraday else t.strftime("%Y-%m-%d")
        if out and day <= out[-1]["date"]:
            raise RuntimeError(f"同花顺 {symbol} 的时间没有递增（{day}），结果不可信")
        if str(a) <= day[:10] <= str(d1):
            out.append(_cn_bar(day, x[1], x[2], x[3], x[4], x[5], x[6]))
    if intraday and d0 and out and out[0]["date"][:10] > str(d0):
        begin = datetime.strptime(out[0]["date"][:10], "%Y-%m-%d").date()
        try:                                   # 少的那几天到底有没有成交，拿日线核对
            missed = [x["date"] for x in stock_kline_ths(symbol, "1d", str(d0), str(begin - timedelta(days=1))) if x["volume"]]
        except DataNotAvailable:
            missed = []
        if missed:
            raise DataNotAvailable(f"同花顺 {symbol} 的 {interval} 线这次最早只给到 {begin}，但 {missed[0]} 起就有成交"
                                   "（超出来源深度），请把 start 改到这天之后")
    if d0 is None:
        out = out[-int(num):]
    if not out:
        raise DataNotAvailable(f"同花顺没有 {symbol} 在该区间的 {interval} K 线")
    return _cn_check_positive(out, f"{symbol} 的价格出现 ≤0（前复权是等差口径的副作用），请改用 adjust=\"\" 或 \"hfq\"")


# ===== 上游代码块:world_index_sina =====
import requests

# Yahoo 写法 → 新浪代码。只收逐日和 Yahoo 对得上的 9 个：日经、KOSPI、印度、澳洲等新浪会在休市日塞进假 K 线
# （连最高价低于最低价的都有），没有办法可靠剔除，所以不提供
_SINA_INDEX = {"^TWII": "TWJQ", "^STI": "STI", "^FTSE": "UKX", "^GDAXI": "DAX", "^FCHI": "CAC", "FTSEMIB.MI": "FTSEMIB",
               "^AEX": "AEX", "^SSMI": "SWI20", "^GSPTSE": "GSPTSE"}


def world_index_sina(symbol: str, num: int = 120) -> list[dict]:
    """
    新浪海外股指日线（C 级），Yahoo 用不了时的备用。symbol 用 Yahoo 写法：^TWII 台湾加权 / ^STI 新加坡 /
    ^FTSE / ^GDAXI / ^FCHI / FTSEMIB.MI / ^AEX / ^SSMI / ^GSPTSE。最多最近 1000 个交易日（约 4 年）
    返回 [{date, open, high, low, close}]，升序；不返回成交量：来源大多写 0，分不清是没有还是真为零
    ⚠️ 每个指数约 1,000 天里有 1~3 天停在盘中价，收盘差 0.3%~3%（2025-10-06 的 AEX、CAC、SMI 等），没有办法从数据本身认出来；
    算收益率前请和 Yahoo 或交易所核对
    """
    key = str(symbol).strip().upper()
    if key not in _SINA_INDEX:
        raise ValueError(f"只支持 {sorted(_SINA_INDEX)}；美股和恒生指数用 stock_kline_tencent()")
    if not 1 <= int(num) <= 1000:
        raise ValueError("num 范围 1–1000")
    _limiter_for("sina.com.cn").wait()
    try:
        r = _vra_requests("get", "https://gi.finance.sina.com.cn/hq/daily", params={"symbol": _SINA_INDEX[key], "num": 1000},
                         headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"}, timeout=20)
        r.raise_for_status()
        rows = r.json()["result"]["data"]
    except (requests.RequestException, ValueError, KeyError, TypeError) as e:
        raise RuntimeError(f"新浪指数接口出错 — {type(e).__name__}: {str(e)[:120]}") from e
    if not rows:
        raise DataNotAvailable(f"新浪没有 {symbol}")
    out = {}
    for x in rows:
        bar = _cn_bar(x["d"], x["o"], x["h"], x["l"], x["c"], 0)
        bar.pop("volume")
        out[bar["date"]] = bar
    return [out[k] for k in sorted(out)][-int(num):]


# ===== 上游代码块:map_security_ids =====
# 依赖「官方源统一出口」的 official_get

def map_security_ids(values, id_type: str = "TICKER", exchange: str = None) -> dict:
    """
    OpenFIGI 证券代码换算：CUSIP / ISIN / SEDOL / 股票代码 / FIGI → FIGI、股票代码、名称、类型。只能往这个方向换，
    返回里没有 CUSIP / ISIN / SEDOL。（S 级：官方开放的是 FIGI 代码本身，名称等按原样提供、不保证准确）
    values: 一个或多个代码（最多 100 个）；id_type: TICKER / CUSIP / ISIN / SEDOL / FIGI
    exchange: 彭博交易所代码，如 US（美股合并）/ HK / LN / JT；不填会返回全球每个上市地，一只股票可能几十条
    返回 {输入: [{figi, name, ticker, exchCode, securityType, marketSector, compositeFIGI, shareClassFIGI}]}，查不到的是 []

    典型用法：13F 和交割失败文件只有 CUSIP，用它换成股票代码。免 key 限制：每分钟 25 次、每次 10 个，超过 10 个自动拆开
    """
    kinds = {"TICKER": "TICKER", "CUSIP": "ID_CUSIP", "ISIN": "ID_ISIN", "SEDOL": "ID_SEDOL", "FIGI": "ID_BB_GLOBAL"}
    kind = kinds.get(str(id_type).upper())
    if not kind:
        raise ValueError(f"id_type 只能是 {list(kinds)}")
    values = [values] if isinstance(values, (str, int)) else list(values)
    values = list(dict.fromkeys(str(v).strip().upper() for v in values))
    if not values or not all(values) or len(values) > 100:
        raise ValueError("values 要有 1–100 个非空代码")
    keep = ("figi", "name", "ticker", "exchCode", "securityType", "marketSector", "compositeFIGI", "shareClassFIGI")
    out = {}
    for i in range(0, len(values), 10):
        part = values[i:i + 10]
        jobs = [dict({"idType": kind, "idValue": v}, **({"exchCode": exchange} if exchange else {})) for v in part]
        res = official_get("https://api.openfigi.com/v3/mapping", json_body=jobs, as_json=True, fixed=True)
        if not isinstance(res, list) or len(res) != len(part):
            raise RuntimeError(f"OpenFIGI 返回条数不对：要 {len(part)} 条，得到 {str(res)[:120]}")
        for v, x in zip(part, res):
            if x.get("error"):
                raise RuntimeError(f"OpenFIGI 拒绝 {v!r}：{x['error']}")
            if not x.get("data") and x.get("warning") != "No identifier found.":      # 查不到时官方就是这么写的
                raise RuntimeError(f"OpenFIGI 对 {v!r} 返回了认不出的内容：{str(x)[:120]}")
            out[v] = [{k: d.get(k) for k in keep} for d in x.get("data") or []]
    return out


# ===== 上游代码块:fails_to_deliver =====
import io, re, zipfile
# 依赖「官方源统一出口」的 official_get / assert_us_ticker（SEC 要求先填 SEC_CONTACT）


def fails_to_deliver(tickers=None, period: str = None, min_shares: int = 0) -> list[dict]:
    """
    SEC 交割失败（Fails-to-Deliver，S 级）：到了交割日还没交出来的股数，一个文件半个月
    tickers: 一个或多个代码；不填返回全市场（约 5 万行），可用 min_shares 过滤
    period: "2026-11a" 上半月 / "2026-11b" 下半月（2009-07 起）；不填取最新一期
    返回 [{date, ticker, cusip, name, fails, price, period}]，日期升序；一行都没有时抛 DataNotAvailable 并说明是哪种没有

    ⚠️ fails 是「截至当天还没交割的累计余额」，不是当天新增，不能把每天相加；那天没有记录 = 余额为 0。
    ⚠️ 上半月的数月底才发、下半月的数次月 15 日前后发，回放历史时按发布时间对齐。
    ⚠️ price 是前一交易日收盘价，来源写 "." 的给 None。交割失败不等于违规裸卖空（SEC 原话大意：多空都可能造成）。
    """
    if period is not None and not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])[ab]", str(period)):
        raise ValueError('period 写成 "2026-11a"（上半月）或 "2026-11b"（下半月）')
    if period is not None and str(period) < "2009-07":
        raise ValueError("半月一期的文件从 2009-07a 开始（更早是另一种格式，本工具不接）")
    want = None
    if tickers is not None:
        want = {assert_us_ticker(t).replace("-", "").replace(".", "")
                for t in ([tickers] if isinstance(tickers, str) else tickers)}
        if not want:
            raise ValueError("tickers 是空的")
    # 文件换过四个目录、个别文件名还带后缀，所以先从官方目录页找地址，不自己拼
    page = official_get("https://www.sec.gov/data-research/sec-markets-data/fails-deliver-data", fixed=True)
    files = {f"{y}-{m}{h}": u for u, y, m, h in
             re.findall(r'href="(/files/[^"]*cnsfails(\d{4})(\d{2})([ab])[^"/]*\.zip)"', page)}
    if len(files) < 200:
        raise RuntimeError(f"SEC 交割失败的目录页改版了（只认出 {len(files)} 个文件）")
    p = str(period) if period else max(files)
    if p not in files:
        raise DataNotAvailable(f"SEC 没有 {p} 这一期（目前最新是 {max(files)}）")
    blob = official_get("https://www.sec.gov" + files[p], raw=True, timeout=60, fixed=True)
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            lines = z.read(z.namelist()[0]).decode("latin-1").splitlines()
    except (zipfile.BadZipFile, IndexError) as e:
        raise RuntimeError(f"SEC {p} 的文件不是有效的 zip") from e
    if not lines or not lines[0].startswith("SETTLEMENT DATE|CUSIP|SYMBOL|QUANTITY"):
        raise RuntimeError(f"SEC {p} 的文件格式变了：{lines[:1]}")
    rows, days, count, top, total = [], set(), 0, None, None
    for line in lines[1:]:
        if not line.strip() or line.startswith("Trailer"):
            total = re.fullmatch(r"Trailer record count\s+(\d+)\s*", line) or total
            continue
        f = line.split("|")
        if len(f) < 6 or not re.fullmatch(r"\d{8}", f[0]) or not re.fullmatch(r"\d+", f[3].strip()):
            raise RuntimeError(f"SEC {p} 的文件里有认不出的一行：{line[:100]!r}")
        count += 1
        days.add(f[0])
        symbol = f[2].strip().upper()        # SEC 写法没有点：BRK.B 是 BRKB
        if want and symbol.replace(".", "").replace("-", "") not in want:
            continue
        top = max(top or 0, int(f[3]))
        if int(f[3]) < min_shares:
            continue
        rows.append({"date": f"{f[0][:4]}-{f[0][4:6]}-{f[0][6:8]}", "ticker": symbol, "cusip": f[1].strip(),
                     "name": "|".join(f[4:-1]).strip(), "fails": int(f[3]),
                     "price": None if f[-1].strip() in (".", "") else float(f[-1]), "period": p})
    if not total or int(total.group(1)) != count:
        raise RuntimeError(f"SEC {p} 文件尾写的条数是 {total and total.group(1)}，实际读到 {count} 行，文件不完整或格式变了")
    if not days or {d[:6] for d in days} != {p[:7].replace("-", "")} \
            or (max(days)[6:] > "16" if p[-1] == "a" else min(days)[6:] < "13"):              # 上半月到 14 日，下半月从 15 日起
        raise RuntimeError(f"SEC {p} 的文件里是 {min(days, default='')}~{max(days, default='')} 的数据，期次对不上")
    if not rows and top is not None:
        raise DataNotAvailable(f"{p} 这一期有记录，但最多只有 {top} 股，都低于 min_shares={min_shares}")
    if not rows:
        raise DataNotAvailable(f"{p} 这一期里没有 {sorted(want or [])}（整半个月余额都是 0，或代码不对）")
    return sorted(rows, key=lambda x: (x["date"], x["ticker"]))


# ===== 上游代码块:insider_trades =====
import xml.etree.ElementTree as ET
from datetime import date as _date, timedelta
# 依赖「官方源统一出口」的 official_get / assert_us_ticker，§9.2 的 _int_in

_sec_tickers = None


def _sec_cik(ticker: str = None, cik=None) -> str:
    """ticker 或 cik → 10 位 CIK 字符串"""
    global _sec_tickers
    if cik is not None and ticker is not None:
        raise ValueError("ticker 和 cik 只给一个")
    if cik is not None:
        s = str(cik).strip()
        if not s.isdigit() or len(s) > 10:
            raise ValueError(f"无效的 CIK: {cik!r}")
        return s.zfill(10)
    if not isinstance(ticker, str) or not ticker.strip():
        raise ValueError("ticker 和 cik 至少给一个")
    t = assert_us_ticker(ticker).replace(".", "-")      # SEC 代码表写 BRK-B
    if _sec_tickers is None:
        _sec_tickers = official_get("https://www.sec.gov/files/company_tickers.json", as_json=True)
    for v in _sec_tickers.values():
        if str(v.get("ticker", "")).upper() == t:
            return str(v["cik_str"]).zfill(10)
    raise ValueError(f"SEC 代码表里没有 {t}（只收录在 SEC 申报的公司）")


def _sec_rows(rec: dict) -> list:
    n = len(rec.get("form") or [])
    return [{k: (rec.get(k) or [None] * n)[i] for k in
             ("form", "filingDate", "reportDate", "accessionNumber", "primaryDocument")}
            for i in range(n)]


def _sec_recent(cik10: str, since: str = None, until: str = None, stop=None) -> tuple:
    """
    公司名 + 申报列表（新的在前）。
    SEC 主文件只含最近一年或最近 1000 份（取多者）；大机构一年就有上万份，更早的在分页文件里。
    since（YYYY-MM-DD）早于主文件覆盖范围时，再读申报日期与 [since, until] 有交集的分页。
    stop：可选判断函数，已读到的行满足它就不再往更早的分页读（分页从新到旧读）。
    """
    j = official_get(f"https://data.sec.gov/submissions/CIK{cik10}.json", as_json=True)
    f = j.get("filings") or {}
    rows = _sec_rows(f.get("recent") or {})
    oldest = min((r["filingDate"] for r in rows if r["filingDate"]), default="9999")
    if since and since < oldest and not (stop and stop(rows)):
        # 分页标注的 filingTo 偶尔比实际最新一行早一两天，放宽 7 天再筛
        lo = (_date.fromisoformat(since) - timedelta(days=7)).isoformat()
        for pg in sorted(f.get("files") or [], key=lambda x: x.get("filingTo") or "", reverse=True):
            if (pg.get("filingTo") or "9999") >= lo and (not until or (pg.get("filingFrom") or "") <= until):
                rows += _sec_rows(official_get(f"https://data.sec.gov/submissions/{pg['name']}", as_json=True))
                if stop and stop(rows):
                    break
        rows.sort(key=lambda r: r["filingDate"] or "", reverse=True)
    return j.get("name"), rows


def _xml(text):
    """解析 XML 并去掉命名空间前缀（13F 信息表带命名空间，Form 4 不带）。
    传 bytes：SEC 的 XML 不声明字符集，按文本解码会把非英文名字解成乱码"""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise RuntimeError(f"SEC XML 解析失败：{e}") from None
    for el in root.iter():
        el.tag = el.tag.rsplit("}", 1)[-1]
    return root


def _xv(el, path: str):
    """取 <x><value>…</value></x> 或 <x>…</x> 的文本，没有返回 None"""
    if el is None:
        return None
    n = el.find(path)
    if n is None:
        return None
    v = n.find("value")
    s = ((v.text if v is not None else n.text) or "").strip()
    return s or None


def _xf(el, path: str):
    s = _xv(el, path)
    try:
        return float(s.replace(",", "")) if s is not None else None
    except ValueError:
        return None


def _xb(el, path: str):
    """布尔字段；元素不存在返回 None（旧版表格没有这一栏 ≠ 否）"""
    s = _xv(el, path)
    return None if s is None else s.lower() in ("1", "true")


_F4_CODES = {
    "P": "公开市场买入", "S": "公开市场卖出", "A": "公司授予", "M": "期权行权转股",
    "F": "缴税扣股", "G": "赠与", "D": "卖回给公司", "C": "衍生品转换", "X": "行权（价内）",
    "O": "行权（价外）", "J": "其他", "W": "继承", "I": "自主交易", "E": "衍生品到期作废",
    "H": "衍生品到期（多头）", "K": "互换", "L": "小额买入", "U": "要约收购", "V": "自愿提前申报",
    "Z": "存取有表决权信托",
}


def insider_trades(ticker: str = None, cik=None, days: int = 90, max_filings: int = 30,
                   codes=None) -> dict:
    """
    SEC Form 4 内部人交易明细（董事、高管、10% 大股东）。
    ticker 或 cik 二选一；days: 回看天数（按申报日，1–3650）。超出 SEC 主文件（约最近一年）时，会读完窗口内的全部历史分页
    （为了数准 form4_in_window，与 max_filings 无关），大机构回看几年可能要一两分钟；
    max_filings: 最多解析多少份 Form 4（1–200，每份一次请求，从新到旧）
    codes: 只保留这些交易代码，如 ("P","S") 或 "PS"；None = 全部（代码含义见 _F4_CODES）
    返回 {"cik","company","days","form4_in_window","filings_scanned","trades":[…],"summary":{…}}
    trades 每条：filed 申报日 / date 交易日 / owner / role / code / code_label / acquired_disposed（A 增 D 减）/
               shares / price / value / owned_after 交易后持股 / direct 是否直接持有 /
               filing_10b5_1 / url
    filing_10b5_1：这份申报勾了 10b5-1 计划选框（True/False）。选框是整份申报的，表示其中有交易按事先登记的
               计划进行，不一定是这一行（同一份里的行权、扣税行也会带上 True），具体哪笔看申报脚注；
               SEC 2023 年起启用的新版表格才有这一栏（实测 AAPL 从 2023-03 开始出现），更早为 None。
    一份申报有多个申报人时，owner 用 " / " 连接，role 为各人身份合并。
    form4_in_window / filings_scanned 也计入该 CIK 作为「申报人」的 Form 4（如伯克希尔买别家股票），这些份不产出交易行。
    只读 Form 4 的非衍生品表（股票本身的买卖、授予、行权转股、扣税）；期权等衍生品表和修订版 4/A 不读。
    summary 只统计公开市场买入 P / 卖出 S——这两类最能反映内部人自己掏钱的判断。
    """
    days = _int_in(days, "days", 1, 3650)
    max_filings = _int_in(max_filings, "max_filings", 1, 200)
    if codes is not None:
        if not isinstance(codes, (str, list, tuple, set, frozenset)):
            raise ValueError(f'codes 要写成 "PS" 或 ("P", "S") 这样，收到 {codes!r}')
        codes = {str(c).strip().upper() for c in codes}
        bad = sorted(codes - set(_F4_CODES))
        if not codes or bad:
            raise ValueError(f"codes 里有无效的交易代码 {bad}，可选 {sorted(_F4_CODES)}")
    cik10 = _sec_cik(ticker, cik)
    since = (_date.today() - timedelta(days=days)).isoformat()
    name, recent = _sec_recent(cik10, since)
    f4 = [r for r in recent if r["form"] == "4" and (r["filingDate"] or "") >= since]
    trades, company, scanned = [], name, 0
    for r in f4[:max_filings]:
        acc = r["accessionNumber"]
        doc = (r["primaryDocument"] or "").rsplit("/", 1)[-1]   # 去掉 xslF345X05/ 渲染前缀，取原始 XML
        if not acc or not doc.lower().endswith(".xml"):
            continue
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik10)}/{acc.replace('-', '')}/{doc}"
        root = _xml(official_get(url, raw=True))
        scanned += 1
        issuer_cik = (root.findtext("issuer/issuerCik") or "").strip()
        if not issuer_cik.isdigit() or int(issuer_cik) != int(cik10):
            continue    # 该 CIK 在这份 Form 4 里是「申报人」而非「发行人」（如伯克希尔买别家股票）
        company = (root.findtext("issuer/issuerName") or company or "").strip()
        owners, roles = [], set()
        for o in root.findall("reportingOwner"):
            owners.append((o.findtext("reportingOwnerId/rptOwnerName") or "").strip())
            rel = o.find("reportingOwnerRelationship")
            if _xb(rel, "isDirector"):
                roles.add("董事")
            if _xb(rel, "isOfficer"):
                roles.add(_xv(rel, "officerTitle") or "高管")
            if _xb(rel, "isTenPercentOwner"):
                roles.add("10%大股东")
            if _xb(rel, "isOther"):
                roles.add(_xv(rel, "otherText") or "其他")
        plan = _xb(root, "aff10b5One")
        for t in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
            code = (t.findtext("transactionCoding/transactionCode") or "").strip()
            if codes and code not in codes:
                continue
            shares = _xf(t, "transactionAmounts/transactionShares")
            price = _xf(t, "transactionAmounts/transactionPricePerShare")
            trades.append({
                "filed": r["filingDate"], "accession": acc,
                "owner": " / ".join(o for o in owners if o), "role": "、".join(sorted(roles)),
                "date": _xv(t, "transactionDate"), "security": _xv(t, "securityTitle"),
                "code": code, "code_label": _F4_CODES.get(code, ""),
                "acquired_disposed": _xv(t, "transactionAmounts/transactionAcquiredDisposedCode"),
                "shares": shares, "price": price,
                "value": round(shares * price, 2) if shares is not None and price is not None else None,
                "owned_after": _xf(t, "postTransactionAmounts/sharesOwnedFollowingTransaction"),
                "direct": _xv(t, "ownershipNature/directOrIndirectOwnership") == "D",
                "filing_10b5_1": plan, "url": url,
            })
    summ = {}
    for k, c in (("buy", "P"), ("sell", "S")):
        rows = [t for t in trades if t["code"] == c]
        summ[k + "_trades"] = len(rows)
        summ[k + "_shares"] = sum(t["shares"] or 0 for t in rows)
        summ[k + "_value"] = round(sum(t["value"] or 0 for t in rows), 2)
    return {"cik": cik10, "company": company, "days": days, "form4_in_window": len(f4),
            "filings_scanned": scanned, "trades": trades, "summary": summ}


# ===== 上游代码块:holdings_13f =====
import re
from datetime import date as _date, timedelta
# 依赖 10.3 的 _sec_cik / _sec_recent / _xml / _xf，及 official_get


def holdings_13f(cik, period: str = None, top: int = None) -> dict:
    """
    SEC 13F-HR 机构持仓明细。
    cik: 机构 CIK（如伯克希尔 1067983；不知道 CIK 可用 10.2 全文检索或 SEC 网站查）
    period: 报告期 YYYY-MM-DD（季末日，如 2026-06-30），不传取报告期最新的一季。
            不传时若最近一年没有 13F-HR，会往更早的分页翻，翻到第一份为止；从没交过 13F 的大公司要翻完全部分页
            （实测 JPMorgan Chase Financial 54 页、约 1 分钟）
    top: 只返回市值前 N 条；None = 全部
    2013 年二季度以前的 13F 是纯文本、没有 XML 持仓表 → DataNotAvailable
    返回 {"cik","manager","period","filed","accession","rows","positions","total_value",
          "reported_total","holdings":[{name,class,cusip,put_call,value,shares,share_type,weight}]}
    同一证券按 (cusip, put_call) 合并；value 单位统一为美元（2023-01-03 前申报的原文单位是千美元，已乘 1000）。
    reported_total 是封面页申报的合计，可与 total_value 对账（不一致说明有行没读到）。
    只读原始 13F-HR，修订版 13F-HR/A 不读。
    """
    if period is not None:
        try:
            pd = _date.fromisoformat(period) if isinstance(period, str) and len(period) == 10 else None
        except ValueError:
            pd = None
        if pd is None or period[5:] not in ("03-31", "06-30", "09-30", "12-31"):
            raise ValueError(f"period 要写成季末日 YYYY-MM-DD（03-31 / 06-30 / 09-30 / 12-31），收到 {period!r}")
        if pd > _date.today():
            raise ValueError(f"period {period} 还没到")
    if top is not None:
        top = _int_in(top, "top", 1, 100000)
    if cik is None:
        raise ValueError("cik 必填（如伯克希尔 1067983）")
    cik10 = _sec_cik(cik=cik)
    if period:      # 原始申报在季末后 45 天内，晚交的也不会晚到一年半以后
        name, recent = _sec_recent(cik10, period, (pd + timedelta(days=548)).isoformat())
    else:           # 主文件里没有 13F-HR（可能很久没交了）就往更早的分页翻，翻到第一份为止
        name, recent = _sec_recent(cik10, "1993-01-01",
                                   stop=lambda rs: any(x["form"] == "13F-HR" for x in rs))
    cands = [r for r in recent if r["form"] == "13F-HR"]
    if period:
        cands = [r for r in cands if r["reportDate"] == period]
    if not cands:
        raise DataNotAvailable(f"CIK {cik10} 没有{'报告期 ' + period + ' 的' if period else ''}13F-HR")
    # 按报告期取最新（晚交的旧季度不会被当成最新）；同一报告期取最晚申报的那份
    r = max(cands, key=lambda x: (x["reportDate"] or "", x["filingDate"] or ""))
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik10)}/{r['accessionNumber'].replace('-', '')}"
    items = ((official_get(base + "/index.json", as_json=True).get("directory") or {})
             .get("item") or [])
    xmls = [i["name"] for i in items if str(i.get("name", "")).lower().endswith(".xml")
            and i["name"].lower() != "primary_doc.xml"]
    if not xmls:
        raise DataNotAvailable(f"{base} 没有 XML 持仓表（2013 年二季度以前的 13F 是纯文本格式，本工具不解析）")
    rows = None
    for x in xmls:                                  # 信息表文件名各家不同，找含 infoTable 的那个
        infos = _xml(official_get(f"{base}/{x}", raw=True)).findall(".//infoTable")
        if infos:
            rows = infos
            break
    if rows is None:
        raise RuntimeError(f"{base} 里没找到持仓明细表（infoTable），格式可能变了")
    mult = 1000.0 if (r["filingDate"] or "") < "2023-01-03" else 1.0
    agg = {}
    for it in rows:
        key = ((it.findtext("cusip") or "").strip(), (it.findtext("putCall") or "").strip())
        v = (_xf(it, "value") or 0.0) * mult
        sh = _xf(it, "shrsOrPrnAmt/sshPrnamt") or 0.0
        a = agg.get(key)
        if a is None:
            agg[key] = {"name": (it.findtext("nameOfIssuer") or "").strip(),
                        "class": (it.findtext("titleOfClass") or "").strip(),
                        "cusip": key[0], "put_call": key[1] or None,
                        "value": v, "shares": sh,
                        "share_type": (it.findtext("shrsOrPrnAmt/sshPrnamtType") or "").strip()}
        else:
            a["value"] += v
            a["shares"] += sh
    hold = sorted(agg.values(), key=lambda x: -x["value"])
    total = sum(h["value"] for h in hold)
    reported = None
    try:
        rv = _xml(official_get(f"{base}/primary_doc.xml", raw=True)).findtext(".//tableValueTotal")
        reported = float(rv) * mult if rv and rv.strip() else None
    except DataNotAvailable:
        pass
    for h in hold:
        h["weight"] = round(h["value"] / total, 4) if total else None
    return {"cik": cik10, "manager": name, "period": r["reportDate"], "filed": r["filingDate"],
            "accession": r["accessionNumber"], "rows": len(rows), "positions": len(hold),
            "total_value": total, "reported_total": reported,
            "holdings": hold[:top] if top else hold}


# ===== 上游代码块:tw_market =====
import re, time
# 依赖「官方源统一出口」的 official_get

_TW = {
    "twse": {"base": "https://openapi.twse.com.tw/v1",
             "quotes": "/exchangeReport/STOCK_DAY_ALL", "valuation": "/exchangeReport/BWIBBU_ALL",
             "revenue": "/opendata/t187ap05_L", "profile": "/opendata/t187ap03_L",
             "margin": "/exchangeReport/MI_MARGN", "exdividend": "/exchangeReport/TWT48U_ALL",
             "dividend": "/opendata/t187ap45_L"},
    "tpex": {"base": "https://www.tpex.org.tw/openapi/v1",
             "quotes": "/tpex_mainboard_daily_close_quotes",
             "valuation": "/tpex_mainboard_peratio_analysis",
             "revenue": "/mopsfin_t187ap05_O", "profile": "/mopsfin_t187ap03_O",
             "margin": "/tpex_mainboard_margin_balance", "exdividend": "/tpex_exright_prepost"},
    # 柜买的股利分派表 mopsfin_t187ap39_O 实测停在 2021 年（2026-10-11），不收
}
# 统一字段名：新名 → (证交所字段, 柜买字段)
_TW_QUOTE = {"code": ("Code", "SecuritiesCompanyCode"), "name": ("Name", "CompanyName"),
             "open": ("OpeningPrice", "Open"), "high": ("HighestPrice", "High"),
             "low": ("LowestPrice", "Low"), "close": ("ClosingPrice", "Close"),
             "change": ("Change", "Change"), "volume": ("TradeVolume", "TradingShares"),
             "turnover": ("TradeValue", "TransactionAmount"), "trades": ("Transaction", "TransactionNumber")}
_TW_VAL = {"code": ("Code", "SecuritiesCompanyCode"), "name": ("Name", "CompanyName"),
           "pe": ("PEratio", "PriceEarningRatio"), "pb": ("PBratio", "PriceBookRatio"),
           "dividend_yield": ("DividendYield", "YieldRatio")}
_TW_CODE_KEYS = ("Code", "SecuritiesCompanyCode", "公司代號", "股票代號")
_tw_cache = {}


def _roc_date(s):
    """民国日期 1151008 → 2026-10-08；11509 → 2026-09；其他原样返回"""
    s = (s or "").strip()
    if s.isdigit() and len(s) in (7, 5):
        y = int(s[:3]) + 1911
        return f"{y}-{s[3:5]}-{s[5:]}" if len(s) == 7 else f"{y}-{s[3:5]}"
    return s or None


def _tw_num(s):
    s = (s or "").strip().replace(",", "")
    if s in ("", "-", "--", "N/A", "X"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _tw_rows(market: str, dataset: str) -> list:
    if market not in _TW:
        raise ValueError("market 取 twse（上市）或 tpex（上柜）")
    if dataset not in _TW[market] or dataset == "base":
        raise ValueError(f"{market} 的 dataset 可选 {[k for k in _TW[market] if k != 'base']}")
    url = _TW[market]["base"] + _TW[market][dataset]
    hit = _tw_cache.get(url)
    if hit and time.time() - hit[0] < 600:          # 全市场快照一天一更，10 分钟内复用
        return hit[1]
    for attempt in range(2):
        try:
            rows = official_get(url, timeout=60, as_json=True)
            break
        except RuntimeError as e:
            if attempt or "请求失败" not in str(e):  # 只对连接中断类错误重试一次
                raise
    if not isinstance(rows, list) or not rows:
        raise DataNotAvailable(f"{market} {dataset} 返回空")
    _tw_cache[url] = (time.time(), rows)
    return rows


def tw_market(dataset: str = "quotes", market: str = "twse", code: str = None) -> list:
    """
    台湾证交所（twse 上市）/ 柜买中心（tpex 上柜）全市场最新一日数据。只有最新一期，没有历史。
    dataset: quotes 行情 / valuation 本益比·殖利率·股价净值比 / revenue 月营收 /
             profile 公司基本资料 / margin 融资融券 / exdividend 除权除息预告 /
             dividend 董事会股利决议（仅 twse）
    code: 只要某一只（如 "2330"）；None = 全市场
    quotes、valuation 统一成英文字段并转成数字（date 转成公历）；当天没有收盘价的 close / change 为 None
    （官方文件偶有成交量不为 0 但价格栏为空的行，照原样保留）；
    其余保留官方原字段（多为中文）、值为字符串，日期为民国纪年（可用 _roc_date 转换）。
    """
    c = None if code is None else str(code).strip().upper()
    if c == "":
        raise ValueError("code 不能为空；要全市场请不传 code")
    rows = _tw_rows(market, dataset)
    k = 0 if market == "twse" else 1
    if c is not None:
        rows = [r for r in rows if any(str(r.get(x, "")).strip().upper() == c for x in _TW_CODE_KEYS)]
    if dataset not in ("quotes", "valuation"):
        return [dict(r) for r in rows]          # 复制一份，调用方改动不会污染 10 分钟缓存
    spec = _TW_QUOTE if dataset == "quotes" else _TW_VAL
    out = []
    for r in rows:
        o = {"date": _roc_date(r.get("Date")), "market": market}
        for nk, src in spec.items():
            v = r.get(src[k])
            o[nk] = (v or "").strip() if nk in ("code", "name") else _tw_num(v)
        if dataset == "quotes" and o["close"] is None:
            o["change"] = None                  # 没有收盘价：官方涨跌栏写 0，不代表持平
        out.append(o)
    return out


def tw_stock(code: str) -> dict:
    """
    单只台股最新行情 + 估值（自动判断上市 / 上柜）。code: 2330 / 2330.TW / 6488.TWO
    估值字段为 None 表示官方当天没给值（如亏损股没有本益比）
    """
    c = str(code).strip().upper() if isinstance(code, (str, int)) and not isinstance(code, bool) else ""
    for suf in (".TWO", ".TW"):
        if c.endswith(suf):
            c = c[:-len(suf)]
            break
    if not re.fullmatch(r"[0-9][0-9A-Z]{3,5}", c):
        raise ValueError(f"无效的台股代码: {code!r}（例：2330、6488）")
    for m in ("twse", "tpex"):
        q = tw_market("quotes", m, c)
        if q:
            v = tw_market("valuation", m, c)
            out = dict(q[0])
            for kk in ("pe", "pb", "dividend_yield"):
                out[kk] = v[0][kk] if v else None
            out["valuation_date"] = v[0]["date"] if v else None
            return out
    raise DataNotAvailable(f"上市、上柜当日行情里都没有 {c}（可能停牌、已下市或代码有误）")


# ===== 上游代码块:energy_prices =====
import csv, io, json, re
from datetime import datetime, timedelta
# 依赖「官方源统一出口」的 official_get；日期检查用 Layer 13 的 _check_range、§6.3 的 _YMD

_EIA_PRICE = {
    "WTI": "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=RWTC&f=D",
    "BRENT": "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=RBRTE&f=D",
    "HENRY_HUB": "https://www.eia.gov/dnav/ng/hist/rngwhhdD.htm",   # 天然气走 LeafHandler 会 404
}
# 历史页每行是一周：<td class='B6'>2026 Oct- 5 to Oct- 9</td> 后跟周一到周五 5 个 <td class='B3'>
_EIA_ROW = re.compile(r"<td class='B6'>(.*?)</td>(.*?)</tr>", re.S)
_EIA_CELL = re.compile(r"<td class='B3'>(.*?)</td>", re.S)
_EIA_WEEK = re.compile(r"(\d{4})\s+([A-Z][a-z]{2})-\s*(\d{1,2})")


def _eia_num(s):
    s = re.sub(r"<[^>]+>|&nbsp;", "", s or "").strip().replace(",", "")
    try:
        return float(s) if s not in ("", "-", "--", "NA", "W") else None
    except ValueError:
        return None


def energy_prices(series: str = "WTI", start: str = None, end: str = None) -> list:
    """
    EIA 能源现货日价（数据由 EIA 转载自 Refinitiv，B 级，见上方合规说明）。
    series: WTI / BRENT（美元/桶）/ HENRY_HUB（美元/百万英热）
    start/end: YYYY-MM-DD（含）
    返回 [{date, price}]，旧的在前（2020-04-20 WTI 为 -36.98，负价是真实值）
    """
    s = series.strip().upper() if isinstance(series, str) else ""
    if s not in _EIA_PRICE:
        raise ValueError(f"series 可选 {list(_EIA_PRICE)}")
    start, end = _check_range(start, end, _YMD)
    html = official_get(_EIA_PRICE[s])
    out = []
    for label, cells in _EIA_ROW.findall(html):
        m = _EIA_WEEK.search(label.replace("&nbsp;", " "))
        if not m:
            continue
        d0 = datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%Y %b %d").date()
        monday = d0 - timedelta(days=d0.weekday())      # 首周可能从周四开始，按周一对齐 5 个格子
        for i, v in enumerate(_EIA_CELL.findall(cells)[:5]):
            p = _eia_num(v)
            if p is None:
                continue
            d = (monday + timedelta(days=i)).isoformat()
            if (start and d < start) or (end and d > end):
                continue
            out.append({"date": d, "price": p})
    if not out:
        raise DataNotAvailable(f"EIA {s} 在所选区间没有数据")
    return out


def _eia_week(h: str):
    try:
        return datetime.strptime(h.strip(), "%m/%d/%y").strftime("%Y-%m-%d")
    except ValueError:
        return None


def energy_inventories() -> dict:
    """
    EIA 最新一周库存。只有最新一周和对比值，没有历史。
    petroleum: 每行 {item, value, week_ago, change, change_pct, year_ago, change_vs_year_ago, pct_vs_year_ago}，
               单位百万桶（周度石油状况报告 WPSR 表 1）
    natural_gas: 每行 {region, value, week_ago, year_ago, net_change, five_year_avg,
                 pct_vs_year_ago, pct_vs_five_year_avg}，单位十亿立方英尺 Bcf（周度天然气储量报告 WNGSR）
    """
    rd = list(csv.reader(io.StringIO(
        official_get("https://ir.eia.gov/wpsr/table1.csv").lstrip("﻿"))))
    if not rd or len(rd[0]) < 8 or rd[0][0].strip() != "STUB_1":
        raise RuntimeError(f"EIA WPSR table1.csv 格式变了：{rd[0][:4] if rd else '空'}")
    head = rd[0]
    pet = []
    for p in rd[1:]:
        if not p or p[0].strip() == "STUB_1":      # 文件后半段是另一张表（供需，千桶/日），不读
            break
        v = [_eia_num(x) for x in p[1:8]] + [None] * 7
        pet.append({"item": p[0].strip(), "value": v[0], "week_ago": v[1], "change": v[2],
                    "change_pct": v[3], "year_ago": v[4], "change_vs_year_ago": v[5],
                    "pct_vs_year_ago": v[6]})
    if not pet:
        raise DataNotAvailable("EIA WPSR table1.csv 没有库存行")
    g = json.loads(official_get("https://ir.eia.gov/ngs/wngsr.json").lstrip("﻿"))
    gas = []
    for se in g.get("series") or []:
        data = {d[0]: d[1] for d in (se.get("data") or []) if isinstance(d, list) and len(d) == 2}
        calc = se.get("calculated") or {}
        gas.append({"region": se.get("name"), "value": data.get(g.get("current_week")),
                    "week_ago": data.get(g.get("week_ago")), "year_ago": data.get(g.get("year_ago")),
                    "net_change": calc.get("net_change"), "five_year_avg": calc.get("5yr-avg"),
                    "pct_vs_year_ago": calc.get("pct-change_yrago"),
                    "pct_vs_five_year_avg": calc.get("pct-chg_5yr-avg")})
    return {"petroleum": {"week": _eia_week(head[1]), "week_ago": _eia_week(head[2]),
                          "year_ago": _eia_week(head[5]), "unit": "million barrels", "rows": pet},
            "natural_gas": {"week": g.get("current_week"), "release_date": (g.get("release_date") or "")[:11],
                            "unit": "bcf", "rows": gas}}


# ===== 上游代码块:chokepoint_transits =====
# 依赖 Layer 13 的 _check_range / _YMD_ONLY、13.6 的 _cell / _csv_rows / _keep_rows

_CHOKEPOINTS = {                          # 名称 → PortWatch 编号
    "suez": 1, "panama": 2, "bosporus": 3, "bab_el_mandeb": 4, "malacca": 5, "hormuz": 6, "cape_of_good_hope": 7,
    "gibraltar": 8, "dover": 9, "oresund": 10, "taiwan": 11, "korea": 12, "tsugaru": 13, "luzon": 14, "lombok": 15,
    "ombai": 16, "bohai": 17, "torres": 18, "sunda": 19, "makassar": 20, "magellan": 21, "yucatan": 22,
    "windward": 23, "mona": 24, "balabac": 25, "bering": 26, "mindoro": 27, "kerch": 28}


def chokepoint_transits(name: str = "hormuz", last: int = 30, start: str = None, end: str = None) -> list[dict]:
    """
    全球 28 条航运要道每天过多少船（IMF PortWatch，按船舶 AIS 信号估算，C 级：条款页打不开、未核实）
    name: suez 苏伊士 / panama 巴拿马 / hormuz 霍尔木兹 / bab_el_mandeb 曼德 / malacca 马六甲 / cape_of_good_hope 好望角 …
    返回 [{date, name, total, tanker, container, dry_bulk, general_cargo, roro, capacity, capacity_tanker}]，升序
      total 等是通过的船数，capacity 是估算的载货量（公吨）。2019 年起，约晚一周更新，最近几天的数以后还会改
    """
    key = str(name).strip().lower().replace(" ", "_").replace("-", "_")
    if key not in _CHOKEPOINTS:
        raise ValueError(f"name 只能是 {list(_CHOKEPOINTS)}")
    start, end = _check_range(start, end, _YMD_ONLY)
    if not 1 <= int(last) <= 5000:
        raise ValueError("last 范围 1–5000")
    # 取官方整份下载（约 3 MB，有缓存）。它的查询接口是全世界共用一份每分钟配额，经常整段时间都报 429
    cols = {"total": "n_total", "tanker": "n_tanker", "container": "n_container", "dry_bulk": "n_dry_bulk",
            "general_cargo": "n_general_cargo", "roro": "n_roro", "capacity": "capacity", "capacity_tanker": "capacity_tanker"}
    got = _csv_rows("https://hub.arcgis.com/api/v3/datasets/3da2b9ca97684916b75c4013f95d18ab_0/downloads/data",
                    {"format": "csv", "spatialRefId": "4326", "where": "1=1"}, need=("date", "portid", *cols.values()))
    want, rows = f"chokepoint{_CHOKEPOINTS[key]}", []
    for r in got:
        if r["portid"] == want:
            day = r["date"][:10].replace("/", "-")
            if not _YMD_ONLY.fullmatch(day):
                raise RuntimeError(f"IMF PortWatch 日期格式变了：{r['date']!r}")
            rows.append(dict({"date": day, "name": key}, **{
                k: None if _cell(r[v]) is None else int(_cell(r[v])) for k, v in cols.items()}))
            if rows[-1]["total"] is None:
                raise RuntimeError(f"IMF PortWatch {want} 在 {day} 没有总船数，文件可能没准备好")
    if not rows:
        raise RuntimeError(f"IMF PortWatch 的文件里没有 {want}（没准备好或改版了）")
    return _keep_rows(rows, last, start, end)


# ===== 上游代码块:us_macro =====
import copy, re, time
import xml.etree.ElementTree as ET
from datetime import date as _date, datetime, timedelta
# 依赖「官方源统一出口」的 official_get（V2.3：bls.gov 自动带 SEC_CONTACT、支持 POST）、
# Layer 13 的 _num / _check_range / _YMD_ONLY、§9.2 的 _int_in、Layer 6 的 _et_today（美东日期）

_BLS_API = "https://api.bls.gov/publicAPI/v1/timeseries/data/"
_BLS_ICS = "https://www.bls.gov/schedule/news_release/bls.ics"
_BLS_MAX_SERIES, _BLS_MAX_YEARS, _BLS_DAILY = 25, 10, 25    # 免 key 版官方上限，2026-11-02 实测一致
_BLS_ID = re.compile(r"[A-Z0-9_#\-]{2,45}")                  # 官方：大写字母、数字，可含 _ - #
_BLS_CITE = ("Source: U.S. Bureau of Labor Statistics, retrieved {d}. BLS.gov cannot vouch for the data "
             "or analyses derived from these data after the data have been retrieved from BLS.gov.")
_BLS_TTL = 3600
_bls_cache = {}                                              # 同一请求 1 小时内复用：免 key 版每天只有 25 次


def _fixed_get(url: str, **kw):
    """本层的地址都是固定的：404 说明地址变了，不是「这一年没数据」，所以改报 RuntimeError"""
    try:
        return official_get(url, **kw)
    except DataNotAvailable as e:
        raise RuntimeError(f"{url} 返回「不存在」，官方可能换了地址：{e}") from e


def _bls_date(year, period):
    """M01–M12 → 2026-09；Q01–Q04 → 2026-Q3；S01/S02 → 2026-H1；A01 → 2026。
    年均值（M13 / Q05 / S03）返回 None；认不出的写法报 RuntimeError，不悄悄丢掉"""
    p, y = str(period or ""), str(year or "")
    if p in ("M13", "Q05", "S03"):
        return None
    n = int(p[1:]) if re.fullmatch(r"\d{4}", y) and re.fullmatch(r"[MQSA]\d{2}", p) else 0
    if p[:1] == "M" and 1 <= n <= 12:
        return f"{y}-{n:02d}"
    if p[:1] == "Q" and 1 <= n <= 4:
        return f"{y}-Q{n}"
    if p[:1] == "S" and n in (1, 2):
        return f"{y}-H{n}"
    if p == "A01" and n:
        return y
    raise RuntimeError(f"BLS 返回了认不出的期次（year={year!r}, period={period!r}），接口格式可能变了")


def _bls_value(v, where: str):
    """BLS 的数：只有 "-"（这一期没有数，如 2025 年 10 月停摆）算 None；别的写法说明格式变了，不能当成 None"""
    t = str(v if v is not None else "").strip()
    if t == "-":
        return None
    if not re.fullmatch(r"-?\d+(\.\d+)?", t):
        raise RuntimeError(f"BLS 返回了读不懂的数 {v!r}（{where}），接口格式可能变了")
    return float(t)


def _bls_parse(series_json) -> list:
    rows, seen = [], set()
    sid = series_json.get("seriesID")
    for d in series_json["data"]:
        if not isinstance(d, dict):
            raise RuntimeError(f"BLS 返回的 {sid} 数据格式变了")
        dt = _bls_date(d.get("year"), d.get("period"))
        if dt is None:
            continue
        if dt in seen:                         # 同一期出现两次：不知道该信哪一个
            raise RuntimeError(f"BLS 返回的 {sid} 里 {dt} 出现了两次")
        seen.add(dt)
        notes = [f for f in (d.get("footnotes") or []) if isinstance(f, dict) and (f.get("code") or f.get("text"))]
        rows.append({"date": dt, "value": _bls_value(d.get("value"), f"{sid} {dt}"),
                     "preliminary": any(f.get("code") in ("P", "I", "U") for f in notes),
                     "footnotes": [(f"{f['code']}: " if f.get("code") else "") + (f.get("text") or "")
                                   for f in notes]})
    return rows


def _bls_request(ids: list, y0: int, y1: int):
    """一次 POST（≤25 个序列、≤10 年）。返回 (结果, 是否来自缓存)"""
    key = (tuple(ids), y0, y1)
    hit = _bls_cache.get(key)
    if hit and time.time() - hit[0] < _BLS_TTL:
        return copy.deepcopy(hit[1]), True
    j = _fixed_get(_BLS_API, json_body={"seriesid": list(ids), "startyear": str(y0), "endyear": str(y1)},
                     as_json=True, timeout=60)
    status = j.get("status")
    msgs = [str(m).strip() for m in (j.get("message") or [])]
    if status == "REQUEST_FAILED_INVALID_PARAMETERS":
        raise ValueError("BLS 拒绝参数：" + "；".join(msgs))
    if status != "REQUEST_SUCCEEDED":
        raise RuntimeError(f"BLS 返回 {status}：{'；'.join(msgs) or '没有说明'}"
                           f"（免 key 版每天 25 次，用完要等第二天）")
    if any("reduced to the system-allowed limit" in m for m in msgs):
        raise RuntimeError("BLS 截短了这次请求，免 key 版上限可能变了，请核对官方 FAQ：" + "；".join(msgs))
    out = {"series": {}, "missing": [], "no_data": {}, "notes": [], "retrieved": _date.today().isoformat()}
    for m in msgs:
        bad = re.fullmatch(r"(?:Series does not exist|Invalid Series) for Series (\S+?)[.!]?", m)
        gap = re.fullmatch(r"No Data Available for Series (\S+) Year: (\d{4})", m)
        if bad:
            out["missing"].append(bad.group(1).upper())
        elif gap:
            out["no_data"].setdefault(gap.group(1).upper(), []).append(int(gap.group(2)))
        elif not m.startswith("Unable to get Catalog Data"):   # v1 不提供序列说明，JOLTS 等会带这句，无害
            out["notes"].append(m)
    res = j.get("Results")
    lst = res.get("series") if isinstance(res, dict) else None
    if not isinstance(lst, list) or not all(isinstance(s, dict) and isinstance(s.get("data"), list) for s in lst):
        raise RuntimeError("BLS 说成功，但返回里没有 Results.series 或格式变了；这次不缓存，请稍后重试")
    got = [str(s.get("seriesID", "")).upper() for s in lst]
    if sorted(got) != sorted(ids):             # 必须正好是请求的那几个、各一次：漏回、多回、重复都不能当成正常结果，也不缓存
        lost = [i for i in ids if i not in got]
        extra = sorted({g for g in got if g not in ids or got.count(g) > 1})
        raise RuntimeError(f"BLS 返回的序列和请求的对不上（漏回 {lost}，多出或重复 {extra}）；这次不缓存，请稍后重试")
    for sid, s in zip(got, lst):
        out["series"][sid] = _bls_parse(s)
    for i in ids:
        if not out["series"][i] and i not in out["missing"] and i not in out["no_data"]:
            out["notes"].append(f"{i} 在 {y0}–{y1} 年没有返回数据，BLS 也没说明原因")
    _bls_cache[key] = (time.time(), out)
    return copy.deepcopy(out), False


def _year_spans(years: list) -> str:
    ys, spans = sorted(set(years)), []
    for y in ys:
        if spans and y == spans[-1][1] + 1:
            spans[-1][1] = y
        else:
            spans.append([y, y])
    return "、".join(str(a) if a == b else f"{a}–{b}" for a, b in spans)


# ── 16.1 BLS 任意序列 ──

def bls_series(series_ids, start_year: int = None, end_year: int = None, max_queries: int = 5) -> dict:
    """
    BLS 公共 API v1（免注册、免 key，S 级；对外展示须注明来源与取数日期，照抄返回的 citation）。
    series_ids : 一个序列号或列表，如 "CUUR0000SA0" 或 ["CUSR0000SA0", "LNS14000000"]（序列号在 data.bls.gov 的 Data Finder 查）
    start_year / end_year : 年份（含），1913 起；不传取最近 3 年（今年和前两年）
    max_queries : 这次最多发几次请求（1–25）。按 25 个序列 × 10 年拆分后超过它，就在联网前报 ValueError
    返回 {"series": {序列号: [{date, value, preliminary, footnotes}]（日期升序）},
          "notes": [BLS 的其他提示], "queries": 实际联网次数（缓存命中不算）, "retrieved": 取数日期, "citation": 引用声明}
      date：月度 2026-09 / 季度 2026-Q3 / 半年 2026-H1 / 年度 2026（年均值行不返回，v1 本来也不给）
      value：None = BLS 这一期写的是 "-"（如 2025 年 10 月政府停摆）；有的序列那一期整行没有，rows 里就没有这一期
      "retrieved" 是实际取数那天（命中缓存时沿用当时的日期）
      preliminary：带 P（初值）或 I / U（链式 CPI 的初值 / 中间值）脚注。False 不代表以后不改，见下方「修订」
    """
    if isinstance(series_ids, str):
        series_ids = [series_ids]
    if not isinstance(series_ids, (list, tuple)) or not series_ids:
        raise ValueError("series_ids 给一个序列号或序列号列表")
    ids = []
    for s in series_ids:
        sid = s.strip().upper() if isinstance(s, str) else ""
        if not _BLS_ID.fullmatch(sid):
            raise ValueError(f"无效的 BLS 序列号：{s!r}")
        if sid not in ids:
            ids.append(sid)
    this_year = _date.today().year
    y1 = this_year if end_year is None else _int_in(end_year, "end_year", 1913, this_year)
    y0 = max(1913, y1 - 2) if start_year is None else _int_in(start_year, "start_year", 1913, this_year)
    if y0 > y1:
        raise ValueError(f"start_year {y0} 晚于 end_year {y1}")
    mq = _int_in(max_queries, "max_queries", 1, _BLS_DAILY)
    chunks = [ids[i:i + _BLS_MAX_SERIES] for i in range(0, len(ids), _BLS_MAX_SERIES)]
    spans = [(y, min(y + _BLS_MAX_YEARS - 1, y1)) for y in range(y0, y1 + 1, _BLS_MAX_YEARS)]
    need = len(chunks) * len(spans)
    if need > mq:
        tip = (f"确定要取就把 max_queries 调到 {need}" if need <= _BLS_DAILY
               else "超过每天 25 次，一天内取不完，请减少序列或缩短年份")
        raise ValueError(f"这次要发 {need} 次请求（{len(ids)} 个序列 × {y1 - y0 + 1} 年，每次最多 "
                         f"{_BLS_MAX_SERIES} 个序列、{_BLS_MAX_YEARS} 年），超过 max_queries={mq}；"
                         f"免 key 版每天只有 25 次，{tip}")
    series, no_data, notes, sent, got = {sid: [] for sid in ids}, {}, [], 0, []
    for ch in chunks:
        for a, b in spans:
            out, cached = _bls_request(ch, a, b)
            sent += 0 if cached else 1
            if out["missing"]:           # 序列号写错：第一次请求就能发现，不再往下发
                raise DataNotAvailable(f"BLS 没有这些序列：{out['missing']}（序列号可在 data.bls.gov 的 Data Finder 查）")
            for sid, ys in out["no_data"].items():
                no_data.setdefault(sid, []).extend(ys)
            notes += [m for m in out["notes"] if m not in notes]
            for sid, rows in out["series"].items():
                if sid in series:
                    series[sid] += rows
            got.append(out["retrieved"])
    for sid in series:
        series[sid].sort(key=lambda r: r["date"])
    if not any(series.values()):
        raise DataNotAvailable(f"{ids} 在 {y0}–{y1} 年没有数据")
    notes += [f"{sid} 没有 {_year_spans(ys)} 年的数据" for sid, ys in no_data.items()]
    d = min(got)                                 # 实际取数那天（缓存跨过午夜也不改）
    return {"series": series, "notes": notes, "queries": sent, "retrieved": d, "citation": _BLS_CITE.format(d=d)}


# ── 16.2 常用指标（名称 → 序列号）──

_US_MACRO = {
    # 名称: (序列号, 说明, 单位, 是否季调, 频率, 发布名称（bls_release_calendar 用）, 类型)
    # 类型 index / money：算变化率；level：只算差值（非农看新增人数）；rate：本身是百分比，只算百分点差
    "cpi": ("CUUR0000SA0", "CPI-U 总指数", "index 1982-84=100", False, "M", "Consumer Price Index", "index"),
    "cpi_sa": ("CUSR0000SA0", "CPI-U 总指数（季调）", "index 1982-84=100", True, "M", "Consumer Price Index", "index"),
    "core_cpi": ("CUUR0000SA0L1E", "核心 CPI（不含食品和能源）", "index 1982-84=100", False, "M", "Consumer Price Index", "index"),
    "core_cpi_sa": ("CUSR0000SA0L1E", "核心 CPI（季调）", "index 1982-84=100", True, "M", "Consumer Price Index", "index"),
    "shelter_cpi_sa": ("CUSR0000SAH1", "CPI 住房分项（季调）", "index 1982-84=100", True, "M", "Consumer Price Index", "index"),
    "cpi_w": ("CWUR0000SA0", "CPI-W 城市工薪和文职人员", "index 1982-84=100", False, "M", "Consumer Price Index", "index"),
    "chained_cpi": ("SUUR0000SA0", "链式 CPI（C-CPI-U）", "index 1999-12=100", False, "M", "Consumer Price Index", "index"),
    "unemployment_rate": ("LNS14000000", "失业率", "percent", True, "M", "Employment Situation", "rate"),
    "u6": ("LNS13327709", "U-6 广义失业率", "percent", True, "M", "Employment Situation", "rate"),
    "participation_rate": ("LNS11300000", "劳动参与率", "percent", True, "M", "Employment Situation", "rate"),
    "employment_population": ("LNS12300000", "就业人口比", "percent", True, "M", "Employment Situation", "rate"),
    "payrolls": ("CES0000000001", "非农就业人数", "thousands of persons", True, "M", "Employment Situation", "level"),
    "avg_hourly_earnings": ("CES0500000003", "私营部门平均时薪", "USD per hour", True, "M", "Employment Situation", "money"),
    "avg_weekly_hours": ("CES0500000002", "私营部门平均周工时", "hours", True, "M", "Employment Situation", "level"),
    "ppi": ("WPSFD4", "PPI 最终需求（季调）", "index 2009-11=100", True, "M", "Producer Price Index", "index"),
    "ppi_nsa": ("WPUFD4", "PPI 最终需求", "index 2009-11=100", False, "M", "Producer Price Index", "index"),
    "core_ppi": ("WPSFD49104", "PPI 最终需求不含食品和能源（季调）", "index 2010-04=100", True, "M", "Producer Price Index", "index"),
    "core_ppi_nsa": ("WPUFD49104", "PPI 最终需求不含食品和能源", "index 2010-04=100", False, "M", "Producer Price Index", "index"),
    "jolts_openings": ("JTS000000000000000JOL", "JOLTS 职位空缺", "thousands", True, "M",
                       "Job Openings and Labor Turnover Survey", "level"),
    "jolts_quits_rate": ("JTS000000000000000QUR", "JOLTS 主动离职率", "percent", True, "M",
                         "Job Openings and Labor Turnover Survey", "rate"),
    "import_prices": ("EIUIR", "进口价格指数", "index 2000=100", False, "M", "U.S. Import and Export Price Indexes", "index"),
    "eci_yoy": ("CIU1010000000000A", "雇佣成本指数 ECI 总薪酬同比", "percent (12-month change)", False, "Q",
                "Employment Cost Index", "rate"),
    "productivity": ("PRS85006092", "非农企业劳动生产率（较上季，季调年化）", "percent (annual rate)", True, "Q",
                     "Productivity and Costs", "rate"),
}


def _macro_names(indicators) -> list:
    if indicators is None:
        return list(_US_MACRO)
    names = [indicators] if isinstance(indicators, str) else indicators
    if not isinstance(names, (list, tuple)) or not names:
        raise ValueError(f"indicators 给名称或名称列表，可选 {list(_US_MACRO)}")
    bad = [n for n in names if n not in _US_MACRO]
    if bad:
        raise ValueError(f"没有这些指标：{bad}；可选 {list(_US_MACRO)}（其他序列用 bls_series）")
    return list(dict.fromkeys(names))


def us_macro(indicators=None, start_year: int = None, end_year: int = None, max_queries: int = 5) -> dict:
    """
    美国常用宏观指标（BLS，S 级）。indicators：名称或列表，None = 全部 23 个（一次请求就够）。
    start_year / end_year / max_queries 同 bls_series（不传取最近 3 年；1913 年起，但多数指标起点更晚）
    返回 {"indicators": {名称: {series_id, name, unit, seasonally_adjusted, frequency, release, rows}},
          "notes", "queries", "retrieved", "citation"}；rows 同 bls_series
    """
    names = _macro_names(indicators)
    r = bls_series([_US_MACRO[n][0] for n in names], start_year, end_year, max_queries)
    out = {}
    for n in names:
        sid, label, unit, sa, freq, release, _kind = _US_MACRO[n]
        out[n] = {"series_id": sid, "name": label, "unit": unit, "seasonally_adjusted": sa,
                  "frequency": "monthly" if freq == "M" else "quarterly", "release": release,
                  "rows": r["series"][sid]}
    return {"indicators": out, "notes": r["notes"], "queries": r["queries"],
            "retrieved": r["retrieved"], "citation": r["citation"]}


def _shift(period: str, k: int) -> str:
    """期次往前推 k 期：2026-09 → 2026-08；2026-Q1 推 1 期 → 2025-Q4"""
    y = int(period[:4])
    if "-Q" in period:
        n = y * 4 + int(period[-1]) - 1 - k
        return f"{n // 4}-Q{n % 4 + 1}"
    n = y * 12 + int(period[5:7]) - 1 - k
    return f"{n // 12}-{n % 12 + 1:02d}"


def us_macro_latest(indicators=None, next_release: bool = True) -> dict:
    """
    各指标最新一期 + 上一期 + 去年同期，变化在本地算（v1 不给变化率）。默认一次 BLS 请求 + 读一次日程。
    返回 {"rows": [{indicator, name, unit, seasonally_adjusted, date, value, preliminary,
                    prev_date, prev, change, change_pct, year_ago, yoy_change, yoy_pct, release, next_release}],
          "notes", "queries", "retrieved", "citation"}
      change / yoy_change：差值（失业率是百分点，非农是千人）；change_pct / yoy_pct：变化率 %，
      只对指数和金额类给（失业率这类本身是百分比的给 None）。按 BLS 的做法用公布值直接算，未四舍五入
      上一期、去年同期按期次找，不按位置；那一期没有数（2025 年 10 月停摆）就是 None
      next_release：下一次发布 {date, time_et}（按美东日期，当天的也算），日程里没有就是 None
    """
    names = _macro_names(indicators)
    m = us_macro(names)
    upcoming, notes = [], list(m["notes"])
    if next_release:
        try:
            upcoming = bls_release_calendar(start=_et_today())     # Layer 6 的美东日期，分得清冬夏令时
        except RuntimeError as e:              # 日程取不到不影响数值（DataNotAvailable 也是 RuntimeError）
            notes.append(f"发布日程没取到，next_release 都是 None：{e}")
    rows = []
    for n in names:
        it, kind = m["indicators"][n], _US_MACRO[n][6]
        vals = {r["date"]: r for r in it["rows"] if r["value"] is not None}
        row = {"indicator": n, "name": it["name"], "unit": it["unit"],
               "seasonally_adjusted": it["seasonally_adjusted"], "release": it["release"],
               "next_release": next(({"date": e["date"], "time_et": e["time_et"]} for e in upcoming
                                     if e["release"] == it["release"]), None)}
        if not vals:                           # 字段照样给全，缺的都是 None
            rows.append(dict(row, **dict.fromkeys(("date", "value", "preliminary", "prev_date", "prev", "change",
                                                   "change_pct", "year_ago", "yoy_change", "yoy_pct"))))
            continue
        last = max(vals)
        cur = vals[last]["value"]
        prev_d = _shift(last, 1)
        prev = vals.get(prev_d, {}).get("value")
        ya = vals.get(_shift(last, 4 if "-Q" in last else 12), {}).get("value")

        def _chg(a):
            return None if a is None else round(cur - a, 6)

        def _pct(a):
            return None if a is None or kind not in ("index", "money") or not a else (cur / a - 1) * 100

        row.update({"date": last, "value": cur, "preliminary": vals[last]["preliminary"],
                    "prev_date": prev_d, "prev": prev, "change": _chg(prev), "change_pct": _pct(prev),
                    "year_ago": ya, "yoy_change": _chg(ya), "yoy_pct": _pct(ya)})
        rows.append(row)
    return {"rows": rows, "notes": notes, "queries": m["queries"],
            "retrieved": m["retrieved"], "citation": m["citation"]}


# ── 16.3 BLS 发布日程 ──

def bls_release_calendar(release: str = None, start=None, end=None) -> list:
    """
    BLS 官方发布日程（官网 iCalendar 文件，S 级；不占 API 次数，但要配好 SEC_CONTACT）。
    release : 按名称筛，不分大小写。和某个发布名称完全一致就只取它（"Employment Situation" 不带上
              "Employment Situation of Veterans"），否则按包含筛（"price" 取全部带 Price 的发布）。
              us_macro 返回的 release 字段可以直接传
    start / end : YYYY-MM-DD（含），按美东日期
    返回 [{date, time_et, release}]，按时间升序。只有 BLS 当前公布的那段日程；只有发布时间，不写这次发的是哪个月的数
    """
    if release is not None and not (isinstance(release, str) and release.strip()):
        raise ValueError("release 给发布名称的一部分，如 'Consumer Price Index'")
    start, end = _check_range(start, end, _YMD_ONLY)
    text = re.sub(r"\r?\n[ \t]", "", _fixed_get(_BLS_ICS))        # iCalendar 折行：以空格开头的行接到上一行
    body = text.strip("\ufeff \t\r\n")
    lines = [ln.strip() for ln in body.splitlines()]
    evs = re.findall(r"^BEGIN:VEVENT\r?$(.*?)^END:VEVENT\r?$", body, re.S | re.M)
    # 整份文件要完整：首尾是 VCALENDAR，事件开闭配对，否则可能是被截断的残件（读出来会少几条，不能当成「没有发布」）
    if not (body.startswith("BEGIN:VCALENDAR") and body.endswith("END:VCALENDAR") and evs
            and lines.count("BEGIN:VEVENT") == lines.count("END:VEVENT") == len(evs)):
        raise RuntimeError(f"BLS 日程不是完整的日历文件（开头：{body[:60]!r}，结尾：{body[-40:]!r}），请核对 {_BLS_ICS}")
    out = []
    for ev in evs:
        t = re.search(r"^DTSTART([^:\r\n]*):(\d{8}T\d{6})\r?$", ev, re.M)
        s = re.search(r"^SUMMARY[^:\r\n]*:(.*?)\r?$", ev, re.M)
        try:
            when = datetime.strptime(t.group(2), "%Y%m%dT%H%M%S") if t else None
        except ValueError:                        # 位数对、日期或时间不存在（如 2 月 30 日、25:61）
            when = None
        if not (when and s and s.group(1).strip()):   # 现在 313 个事件都带合法时间和名称；缺了说明格式变了，不能悄悄少几条
            raise RuntimeError(f"BLS 日程里有一条读不懂的事件（{ev.strip()[:120]!r}），请核对 {_BLS_ICS}")
        if "TZID=US-Eastern" not in t.group(1):
            raise RuntimeError(f"BLS 日程的时区写法变了（{t.group(1)!r}），请核对 {_BLS_ICS}")
        name = s.group(1).strip().replace("\\,", ",").replace("\\;", ";")
        out.append({"date": when.strftime("%Y-%m-%d"), "time_et": when.strftime("%H:%M"), "release": name})
    if release:                                   # 先在整份日程里定筛法，再筛日期
        want = release.strip().lower()
        exact = any(r["release"].lower() == want for r in out)
        out = [r for r in out if (r["release"].lower() == want if exact else want in r["release"].lower())]
    out = [r for r in out if not ((start and r["date"] < start) or (end and r["date"] > end))]
    if not out:
        raise DataNotAvailable(f"BLS 日程里没有符合条件的发布（release={release!r}, {start}–{end}）")
    return sorted(out, key=lambda r: (r["date"], r["time_et"]))


# ── 16.4 每周失业金申领 — 劳工部 ETA ──

_DOL_CLAIMS = "https://oui.doleta.gov/unemploy/wkclaims/report.asp"
_DOL_FIELDS = (("initial_nsa", "InitialClaims/NSA"), ("initial_sa", "InitialClaims/SA"),
               ("initial_sa_4wk", "InitialClaims/SA4WK"), ("continued_nsa", "ContinuedClaims/NSA"),
               ("continued_sa", "ContinuedClaims/SA"), ("continued_sa_4wk", "ContinuedClaims/SA4WK"),
               ("iur_nsa", "IUR/NSA"), ("iur_sa", "IUR/SA"), ("covered_employment", "CoveredEmployment"))


def _dol_num(s, where: str):
    t = (s or "").replace("\xa0", " ").strip()                       # 空格子是 &#160;，数字带千分位
    if not t:
        return None
    if not re.fullmatch(r"-?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?", t):    # 先按完整写法校验再去逗号；只有空格子算没有数
        raise RuntimeError(f"劳工部申领文件里有读不懂的数 {s!r}（{where}），格式可能变了")
    t = t.replace(",", "")
    return float(t) if "." in t else int(t)


def us_jobless_claims(start_year: int = None, end_year: int = None) -> list:
    """
    美国每周失业金申领，全美合计（劳工部 ETA，S 级，注明来源 U.S. Department of Labor）。1967 年起。
    start_year / end_year : 年份（含），不传取今年和去年
    返回 [{week_ended, initial_nsa, initial_sa, initial_sa_4wk, continued_nsa, continued_sa, continued_sa_4wk,
           iur_nsa, iur_sa, covered_employment}]，按周升序；week_ended 是那一周的周六
      initial：这一周新提交的初次申请；continued：这一周仍在领取的周数（又叫 insured unemployment），比初请晚一周公布
      iur：保险失业率 %（续请 ÷ 失业保险覆盖的就业人数）；没有的格子是 None（1967 年的四周均值、保险失业率等）
    还没有数的周不返回（官方文件里未来的周只有季节因子）
    """
    this_year = _date.today().year
    y1 = this_year if end_year is None else _int_in(end_year, "end_year", 1967, this_year)
    y0 = max(1967, y1 - 1) if start_year is None else _int_in(start_year, "start_year", 1967, this_year)
    if y0 > y1:
        raise ValueError(f"start_year {y0} 晚于 end_year {y1}")
    raw = _fixed_get(_DOL_CLAIMS, data={"level": "us", "strtdate": str(y0), "enddate": str(y1),
                                          "filetype": "xml"}, raw=True, timeout=90)
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:      # 2026-11-02 实测：对方数据库连不上时返回 200 和一句 "Unable to connect!…"
        head = re.sub(r"\s+", " ", raw[:150].decode("utf-8", "replace")).strip()
        raise RuntimeError(f"劳工部没有返回 XML（返回开头：{head!r}）：可能是对方数据库临时故障（稍后再试），"
                           "也可能是表单规则变了，请到 oui.doleta.gov/unemploy/claims.asp 核对") from None
    if root.tag != "r539cyNational":
        raise RuntimeError(f"劳工部申领文件格式变了（根节点 {root.tag!r}）")
    out = []
    for w in root.findall("week"):
        raw_wk = w.findtext("weekEnded")
        try:
            wk = datetime.strptime((raw_wk or "").strip(), "%m/%d/%Y").date().isoformat()
        except ValueError:
            raise RuntimeError(f"劳工部申领文件里有读不懂的日期 {raw_wk!r}，格式可能变了") from None
        row = {"week_ended": wk}
        row.update({k: _dol_num(w.findtext(path), f"{wk} {path}") for k, path in _DOL_FIELDS})
        if all(row[k] is None for k, _ in _DOL_FIELDS):
            continue
        out.append(row)
    if not out:
        raise DataNotAvailable(f"劳工部 {y0}–{y1} 年没有申领数据")
    return sorted(out, key=lambda r: r["week_ended"])


# ===== 上游代码块:ofr_series =====
import re
# 依赖 official_get、Layer 13 的 _check_range / _YMD_ONLY、13.6 的 _cell / _day

_OFR_API = "https://data.financialresearch.gov/v1/"
_REPO_VENUES = {"triparty": "TRI", "dvp": "DVP", "gcf": "GCF"}


def ofr_search(text: str) -> list[str]:
    """在 OFR 短期融资监测库里按编号片段找序列，如 ofr_search("GCF")、ofr_search("MMF")。全库约 440 个"""
    if not str(text).strip():
        raise ValueError("text 不能是空的")
    names = official_get(_OFR_API + "metadata/mnemonics", as_json=True, fixed=True)
    if not isinstance(names, list) or not names or not all(isinstance(x, str) for x in names):
        raise RuntimeError(f"OFR 的序列清单格式变了：{str(names)[:120]}")
    return sorted(x for x in names if str(text).upper() in x.upper())


def ofr_series(mnemonic: str, last: int = 10, start: str = None, end: str = None) -> dict:
    """
    OFR（美国财政部金融研究办公室）短期融资监测：任意一个序列（S 级，官方写明公开使用、无需注册）
    返回 {"mnemonic", "name", "notes", "rows": [{date, value}]}，日期升序
    回购编号读法：REPO-TRI_AR_OO-P = 三方回购 / 平均利率(AR) 或 成交额(TV)、余额(OV) / 隔夜(OO)、全部(TOT) / 初值(P)、终值(F)
    """
    start, end = _check_range(start, end, _YMD_ONLY)
    if not 1 <= int(last) <= 20000:
        raise ValueError("last 范围 1–20000")
    q = {"mnemonic": str(mnemonic).strip()}
    try:
        meta = official_get(_OFR_API + "metadata/query", params=q, as_json=True, fixed=True)
    except RuntimeError as e:
        if "Invalid mnemonic" in str(e):
            raise DataNotAvailable(f"OFR 没有序列 {mnemonic!r}，可用 ofr_search() 找") from e
        raise
    data = official_get(_OFR_API + "series/timeseries", params=dict(
        q, **({"start_date": start} if start else {}), **({"end_date": end} if end else {})), as_json=True, fixed=True)
    if not isinstance(data, list) or not all(isinstance(x, list) and len(x) == 2 for x in data):
        raise RuntimeError(f"OFR {mnemonic} 的数据格式变了：{str(data)[:120]}")
    days = [_day(x[0], "%Y-%m-%d") for x in data]
    if len(set(days)) != len(days) or any((start and d < start) or (end and d > end) for d in days):
        raise RuntimeError(f"OFR {mnemonic} 返回的日期重复或超出了请求区间")
    rows = sorted(({"date": d, "value": _cell(x[1])} for d, x in zip(days, data) if _cell(x[1]) is not None),
                  key=lambda r: r["date"])                     # 没成交或保密不公布的是 null，去掉再取最近 last 个
    rows = rows if start or end else rows[-int(last):]
    if not rows:
        raise DataNotAvailable(f"OFR {mnemonic} 在该区间没有数据")
    info = meta.get("description") or {}
    return {"mnemonic": meta["mnemonic"], "name": info.get("name"), "notes": info.get("notes"), "rows": rows}


def us_repo_market(venue: str = "triparty", last: int = 5, start: str = None, end: str = None) -> list[dict]:
    """
    美国回购市场隔夜利率和成交额（OFR，S 级）。venue: triparty 三方回购 / dvp 交割对付款 / gcf 一般担保融资
    返回 [{date, rate, volume_bn}]：rate 是隔夜加权平均利率 %，volume_bn 是隔夜成交额（十亿美元）；用初值，当天不公布的是 None
    """
    v = _REPO_VENUES.get(str(venue).lower())
    if not v:
        raise ValueError(f"venue 只能是 {list(_REPO_VENUES)}")
    got = []
    for tag in ("AR", "TV"):
        try:
            got.append({r["date"]: r["value"] for r in ofr_series(f"REPO-{v}_{tag}_OO-P", last, start, end)["rows"]})
        except DataNotAvailable as e:
            if "没有序列" in str(e):
                raise RuntimeError(f"OFR 的回购编号变了 — {e}") from e
            got.append({})                 # 这段时间一条没数，另一条照给
    rates, vol = got
    days = sorted(set(rates) | set(vol))   # 两条发布有先后，合并后再取最近 last 天
    if not days:
        raise DataNotAvailable(f"OFR {venue} 在该区间没有数据")
    return [{"date": d, "rate": rates.get(d), "volume_bn": round(vol[d] / 1e9, 3) if d in vol else None}
            for d in (days if start or end else days[-int(last):])]


_DEALER = {"treasury": "PDPOSGST-TOT", "tbill": "PDPOSGS-B", "mbs": "PDPOSMBS-TOT", "corporate": "PDPOSCS-TOT",
           "agency": "PDPOSFGS-TOT", "muni": "PDPOSSMGO-TOT", "abs": "PDPOSABS-TOT"}


def primary_dealer(item: str = "treasury", last: int = 8) -> list[dict]:
    """
    纽约联储一级交易商净持仓（S 级，每周三为准、约晚一周发布，单位百万美元）。正数 = 净多头
    item: treasury 国债（不含 TIPS）/ tbill 短债 / mbs / corporate 公司债 / agency / muni 市政债 / abs，
          或直接写纽约联储的净持仓编号（如 PDPOSGSC-G21 = 21 年以上国债）。只收 PDPOS 开头的净持仓；
          末尾多一个 C 的是「比上周的变化」，别的开头是交易额、融资，都不是持仓，一律拒绝
    返回 [{date, item, net_position_mn}]，升序；来源写 "*"（不公布）的给 None
    """
    key = _DEALER.get(str(item).lower(), str(item).strip().upper())
    change = key.endswith("C") and key not in ("PDPOSFGS-C", "PDPOSMBSFGS-C")      # 这两个的 C 是付息债 / 商业地产 MBS
    if not re.fullmatch(r"PDPOS[A-Z0-9\-]+", key) or change:
        raise ValueError(f"item 只能是 {list(_DEALER)} 或 PDPOS 开头的净持仓编号（末尾带 C 的是周变化），收到 {item!r}")
    if not 1 <= int(last) <= 5000:
        raise ValueError("last 范围 1–5000")
    j = official_get(f"https://markets.newyorkfed.org/api/pd/get/{key}.json", as_json=True, fixed=True)
    rows = (j.get("pd") or {}).get("timeseries")
    if not isinstance(rows, list):
        raise RuntimeError(f"纽约联储的返回格式变了：{str(j)[:120]}")
    if not rows:
        raise DataNotAvailable(f"纽约联储没有 {key}")
    if any(r.get("keyid") != key for r in rows):
        raise RuntimeError(f"纽约联储返回的不是 {key}：{[r.get('keyid') for r in rows][:3]}")
    out = {r["asofdate"]: {"date": r["asofdate"], "item": key, "net_position_mn": _cell(r["value"])} for r in rows}
    return [out[k] for k in sorted(out)][-int(last):]


# ===== 上游代码块:financial_stress =====
# 依赖 Layer 13 的 _check_range / _PERIOD_D、13.6 的 _cell / _day / _csv_rows / _keep_rows

_STRESS = {
    "ofr": ("https://www.financialresearch.gov/financial-stress-index/data/fsi.csv", "Date", "%Y-%m-%d",
            ("OFR FSI", "Credit", "Equity valuation", "Safe assets", "Funding", "Volatility")),
    # 官网旧地址 /-/media/publications/nfci/ 还能下载，但停在 2026-04-24，别用
    "chicago": ("https://api.data.chicagofed.org/NFCI/nfci-data-series-csv.csv", "Friday_of_Week", "%m/%d/%Y",
                ("NFCI", "ANFCI")),
}


def financial_stress(source: str = "ofr", last: int = 10, start: str = None, end: str = None) -> list[dict]:
    """
    美国金融压力 / 金融条件指数
    source="ofr"     OFR 金融压力指数，工作日更新，2000 起（S 级）。0 = 正常水平，正数 = 压力高于平均；
                     分项（信用、股票估值、安全资产、融资、波动率）加总等于总指数，另有美国 / 其他发达 / 新兴三个地区分项
    source="chicago" 芝加哥联储全国金融条件指数 NFCI，每周，1971 起（C 级：非商用转载须署名，其他用途要书面许可）。
                     正数 = 金融条件比历史平均紧；ANFCI 是剔除经济和通胀影响后的版本
    返回 [{date, 列名: 数值}]，升序，列名照官方文件。两家指数每次更新都会重算整段历史，回测时这些历史值当时并不知道
    """
    if source not in _STRESS:
        raise ValueError(f"source 只能是 {list(_STRESS)}")
    start, end = _check_range(start, end, _PERIOD_D)
    if not 1 <= int(last) <= 20000:
        raise ValueError("last 范围 1–20000")
    url, col, fmt, need = _STRESS[source]
    rows = [dict({"date": _day(r[col], fmt)}, **{k: _cell(v) for k, v in r.items() if k and k != col})
            for r in _csv_rows(url, need=(col, *need))]
    return _keep_rows(rows, last, start, end)


# ===== 上游代码块:inflation_nowcast =====
import io, re, zipfile
import xml.etree.ElementTree as ET
from datetime import date as _date, timedelta
# 依赖 official_get、Layer 13 的 _check_range / _YMD_ONLY、13.6 的 _cell

_NOWCAST_LINES = {"CPI Inflation": "cpi", "Core CPI Inflation": "core_cpi", "PCE Inflation": "pce",
                  "Core PCE Inflation": "core_pce"}


def inflation_nowcast(kind: str = "month", periods: int = 3, history: bool = False, as_of: str = None) -> list[dict]:
    """
    克利夫兰联储通胀即时预测（C 级：官网没有找到数据使用条款）。官方 CPI / PCE 公布之前，每个工作日更新的估计
    kind: "month" 环比 % / "year" 同比 % / "quarter" 季度年化 %；periods: 最近几期（1–200），2013 年起
    返回 [{period, date, cpi, core_cpi, pce, core_pce, actual_cpi, actual_core_cpi, actual_pce, actual_core_pce}]
      每期一行，每个数都是到 date 为止最后一次给出的；date 是这一行里最新那个数的日子。官方数公布后估计停在公布前那次，
      actual_* 填官方数（没公布是 None）
    as_of="2026-11-05" 只用当天和之前给出的数，回测用这个；不填就是今天看到的样子，过去的期次里已经带着后来公布的官方数
    history=True 返回每一天的估计（同一期多行），actual_* 只出现在公布那天
    """
    as_of = _check_range(as_of, None, _YMD_ONLY)[0]
    if kind not in ("month", "year", "quarter"):
        raise ValueError('kind 只能是 "month" / "year" / "quarter"')
    if not 1 <= int(periods) <= 200:
        raise ValueError("periods 范围 1–200")
    charts = official_get("https://www.clevelandfed.org/-/media/files/webcharts/inflationnowcasting/"
                          f"nowcast_{kind}.json", as_json=True, timeout=60, fixed=True)
    out, done = [], 0
    for c in reversed(charts):                               # 从最新一期往回，凑够 periods 期为止
        if done == int(periods):
            break
        period = str(c["chart"]["subcaption"])
        labels = [x["label"] for x in c["categories"][0]["category"] if x.get("vline") != "true"]   # vline 是公布日竖线
        m = re.fullmatch(r"(\d{4})(?:-(\d{1,2})|[:\-]?Q(\d))", period)
        if not m:
            raise RuntimeError(f"克利夫兰联储的期次写法变了：{period!r}")
        base = _date(int(m.group(1)), int(m.group(2) or 3 * int(m.group(3)) - 2), 1)
        period = f"{base.year}-{base.month:02d}" if m.group(2) else f"{base.year}-Q{m.group(3)}"
        days = []
        for x in labels:                                     # 标签只有月 / 日，按「离这一期最近」补年份
            mm, dd = (int(v) for v in x.split("/"))
            days.append(min((_date(y, mm, dd) for y in (base.year - 1, base.year, base.year + 1)
                             if not (mm == 2 and dd == 29 and y % 4)), key=lambda d: abs((d - base).days - 45)))
        rows = [{"period": period, "date": d.isoformat()} for d in days]
        for s in c["dataset"]:
            name = s["seriesname"]
            key = ("actual_" if name.startswith("Actual ") else "") + _NOWCAST_LINES.get(name.replace("Actual ", "", 1), "?")
            if key.endswith("?"):
                raise RuntimeError(f"克利夫兰联储多了没见过的序列：{name!r}")
            if len(s["data"]) != len(rows) or days != sorted(days):
                raise RuntimeError(f"克利夫兰联储 {period} 的日期和数据对不上（{len(rows)} 天 / {len(s['data'])} 个数）")
            for r, v in zip(rows, s["data"]):
                r[key] = _cell(v.get("value"))
        keys = [p + k for p in ("", "actual_") for k in _NOWCAST_LINES.values()]
        rows = [r for r in rows if any(r.get(k) is not None for k in keys) and (not as_of or r["date"] <= as_of)]
        if not rows:
            continue
        done += 1
        if history:
            out = [dict({"period": period, "date": r["date"]}, **{k: r.get(k) for k in keys}) for r in rows] + out
        else:
            final = {k: next((r[k] for r in reversed(rows) if r.get(k) is not None), None) for k in keys}
            out.insert(0, dict({"period": period, "date": rows[-1]["date"]}, **final))
    if not out:
        raise DataNotAvailable(f"克利夫兰联储在 {as_of} 之前没有任何估计" if as_of else "克利夫兰联储没有返回任何估计")
    return out


def _xlsx_rows(blob: bytes, sheet: str) -> list[dict]:
    """只用标准库读 xlsx 的一张表，返回 [{列字母: 值}]（数字仍是字符串），省掉 openpyxl 依赖"""
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    rid = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        ids = {s.get("name"): s.get(rid) for s in ET.fromstring(z.read("xl/workbook.xml")).iter(ns + "sheet")}
        if sheet not in ids:
            raise RuntimeError(f"文件里没有「{sheet}」这张表，只有 {list(ids)}")
        path = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}[ids[sheet]]
        shared = ["".join(t.text or "" for t in si.iter(ns + "t"))
                  for si in ET.fromstring(z.read("xl/sharedStrings.xml"))] if "xl/sharedStrings.xml" in z.namelist() else []
        rows = []
        for row in ET.fromstring(z.read("xl/" + path.lstrip("/").replace("xl/", "", 1))).iter(ns + "row"):
            cells = {}
            for c in row.iter(ns + "c"):
                v = c.find(ns + "v")
                if v is not None and v.text is not None:
                    cells[re.match(r"[A-Z]+", c.get("r")).group()] = shared[int(v.text)] if c.get("t") == "s" else v.text
            rows.append(cells)
    return rows


def gdp_nowcast(last: int = 8, history: bool = False) -> list[dict]:
    """
    纽约联储 GDP 即时预测（S 级；转载按其条款注明出处）：美国实际 GDP 环比折年率 %，每周五更新，2023 一季度起
    默认返回最近 last 个季度各自最后一次的预测 [{quarter, date, forecast}]，季度升序
    history=True 返回每周的全部预测（同一季度多行）：季度开始前约 2 个月就有第一次预测，到官方初值发布那周停止
    """
    if not 1 <= int(last) <= 200:
        raise ValueError("last 范围 1–200")
    blob = official_get("https://www.newyorkfed.org/medialibrary/Research/Interactives/Data/NowCast/"
                        "Downloads/New-York-Fed-Staff-Nowcast_download_data.xlsx", raw=True, timeout=60, fixed=True)
    try:
        rows = _xlsx_rows(blob, "Forecasts By Quarter")
    except (zipfile.BadZipFile, ET.ParseError, KeyError, IndexError, AttributeError, ValueError) as e:
        raise RuntimeError(f"纽约联储的 xlsx 读不出来 — {type(e).__name__}: {str(e)[:100]}") from e
    head = next((i for i, r in enumerate(rows) if str(r.get("A", "")).lower() == "forecast date"), None)
    if head is None:
        raise RuntimeError("纽约联储的文件格式变了（找不到 Forecast Date 表头）")
    cols = {k: v for k, v in rows[head].items() if k != "A"}
    nth = [int(v[:4]) * 4 + int(v[5]) if re.fullmatch(r"\d{4}Q[1-4]", v) else None for v in cols.values()]
    if not nth or None in nth or nth != list(range(nth[0], nth[0] + len(nth))):
        raise RuntimeError(f"纽约联储的季度表头不连续或写法变了：{list(cols.values())[-6:]}")
    stray = {k for r in rows[head + 1:] for k, v in r.items() if k not in rows[head] and _cell(v) is not None}
    if stray or any(len(r) > 0 and not r.get("A") for r in rows[head + 1:]):
        raise RuntimeError(f"纽约联储的文件里有数却没有季度表头或日期：{sorted(stray)[:5]}")
    out = [{"quarter": f"{q[:4]}-{q[4:]}", "date": (_date(1899, 12, 30) + timedelta(days=int(_cell(r["A"])))).isoformat(),
            "forecast": round(_cell(r[k]), 4)}
           for k, q in cols.items() for r in rows[head + 1:] if r.get("A") and _cell(r.get(k)) is not None]
    quarters = sorted({r["quarter"] for r in out})[-int(last):]
    if not quarters:
        raise DataNotAvailable("纽约联储的文件里没有预测值")
    out = sorted((r for r in out if r["quarter"] in quarters), key=lambda r: (r["quarter"], r["date"]))
    return out if history else [[r for r in out if r["quarter"] == q][-1] for q in quarters]
