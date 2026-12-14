#!/usr/bin/env python3
"""把 global-stock-data SKILL.md 里 v2.1–v2.4 的代码块原样移植成
`.agents/skills/data-access/scripts/sources/gstock_ported.py`。

用法:python datasources/port_gstock.py <global-stock-data 仓库里的 SKILL.md> [--check]
  --check:只比对、不写文件;生成结果与现有文件不同则退出码 1。

上游没有标记块,按「哪个代码块定义了这个函数」定位。v2.0 及以前的端点早已手工移植在 sec.py / finra.py / cboe.py /
yahoo.py / macro_us.py 等文件里,这里不重复。改完记得同步 datasources/UPSTREAM.md。
"""
from __future__ import annotations

import ast
import builtins
import os
import re
import subprocess
import symtable
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TARGET = os.path.join(os.path.dirname(HERE), ".agents", "skills", "data-access", "scripts", "sources", "gstock_ported.py")

# 按依赖顺序:每项是目标代码块里的一个函数名
BLOCKS = ["official_get", "filter_expiry:_et_today", "short_interest", "vol_index_history", "policy_rates", "gov_bond_yields", "stock_kline_tencent",
          "world_index_sina", "map_security_ids", "fails_to_deliver", "insider_trades", "holdings_13f", "tw_market", "energy_prices",
          "chokepoint_transits", "us_macro", "ofr_series", "financial_stress", "inflation_nowcast"]

# 与上游的全部差别:(代码块, 原文, 替换, 必须命中的次数)
SUBS = [
    ("official_get", 'SEC_CONTACT = "your-name your-email@example.com"', 'SEC_CONTACT = _vra_sec_contact() or "your-name your-email@example.com"', 1),
    ("official_get", "class DataNotAvailable(RuntimeError):", "class DataNotAvailable(_VraDataNotAvailable):", 1),
    ("official_get", "r = requests.post(", "r = _vra_requests(\"post\", ", 1),
    ("official_get", "r = requests.get(", "r = _vra_requests(\"get\", ", 1),
    # 联系方式是用户填的姓名邮箱,不能进错误消息(会写进信封、经 API / MCP 回传)
    ("official_get", '                f"当前 SEC_CONTACT={SEC_CONTACT!r}，"\n                f"格式应为 \'Company Name AdminContact@domain.com\'") from e',
     '                f"请检查「接入 AI」页填的 SEC 联系方式（英文姓名 邮箱）") from e', 1),
    ("official_get", "请确认 SEC_CONTACT 里是真实邮箱（当前 {SEC_CONTACT!r}）；", "", 1),
    ("official_get", "也可能是请求太频繁被临时封，稍后再试", "多半是请求太频繁被临时封，稍后再试", 1),
    # 页面对用户承诺「只发给 SEC」:BLS 的数据接口不要求联系方式,不带。官网的发布日程文件不带就拒绝,所以那个函数不登记成端点
    ("official_get", 'if "sec.gov" in url or "bls.gov" in url:', 'if "sec.gov" in url:', 1),
    ("official_get", '"User-Agent 里留联系方式：SEC 不留返回 Undeclared Automated Tool 错误，BLS 网站直接 403。"', '"User-Agent 里留联系方式，不留返回 Undeclared Automated Tool 错误。"', 1),
    ("official_get", '"请先把 SEC_CONTACT 改成你的真实姓名与邮箱 —— SEC 与 BLS 都要求程序在 "', '"请先在「接入 AI」页填 SEC 联系方式（或设环境变量 VRA_SEC_CONTACT）—— SEC 要求程序在 "', 1),
    ("stock_kline_tencent", "requests.post(url, ", "_vra_requests(\"post\", url, ", 1),
    ("stock_kline_tencent", "requests.get(", "_vra_requests(\"get\", ", 2),
    ("world_index_sina", "requests.get(", "_vra_requests(\"get\", ", 1),
]

HEADER = '''"""global-stock-data v{version}({commit})v2.1–v2.4 端点原样移植:腾讯 / 同花顺港美股 K 线、新浪海外指数、各国国债收益率与政策利率、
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

UPSTREAM_VERSION = "{version}"
UPSTREAM_COMMIT = "{commit}"


def _vra_requests(method, *args, **kwargs):
    """requests.get / post + 响应原文落盘到当前捕获上下文。"""
    import requests
    send = getattr(requests, method)
    contact = _vra_sec_contact()
    if contact and (kwargs.get("headers") or {{}}).get("User-Agent") == contact:
        response = _vra_send_to_sec(send, *args, **kwargs)
    else:
        response = send(*args, **kwargs)
    cap = _vra_capture()
    if cap is not None:
        body = response.content
        ext = "zip" if body[:2] == b"PK" else _vra_guess_ext(response.headers.get("Content-Type", ""), response.url, body)
        response._vra_raw_ref = cap.record(body, ext, response.url)
    return response
'''


