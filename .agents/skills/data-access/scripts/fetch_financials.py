#!/usr/bin/env python3
"""季度财务(报告期累计值):营业总收入 / 归母净利润 / 扣非净利润 / 基本每股收益,最近 N 期。

主源:新浪财务摘要(经 akshare `stock_financial_abstract`,零 key;落盘为 extracted CSV,非传输层原始响应);
备源:新浪利润表(营收、归母、基本每股收益),东方财富财务主要指标按报告期(扣非、基本每股收益)。
     必需字段缺失才请求备源,按字段和报告期补缺,保留传输层原始 JSON。使用备源时保留 partial。
完整性:关键字段 = revenue_cum / net_profit_parent_cum / net_profit_deducted_cum 在最近 `--required-periods`(默认 8)个报告期内逐期齐全;
任一缺失 → status=partial(退出码 2)并在 missing 列出缺失矩阵;eps_basic_cum 为可选字段。
输出只给累计值(YTD);单季拆分 / TTM / 同比环比一律交给 calc 库。
用法:python fetch_financials.py --symbol 300308 --periods 12 [--required-periods 8] [--out-dir ...]
"""
from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime
from math import isfinite

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import (UA, _em_serial, base_parser, evidence, finish, lib_versions, parse_symbol_or_exit, record_error,
                    result_skeleton, save_raw, tencent_code, to_float)

SCRIPT = "fetch_financials"
REQUIRED_FIELDS = ("revenue_cum", "net_profit_parent_cum", "net_profit_deducted_cum")
ABSTRACT_FIELDS = {  # 新浪摘要指标名 → 契约字段名(报告期累计值)
    "营业总收入": ("revenue_cum", "元"),
    "归母净利润": ("net_profit_parent_cum", "元"),
    "扣非净利润": ("net_profit_deducted_cum", "元"),
    "基本每股收益": ("eps_basic_cum", "元/股"),
}
LRB_FIELDS = {  # 新浪利润表科目 → 字段名
    "营业总收入": ("revenue_cum", "元"),
    "归属于母公司所有者的净利润": ("net_profit_parent_cum", "元"),
    "基本每股收益": ("eps_basic_cum", "元/股"),
}
# 按报告期对照 300476 / 688041 的巨潮定期报告(2024 年报至 2026 三季报，共 16 期)。
# 300476 2026 三季报累计列：https://static.cninfo.com.cn/finalpage/2026-10-30/1225644765.PDF#page=2
EM_FIELDS = {
    "KCFJCXSYJLR": ("net_profit_deducted_cum", "元"),
    "EPSJB": ("eps_basic_cum", "元/股"),
}
EM_REPORT = "RPT_F10_FINANCE_MAINFINADATA"
QUARTER_ENDS = ("-03-31", "-06-30", "-09-30", "-12-31")


def fmt_period(p: str) -> str:
    p = str(p)
    return f"{p[:4]}-{p[4:6]}-{p[6:8]}" if len(p) == 8 and p.isdigit() else p


def required_quarters(periods: set[str], count: int) -> list[str]:
    latest = max((p for p in periods if p[4:] in QUARTER_ENDS and p[:4].isdigit()), default=None)
    if latest is None:
        return []
    last = int(latest[:4]) * 4 + QUARTER_ENDS.index(latest[4:])
    return [f"{q // 4:04d}{QUARTER_ENDS[q % 4]}" for q in range(last, last - count, -1)]


def completeness(res: dict, required_periods: int) -> None:
    """从来源已返回的最新报告期起算,中间缺期也须逐字段计入缺失。"""
    periods = set(res["extra"].get("periods", []))
    expected = required_quarters(periods, required_periods)
    count = len(periods.intersection(expected))
    missing = []
    if count < required_periods:
        missing.append({"field": "*", "period": f"仅 {count} 期 < 要求 {required_periods} 期",
                        "reason": "连续报告期数不足,不得拼凑 TTM / 同比序列"})
    have = {(e["field"], e["period"]) for e in res["evidence"]}
    missing.extend({"field": f, "period": p} for f in REQUIRED_FIELDS for p in expected if (f, p) not in have)
    res["missing"] = missing


