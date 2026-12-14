"""按代码 / 名称 / 拼音找标的的 **JSON 入口**：stdin 进 ``{query}`` 或 ``{queries: [...]}``，stdout 出候选。

给四个页面共用的搜索框和自选批量粘贴用，不需要模型。走东财搜索框同款联想接口（取数层
``sources.eastmoney.suggest_rows``），它本身认中文名、拼音首字母和代码：「gzmt」「茅台」「600519」都能到贵州茅台。

🔴 只留本产品能处理的三地标的：沪深京 A 股（含科创板、创业板）、沪深场内基金（ETF / LOF）、
   港股、美股。指数、板块、期货、期权、债券、场外基金、新三板、其他国家的股票一律不进候选。
🔴 港股只留 00001–09999：按港交所《Stock Code Allocation Plan》（2026-03-12 版），
   10000–29999 是衍生权证、47000–48999 是界内证、49500–69999 是牛熊证、80000–89999 是人民币柜台，
   这些不是股票本身，搜「腾讯」时不该把一串「腾讯法兴七三购A」排进来。
🔴 输出的代码是界面和台账用的规范形（``600519`` / ``00700.HK`` / ``BRK.B``），与前端 ``normalizeMarketSymbol`` 一致。
🔴 批量模式只在能唯一确定时才替用户选（代码完全一致、名称完全一致、拼音完全一致、或者只有一个候选）；
   有歧义就把候选交回去让用户点，不猜。

用法::

    echo '{"query":"gzmt"}' | python -m backtest.symbol_search
    echo '{"queries":["茅台","txkg","AAPL"]}' | python -m backtest.symbol_search
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backtest.stdio_utf8 import force_utf8_stdio

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents" / "skills" / "data-access" / "scripts"))

MAX_QUERY_LEN = 30
MAX_BATCH = 30
DEFAULT_LIMIT = 8
MAX_LIMIT = 20
#: 向接口要的条数比最终给的多：期货、期权、板块等会被筛掉，要多留余量
FETCH_COUNT = 20

#: 东财 SecurityTypeName → 是否是本产品认的 A 股 / 场内基金（MktNum 为 0 深/京、1 沪）
A_TYPES = {"沪A": "股票", "深A": "股票", "京A": "股票", "科创板": "股票", "创业板": "股票", "基金": "场内基金"}
US_MKTS = {"105", "106", "107"}
HK_MKT = "116"

_US_TICKER = re.compile(r"^[A-Z][A-Z0-9]{0,9}(?:[.-][A-Z0-9]{1,4})?$")

#: 行情软件、雪球复制出来的「名称+代码」里的代码段。光秃秃的 2、7 开头 6 位数多半是日期或申购代码，不认
_PASTED_CODE = re.compile(
    r"(?:^|[^A-Za-z0-9.])"
    r"((?:sh|sz|bj)[0-9]{6}|(?![27])[0-9]{6}(?:\.(?:sh|sz|bj))?|[0-9]{1,5}\.hk|hk[:.]?[0-9]{1,5})"
    r"(?![A-Za-z0-9]|\.[0-9])", re.I | re.A)
_PASTED_HK = re.compile(r"\(([0-9]{5})\)")
#: 写明了交易所的指数代码（上证 SH000001、深证成指 399001.SZ）：去掉前后缀就撞上同号股票，SH000001 会变成平安银行
_INDEX_CODE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:sh000[0-9]{3}|sz399[0-9]{3}|000[0-9]{3}\.sh|399[0-9]{3}\.sz)(?![A-Za-z0-9])", re.I | re.A)
_HALF_WIDTH = {c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)}
_HALF_WIDTH[0x3000] = 0x20


class SearchError(ValueError):
    """入参不对，或接口不通（错误文字会原样显示在搜索框下面）。"""


def half_width(text: str) -> str:
    """全角字母、数字、括号换成半角（手机中文输入法常打出 ６００５１９）。前端 halfWidth 同一套规则。"""
    return text.translate(_HALF_WIDTH).strip()


def _name_key(name: str) -> str:
    return re.sub(r"[^一-鿿A-Z0-9]", "", half_width(name).upper())


def split_pasted(text: str) -> Optional[Tuple[str, str]]:
    """「贵州茅台(600519)」「$贵州茅台(SH600519)$」→ ("贵州茅台", "600519")。

    要恰好一个代码、外加中文名称才算；其余返回 None，按普通搜索词处理。
    """
    found = list(_PASTED_CODE.finditer(text)) + list(_PASTED_HK.finditer(text))
    codes = {c for c in (normalize_code(m.group(1)) for m in found) if c}
    name = text
    for m in found:
        name = name.replace(m.group(1), " ")
    if len(codes) != 1 or not re.search(r"[一-鿿]{2}", name):
        return None
    return _name_key(name), codes.pop()


def search_term(text: str) -> str:
    """真正拿去搜的词：东财只认不带市场前后缀的代码，SH600519、00700.HK、BJ430047 一律返回空。"""
    pasted = split_pasted(text)
    if pasted:
        return pasted[1].split(".")[0]
    code = normalize_code(text)
    if code and re.fullmatch(r"(?:sh|sz|bj|hk[:.]?)[0-9]+|[0-9]+\.(?:sh|sz|bj|hk)", text, re.I | re.A):
        return code.split(".")[0]
    return text


def normalize_code(text: str) -> Optional[str]:
    """把一段文字按「代码」理解成规范形；认不出返回 None。和前端 normalizeMarketSymbol 同一套规则。"""
    raw = text.strip()
    if not raw:
        return None
    m = re.match(r"^(?:sh|sz|bj)([0-9]{6})$", raw, re.I) or re.match(r"^([0-9]{6})\.(?:sh|sz|bj)$", raw, re.I)
    if m:
        return m.group(1)
    if re.fullmatch(r"[0-9]{6}", raw):   # \d 会连全角数字一起认，返回前端不收的「６００５１９」
        return raw
    m = re.match(r"^hk[:.]?([0-9]{1,5})$", raw, re.I) or re.match(r"^([0-9]{1,5})\.hk$", raw, re.I)
    digits = m.group(1) if m else (raw if re.fullmatch(r"[0-9]{1,5}", raw) else None)
    if digits:
        return f"{digits.zfill(5)}.HK"
    m = re.match(r"^us([A-Z][A-Za-z0-9]{0,9}(?:[.-][A-Za-z0-9]{1,4})?)$", raw) or \
        re.match(r"^us[:.]([a-z][a-z0-9]{0,9}(?:[.-][a-z0-9]{1,4})?)$", raw, re.I)
    ticker = (m.group(1) if m else raw).upper()
    return ticker if _US_TICKER.match(ticker) else None


def _match_of(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """东财一行 → 本产品的候选；不是三地可处理的标的返回 None。"""
    code = str(row.get("Code") or "").strip()
    name = str(row.get("Name") or "").strip()
    mkt = str(row.get("MktNum") or "")
    stype = str(row.get("SecurityTypeName") or "")
    pinyin = str(row.get("PinYin") or "").upper()
    if not code or not name:
        return None
    if mkt in ("0", "1") and re.fullmatch(r"\d{6}", code) and stype in A_TYPES:
        return {"symbol": code, "name": name, "market": "CN", "kind": A_TYPES[stype], "board": stype, "pinyin": pinyin}
    if mkt == HK_MKT and re.fullmatch(r"\d{5}", code) and 1 <= int(code) <= 9999:
        return {"symbol": f"{code}.HK", "name": name, "market": "HK", "kind": "港股", "board": "港股", "pinyin": pinyin}
    if mkt in US_MKTS:
        ticker = code.upper().replace("_", ".")   # 东财把 BRK.B 写成 BRK_B
        if _US_TICKER.match(ticker):
            return {"symbol": ticker, "name": name, "market": "US", "kind": "美股", "board": "美股", "pinyin": pinyin}
    return None


def _clean_query(q: Any) -> str:
    if not isinstance(q, str):
        raise SearchError("搜索词要是文字")
    q = q.strip()
    if not q:
        raise SearchError("搜索词是空的")
    if len(q) > MAX_QUERY_LEN:
        raise SearchError(f"搜索词太长（最多 {MAX_QUERY_LEN} 个字）")
    return q


def search(query: str, limit: int = DEFAULT_LIMIT) -> List[Dict[str, Any]]:
    """一次联想：去重后按接口原顺序给前 limit 个。接口不通抛 SearchError。"""
    from sources.eastmoney import suggest_rows   # 延迟导入：入参校验不需要联网层
    try:
        rows = suggest_rows(query, FETCH_COUNT)
    except Exception as exc:  # noqa: BLE001 — 网络 / 风控 / 返回不是 JSON，统一成一句能看懂的话
        raise SearchError(f"名称搜索暂时不通（{type(exc).__name__}），可以直接输入代码：600519 / 00700.HK / AAPL") from exc
    out: List[Dict[str, Any]] = []
    seen = set()
    for row in rows:
        m = _match_of(row)
        if m and m["symbol"] not in seen:
            seen.add(m["symbol"])
            out.append(m)
    return out[:limit]


def resolve(query: str, matches: List[Dict[str, Any]]) -> Dict[str, Any]:
    """批量粘贴时替用户选一个：只有能唯一确定才选，否则交回候选。

    某条规则命中多个时（「中国平安」A 股和港股同名、「ndsd」两地宁德时代），只把命中的那几个交回去，
    接口顺带联想出来的无关标的（一串美股债券 ETF）不再列给用户。
    """
    code = normalize_code(query)
    upper = query.upper()
    rules = (
        ("代码一致", lambda m: code is not None and m["symbol"] == code),
        ("名称一致", lambda m: m["name"] == query),
        ("拼音一致", lambda m: bool(m["pinyin"]) and m["pinyin"] == upper),
    )
    for why, hit in rules:
        hits = [m for m in matches if hit(m)]
        if len(hits) == 1:
            return {"pick": hits[0], "reason": why}
        if len(hits) > 1:
            return {"pick": None, "reason": f"{why}的有 {len(hits)} 个，请选一个", "matches": hits}
    if not matches and code is not None and not re.fullmatch(r"[A-Z]+|[48][0-9]{5}", code):
        # 搜索索引里偶尔没有（如 BRK.B），但长得明确就是代码（6 位数字 / 港股 / 带股份类别的美股），按原样用。
        # 4、8 开头的北交所老代码除外：早已停用，查不到新代码就是没有，交给用户确认
        market = "HK" if code.endswith(".HK") else "CN" if re.fullmatch(r"\d{6}", code) else "US"
        return {"pick": {"symbol": code, "name": "", "market": market, "kind": "", "board": "", "pinyin": ""},
                "reason": "搜索里没有，按代码原样使用，请核对"}
    if len(matches) == 1:
        m = matches[0]
        # 北交所老代码（43/83/87 开头）搜出来是迁移后的 920 号段，说清楚换了号
        moved = code is not None and re.fullmatch(r"\d{6}", code) and m["market"] == "CN" and m["symbol"] != code
        return {"pick": m, "reason": f"代码已变更：{code} → {m['symbol']}" if moved else "只有一个候选"}
    if not matches:
        return {"pick": None, "reason": "没找到"}
    return {"pick": None, "reason": f"有 {len(matches)} 个可能，请选一个"}


def resolve_pasted(name: str, code: str, matches: List[Dict[str, Any]]) -> Dict[str, Any]:
    """粘贴的是「名称+代码」：查出来的名称也对得上才替用户选。

    「上证指数(000001)」是指数，同一个代码在股票里是平安银行，只看代码就会加错。
    """
    hits = [m for m in matches if m["symbol"] == code] or \
        [m for m in matches if code[:1] in "48" and m["symbol"].startswith("92")]   # 北交所老代码已换号
    if len(hits) == 1:
        found = _name_key(hits[0]["name"])
        if found in name or name in found:
            moved = hits[0]["symbol"] != code
            return {"pick": hits[0], "reason": f"代码已变更：{code} → {hits[0]['symbol']}" if moved else "代码一致"}
        # 不列成候选：粘贴的是指数时，点一下就加成了同号的股票
        return {"pick": None, "reason": f"名称和代码对不上，{code} 是{hits[0]['name']}；要加这只请单独输入代码", "matches": [], "code": None}
    return {"pick": None, "reason": "没找到", "matches": [], "code": None}


def _find(text: str, limit: int) -> Dict[str, Any]:
    """搜一个词并判断能不能替用户选定。"""
    if _INDEX_CODE.search(text):
        return {"pick": None, "reason": "这是指数代码，这里只支持股票和场内基金", "matches": [], "code": None}
    term, pasted = search_term(text), split_pasted(text)
    matches = search(term, limit)
    # code：这段文字如果当代码理解是什么（纯字母没搜到时，界面可以让用户确认「就按美股代码加」）
    # resolve 收窄了候选时，它给的 matches 覆盖前面的完整列表
    return {"code": normalize_code(term), "matches": matches,
            **(resolve_pasted(*pasted, matches) if pasted else resolve(term, matches))}


def build(req: Dict[str, Any]) -> Dict[str, Any]:
    if "queries" in req:
        qs = req["queries"]
        if not isinstance(qs, list) or not qs:
            raise SearchError("queries 要是非空列表")
        if len(qs) > MAX_BATCH:
            raise SearchError(f"一次最多查 {MAX_BATCH} 个名称")
        items = []
        for raw in qs:
            q = _clean_query(raw)
            items.append({"query": q, **_find(half_width(q), DEFAULT_LIMIT)})
        return {"items": items, "source": "东财搜索联想"}
    q = _clean_query(req.get("query"))
    limit = req.get("limit", DEFAULT_LIMIT)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise SearchError(f"limit 要是 1 到 {MAX_LIMIT} 的整数")
    text = half_width(q)
    if split_pasted(text) or _INDEX_CODE.search(text):
        # 搜索框按回车就选第一个，所以名称对不上的不能列出来
        pick = _find(text, limit)["pick"]
        return {"query": q, "matches": [pick] if pick else [], "source": "东财搜索联想"}
    return {"query": q, "matches": search(search_term(text), limit), "source": "东财搜索联想"}


CATALOG = {
    "description": "按代码、中文名或拼音首字母找 A 股 / 场内基金 / 港股 / 美股，给出规范代码。"
                   "批量模式只在能唯一确定时替你选，有歧义就列出候选。不含指数、期货、期权、权证和牛熊证。",
    "parameters": {
        "query": "一个搜索词，如 gzmt / 茅台 / 600519 / 腾讯 / AAPL",
        "limit": f"最多返回几个候选（1–{MAX_LIMIT}，默认 {DEFAULT_LIMIT}）",
        "queries": f"批量模式：搜索词列表（最多 {MAX_BATCH} 个），与 query 二选一",
    },
}


def main() -> None:
    force_utf8_stdio()
    raw = sys.stdin.read()
    try:
        req = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as exc:
        print(json.dumps({"ok": False, "error": f"入参不是合法 JSON：{exc}"}, ensure_ascii=False))
        return
    if not isinstance(req, dict):
        print(json.dumps({"ok": False, "error": "入参必须是对象"}, ensure_ascii=False))
        return
    if req.get("action") == "catalog":
        print(json.dumps({"ok": True, "catalog": CATALOG}, ensure_ascii=False))
        return
    try:
        result = build(req)
    except SearchError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return
    print(json.dumps({"ok": True, "result": result}, ensure_ascii=False))


if __name__ == "__main__":
    main()