def _defs(tree: ast.Module) -> set:
    return {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}


def _pick(src: str, tree: ast.Module, name: str) -> str:
    """只取块里的一个函数,连同它用到的模块级常量(那一块的其余部分产品已经手工移植过)。"""
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    used = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
    head: list = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
    for n in tree.body:
        if isinstance(n, (ast.Assign, ast.AnnAssign, ast.Try)) and _stored(n) & used:
            head.append(n)
    return "\n".join(str(ast.get_source_segment(src, n)) for n in head) + "\n\n\n" + str(ast.get_source_segment(src, node)) + "\n"


def _stored(node: ast.AST) -> set:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}


def _undefined(text: str) -> set:
    """函数里引用了、但整个文件没有定义的全局名:漏带常量或代码块时在生成这一步就停,不等运行时 NameError。"""
    tree = ast.parse(text)
    known = set(dir(builtins)) | {"__file__"} | _defs(tree)
    for n in ast.walk(tree):
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            known |= {(a.asname or a.name).split(".")[0] for a in n.names}
    for n in tree.body:
        if not isinstance(n, (ast.FunctionDef, ast.ClassDef)):
            known |= _stored(n)
    missing, stack = set(), [symtable.symtable(text, "<ported>", "exec")]
    while stack:
        table = stack.pop()
        if isinstance(table, symtable.Function):
            missing |= set(table.get_globals()) - known
        stack.extend(table.get_children())
    return missing


def _strip_examples(src: str, tree: ast.Module) -> str:
    """去掉模块级的示例调用,保留定义、常量与注释。"""
    drop: set = set()
    for node in tree.body:
        if isinstance(node, ast.Expr) and not isinstance(node.value, ast.Constant):
            drop.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    return "\n".join(line for i, line in enumerate(src.split("\n"), 1) if i not in drop).rstrip() + "\n"


def build(skill_path: str) -> str:
    with open(skill_path, encoding="utf-8") as f:
        skill = f.read()
    m = re.search(r"^version:\s*\"?([0-9.]+)", skill, re.M) or re.search(r"V(\d+\.\d+\.\d+)", skill)
    version = m.group(1) if m else "unknown"
    try:
        commit = subprocess.run(["git", "-C", os.path.dirname(os.path.abspath(skill_path)), "rev-parse", "--short", "HEAD"],
                                capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        commit = "unknown"
    blocks = [(b, ast.parse(b)) for b in re.findall(r"```python\n(.*?)\n```", skill, re.S)]
    chunks, used = [HEADER.format(version=version, commit=commit)], set()
    for item in BLOCKS:
        where, _, only = item.partition(":")
        hits = [(b, t) for b, t in blocks if where in _defs(t)]
        if len(hits) != 1:
            raise SystemExit(f"{where} 出现在 {len(hits)} 个代码块里(应为 1)")
        src, tree = hits[0]
        code = _pick(src, tree, only) if only else _strip_examples(src, tree)
        for i, (block, old, new, n) in enumerate(SUBS):
            if block != where:
                continue
            if code.count(old) != n:
                raise SystemExit(f"{where}:替换 {old.strip()[:60]!r} 命中 {code.count(old)} 次(应为 {n}),上游代码可能已变,请先核对再改 SUBS")
            code = code.replace(old, new)
            used.add(i)
        chunks.append(f"# ===== 上游代码块:{only or where} =====\n" + code)
    if len(used) != len(SUBS):
        raise SystemExit("有替换规则没用上:" + ", ".join(SUBS[i][0] for i in range(len(SUBS)) if i not in used))
    text = "\n\n".join(chunks)
    seen: dict = {}
    for node in ast.parse(text).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            seen[node.name] = seen.get(node.name, 0) + 1
    dup = sorted(k for k, v in seen.items() if v > 1)
    if dup:
        raise SystemExit(f"顶层函数重复定义:{dup}")
    missing = _undefined(text)
    if missing:
        raise SystemExit(f"生成的文件里有没定义的名字:{sorted(missing)}(代码块没带全)")
    return text


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        raise SystemExit(__doc__)
    text = build(args[0])
    if "--check" in sys.argv:
        current = ""
        if os.path.exists(TARGET):
            with open(TARGET, encoding="utf-8") as f:
                current = f.read()
        if current != text:
            print("gstock_ported.py 与上游生成结果不一致")
            raise SystemExit(1)
        print("gstock_ported.py 与上游生成结果一致")
        return
    with open(TARGET, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"已生成 {os.path.relpath(TARGET, os.path.dirname(HERE))}({text.count(chr(10))} 行)")


if __name__ == "__main__":
    main()