def src_akshare_abstract(digits, market, out_dir, periods, res):
    import warnings
    warnings.filterwarnings("ignore")
    import akshare as ak

    df = ak.stock_financial_abstract(symbol=digits)
    raw = save_raw(out_dir, "sina_abstract", "akshare.stock_financial_abstract", df.to_csv(index=False).encode("utf-8"),
                   "csv", kind="extracted")
    period_cols = [c for c in df.columns if str(c)[:2] == "20" and len(str(c)) == 8][:periods]
    if not period_cols:
        raise ValueError("新浪财务摘要无报告期列")
    seen = set()
    for _, row in df.iterrows():
        name = str(row["指标"])
        if name not in ABSTRACT_FIELDS or name in seen:
            continue
        seen.add(name)
        field, unit = ABSTRACT_FIELDS[name]
        for c in period_cols:
            val = to_float(row[c])
            if val is None or not isfinite(val):
                continue
            res["evidence"].append(evidence(script=SCRIPT, symbol=digits, market=market, field=field, value=val, unit=unit,
                                            period=fmt_period(c), source="sina_abstract",
                                            endpoint="akshare.stock_financial_abstract", raw_ref=raw["raw_ref"],
                                            note="报告期累计值(YTD);extracted:akshare DataFrame 落盘"))
    if not res["evidence"]:
        raise ValueError("新浪财务摘要未解析出目标指标")
    res["extra"]["periods"] = [fmt_period(c) for c in period_cols]
    res["used_sources"].append("sina_abstract")


def src_sina_lrb(digits, market, out_dir, periods, res):
    url = ("https://quotes.sina.cn/cn/api/openapi.php/CompanyFinanceService.getFinanceReport2022?"
           + urllib.parse.urlencode({"paperCode": tencent_code(digits, market), "source": "lrb", "type": "0",
                                     "page": "1", "num": str(periods)}))
    content = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20).read()
    raw = save_raw(out_dir, "sina_report", "getFinanceReport2022.lrb", content, "json")
    j = json.loads(content.decode("utf-8", errors="ignore")) or {}
    report_list = ((j.get("result") or {}).get("data") or {}).get("report_list") or {}
    if not report_list:
        raise ValueError("新浪利润表无数据")
    ordered = sorted(report_list.keys(), reverse=True)[:periods]
    for period in ordered:
        for it in report_list[period].get("data", []) or []:
            title = it.get("item_title", "")
            if title in LRB_FIELDS and it.get("item_value") not in (None, ""):
                field, unit = LRB_FIELDS[title]
                val = to_float(str(it["item_value"]).replace(",", ""))
                if val is None or not isfinite(val):
                    continue
                res["evidence"].append(evidence(script=SCRIPT, symbol=digits, market=market, field=field, value=val,
                                                unit=unit, period=fmt_period(period), source="sina_report",
                                                endpoint="getFinanceReport2022.lrb", raw_ref=raw["raw_ref"],
                                                note="报告期累计值(YTD);利润表无扣非净利润"))
    if not res["evidence"]:
        raise ValueError("新浪利润表未解析出目标科目")
    res["extra"]["periods"] = [fmt_period(p) for p in ordered]
    res["used_sources"].append("sina_report")


def src_eastmoney(digits: str, market: str, out_dir: str | None, periods: int, timeout: int, res: dict) -> None:
    secucode = f"{digits}.{market}"
    params = {"type": EM_REPORT, "sty": "APP_F10_MAINFINADATA", "quoteColumns": "",
              "filter": f'(SECUCODE="{secucode}")', "p": 1, "ps": periods, "sr": -1, "st": "REPORT_DATE",
              "source": "HSF10", "client": "PC"}
    url = "https://datacenter.eastmoney.com/securities/api/data/get?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://emweb.eastmoney.com/"})

    def read_response() -> bytes:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()

    content = _em_serial(read_response)
    raw = save_raw(out_dir, "eastmoney", EM_REPORT, content, "json")
    payload = json.loads(content)
    if not isinstance(payload, dict) or payload.get("success") is not True or payload.get("code") != 0:
        raise ValueError("东财按报告期接口返回业务错误")
    result = payload.get("result")
    rows = result.get("data") if isinstance(result, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("东财按报告期接口无数据")
    if any(not isinstance(row, dict) or row.get("SECUCODE") != secucode or row.get("SECURITY_CODE") != digits
           for row in rows):
        raise ValueError("东财财务主要指标证券身份不匹配")

    try:
        dated_rows = [(datetime.fromisoformat(row["REPORT_DATE"]).date().isoformat(), row) for row in rows]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("东财报告期缺失或格式错误") from exc

    counts = Counter(period for period, _ in dated_rows)
    # 已确认的标准季末参与缺项核算，即使该期所有版本均无法作为证据。
    observed_periods = sorted((p for p in counts if p[4:] in QUARTER_ENDS), reverse=True)[:periods]
    reports: dict[str, dict] = {}
    issues = []
    for index, (period, row) in enumerate(dated_rows, start=1):
        reasons = []
        if period[4:] not in QUARTER_ENDS:
            reasons.append("non_quarter_end")
        if counts[period] > 1:
            reasons.append("duplicate_period")
        dates = {}
        for name in ("NOTICE_DATE", "UPDATE_DATE"):
            try:
                dates[name] = datetime.fromisoformat(row[name]).date().isoformat()
            except (KeyError, TypeError, ValueError):
                reasons.append(f"invalid_{name.lower()}")
        for name, value in dates.items():
            if value < period:
                reasons.append(f"{name.lower()}_before_report_date")
        if "NOTICE_DATE" in dates and "UPDATE_DATE" in dates and dates["UPDATE_DATE"] < dates["NOTICE_DATE"]:
            reasons.append("update_date_before_notice_date")
        if reasons:
            issues.append({"period": period, "row": index, "reasons": reasons, "REPORT_DATE": row["REPORT_DATE"],
                           "NOTICE_DATE": row.get("NOTICE_DATE"), "UPDATE_DATE": row.get("UPDATE_DATE"),
                           "raw_ref": raw["raw_ref"], "raw_sha256": raw["sha256"]})
            continue
        # 响应级元数据可包含未进入证据窗口的合格行。
        reports[period] = {"source": "eastmoney", "NOTICE_DATE": row["NOTICE_DATE"],
                           "UPDATE_DATE": row["UPDATE_DATE"], "raw_ref": raw["raw_ref"], "raw_sha256": raw["sha256"]}
        if period not in observed_periods:
            continue
        for key, (field, unit) in EM_FIELDS.items():
            value = row.get(key)
            val = None if isinstance(value, bool) else to_float(value)
            if val is None or not isfinite(val):
                continue
            res["evidence"].append(evidence(script=SCRIPT, symbol=digits, market=market, field=field, value=val,
                                            unit=unit, period=period, source="eastmoney", endpoint=EM_REPORT,
                                            raw_ref=raw["raw_ref"], as_of=dates["UPDATE_DATE"],
                                            note="东方财富财务主要指标按报告期累计值(YTD)"))
    res["extra"]["periods"] = observed_periods
    res["extra"]["eastmoney_reports"] = reports
    if issues:
        res["extra"]["eastmoney_row_issues"] = issues
    if res["evidence"]:
        res["used_sources"].append("eastmoney")
    else:
        record_error(res, "eastmoney", EM_REPORT, ValueError("东财按报告期接口未解析出累计扣非或累计基本每股收益"))


def backfill_missing(res: dict, fallback: dict, periods: int, required_periods: int) -> int:
    known_periods = set(res["extra"]["periods"]) | set(fallback["extra"]["periods"])
    res["extra"]["periods"] = sorted(known_periods, reverse=True)[:periods]
    completeness(res, required_periods)
    need = {(m["field"], m["period"]) for m in res["missing"]}
    kept_periods = set(res["extra"]["periods"])
    need_periods = {p for _, p in need}.intersection(kept_periods)
    present = {(e["field"], e["period"]): e for e in res["evidence"]}
    added, conflicts = 0, []
    for e in fallback["evidence"]:
        field, period = e["field"], e["period"]
        if period not in kept_periods:
            continue
        key = (field, period)
        kept = present.get(key)
        if kept is not None:
            if kept["value"] != e["value"]:
                conflicts.append({"field": field, "period": period, "kept_value": kept["value"],
                                  "kept_source": kept["source"], "kept_evidence_id": kept["id"],
                                  "candidate_value": e["value"], "candidate_source": e["source"],
                                  "candidate_raw_ref": e["raw_ref"]})
            continue
        if period in need_periods and (key in need or field == "eps_basic_cum"):
            e["note"] = (e.get("note") or "") + ";备源补齐主源缺失"
            res["evidence"].append(e)
            present[key] = e
            added += 1
    if conflicts:
        res["extra"].setdefault("source_conflicts", []).extend(conflicts)
    completeness(res, required_periods)
    return added


def backfill_from_lrb(digits, market, out_dir, periods, required_periods, res) -> int:
    """补齐已确认的营收、归母缺项，同报告期可顺带补可选 EPS。"""
    fallback = result_skeleton(SCRIPT, digits, market)
    src_sina_lrb(digits, market, out_dir, periods, fallback)
    added = backfill_missing(res, fallback, periods, required_periods)
    if added:
        res["used_sources"].append("sina_report(backfill)")
    return added


def main() -> None:
    p = base_parser("季度财务累计值(新浪摘要主源 / 新浪利润表与东方财富备源)")
    p.add_argument("--periods", type=int, default=12, help="最近 N 个报告期(默认 12)")
    p.add_argument("--required-periods", type=int, default=8, help="关键字段必须齐全的最近报告期数(默认 8)")
    args = p.parse_args()
    digits, market = parse_symbol_or_exit(args.symbol, SCRIPT, args.out_dir)
    res = result_skeleton(SCRIPT, digits, market)
    lrb_requested = False
    for name, fn in (("sina_abstract", src_akshare_abstract), ("sina_report", src_sina_lrb)):
        if name == "sina_report":
            lrb_requested = True
        candidate = result_skeleton(SCRIPT, digits, market)
        try:
            fn(digits, market, args.out_dir, args.periods, candidate)
        except Exception as e:  # noqa: BLE001
            record_error(res, name, "financials", e)
            continue
        res.update(primary_source=name, evidence=candidate["evidence"],
                   used_sources=candidate["used_sources"], extra=candidate["extra"])
        completeness(res, args.required_periods)
        break

    def try_lrb_backfill() -> None:
        nonlocal lrb_requested
        if lrb_requested or res["primary_source"] != "sina_abstract":
            return
        if not any(m["field"] in ("revenue_cum", "net_profit_parent_cum") for m in res["missing"]):
            return
        lrb_requested = True
        try:
            backfill_from_lrb(digits, market, args.out_dir, args.periods, args.required_periods, res)
        except Exception as e:  # noqa: BLE001 — 补齐失败只记录
            record_error(res, "sina_report", "backfill", e)

    try_lrb_backfill()
    if not res["evidence"] or res["missing"]:
        fallback = result_skeleton(SCRIPT, digits, market)
        try:
            src_eastmoney(digits, market, args.out_dir, args.periods, args.timeout, fallback)
        except Exception as e:  # noqa: BLE001 — 补齐失败只记录
            record_error(res, "eastmoney", EM_REPORT, e)
        else:
            res["errors"].extend(fallback["errors"])
            if res["evidence"]:
                if backfill_missing(res, fallback, args.periods, args.required_periods):
                    res["used_sources"].append("eastmoney")
                res["extra"].update({key: value for key, value in fallback["extra"].items() if key != "periods"})
            else:
                res["extra"].update(fallback["extra"])
                if fallback["evidence"]:
                    res.update(primary_source="eastmoney", evidence=fallback["evidence"],
                               used_sources=fallback["used_sources"])
            # 东财带回更新的标准季末后，必需窗口可能新增营收或归母缺项。
            try_lrb_backfill()

    if "periods" in res["extra"]:
        kept_periods = set(res["extra"]["periods"])
        res["evidence"] = [e for e in res["evidence"] if e["period"] in kept_periods]
        if conflicts := res["extra"].pop("source_conflicts", []):
            kept_ids = {e["id"] for e in res["evidence"]}
            kept_conflicts = [c for c in conflicts if c["kept_evidence_id"] in kept_ids]
            if kept_conflicts:
                res["extra"]["source_conflicts"] = kept_conflicts
        completeness(res, args.required_periods)
        if issues := res["extra"].get("eastmoney_row_issues"):
            # 按最终输出和必需季度的较早边界认定窗外，不依赖响应顺序。
            earliest = min(kept_periods.union(required_quarters(kept_periods, args.required_periods)), default=None)
            for issue in issues:
                if earliest is None:
                    issue["window"] = "unknown"
                else:
                    issue["window"] = "outside" if issue["period"] < earliest else "inside"

    if res["evidence"]:
        primary = res["primary_source"]
        source_counts = Counter(e["source"] for e in res["evidence"])
        res["used_sources"] = [s for s in res["used_sources"] if s.removesuffix("(backfill)") in source_counts]
        lrb_added = source_counts["sina_report"] if primary != "sina_report" else 0
        em_added = source_counts["eastmoney"] if primary != "eastmoney" else 0
        parts = []
        if primary != "sina_abstract":
            parts.append(f"主源新浪财务摘要失败,降级 {primary}")
        if lrb_added:
            parts.append(f"已用新浪利润表补齐 {lrb_added} 项")
        if em_added:
            parts.append(f"已用东方财富补齐 {em_added} 项")
        if res["missing"]:
            parts.append(f"关键字段×报告期仍缺失 {len(res['missing'])} 处,见 missing")
        res["status"] = "partial" if parts else "ok"
        if parts:
            res["extra"]["degraded"] = ";".join(parts)
        if lrb_added or em_added:
            res["extra"]["backfilled"] = lrb_added + em_added
        res["extra"]["fields"] = sorted({e["field"] for e in res["evidence"]})
    else:
        res["primary_source"] = None
        res["used_sources"] = []
    res["extra"]["provenance"] = lib_versions("akshare", "pandas")
    finish(res, args.out_dir)


if __name__ == "__main__":
    main()
