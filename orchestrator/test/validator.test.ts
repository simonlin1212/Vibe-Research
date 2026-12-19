import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { test } from "node:test";

import { packCriticalScripts, makeConfig } from "../src/config.ts";
import { allCriticalFetchFailed, checkAgentTrace, deriveQuoteDecision, deriveStageStatus, loadRun, validateFetchIntegrity, validateStage, validateCalcSlots, verifyCalcs, isUpstreamContractError, type StageOutput } from "../src/validator.ts";
import { detectSourceConflicts, mergeEvidence, rawHashes } from "../src/merge.ts";
import { sha256File, writeJson } from "../src/fsutil.ts";
import { validateCalcRecord, validateEvidenceItem, validateFetchEnvelope, validateStageOutput } from "../src/schemas.ts";
import { loadLedgerFromDisk, saveLedger } from "../src/fetchrun.ts";
import { loadProductConfig } from "../src/productConfig.ts";
import { registerPlugin, resetPlugin } from "../src/plugin.ts";
import { FINANCE_PLUGIN } from "../src/finance/plugin.ts";


import "../src/finance/register.ts";   // 测试文件也是入口:插件要先注册
const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
function tmpRun(): string {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "vra-run-"));
  for (const s of ["raw", "fetch", "calcs", "stages"]) fs.mkdirSync(path.join(d, s), { recursive: true });
  return d;
}

const TS = "2026-08-21T10:00:00+08:00";
function ev(id: string, field: string, value: unknown, extra: Record<string, unknown> = {}) {
  return { id, symbol: "300308", market: "SZ", field, value, unit: "元", currency: "CNY", period: "2026-08-21", as_of: "2026-08-21",
    source: "tencent", endpoint: "qt", fetched_at: TS, adjustment: "none", raw_ref: "raw/fake.json", ...extra };
}
function envelope(script: string, status: "ok" | "partial" | "failed", evidence: unknown[], extra: Record<string, unknown> = {}) {
  return { script, symbol: "300308", market: "SZ", status, fetched_at: TS, primary_source: "tencent", used_sources: ["tencent"], evidence, extra, errors: [], missing: [] };
}
/** 写 fetch 文件并登记账本(模拟编排器执行) */
function putFetch(d: string, script: string, status: "ok" | "partial" | "failed", evidence: unknown[], extra: Record<string, unknown> = {}, top: Record<string, unknown> = {}) {
  const f = path.join(d, "fetch", `${script}.json`);
  // top:信封**顶层**字段(如契约自带的 missing);与 extra 是两处,校验要同时看(修复复审 r1-P2-5)
  writeJson(f, { ...envelope(script, status, evidence, extra), ...top });
  const ledger = loadLedgerFromDisk(d);
  // 假 raw:raw/fake.json 由第一个登记它的脚本"取得"(每条证据必有 raw_ref 规则)
  const rawP = path.join(d, "raw", "fake.json");
  const first = !fs.existsSync(rawP);
  if (first) { fs.mkdirSync(path.dirname(rawP), { recursive: true }); fs.writeFileSync(rawP, "{}"); }
  ledger[script] = { script, argv: [], exit_code: status === "ok" ? 0 : status === "partial" ? 2 : 3, duration_ms: 1, status, file: `fetch/${script}.json`, sha256: sha256File(f), raw_files: first ? { "fake.json": sha256File(rawP) } : {}, started_at: TS, finished_at: TS, stage: "x" };
  saveLedger(d, ledger);
}
const CALC_ID = "calc-0123456789abcdef";
const CALC_ID2 = "calc-fedcba9876543210";
function calc(fn: string, refs: { ref_type: "evidence" | "calculation"; ref_id: string }[], id = CALC_ID, status: "ok" | "not_meaningful" | "error" = "ok") {
  return { calculation_id: id, function: fn, calc_version: "0.2.0", inputs: { a: 1 }, inputs_resolved: {}, inputs_refs: refs,
    output: { status, value: status === "ok" ? 1.5 : null, unit: "倍", reason: "", details: {} } };
}
const gap = (operation: string, reason_code = "source_failed") => ({ operation, reason_code, detail: "x" });

test("缺失行情不能把 normal 当作有效决策", () => {
  const d = tmpRun();
  try {
    putFetch(d, "fetch_profile", "ok", [ev("ev-aaaaa1", "security_name", "合成样本")]);
    putFetch(d, "fetch_quote", "failed", []);
    writeJson(path.join(d, "stages", "profile.json"), {
      stage: "profile", status: "incomplete", summary: "行情缺口", evidence_ids: ["ev-aaaaa1"],
      calculation_ids: [], gaps: [gap("fetch_quote")], quote_decision: "normal", quote_decision_reason: "无行情", moat_tag: "待补",
    });
    assert.ok(validateStage("profile", loadRun(d)).errors.some(e => e.includes("quote_decision 应为 unknown_unverified")));
  } finally { fs.rmSync(d, { recursive: true, force: true }); }
});

test("schema:evidence / fetch / calc / 阶段产物(additionalProperties 关闭)", () => {
  assert.deepEqual(validateEvidenceItem(ev("ev-aaaaaa", "price", 943)), []);
  assert.ok(validateEvidenceItem({ ...ev("ev-aaaaaa", "price", 943), market: "XX" }).length > 0); // Phase 1 起 US / HK 为合法市场
  assert.equal(validateEvidenceItem({ ...ev("ev-aaaaaa", "price", 943), market: "US", symbol: "AAPL" }).length, 0);
  assert.ok(validateEvidenceItem({ ...ev("ev-aaaaaa", "price", 943), extra_field: 1 }).length > 0);
  assert.ok(validateEvidenceItem({ ...ev("ev-aaaaaa", "price", 943), as_of: "2026/08/21" }).length > 0);
  assert.deepEqual(validateFetchEnvelope(envelope("fetch_quote", "ok", [ev("ev-aaaaaa", "price", 943)])), []);
  assert.deepEqual(validateCalcRecord(calc("peg", [{ ref_type: "evidence", ref_id: "ev-aaaaaa" }])), []);
  assert.ok(validateCalcRecord({ ...calc("peg", []), calculation_id: "calc-short" }).length > 0);
  assert.ok(validateStageOutput("profile", { stage: "profile", status: "complete", summary: "s", evidence_ids: [], calculation_ids: [], gaps: [{ what: "x" }] }).length > 0);
  assert.deepEqual(validateStageOutput("profile", { stage: "profile", status: "complete", summary: "s", evidence_ids: [], calculation_ids: [], gaps: [gap("fetch_profile")], quote_decision: "normal", quote_decision_reason: "r", moat_tag: "待补" }), []);
});

test("取数完整性:无账本 / sha 不符 / raw_ref 越界 / market-symbol 联动", () => {
  const d = tmpRun();
  writeJson(path.join(d, "fetch", "fetch_quote.json"), envelope("fetch_quote", "ok", [ev("ev-aaaaa2", "price", 943)]));
  let r = validateFetchIntegrity(loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("没有编排器账本记录")));
  putFetch(d, "fetch_quote", "ok", [ev("ev-aaaaa2", "price", 943)]);
  assert.deepEqual(validateFetchIntegrity(loadRun(d)).errors, []);
  fs.writeFileSync(path.join(d, "fetch", "fetch_quote.json"), JSON.stringify(envelope("fetch_quote", "ok", [ev("ev-aaaaa2", "price", 1)])));
  r = validateFetchIntegrity(loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("sha256 不一致")));
  putFetch(d, "fetch_x", "ok", [ev("ev-aaaaa3", "f", 1, { raw_ref: "../outside.txt" }), ev("ev-aaaaa4", "g", 1, { raw_ref: "raw/missing.json" }), ev("ev-aaaaa5", "h", 1, { market: "CN" })]);
  r = validateFetchIntegrity(loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("越出 raw/")));
  assert.ok(r.errors.some((e) => e.includes("raw_ref 文件不存在")));
  assert.ok(r.errors.some((e) => e.includes("market/symbol 不匹配")));
});

function profileRun(d: string, quoteExtra: Record<string, unknown>, calExtra: Record<string, unknown>, klineExtra?: Record<string, unknown>,
                    profileOpts?: { status?: "ok" | "partial" | "failed"; extra?: Record<string, unknown>; top?: Record<string, unknown> }) {
  putFetch(d, "fetch_profile", profileOpts?.status ?? "ok", [ev("ev-aaaaa1", "total_market_cap", 11030)], profileOpts?.extra ?? {}, profileOpts?.top ?? {});
  putFetch(d, "fetch_quote", quoteExtra.is_stale === true || quoteExtra.is_stale === "unknown" ? "partial" : "ok", [ev("ev-aaaaa2", "price", 943)], quoteExtra);
  putFetch(d, "fetch_trade_calendar", "ok", [ev("ev-aaaaa3", "last_trading_day", "2026-08-21", { market: "CN", symbol: "MARKET", currency: "n/a", adjustment: "not_applicable" })], calExtra);
  if (klineExtra) putFetch(d, "fetch_kline", "ok", [], klineExtra);
}

test("确定性报价判定:normal / pre_open / stale / 未来日期 / unknown 二次验证", () => {
  const cal = { session_phase: "non_trading_day", reference_quote_day: "2026-08-21", last_trading_day: "2026-08-21" };
  let d = tmpRun(); profileRun(d, { is_stale: false, quote_date: "2026-08-21" }, cal);
  assert.equal(deriveQuoteDecision(loadRun(d)).decision, "normal");
  d = tmpRun(); profileRun(d, { is_stale: true, quote_date: "2026-08-21" }, cal);
  assert.equal(deriveQuoteDecision(loadRun(d)).decision, "stale");
  d = tmpRun(); profileRun(d, { is_stale: true, quote_date: "2026-08-21" }, { session_phase: "pre_open", reference_quote_day: "2026-08-21", last_trading_day: "2026-08-22" });
  assert.equal(deriveQuoteDecision(loadRun(d)).decision, "pre_open");
  d = tmpRun(); profileRun(d, { is_stale: true, quote_date: "2026-08-22" }, { session_phase: "pre_open", reference_quote_day: "2026-08-21", last_trading_day: "2026-08-22" });
  assert.equal(deriveQuoteDecision(loadRun(d)).decision, "pre_open"); // 集合竞价已切到当日
  d = tmpRun(); profileRun(d, { is_stale: false, quote_date: "2026-08-19" }, cal);
  assert.equal(deriveQuoteDecision(loadRun(d)).decision, "stale");
  d = tmpRun(); profileRun(d, { is_stale: false, quote_date: "2026-08-25" }, cal);
  assert.equal(deriveQuoteDecision(loadRun(d)).decision, "stale");
  d = tmpRun(); profileRun(d, { is_stale: "unknown", quote_date: "2026-08-21" }, cal, { end: "2026-08-21" });
  assert.equal(deriveQuoteDecision(loadRun(d)).decision, "unknown_unverified");
  for (const [volume, period, expected] of [[0, "2026-08-21", "unknown_unverified"], [-1, "2026-08-21", "unknown_unverified"], [42, "2026-08-20", "unknown_unverified"], [42, "2026-08-21", "normal"]] as const) {
    putFetch(d, "fetch_kline", "partial", [ev("ev-aaaabc", "volume_latest", volume, { period })], { end: "2026-08-21" });
    assert.equal(deriveQuoteDecision(loadRun(d)).decision, expected);
  }
  d = tmpRun(); profileRun(d, { is_stale: "unknown", quote_date: "2026-08-21" }, cal);
  assert.equal(deriveQuoteDecision(loadRun(d)).decision, "unknown_unverified");
});

test("序列语义绑定:真实 calc 错列、过滤、文件、期间和内联序列不能冒充历史证据", () => {
  const d = tmpRun();
  try {
    const csv = "date,peTTM,close,tradestatus\n" + Array.from({ length: 25 }, (_, i) => `2025-01-${String(i + 1).padStart(2, "0")},${i + 1},${100 + i},1`).join("\n");
    for (const f of ["pe.csv", "other.csv"]) fs.writeFileSync(path.join(d, "raw", f), csv);
    const historyEvidence = ev("ev-abcd01", "pe_ttm_traded_history_points", 25, { raw_ref: "raw/pe.csv", period: "2025-01-01..2025-01-25" });
    putFetch(d, "fetch_pe_history", "ok", [historyEvidence, ev("ev-abcd02", "pe_ttm_latest", 25, { source: "tencent", raw_ref: "raw/pe.csv", period: "2025-01-25" })]);
    const good = { raw_ref: "raw/pe.csv", column: "peTTM", where: { tradestatus: "1" }, date_column: "date", include_latest: true };
    for (const [history, period, ok] of [
      [{ history_csv: good }, historyEvidence.period, true],
      [{ history_csv: { ...good, column: "close" } }, historyEvidence.period, false],
      [{ history_csv: { ...good, where: {} } }, historyEvidence.period, false],
      [{ history_csv: { ...good, raw_ref: "raw/other.csv" } }, historyEvidence.period, false],
      [{ history_csv: good }, "2024-01-01..2025-01-25", false],
      [Array.from({ length: 25 }, (_, i) => i + 1), historyEvidence.period, false],
    ] as const) {
      putFetch(d, "fetch_pe_history", "ok", [{ ...historyEvidence, period }, ev("ev-abcd02", "pe_ttm_latest", 25, { source: "tencent", raw_ref: "raw/pe.csv", period: "2025-01-25" })]);
      const python = loadProductConfig(REPO, { env: process.env }).python ?? process.env.VRA_PYTHON ?? "python3";
      const proc = spawnSync(python, [path.join(REPO, "calc", "cli.py"), "percentile_rank", "--args", JSON.stringify({ history, current: 25 }), "--run-dir", d, "--evidence", "ev-abcd01", "ev-abcd02"], { encoding: "utf8" });
      assert.equal(proc.status, 0, proc.stdout + proc.stderr);
      const record = JSON.parse(proc.stdout);
      writeJson(path.join(d, "calcs", "percentile.json"), record);
      writeJson(path.join(d, "stages", "valuation.json"), { stage: "valuation", status: "incomplete", summary: "ok", evidence_ids: ["ev-abcd01", "ev-abcd02"], calculation_ids: [record.calculation_id], gaps: [], standard_columns: {} });
      const errors = validateStage("valuation", loadRun(d)).errors.filter(e => e.includes("序列实参"));
      assert.equal(errors.length === 0, ok, JSON.stringify({ history, period, errors }));
    }
  } finally { fs.rmSync(d, { recursive: true, force: true }); }
});

test("profile 阶段:缺账本 / 缺阶段文件 → 不过;quote_decision 与推导不符 → 不过;齐全 → 过", () => {
  const d = tmpRun();
  let r = validateStage("profile", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("fetch_profile 未被编排器执行")));
  profileRun(d, { is_stale: true, quote_date: "2026-08-21" }, { session_phase: "non_trading_day", reference_quote_day: "2026-08-21", last_trading_day: "2026-08-21" });
  r = validateStage("profile", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("stages/profile.json")));
  writeJson(path.join(d, "stages", "profile.json"), { stage: "profile", status: "complete", summary: "ok", evidence_ids: ["ev-aaaaa1", "ev-aaaaa2"], calculation_ids: [], gaps: [], quote_decision: "normal", quote_decision_reason: "x", moat_tag: "待补" });
  r = validateStage("profile", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("quote_decision 应为 stale")));
  writeJson(path.join(d, "stages", "profile.json"), { stage: "profile", status: "complete", summary: "ok", evidence_ids: ["ev-aaaaa1", "ev-aaaaa2"], calculation_ids: [], gaps: [], quote_decision: "stale", quote_decision_reason: "x", moat_tag: "待补" });
  r = validateStage("profile", loadRun(d));
  assert.deepEqual(r.errors, []);

  // 🔴 阶段产物的自由文本必须过合规 gate:旧实现只在 report 阶段查,而 viewer / 附录会把整个
  //    record 抄给调用方 ⇒ 建议写进 summary / gaps[].detail 就绕过了产出红线(全审 r3-P1-2)。
  //    这条**必须走 validateStage 真实路径** —— 直接调 stageComplianceErrors 的话,
  //    把 validateStage 里的调用删掉测试照样绿(变异测试当场证明过)。
  const prof = JSON.parse(fs.readFileSync(path.join(d, "stages", "profile.json"), "utf8"));
  writeJson(path.join(d, "stages", "profile.json"), { ...prof, summary: `${prof.summary} 建议逢低买入。` });
  r = validateStage("profile", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("触发产出红线")), JSON.stringify(r.errors));
  // 免责声明式的"提及"不该被拦
  writeJson(path.join(d, "stages", "profile.json"), { ...prof, summary: `${prof.summary} 本节不含目标价与止损位。` });
  assert.deepEqual(validateStage("profile", loadRun(d)).errors, []);
});

test("financials 阶段:必需 calc 以 calculation_ids + operation 精确匹配;自由文本不放行;无 inputs_refs 不过", () => {
  const d = tmpRun();
  putFetch(d, "fetch_financials", "ok", [ev("ev-bbbbb1", "net_profit_deducted_cum", 1e9)]);
  writeJson(path.join(d, "stages", "financials.json"), { stage: "financials", status: "complete", summary: "ok", evidence_ids: ["ev-bbbbb1"], calculation_ids: [], gaps: [] });
  let r = validateStage("financials", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("缺少 calc quarterize")));
  writeJson(path.join(d, "calcs", "01_quarterize.json"), calc("quarterize", [{ ref_type: "evidence", ref_id: "ev-bbbbb1" }]));
  r = validateStage("financials", loadRun(d)); // calc 存在但未列入 calculation_ids → 仍不过
  assert.ok(r.errors.some((e) => e.includes("缺少 calc quarterize")));
  writeJson(path.join(d, "stages", "financials.json"), { stage: "financials", status: "incomplete", summary: "ok", evidence_ids: ["ev-bbbbb1"], calculation_ids: [CALC_ID],
    gaps: [gap("latest_quarter", "insufficient_periods"), gap("ttm_sum", "insufficient_periods"), gap("ttm_yoy", "insufficient_periods"), gap("qoq", "insufficient_periods")] });
  r = validateStage("financials", loadRun(d)); // 槽位:营收 / 归母的 quarterize 既没做也没写 gaps → 不过
  assert.ok(r.errors.some((e) => e.includes("缺少对 revenue_cum 的 quarterize")));
  writeJson(path.join(d, "stages", "financials.json"), { stage: "financials", status: "incomplete", summary: "ok", evidence_ids: ["ev-bbbbb1"], calculation_ids: [CALC_ID],
    gaps: [gap("latest_quarter", "insufficient_periods"), gap("ttm_sum", "insufficient_periods"), gap("ttm_yoy", "insufficient_periods"), gap("qoq", "insufficient_periods"),
      gap("quarterize:revenue_cum", "source_partial"), gap("quarterize:net_profit_parent_cum", "source_partial")] });
  r = validateStage("financials", loadRun(d));
  assert.deepEqual(r.errors, []);
  writeJson(path.join(d, "calcs", "03_bad.json"), { ...calc("ttm_yoy", []), calculation_id: CALC_ID2 });
  r = validateStage("financials", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("没有 inputs_refs")));

  // 🔴 必需 calc 的输出是 error ⇒ 与"没算"等价,不许算作已完成(全审 r1-P1-1)。
  //    旧实现只看"函数名出现过",于是「必须计算」退化成「存在一条同名调用记录」。
  //    ⚠️ 这条必须走 validateStage 真实路径。
  const d2 = tmpRun();
  putFetch(d2, "fetch_financials", "ok", [ev("ev-bbbbb1", "net_profit_deducted_cum", 1e9)]);
  writeJson(path.join(d2, "calcs", "01_quarterize.json"), calc("quarterize", [{ ref_type: "evidence", ref_id: "ev-bbbbb1" }], CALC_ID, "error"));
  writeJson(path.join(d2, "stages", "financials.json"), { stage: "financials", status: "incomplete", summary: "ok", evidence_ids: ["ev-bbbbb1"], calculation_ids: [CALC_ID],
    // ⚠️ 角色要对得上:出错的 quarterize 引用的是 net_profit_deducted_cum,gap 就得写这个角色 ——
    //    写别的角色会把这次失败藏在不相干的缺口后面(修复复审 r2-P2-2)。
    gaps: [gap("latest_quarter"), gap("ttm_sum"), gap("ttm_yoy"), gap("qoq"),
      gap("quarterize:revenue_cum"), gap("quarterize:net_profit_parent_cum"), gap("quarterize:net_profit_deducted_cum")] });
  // ⚠️ 没写进 gaps 才报错;如实写了就该放行,由状态推导降为 incomplete(修复复审 r1-P2-6):
  //    "失败已披露"与"失败被藏起来"是两回事,不能都判 failed。
  const r2 = validateStage("financials", loadRun(d2));
  assert.ok(!r2.errors.some((e) => e.includes("status=error")), `如实写了 gap 就不该报错:${JSON.stringify(r2.errors)}`);
  assert.equal(deriveStageStatus("financials", true, false, loadRun(d2)), "incomplete", "应降级而不是通过");
  // 藏起来(把该函数的 gap 去掉)才报错
  const hidden = JSON.parse(fs.readFileSync(path.join(d2, "stages", "financials.json"), "utf8"));
  // 🔴 换成**别的角色**的 gap:旧实现只比裸函数名,这条就能把失败盖过去(修复复审 r2-P2-2)
  writeJson(path.join(d2, "stages", "financials.json"), { ...hidden,
    gaps: hidden.gaps.filter((g: { operation: string }) => g.operation !== "quarterize:net_profit_deducted_cum") });
  assert.ok(validateStage("financials", loadRun(d2)).errors.some((e) => e.includes("status=error")), "角色对不上的 gap 不许盖过失败");
  // 🔴 解析不出角色的退化路径也只接受**严格相等**:编个后缀不许盖过失败(修复复审 r3-P1)。
  //    这里必须让**记录存在**(否则先被"缺少 calc"拦下,压根走不到 error 分支)且**解析不出角色**。
  writeJson(path.join(d2, "calcs", "02_err.json"), { ...calc("ttm_yoy", [{ ref_type: "evidence", ref_id: "ev-bbbbb1" }], CALC_ID2, "error"), inputs: {} });
  const fakeSuffix = { ...hidden, calculation_ids: [CALC_ID, CALC_ID2],
    gaps: hidden.gaps.map((g: { operation: string }) => (g.operation === "ttm_yoy" ? { ...g, operation: "ttm_yoy:编出来的后缀" } : g)) };
  writeJson(path.join(d2, "stages", "financials.json"), fakeSuffix);
  const withFake = validateStage("financials", loadRun(d2));
  assert.ok(withFake.errors.some((e) => e.includes("status=error")),
    `带编造后缀的 gap 不该被当成已披露:${JSON.stringify(withFake.errors)}`);
  // 写成严格相等的 gap 就放行(证明上一条不是被别的规则误拦)
  writeJson(path.join(d2, "stages", "financials.json"), { ...fakeSuffix, gaps: hidden.gaps });
  assert.ok(!validateStage("financials", loadRun(d2)).errors.some((e) => e.includes("status=error")),
    "如实写 operation=ttm_yoy 的 gap 就该放行");
  fs.rmSync(path.join(d2, "calcs", "02_err.json"));
  // 🔴 追加第三段照样得拦:`<函数>:<真角色>:任意尾巴` —— 只看前两段就会被蒙混过关(复审 r4-P1)。
  //    这条要落在**"缺少 calc"**那条路上(ttm_yoy 此时没有任何记录),它才是用归一化函数的地方。
  writeJson(path.join(d2, "stages", "financials.json"), { ...hidden,
    gaps: hidden.gaps.map((g: { operation: string }) => (g.operation === "ttm_yoy" ? { ...g, operation: "ttm_yoy:revenue_cum:任意尾巴" } : g)) });
  assert.ok(validateStage("financials", loadRun(d2)).errors.some((e) => e.includes("缺少 calc ttm_yoy")),
    "三段式 operation 不该被当成已覆盖必需计算");
  // 正当的两段式(函数:已声明角色)仍要放行 —— 证明上一条不是把合法写法一起拦了
  writeJson(path.join(d2, "stages", "financials.json"), { ...hidden,
    gaps: hidden.gaps.map((g: { operation: string }) => (g.operation === "ttm_yoy" ? { ...g, operation: "ttm_yoy:revenue_cum" } : g)) });
  assert.ok(!validateStage("financials", loadRun(d2)).errors.some((e) => e.includes("缺少 calc ttm_yoy")),
    "两段式的正当写法不该被误拦");
  writeJson(path.join(d2, "stages", "financials.json"), hidden);
  // not_meaningful 是**确定的结论**(如分母为负),不是失败 → 不许因此判错
  writeJson(path.join(d2, "calcs", "01_quarterize.json"), calc("quarterize", [{ ref_type: "evidence", ref_id: "ev-bbbbb1" }], CALC_ID, "not_meaningful"));
  assert.ok(!validateStage("financials", loadRun(d2)).errors.some((e) => e.includes("status=error")));
});

test("必需取数 failed:合法缺口但阶段不得 complete,且 gaps 需 operation=脚本名", () => {
  const d = tmpRun();
  putFetch(d, "fetch_estimates", "failed", []);
  writeJson(path.join(d, "stages", "estimates.json"), { stage: "estimates", status: "complete", summary: "ok", evidence_ids: [], calculation_ids: [], gaps: [gap("forward_cagr"), gap("consensus_dispersion")] });
  let r = validateStage("estimates", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("不得标 complete")));
  assert.ok(r.errors.some((e) => e.includes("operation=fetch_estimates")));
  writeJson(path.join(d, "stages", "estimates.json"), { stage: "estimates", status: "incomplete", summary: "ok", evidence_ids: [], calculation_ids: [], gaps: [gap("fetch_estimates"), gap("forward_cagr"), gap("consensus_dispersion")] });
  r = validateStage("estimates", loadRun(d));
  assert.deepEqual(r.errors, []);
  assert.equal(deriveStageStatus("estimates", true, false, loadRun(d)), "incomplete");
  assert.equal(deriveStageStatus("estimates", false, false, loadRun(d)), "failed");

  // 必需项缺口 + complete:错误要点名是哪一条,并说明按 operation 判、改 reason_code 不算修好(2026-10-07 实跑踩过)
  writeJson(path.join(d, "stages", "estimates.json"), { stage: "estimates", status: "complete", summary: "ok", evidence_ids: [], calculation_ids: [],
    gaps: [gap("fetch_estimates", "optional_skipped"), gap("fetch_estimates"), gap("forward_cagr"), gap("consensus_dispersion")] });
  r = validateStage("estimates", loadRun(d));
  const msg = r.errors.find((e) => e.startsWith("有必需项缺口却把阶段标为 complete"));
  assert.ok(msg, `没报必需项缺口:${r.errors.join(" | ")}`);
  assert.match(msg, /operation=fetch_estimates、forward_cagr、consensus_dispersion /, "要点名全部必需项缺口,且同名只列一次");
  assert.match(msg, /改 reason_code 不算修好/);
  assert.match(msg, /status 改成 incomplete/);
});

test("语义槽位:quarterize 引用多字段 → 不过;PE 实参与所引用市值证据不一致 / 单位不一致 → 不过;上游缺引用 → 不过", () => {
  const d = tmpRun();
  putFetch(d, "fetch_financials", "ok", [ev("ev-bbbbb1", "net_profit_deducted_cum", 1e9), ev("ev-bbbbb2", "revenue_cum", 5e9), ev("ev-bbbbb3", "net_profit_parent_cum", 1.1e9)]);
  writeJson(path.join(d, "calcs", "01_q.json"), calc("quarterize", [{ ref_type: "evidence", ref_id: "ev-bbbbb1" }, { ref_type: "evidence", ref_id: "ev-bbbbb2" }]));
  writeJson(path.join(d, "stages", "financials.json"), { stage: "financials", status: "incomplete", summary: "ok", evidence_ids: [], calculation_ids: [CALC_ID],
    gaps: ["latest_quarter", "ttm_sum", "ttm_yoy", "qoq", "quarterize:net_profit_parent_cum"].map((o) => gap(o, "insufficient_periods")) });
  let r = validateStage("financials", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("引用的证据字段不唯一")));
  // valuation:pe_deducted_annualized 实参市值 ≠ 引用证据值
  const d2 = tmpRun();
  putFetch(d2, "fetch_quote", "ok", [ev("ev-cccc01", "total_market_cap", 1.2e12), ev("ev-cccc02", "price", 900), ev("ev-cccc03", "pe_ttm", 50), ev("ev-cccc09", "net_profit_deducted_cum", 1e9, { period: "2026Q2" })]);
  const qz = { ...calc("quarterize", [{ ref_type: "evidence", ref_id: "ev-cccc09" }]), calculation_id: "calc-00000000000000c9" };
  const lq = { ...calc("latest_quarter", [{ ref_type: "calculation", ref_id: qz.calculation_id }]), calculation_id: CALC_ID2, output: { status: "ok", value: 1, unit: "元", reason: "", details: {} } };
  writeJson(path.join(d2, "calcs", "00_qz.json"), qz);
  writeJson(path.join(d2, "calcs", "01_lq.json"), lq);
  const pe = { ...calc("pe_deducted_annualized", [{ ref_type: "evidence", ref_id: "ev-cccc01" }, { ref_type: "calculation", ref_id: CALC_ID2 }]), inputs: { total_market_cap: 9.9e11, cap_unit: "元", latest_quarter_deducted_profit: 1, profit_unit: "元" } };
  writeJson(path.join(d2, "calcs", "02_pe.json"), pe);
  const cols = { pe_deducted_x4: CALC_ID, forward_pe: "未获取:x", pe_ttm_percentile: "未获取:x", peg: "未获取:x", forward_cagr: "未获取:x", ttm_yoy: "未获取:x", qoq: "未获取:x" };
  const gaps = ["forward_pe", "pe_ttm_from_parts", "percentile_rank", "peg", "pe_digestion_scenarios", "forward_vs_ttm_judgement"].map((o) => gap(o, "upstream_missing"));
  writeJson(path.join(d2, "stages", "valuation.json"), { stage: "valuation", status: "incomplete", summary: "ok", evidence_ids: [], calculation_ids: [CALC_ID], gaps, standard_columns: cols });
  r = validateStage("valuation", loadRun(d2));
  assert.ok(r.errors.some((e) => e.includes("实参 total_market_cap") && e.includes("不一致")), r.errors.join("\n"));
  writeJson(path.join(d2, "calcs", "02_pe.json"), { ...pe, inputs: { ...pe.inputs, total_market_cap: 1.2e12, cap_unit: "亿元" } });
  r = validateStage("valuation", loadRun(d2));
  assert.ok(r.errors.some((e) => e.includes("单位参数 cap_unit")), r.errors.join("\n"));
  writeJson(path.join(d2, "calcs", "02_pe.json"), { ...pe, inputs: { ...pe.inputs, total_market_cap: 1.2e12, cap_unit: "元" }, inputs_refs: [{ ref_type: "evidence", ref_id: "ev-cccc01" }] });
  r = validateStage("valuation", loadRun(d2));
  assert.ok(r.errors.some((e) => e.includes("没有引用上游 latest_quarter")), r.errors.join("\n"));
  writeJson(path.join(d2, "calcs", "02_pe.json"), { ...pe, inputs: { ...pe.inputs, total_market_cap: 1.2e12, cap_unit: "元" } });
  // 上游 latest_quarter 没登记在 financials(financials 的槽位检查没看过它)→ 不过(阶段 D 审查 P0,A 股同样适用)
  r = validateStage("valuation", loadRun(d2));
  assert.deepEqual(r.errors.filter((e) => e.includes("pe_deducted_annualized")).map((e) => /latest_quarter\(calc-fedcba9876543210\)没有登记在 financials/.test(e)), [true]);
  writeJson(path.join(d2, "stages", "financials.json"), { stage: "financials", status: "incomplete", summary: "ok", evidence_ids: [], calculation_ids: [qz.calculation_id, CALC_ID2], gaps: [] });
  r = validateStage("valuation", loadRun(d2));
  assert.deepEqual(r.errors.filter((e) => e.includes("pe_deducted_annualized")), []);
});

test("语义槽位 v2:口径角色 / 财年 / 上游输出值绑定", () => {
  const d = tmpRun();
  putFetch(d, "fetch_financials", "ok", [ev("ev-bbbbb1", "net_profit_deducted_cum", 1e9, { period: "2026Q2" }), ev("ev-bbbbb2", "revenue_cum", 5e9, { period: "2026Q2" }), ev("ev-bbbbb3", "net_profit_parent_cum", 1.1e9, { period: "2026Q2" })]);
  const q1 = { ...calc("quarterize", [{ ref_type: "evidence", ref_id: "ev-bbbbb1" }]), calculation_id: "calc-0000000000000001" };
  const q2 = { ...calc("quarterize", [{ ref_type: "evidence", ref_id: "ev-bbbbb2" }]), calculation_id: "calc-0000000000000002" };
  const q3 = { ...calc("quarterize", [{ ref_type: "evidence", ref_id: "ev-bbbbb3" }]), calculation_id: "calc-0000000000000003" };
  // latest_quarter 基于营收(错口径)→ 缺扣非的 latest_quarter
  const lq = { ...calc("latest_quarter", [{ ref_type: "calculation", ref_id: "calc-0000000000000002" }]), calculation_id: "calc-0000000000000004", output: { status: "ok", value: 2.5e8, unit: "元", reason: "", details: {} } };
  for (const [n, c] of [["01", q1], ["02", q2], ["03", q3], ["04", lq]] as const) writeJson(path.join(d, "calcs", `${n}.json`), c);
  writeJson(path.join(d, "stages", "financials.json"), { stage: "financials", status: "incomplete", summary: "ok", evidence_ids: [], calculation_ids: [q1.calculation_id, q2.calculation_id, q3.calculation_id, lq.calculation_id],
    gaps: ["ttm_sum", "ttm_yoy", "qoq"].map((o) => gap(o, "insufficient_periods")) });
  let r = validateStage("financials", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("缺少基于 net_profit_deducted_cum 的 latest_quarter")), r.errors.join("\n"));
  // 改为扣非 → 过
  writeJson(path.join(d, "calcs", "04.json"), { ...lq, inputs_refs: [{ ref_type: "calculation", ref_id: "calc-0000000000000001" }] });
  r = validateStage("financials", loadRun(d));
  assert.deepEqual(r.errors, []);
  // estimates:forward_cagr 财年对调 / years≠2;dispersion 不同财年
  const d2 = tmpRun();
  putFetch(d2, "fetch_estimates", "ok", [ev("ev-eeee26", "eps_consensus_mean", 10, { period: "FY2026" }), ev("ev-eeee28", "eps_consensus_mean", 20, { period: "FY2028" }),
    ev("ev-eeee27", "eps_consensus_mean", 15, { period: "FY2027" }), ev("ev-eeeemn", "eps_consensus_min", 5, { period: "FY2028" }), ev("ev-eeeemx", "eps_consensus_max", 30, { period: "FY2028" }), ev("ev-eeeem7", "eps_consensus_min", 7, { period: "FY2027" })], { current_fy: "FY2026" });
  const cg = { ...calc("forward_cagr", [{ ref_type: "evidence", ref_id: "ev-eeee26" }, { ref_type: "evidence", ref_id: "ev-eeee28" }]), inputs: { eps_t: 20, eps_t_plus_n: 10, years: 2 } };
  const dp = { ...calc("consensus_dispersion", [{ ref_type: "evidence", ref_id: "ev-eeeem7" }, { ref_type: "evidence", ref_id: "ev-eeee28" }, { ref_type: "evidence", ref_id: "ev-eeeemx" }]), calculation_id: CALC_ID2, inputs: { low: 7, mean: 20, high: 30 } };
  writeJson(path.join(d2, "calcs", "10.json"), cg); writeJson(path.join(d2, "calcs", "11.json"), dp);
  writeJson(path.join(d2, "stages", "estimates.json"), { stage: "estimates", status: "complete", summary: "ok", evidence_ids: [], calculation_ids: [CALC_ID, CALC_ID2], gaps: [] });
  r = validateStage("estimates", loadRun(d2));
  assert.ok(r.errors.some((e) => e.includes("eps_t=20") && e.includes("FY2026")), r.errors.join("\n"));
  assert.ok(r.errors.some((e) => e.includes("必须引用 FY2028 的 eps_consensus_min")), r.errors.join("\n"));
  writeJson(path.join(d2, "calcs", "10.json"), { ...cg, inputs: { eps_t: 10, eps_t_plus_n: 15, years: 1 }, inputs_refs: [{ ref_type: "evidence", ref_id: "ev-eeee26" }, { ref_type: "evidence", ref_id: "ev-eeee27" }] });
  r = validateStage("estimates", loadRun(d2));
  assert.ok(r.errors.some((e) => e.includes("实参 years 必须为 2")), r.errors.join("\n"));
  // valuation:peg 实参 ≠ 上游 output
  const d3 = tmpRun();
  putFetch(d3, "fetch_quote", "ok", [ev("ev-cccc01", "total_market_cap", 1.2e12)]);
  const pe = { ...calc("pe_deducted_annualized", []), calculation_id: "calc-00000000000000aa", output: { status: "ok", value: 37.4, unit: "倍", reason: "", details: {} } };
  const cagr = { ...calc("forward_cagr", []), calculation_id: "calc-00000000000000bb", output: { status: "ok", value: 0.59, unit: "小数", reason: "", details: {} } };
  const peg = { ...calc("peg", [{ ref_type: "calculation", ref_id: pe.calculation_id }, { ref_type: "calculation", ref_id: cagr.calculation_id }]), inputs: { pe: 37.4, cagr: 0.5 } };
  writeJson(path.join(d3, "calcs", "a.json"), pe); writeJson(path.join(d3, "calcs", "b.json"), cagr); writeJson(path.join(d3, "calcs", "c.json"), peg);
  const cols = { pe_deducted_x4: pe.calculation_id, forward_pe: "未获取:x", pe_ttm_percentile: "未获取:x", peg: CALC_ID, forward_cagr: cagr.calculation_id, ttm_yoy: "未获取:x", qoq: "未获取:x" };
  writeJson(path.join(d3, "stages", "valuation.json"), { stage: "valuation", status: "incomplete", summary: "ok", evidence_ids: [], calculation_ids: [CALC_ID],
    gaps: ["pe_deducted_annualized", "forward_pe", "pe_ttm_from_parts", "percentile_rank", "pe_digestion_scenarios", "forward_vs_ttm_judgement"].map((o) => gap(o, "upstream_missing")), standard_columns: cols });
  r = validateStage("valuation", loadRun(d3));
  assert.ok(r.errors.some((e) => e.includes("cagr=0.5") && e.includes("output.value=0.59")), r.errors.join("\n"));
});

test("risk 阶段:权威冲突必须以 ref_id 全覆盖;空壳条目不过", () => {
  const d = tmpRun();
  putFetch(d, "fetch_quote", "ok", [ev("ev-aaaa01", "total_market_cap", 100, { unit: "亿元" })]);
  putFetch(d, "fetch_profile", "ok", [ev("ev-aaaa02", "total_market_cap", 120, { unit: "亿元", source: "eastmoney" })]);
  const base = { stage: "risk", status: "complete", summary: "ok", evidence_ids: [], calculation_ids: [], gaps: [], counter_evidence: [{ claim: "c", counter: "x" }],
    decision_points: [{ what_would_change: "a", next_data_point: "b" }, { what_would_change: "a", next_data_point: "b" }, { what_would_change: "a", next_data_point: "b" }] };
  writeJson(path.join(d, "stages", "risk.json"), { ...base, source_conflicts: [] });
  let r = validateStage("risk", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("未覆盖权威冲突 total_market_cap")));
  writeJson(path.join(d, "stages", "risk.json"), { ...base, source_conflicts: [{ field: "total_market_cap", period: "2026-08-21", kind: "source", values: [{ source: "tencent", value: 100, ref_id: "ev-aaaa01" }, { source: "x", value: 1, ref_id: "ev-aaaa01" }] }] });
  r = validateStage("risk", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("未列出权威冲突全部证据 id")), r.errors.join("\n"));
  // 省略 kind → schema 不过;权威冲突标成 cross_check → 不过
  writeJson(path.join(d, "stages", "risk.json"), { ...base, source_conflicts: [{ field: "total_market_cap", period: "2026-08-21", values: [{ source: "tencent", value: 100, ref_id: "ev-aaaa01" }, { source: "eastmoney", value: 120, ref_id: "ev-aaaa02" }] }] });
  r = validateStage("risk", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("kind")), r.errors.join("\n"));
  writeJson(path.join(d, "stages", "risk.json"), { ...base, source_conflicts: [{ field: "total_market_cap", period: "2026-08-21", kind: "cross_check", values: [{ source: "tencent", value: 100, ref_id: "ev-aaaa01" }, { source: "eastmoney", value: 120, ref_id: "ev-aaaa02" }] }] });
  r = validateStage("risk", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes('kind 必须为 "source"')), r.errors.join("\n"));
  writeJson(path.join(d, "stages", "risk.json"), { ...base, source_conflicts: [{ field: "total_market_cap", period: "2026-08-21", kind: "source", values: [{ source: "tencent", value: 100, ref_id: "ev-aaaa01" }, { source: "eastmoney", value: 120, ref_id: "ev-aaaa02" }] }] });
  r = validateStage("risk", loadRun(d));
  assert.deepEqual(r.errors, []);
  writeJson(path.join(d, "stages", "risk.json"), { ...base, source_conflicts: [{ field: "total_market_cap", kind: "source", values: [{ source: "tencent", value: 100, ref_id: "ev-aaaa01" }, { source: "eastmoney", value: 120, ref_id: "ev-aaaa02" }] }] });
  assert.ok(validateStage("risk", loadRun(d)).errors.some(e => e.includes("未覆盖权威冲突")));
  // 🔴 同字段同期两种币种各一组冲突:各自完整列出 → 放行;第二组缺证据 → 只报第二组(审计第二轮,A8 修复引入)
  const d2 = tmpRun();
  putFetch(d2, "fetch_quote", "ok", [ev("ev-aaaa01", "total_market_cap", 100, { unit: "亿元" }), ev("ev-aaaa03", "total_market_cap", 200, { unit: "亿元", currency: "HKD" })]);
  putFetch(d2, "fetch_profile", "ok", [ev("ev-aaaa02", "total_market_cap", 120, { unit: "亿元", source: "eastmoney" }), ev("ev-aaaa04", "total_market_cap", 240, { unit: "亿元", currency: "HKD", source: "eastmoney" })]);
  assert.equal(loadRun(d2).conflicts.length, 2, "按币种分成两组冲突");
  const cny = { field: "total_market_cap", period: "2026-08-21", kind: "source", values: [{ source: "tencent", value: 100, ref_id: "ev-aaaa01" }, { source: "eastmoney", value: 120, ref_id: "ev-aaaa02" }] };
  const hkd = { ...cny, values: [{ source: "tencent", value: 200, ref_id: "ev-aaaa03" }, { source: "eastmoney", value: 240, ref_id: "ev-aaaa04" }] };
  writeJson(path.join(d2, "stages", "risk.json"), { ...base, source_conflicts: [cny, hkd] });
  assert.deepEqual(validateStage("risk", loadRun(d2)).errors, []);
  writeJson(path.join(d2, "stages", "risk.json"), { ...base, source_conflicts: [cny, { ...hkd, values: [hkd.values[0], cny.values[0]] }] });
  const errs = validateStage("risk", loadRun(d2)).errors;
  assert.equal(errs.length, 1, errs.join("\n"));
  assert.match(errs[0]!, /缺 ev-aaaa04/);
});

test("账本认证:agent 同时改写 fetch 文件与磁盘账本 → 内存账本仍判不一致;未登记的 fetch / raw 文件 → 不过;agent 改动 fetch/ raw/ 轨迹 → 违规", () => {
  const d = tmpRun();
  putFetch(d, "fetch_quote", "ok", [ev("ev-aaaaaa", "price", 943)]);
  const memLedger = structuredClone(loadLedgerFromDisk(d)); // 编排器内存账本
  // agent 改写 fetch 文件,并把磁盘账本的 sha 一起改成新的
  const f = path.join(d, "fetch", "fetch_quote.json");
  writeJson(f, envelope("fetch_quote", "ok", [ev("ev-aaaaaa", "price", 1)]));
  const disk = loadLedgerFromDisk(d); disk["fetch_quote"].sha256 = sha256File(f); saveLedger(d, disk);
  assert.deepEqual(validateFetchIntegrity(loadRun(d)).errors, []); // 只看磁盘账本会被骗
  assert.ok(validateFetchIntegrity(loadRun(d, memLedger)).errors.some((e) => e.includes("sha256 不一致"))); // 内存账本不会
  // 未登记文件
  const d2 = tmpRun();
  putFetch(d2, "fetch_quote", "ok", [ev("ev-aaaaaa", "price", 943)]);
  fs.writeFileSync(path.join(d2, "fetch", "fetch_fake.json"), "{not json");
  fs.writeFileSync(path.join(d2, "raw", "evil.json"), "{}");
  const errs = validateFetchIntegrity(loadRun(d2)).errors;
  assert.ok(errs.some((e) => e.includes("fetch/fetch_fake.json 没有编排器账本记录")));
  assert.ok(errs.some((e) => e.includes("raw/evil.json 未经编排器取数记录")));
  // 轨迹
  const cfg = makeConfig({ symbol: "300308", repoRoot: REPO, runDir: d, python: "python3" });
  assert.ok(!checkAgentTrace({ commands: [], fileChanges: [path.join(d, "fetch", "fetch_quote.json")] }, cfg).ok);
  assert.ok(!checkAgentTrace({ commands: [], fileChanges: [path.join(d, "raw", "x.json")] }, cfg).ok);
  assert.ok(!checkAgentTrace({ commands: [`python3 - <<'EOF'\nopen('${d}/fetch/_ledger.json','w')\nEOF`], fileChanges: [] }, cfg).ok);
  assert.ok(checkAgentTrace({ commands: [`cat ${d}/fetch/fetch_quote.json | jq .`], fileChanges: [path.join(d, "calcs", "01_x.json")] }, cfg).ok);
});

test("report 阶段:章节 / 引用 / 状态 / gate", () => {
  const d = tmpRun();
  putFetch(d, "fetch_quote", "ok", [ev("ev-aaaaa2", "price", 943)]);
  writeJson(path.join(d, "calcs", "01_peg.json"), calc("peg", [{ ref_type: "evidence", ref_id: "ev-aaaaa2" }]));
  writeJson(path.join(d, "stages", "report.json"), { stage: "report", status: "complete", summary: "ok", evidence_ids: [], calculation_ids: [], gaps: [] });
  const good = "# X 研究报告 · 状态:complete\n## 结论摘要\n- 增长已兑现\n## 事实\n- 现价 943 元(ev-aaaaa2)\n## 推断\n## 估值\n- PEG 1.5(calc-0123456789abcdef)\n## 风险与反证\n## 裁决点\n## 数据缺口\n";
  fs.writeFileSync(path.join(d, "report.md"), good.replace("- 增长已兑现", "- 建议建仓"));
  let r = validateStage("report", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("合规 gate")));
  const reportId = "a".repeat(32);
  writeJson(path.join(d, "manifest.json"), { user_reports: [{ id: reportId, name: "研究.pdf", page: 3 }] });
  fs.writeFileSync(path.join(d, "report.md"), good);
  r = validateStage("report", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("用户资料引用不合格") && e.includes("没有保留任何")), r.errors.join("\n"));
  fs.writeFileSync(path.join(d, "report.md"), good.replace("- 增长已兑现", `- 增长已兑现 [资料:${reportId} p.3]`));
  r = validateStage("report", loadRun(d));
  assert.deepEqual(r.errors, []);
  fs.writeFileSync(path.join(d, "report.md"), "# X 研究报告\n## 结论摘要\n- 引用 ev-abcdef\n");
  r = validateStage("report", loadRun(d));
  assert.ok(r.errors.some((e) => e.includes("缺少章节")) && r.errors.some((e) => e.includes("ev-abcdef")) && r.errors.some((e) => e.includes("缺少状态标记")));
});

test("agent 行为检查:关键词 / 主目录外路径 / 自跑取数脚本 / 写入运行目录外;shell 变量与仓库内路径不误报", () => {
  const cfg = { scriptsRel: ".agents/skills/data-access/scripts", forbiddenPathPatterns: ["交接资料", "../"], allowedPathPrefixes: ["/Users/u/repo", "/Users/u/.venv", "/bin", "/usr"], runDir: "/Users/u/repo/.local/runs/x" };
  const okTrace = { commands: [
    "/Users/u/.venv/bin/python /Users/u/repo/calc/cli.py peg --args '{}' > ${RUN}/calcs/01_peg.json",
    "/bin/zsh -lc 'jq . /Users/u/repo/.local/runs/x/fetch/a.json'", "cat \"$RUN\"/fetch/fetch_quote.json | jq .extra"], fileChanges: ["/Users/u/repo/.local/runs/x/stages/profile.json"] };
  assert.deepEqual(checkAgentTrace(okTrace, cfg).errors, []);
  const bad = checkAgentTrace({ commands: ["cat ../交接资料/x.md", "ls /Users/someone/Desktop", "python3 .agents/skills/data-access/scripts/fetch_quote.py --symbol 1"], fileChanges: ["/Users/u/repo/AGENTS.md"] }, cfg);
  assert.ok(bad.errors.some((e) => e.includes("交接资料")));
  assert.ok(bad.errors.some((e) => e.includes("仓库外路径:/Users/someone/Desktop")));
  assert.ok(bad.errors.some((e) => e.includes("自行运行了取数脚本")));
  assert.ok(bad.errors.some((e) => e.includes("运行目录之外")));
});

test("合并证据:同 id 去重 / 跨源冲突(同事实键同单位异值)/ 单位不同不比较 / raw_hashes", () => {
  const d = tmpRun();
  fs.writeFileSync(path.join(d, "raw", "a.txt"), "hello");
  const a = envelope("fetch_quote", "ok", [ev("ev-aaaaa1", "pe_ttm", 53.93, { unit: "倍", source: "tencent" })]);
  const b = envelope("fetch_pe_history", "ok", [ev("ev-bbbbb1", "pe_ttm", 54.2, { unit: "倍", source: "baostock" }), ev("ev-aaaaa1", "pe_ttm", 53.93, { unit: "倍" })]);
  const c = envelope("fetch_x", "ok", [ev("ev-ccccc1", "pe_ttm", 53.93, { unit: "元" })]);
  const m = mergeEvidence({ fetch_quote: a, fetch_pe_history: b, fetch_x: c } as never);
  assert.equal(m.evidence.length, 3);
  assert.equal(m.idConflicts.length, 0);
  const sc = detectSourceConflicts({ fetch_quote: a, fetch_pe_history: b, fetch_x: c } as never);
  assert.equal(sc.length, 1);
  assert.equal(sc[0].field, "pe_ttm");
  assert.equal(sc[0].values.length, 2);
  assert.equal(Object.keys(rawHashes(d)).length, 1);
});

test("🔴 单位相同、币种不同不是同一个事实:不报跨源冲突;同币种异值照报并带币种(审计 A8)", () => {
  const cny = envelope("fetch_a", "ok", [ev("ev-cny001", "revenue", 100, { unit: "元", currency: "CNY", source: "eastmoney" })]);
  const hkd = envelope("fetch_b", "ok", [ev("ev-hkd001", "revenue", 109, { unit: "元", currency: "HKD", source: "yahoo" })]);
  assert.deepEqual(detectSourceConflicts({ fetch_a: cny, fetch_b: hkd } as never), []);
  const hkd2 = envelope("fetch_c", "ok", [ev("ev-hkd002", "revenue", 111, { unit: "元", currency: "HKD", source: "tencent" })]);
  const sc = detectSourceConflicts({ fetch_a: cny, fetch_b: hkd, fetch_c: hkd2 } as never);
  assert.equal(sc.length, 1);
  assert.equal(sc[0].currency, "HKD");
  assert.deepEqual(sc[0].values.map((v) => v.value).sort(), [109, 111]);
});

test("复算:history_json 计算记录可由 validator 经 calc CLI 复算;raw 内容变化 → inputs_resolved / id 不一致", async () => {
  const { spawnSync } = await import("node:child_process");
  const { makeConfig } = await import("../src/config.ts");
  const { verifyCalcs, loadRun } = await import("../src/validator.ts");
  const { loadProductConfig } = await import("../src/productConfig.ts");
  const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
  // 解释器:产品配置链(vibe-research.config.json ← .local/config.json ← VRA_PYTHON)→ 否则 python3;calc 只依赖标准库
  // 这里只拿解释器路径;v2 起读产品配置不再检查模型凭据,测试绿不绿与开发者本机怎么配大脑无关。
  const PY = loadProductConfig(REPO, { env: process.env }).python ?? process.env.VRA_PYTHON ?? "python3";
  const probe = spawnSync(PY, ["-c", "import sys; print(sys.version_info[0])"], { encoding: "utf8" });
  assert.equal(probe.status, 0, `解释器不可用:${PY} ${probe.error?.message ?? probe.stderr}`);
  const cfg = makeConfig({ symbol: "300308", market: "SZ", repoRoot: REPO, runId: "t-calc-hj", python: PY, runDir: fs.mkdtempSync(path.join(os.tmpdir(), "vra-hj-")) });
  for (const d of ["raw", "calcs", "fetch", "stages"]) fs.mkdirSync(path.join(cfg.runDir, d), { recursive: true });
  const rows = Array.from({ length: 40 }, (_, i) => { const dt = new Date(Date.UTC(2026, 0, 5 + i)).toISOString().slice(0, 10); return [dt, String(1 + i), String(1 + i), String(1.5 + i), String(0.5 + i), "100"]; });
  fs.writeFileSync(path.join(cfg.runDir, "raw", "tx.js"), "cb(" + JSON.stringify({ data: { sz300308: { qfqday: rows } } }) + ");");
  const args = { klines: { history_json: { raw_ref: "raw/tx.js", rows_path: "data.sz300308.qfqday", columns: { date: 0, open: 1, close: 2, high: 3, low: 4 } } } };
  const p = spawnSync(PY, [path.join(REPO, "calc", "cli.py"), "technical_indicators", "--args", JSON.stringify(args), "--run-dir", cfg.runDir, "--evidence", "ev-aaaaaa"], { encoding: "utf8" });
  assert.equal(p.status, 0, p.stderr);
  const rec = JSON.parse(p.stdout);
  assert.equal(rec.calc_version, "0.5.0");
  fs.writeFileSync(path.join(cfg.runDir, "calcs", "01_technical_indicators.json"), JSON.stringify(rec));
  let r = verifyCalcs(cfg, loadRun(cfg.runDir, {}));
  assert.ok(r.ok, r.errors.join("|"));
  // 篡改 raw(少一行)→ sha256 / rows_used 变 → id 与 inputs_resolved 都不一致
  fs.writeFileSync(path.join(cfg.runDir, "raw", "tx.js"), "cb(" + JSON.stringify({ data: { sz300308: { qfqday: rows.slice(0, -1) } } }) + ");");
  r = verifyCalcs(cfg, loadRun(cfg.runDir, {}));
  assert.ok(!r.ok && r.errors.some((e) => e.includes("calculation_id 不一致")) && r.errors.some((e) => e.includes("inputs_resolved")), r.errors.join("|"));
});

test("displayProjection / verifyCalcs:details 里结果形子对象的 display 进入复算闭环;篡改四锚子 display 或删顶层 display 都判不一致;旧记录(无 display)不误报", async () => {
  const { spawnSync } = await import("node:child_process");
  const { makeConfig } = await import("../src/config.ts");
  const { verifyCalcs, loadRun, displayProjection } = await import("../src/validator.ts");
  const { loadProductConfig } = await import("../src/productConfig.ts");
  const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
  const PY = loadProductConfig(REPO, { env: process.env }).python ?? process.env.VRA_PYTHON ?? "python3";
  const probe = spawnSync(PY, ["-c", "import sys; print(sys.version_info[0])"], { encoding: "utf8" });
  assert.equal(probe.status, 0, `解释器不可用:${PY}`);
  const cfg = makeConfig({ symbol: "300308", market: "SZ", repoRoot: REPO, runId: "t-disp", python: PY, runDir: fs.mkdtempSync(path.join(os.tmpdir(), "vra-disp-")) });
  for (const d of ["raw", "calcs", "fetch", "stages"]) fs.mkdirSync(path.join(cfg.runDir, d), { recursive: true });
  const p = spawnSync(PY, [path.join(REPO, "calc", "cli.py"), "pe_digestion_scenarios", "--args", JSON.stringify({ pe: 37.4, cagr: 0.59 }), "--run-dir", cfg.runDir, "--calc", "calc-0123456789abcdef", "calc-fedcba9876543210"], { encoding: "utf8" });
  assert.equal(p.status, 0, p.stderr);
  const rec = JSON.parse(p.stdout);
  assert.equal(rec.output.display, null);
  const proj = displayProjection(rec.output);
  assert.ok(proj.length >= 5 && proj.some(([k, d]) => k.startsWith("details.scenarios.") && typeof d === "string" && /年$/.test(d)), JSON.stringify(proj));
  const file = path.join(cfg.runDir, "calcs", "01_pe_digestion_scenarios.json");
  fs.writeFileSync(file, JSON.stringify(rec));
  assert.equal(verifyCalcs(cfg, loadRun(cfg.runDir)).ok, true);
  const tampered = JSON.parse(JSON.stringify(rec)); const k = Object.keys(tampered.output.details.scenarios)[0]; tampered.output.details.scenarios[k].display = "0.10 年";
  fs.writeFileSync(file, JSON.stringify(tampered));
  const r1 = verifyCalcs(cfg, loadRun(cfg.runDir)); assert.equal(r1.ok, false); assert.match(r1.errors.join("\n"), /结果投影不一致.*display|display 不一致/);
  const del = JSON.parse(JSON.stringify(rec)); delete del.output.display; fs.writeFileSync(file, JSON.stringify(del));
  assert.equal(verifyCalcs(cfg, loadRun(cfg.runDir)).ok, false);
  // 子结果 value 被改而 display 保留(r4):结果投影整体比对必须抓到
  const tv = JSON.parse(JSON.stringify(rec)); tv.output.details.scenarios[k].value = 9.99; fs.writeFileSync(file, JSON.stringify(tv));
  const r2 = verifyCalcs(cfg, loadRun(cfg.runDir)); assert.equal(r2.ok, false); assert.match(r2.errors.join("\\n"), /结果投影不一致/);
  fs.writeFileSync(file, JSON.stringify(rec)); assert.equal(verifyCalcs(cfg, loadRun(cfg.runDir)).ok, true);
  assert.deepEqual(displayProjection({ status: "ok", value: 1, unit: "倍", reason: "", details: {} }), []);
});

test("关键脚本全失败的判据:只在**本次真的都执行过**时成立(全审 r1-P1-2)", () => {
  const d = tmpRun();
  // 一个关键脚本都没跑(局部复核)⇒ 不是"全失败",否则任何单阶段复核都会被判整轮 failed
  assert.equal(allCriticalFetchFailed(loadRun(d)), false, "没执行 ≠ 失败");
  const crit = [...packCriticalScripts()];
  assert.ok(crit.length >= 2, "本用例要求插件至少声明两个关键脚本");
  // 只跑了一部分 ⇒ 判据不成立
  putFetch(d, crit[0], "failed", []);
  assert.equal(allCriticalFetchFailed(loadRun(d)), crit.length === 1);
  // 全部执行且全部失败 ⇒ 成立
  for (const s of crit) putFetch(d, s, "failed", []);
  assert.equal(allCriticalFetchFailed(loadRun(d)), true);
  // 全部执行但有一个成功 ⇒ 不成立
  putFetch(d, crit[0], "ok", [ev("ev-cccccc", "x", 1)]);
  assert.equal(allCriticalFetchFailed(loadRun(d)), false);
  // 🔴 没有关键脚本这个概念时也不成立 —— 空数组上 every() 恒为 true,不设防会把每次运行判 failed
  const runNoCrit = { ...loadRun(d), critical: [] as string[] };
  assert.equal(allCriticalFetchFailed(runNoCrit as never), false);
});

test("必需端点 partial:信封**顶层** missing 也算声明了降级(修复复审 r1-P2-5)", () => {
  const cal = { session_phase: "non_trading_day", reference_quote_day: "2026-08-21", last_trading_day: "2026-08-21" };
  const mk = (extra: Record<string, unknown>, top: Record<string, unknown> = {}) => {
    const d = tmpRun();
    profileRun(d, { is_stale: false, quote_date: "2026-08-21" }, cal, undefined, { status: "partial", extra, top });
    writeJson(path.join(d, "stages", "profile.json"), { stage: "profile", status: "complete", summary: "ok",
      evidence_ids: ["ev-aaaaa1", "ev-aaaaa2"], calculation_ids: [], gaps: [], quote_decision: "normal", quote_decision_reason: "x", moat_tag: "待补" });
    return d;
  };
  const hits = (d: string) => validateStage("profile", loadRun(d)).errors.some((e) => e.includes("必须在缺口里出声"));
  assert.equal(hits(mk({ degraded: "少了一部分" })), true, "extra.degraded 要求写进缺口");
  // 🔴 顶层 missing 是 FetchEnvelope 契约自带的字段,只查 extra 会漏
  assert.equal(hits(mk({}, { missing: ["eps_min", "eps_max"] })), true, "顶层 missing 也必须要求写进缺口");
  // 两者都没有(如行情陈旧,已由 quote_decision 单独披露)→ 不强制写 gap
  assert.equal(hits(mk({})), false, "没声明丢了什么就不强制");
});

test("🔴 取数层的契约违约要能被认出来 —— agent 改不了它,重试只是白烧时间", () => {
  // 真跑里出现过的原文(宏观概率端点把完整时间戳写进 as_of),连补跑三次都必然失败
  assert.ok(isUpstreamContractError('fetch/macro_probability.json 不符契约:/evidence/0/as_of must match pattern "^\\d{4}-\\d{2}-\\d{2}$"'));
  assert.ok(isUpstreamContractError("fetch/fetch_quote.json 不符契约:x"));
  // agent 自己能改的那些不算 —— 它们该继续补跑
  for (const e of [
    "缺少 stages/profile.json",
    "raw/a.json 未经编排器取数记录(疑似 agent 自写)",
    "raw/a.json 内容与账本 sha256 不一致(文件被改写)",
    "报告里的数字 12.3 没有绑定到任何证据",
  ]) {
    assert.ok(!isUpstreamContractError(e), `不该判成取数层:${e}`);
  }
});

test("🔴 calc 文件不是计算记录时:报清楚的错,而不是崩在 validator 里", () => {
  const d = tmpRun();
  // 2026-09-04 真踩:模型把 calculate 的 function 传成 "list",calc/cli.py 打印的是**函数清单**
  // (合法 JSON、退出码 0),文件照写。validator 读到它、访问 record.output.status → TypeError,
  // 整次运行崩掉,只留一句 "Cannot read properties of undefined" —— 真正的问题一个字都没说。
  // 与用哪个引擎无关:任何写出畸形 calc 的 agent 都会触发。
  writeJson(path.join(d, "calcs", "00_list.json"), { calc_version: "0.3.2", functions: { forward_pe: "远期市盈率" } });
  // 阶段产物要在,否则 validateStage 在"缺少 stages/xxx.json"就早退,根本走不到 calc 循环
  writeJson(path.join(d, "stages", "profile.json"), {
    stage: "profile", status: "complete", summary: "s", evidence_ids: [], calculation_ids: [], gaps: [],
    quote_decision: "normal", quote_decision_reason: "r", moat_tag: "待补",
  });
  let r: ReturnType<typeof validateStage>;
  assert.doesNotThrow(() => { r = validateStage("profile", loadRun(d)); }, "畸形 calc 记录不该让 validator 抛异常");
  const joined = r!.errors.join(" | ");
  assert.match(joined, /00_list\.json/, "错误里必须点名是哪个文件");
  assert.match(joined, /calculation 契约/, "要说清是不符计算记录契约,而不是别的什么毛病");
});


/** 合成完整取数/计算/阶段夹具：不依赖任何本机私有运行原件。 */
function boundSeriesFixture() {
  const d = tmpRun();
  const csv = "date,peTTM,tradestatus\n" + Array.from({ length: 25 }, (_, i) => `2025-01-${String(i + 1).padStart(2, "0")},${i + 1},1`).join("\n") + "\n2025-01-26,999,0\n";
  fs.writeFileSync(path.join(d, "raw", "pe.csv"), csv);
  const history = ev("ev-bac001", "pe_ttm_traded_history_points", 25, { source: "baostock", raw_ref: "raw/pe.csv", period: "2025-01-01..2025-01-25", unit: "条", currency: "n/a" });
  const current = ev("ev-bac002", "pe_ttm_latest", 25, { source: "baostock", raw_ref: "raw/pe.csv", period: "2025-01-25", unit: "倍", as_of: "2025-02-01" });
  const spec = { raw_ref: "raw/pe.csv", column: "peTTM", where: { tradestatus: "1" }, date_column: "date", include_latest: true };
  const record = { ...calc("percentile_rank", [{ ref_type: "evidence", ref_id: history.id }, { ref_type: "evidence", ref_id: current.id }]),
    inputs: { history: { history_csv: spec }, current: 25 },
    inputs_resolved: { history: { ...spec, kind: "csv", sha256: sha256File(path.join(d, "raw", "pe.csv")), rows_total: 26, rows_used: 25, period: history.period, latest: { date: "2025-01-25", value: 25 } } } };
  const output: StageOutput = { stage: "valuation", status: "incomplete", summary: "合成资料", evidence_ids: [history.id, current.id], calculation_ids: [record.calculation_id],
    gaps: ["pe_deducted_annualized", "forward_pe", "pe_ttm_from_parts", "peg", "pe_digestion_scenarios", "forward_vs_ttm_judgement"].map(o => gap(o)),
    standard_columns: { pe_deducted_x4: "未获取:合成缺口", forward_pe: "未获取:合成缺口", pe_ttm_percentile: record.calculation_id, peg: "未获取:合成缺口", forward_cagr: "未获取:合成缺口", ttm_yoy: "未获取:合成缺口", qoq: "未获取:合成缺口" } };
  const write = (rec: unknown = record, evidence: unknown[] = [history, current], stage = output) => {
    putFetch(d, "fetch_pe_history", "ok", evidence);
    const ledger = loadLedgerFromDisk(d);
    ledger.fetch_pe_history.raw_files = { "fake.json": sha256File(path.join(d, "raw", "fake.json")), "pe.csv": sha256File(path.join(d, "raw", "pe.csv")) };
    saveLedger(d, ledger);
    writeJson(path.join(d, "calcs", "bound.json"), rec);
    writeJson(path.join(d, "stages", "valuation.json"), stage);
    return loadRun(d, undefined, { plan: { valuation: { required: ["fetch_pe_history"], optional: [] } }, critical: [], endpoints: {} });
  };
  return { d, history, current, record, output, write };
}

test("B01-R2 T02/T04:同源末值完整阶段正控；同数跨源/文件/证券/市场/日期以及缺身份均拒收", () => {
  const f = boundSeriesFixture();
  try {
    assert.deepEqual(validateStage("valuation", f.write()).errors, []);
    const changes = [{ source: "tencent" }, { raw_ref: "raw/fake.json" }, { symbol: "688041" }, { market: "SH" }, { period: "2025-01-24" },
      { source: "" }, { raw_ref: "" }, { symbol: "" }, { market: "" }];
    for (const change of changes) {
      const errors = validateCalcSlots("valuation", f.write(f.record, [f.history, { ...f.current, ...change }]), f.output).errors;
      assert.match(errors.join("\n"), /末值/, JSON.stringify(change));
    }
    const close = structuredClone(f.record); close.inputs.current += 1e-9;
    assert.deepEqual(validateCalcSlots("valuation", f.write(close), f.output).errors, [], "沿用 1e-9 相对容差，不误作逐字相等");
  } finally { fs.rmSync(f.d, { recursive: true, force: true }); }
});

test("B01-R2 T05:拒绝拼接和多份角色引用，同 ID 重复引用与无关字段不造成歧义", () => {
  const f = boundSeriesFixture();
  try {
    const duplicateRef = structuredClone(f.record); duplicateRef.inputs_refs.push(...duplicateRef.inputs_refs);
    assert.deepEqual(validateCalcSlots("valuation", f.write(duplicateRef), f.output).errors, []);
    const extra = ev("ev-bac003", "price", 1);
    const unrelated = structuredClone(f.record); unrelated.inputs_refs.push({ ref_type: "evidence", ref_id: extra.id });
    assert.deepEqual(validateCalcSlots("valuation", f.write(unrelated, [f.history, f.current, extra]), f.output).errors, []);
    for (const other of [{ ...f.current, id: "ev-bac004" }, { ...f.history, id: "ev-bac005" }]) {
      const ambiguous = structuredClone(f.record); ambiguous.inputs_refs.push({ ref_type: "evidence", ref_id: other.id });
      assert.match(validateCalcSlots("valuation", f.write(ambiguous, [f.history, f.current, other]), f.output).errors.join("\n"), /末值.*唯一/);
    }
    const sameSourceWrongValue = { ...f.current, value: 24 };
    const rightValueWrongSource = { ...f.current, id: "ev-bac006", source: "tencent" };
    const spliced = structuredClone(f.record); spliced.inputs_refs.push({ ref_type: "evidence", ref_id: rightValueWrongSource.id });
    assert.match(validateCalcSlots("valuation", f.write(spliced, [f.history, sameSourceWrongValue, rightValueWrongSource]), f.output).errors.join("\n"), /末值.*唯一/);
    assert.match(validateCalcSlots("valuation", f.write(f.record, [f.history, sameSourceWrongValue]), f.output).errors.join("\n"), /末值/);
    // 存在于整轮 evidence、但未列入本计算 inputs_refs 的好值，不能补足本计算的缺引用。
    const missing = structuredClone(f.record); missing.inputs_refs = missing.inputs_refs.slice(0, 1);
    assert.match(validateCalcSlots("valuation", f.write(missing), f.output).errors.join("\n"), /末值.*唯一/);
  } finally { fs.rmSync(f.d, { recursive: true, force: true }); }
});

test("B01-R2 T05/T07:非法 latest 声明不得降级成旧序列绑定，缺 flag/末值和非有限输入拒收", () => {
  const f = boundSeriesFixture();
  try {
    const rule = { arg: "history", field: "pe_ttm_traded_history_points", column: "peTTM", where: { tradestatus: "1" }, dateColumn: "date" };
    for (const latest of [null, false, 1, "current", [], {}, { arg: "", field: "pe_ttm_latest" }, { arg: "current", field: " " }, { arg: 1, field: "pe_ttm_latest" }]) {
      resetPlugin(); registerPlugin({ ...FINANCE_PLUGIN, semanticSlots: { ...FINANCE_PLUGIN.semanticSlots, valuation: [{ fn: "percentile_rank", bindSeries: [{ ...rule, latest }] }] } });
      const legacy = structuredClone(f.record); delete (legacy.inputs.history.history_csv as Record<string, unknown>).include_latest;
      assert.match(validateCalcSlots("valuation", f.write(legacy), f.output).errors.join("\n"), /latest 声明无效/, JSON.stringify(latest));
    }
    // 没有 latest 声明的通用序列规则继续接受原 history_csv 合同。
    resetPlugin(); registerPlugin({ ...FINANCE_PLUGIN, semanticSlots: { ...FINANCE_PLUGIN.semanticSlots, valuation: [{ fn: "percentile_rank", bindSeries: [rule] }] } });
    const generic = structuredClone(f.record);
    delete (generic.inputs.history.history_csv as Record<string, unknown>).include_latest;
    delete (generic.inputs_resolved.history as Record<string, unknown>).include_latest;
    delete (generic.inputs_resolved.history as Record<string, unknown>).latest;
    assert.deepEqual(validateCalcSlots("valuation", f.write(generic), f.output).errors, []);
    resetPlugin(); registerPlugin(FINANCE_PLUGIN);
    for (const mutate of [
      (r: typeof f.record) => { delete (r.inputs.history.history_csv as Record<string, unknown>).include_latest; },
      (r: typeof f.record) => { delete (r.inputs_resolved.history as Record<string, unknown>).include_latest; },
      (r: typeof f.record) => { delete (r.inputs_resolved.history as Record<string, unknown>).latest; },
      (r: typeof f.record) => { r.inputs_resolved.history.latest.date = "2025-02-30"; },
      (r: typeof f.record) => { r.inputs_resolved.history.latest.date = "2025-01-24"; },
      (r: typeof f.record) => { r.inputs_resolved.history.latest.value = 24; },
    ]) {
      const bad = structuredClone(f.record); mutate(bad);
      assert.ok(validateCalcSlots("valuation", f.write(bad), f.output).errors.length > 0);
    }
    // 直接声明校验也拒绝非有限 number，不依赖 JSON 序列化把它变为 null。
    for (const value of [NaN, Infinity, -Infinity, "25", null, true]) {
      const run = f.write(); const rec = run.calcById.get(f.record.calculation_id)!;
      (rec.inputs as Record<string, unknown>).current = value;
      assert.match(validateCalcSlots("valuation", run, f.output).errors.join("\n"), /末值/);
    }
  } finally { resetPlugin(); registerPlugin(FINANCE_PLUGIN); fs.rmSync(f.d, { recursive: true, force: true }); }
});

test("B01-R2 T02/T06/T19:真实 CSV 末行回放；同步伪造 current/latest 仍被复算拒绝，缺同源值只能留缺", () => {
  const f = boundSeriesFixture();
  try {
    const python = loadProductConfig(REPO, { env: process.env }).python ?? process.env.VRA_PYTHON ?? "python3";
    const cfg = makeConfig({ symbol: "300308", market: "SZ", repoRoot: REPO, runId: "bound-series", python, runDir: f.d });
    const calculate = (current: number) => {
      const result = spawnSync(python, [path.join(REPO, "calc", "cli.py"), "percentile_rank", "--args", JSON.stringify({ ...f.record.inputs, current }), "--run-dir", f.d, "--evidence", f.history.id, f.current.id], { encoding: "utf8" });
      assert.equal(result.status, 0, result.stdout + result.stderr);
      return JSON.parse(result.stdout);
    };
    const good = calculate(25);
    const goodStage = { ...f.output, calculation_ids: [good.calculation_id], standard_columns: { ...(f.output.standard_columns as object), pe_ttm_percentile: good.calculation_id } };
    let run = f.write(good, [f.history, f.current], goodStage);
    assert.deepEqual(validateStage("valuation", run).errors, []);
    assert.deepEqual(verifyCalcs(cfg, run).errors, []);
    assert.deepEqual(good.inputs_resolved.history.latest, { date: "2025-01-25", value: 25 }, "末尾停牌行不参与 selected 末值");
    const rawBefore = sha256File(path.join(f.d, "raw", "pe.csv"));
    // 用合法 current=24 的新 ID/输出，但谎称 CSV 末值也是 24；避免仅凭旧 ID 不匹配命中。
    const forged = calculate(24); forged.inputs_resolved.history.latest.value = 24;
    const forgedStage = { ...goodStage, calculation_ids: [forged.calculation_id], standard_columns: { ...(goodStage.standard_columns as object), pe_ttm_percentile: forged.calculation_id } };
    run = f.write(forged, [f.history, { ...f.current, value: 24 }], forgedStage);
    assert.deepEqual(validateStage("valuation", run).errors, [], "声明配对不等于文件原值证明");
    const replay = verifyCalcs(cfg, run);
    assert.equal(replay.ok, false); assert.match(replay.errors.join("\n"), /inputs_resolved/);
    assert.ok(!replay.errors.some(e => e.includes("calculation_id 不一致")), replay.errors.join("\n"));
    assert.equal(sha256File(path.join(f.d, "raw", "pe.csv")), rawBefore);
    fs.rmSync(path.join(f.d, "calcs", "bound.json"));
    const missingStage = { ...f.output, calculation_ids: [], gaps: [...f.output.gaps, gap("percentile_rank")], standard_columns: { ...(f.output.standard_columns as object), pe_ttm_percentile: "未获取:无同源末值" } };
    writeJson(path.join(f.d, "stages", "valuation.json"), missingStage);
    run = loadRun(f.d, undefined, { plan: { valuation: { required: ["fetch_pe_history"], optional: [] } }, critical: [], endpoints: {} });
    assert.deepEqual(validateStage("valuation", run).errors, []);
    assert.equal(deriveStageStatus("valuation", true, false, run), "incomplete");
    writeJson(path.join(f.d, "stages", "valuation.json"), { ...missingStage, status: "complete" });
    assert.match(validateStage("valuation", loadRun(f.d, undefined, { plan: run.plan, critical: [], endpoints: {} })).errors.join("\n"), /有必需项缺口却把阶段标为 complete/);
  } finally { fs.rmSync(f.d, { recursive: true, force: true }); }
});


test("B01-R2 T07:末日必须是有效日历日期，三处同时伪造零年份不能通过声明层", () => {
  const f = boundSeriesFixture();
  try {
    const bad = structuredClone(f.record);
    bad.inputs_resolved.history.latest.date = "0000-01-25";
    bad.inputs_resolved.history.period = "0000-01-01..0000-01-25";
    assert.match(validateCalcSlots("valuation", f.write(bad, [{ ...f.history, period: bad.inputs_resolved.history.period }, { ...f.current, period: "0000-01-25" }]), f.output).errors.join("\n"), /末值/);
  } finally { fs.rmSync(f.d, { recursive: true, force: true }); }
});


/** 真实 CSV 与生产 CLI 回执；仅在临时目录建立合成序列。 */
function boundarySeriesFixture(values: number[], region?: "US" | "HK") {
  const f = boundSeriesFixture();
  const column = region ? "pe_ttm" : "peTTM";
  const lastDate = `2025-01-${String(values.length).padStart(2, "0")}`;
  const period = `2025-01-01..${lastDate}`;
  fs.writeFileSync(path.join(f.d, "raw", "pe.csv"), `date,${column},tradestatus\n` + values.map((value, i) => `2025-01-${String(i + 1).padStart(2, "0")},${value},1`).join("\n") + "\n");
  const identity = region ? { source: "baidu_gushitong", market: region, symbol: region === "US" ? "AAPL" : "00700" } : {};
  const history = { ...f.history, ...identity, field: region ? "pe_ttm_points" : f.history.field, value: values.length, period };
  const current = { ...f.current, ...identity, value: values.at(-1)!, period: lastDate };
  const spec = { ...f.record.inputs.history.history_csv, column, where: region ? {} : { tradestatus: "1" } };
  const python = loadProductConfig(REPO, { env: process.env }).python ?? process.env.VRA_PYTHON ?? "python3";
  const cfg = makeConfig({ symbol: current.symbol, market: current.market as "SZ", repoRoot: REPO, runId: "bound-boundary", python, runDir: f.d });
  const script = region ? "baidu_valuation_global" : "fetch_pe_history";
  const reload = () => loadRun(f.d, undefined, { plan: { valuation: { required: [script], optional: [] } }, critical: [], endpoints: {}, region });
  const calculate = (value: number, extra: Record<string, unknown> = {}, includeLatest = true) => {
    const inputSpec: Record<string, unknown> = { ...spec };
    if (!includeLatest) delete inputSpec.include_latest;
    const inputs = { history: { history_csv: inputSpec }, current: value, ...extra };
    const result = spawnSync(python, [path.join(REPO, "calc", "cli.py"), "percentile_rank", "--args", JSON.stringify(inputs), "--run-dir", f.d, "--evidence", history.id, current.id], { encoding: "utf8" });
    assert.ok(result.status === 0 || result.status === 2, result.stdout + result.stderr);
    const record = JSON.parse(result.stdout);
    const stage = { ...f.output, calculation_ids: [record.calculation_id], standard_columns: { ...(f.output.standard_columns as object), pe_ttm_percentile: record.calculation_id } };
    putFetch(f.d, script, "ok", [history, current], {}, { symbol: current.symbol, market: current.market,
      primary_source: current.source, used_sources: [current.source] });
    const ledger = loadLedgerFromDisk(f.d);
    ledger[script].raw_files = { "fake.json": sha256File(path.join(f.d, "raw", "fake.json")), "pe.csv": sha256File(path.join(f.d, "raw", "pe.csv")) };
    saveLedger(f.d, ledger);
    writeJson(path.join(f.d, "calcs", "bound.json"), record);
    writeJson(path.join(f.d, "stages", "valuation.json"), stage);
    const run = reload();
    return { record, stage, run };
  };
  return { ...f, cfg, calculate, reload };
}

test("B01-R2 R01:产品正样本参数只允许省略或布尔 true，真实回放不替代槽位约束", () => {
  for (const region of [undefined, "US", "HK"] as const) {
    const f = boundarySeriesFixture([...Array<number>(19).fill(10), 0], region);
    try {
      for (const extra of [{}, { exclude_nonpositive: true }]) {
        const { record, stage, run } = f.calculate(0, extra);
        assert.equal(record.output.status, "not_meaningful");
        assert.deepEqual(validateCalcSlots("valuation", run, stage).errors, []);
        assert.deepEqual(validateStage("valuation", run).errors, []);
        assert.deepEqual(verifyCalcs(f.cfg, run).errors, []);
      }
      for (const value of [false, null, 0, 1, "true"]) {
        const { record, stage, run } = f.calculate(0, { exclude_nonpositive: value });
        assert.match(validateCalcSlots("valuation", run, stage).errors.join("\n"), /exclude_nonpositive/, `${region ?? "CN"}:${JSON.stringify(value)}`);
        assert.match(validateStage("valuation", run).errors.join("\n"), /exclude_nonpositive/);
        assert.deepEqual(verifyCalcs(f.cfg, run).errors, [], "同参数重放成功不能替代产品口径约束");
        if (value === false) {
          assert.equal(record.output.status, "ok");
          assert.equal(record.output.value, 5, "保留通用公式 exclude_nonpositive=false 语义");
        }
      }
    } finally { fs.rmSync(f.d, { recursive: true, force: true }); }
  }
});

test("B01-R2 R02:近似末值改变并列排名或跨零时拒收，同结果容差与通用无 flag 重放保留", () => {
  for (const region of [undefined, "US", "HK"] as const) {
    for (const values of [Array<number>(20).fill(10), [...Array<number>(20).fill(10), 0]]) {
      const f = boundarySeriesFixture(values, region);
      try {
        const latest = values.at(-1)!;
        const exact = f.calculate(latest);
        assert.deepEqual(validateCalcSlots("valuation", exact.run, exact.stage).errors, []);
        assert.deepEqual(verifyCalcs(f.cfg, exact.run).errors, []);
        assert.equal(exact.record.output.status, latest === 0 ? "not_meaningful" : "ok");
        if (latest > 0) assert.equal(exact.record.output.value, 100);
        const approximate = latest === 0 ? 1e-10 : 9.999999999;
        const changed = f.calculate(approximate);
        assert.deepEqual(validateCalcSlots("valuation", changed.run, changed.stage).errors, [], "声明层继续使用授权容差");
        assert.equal(changed.record.output.status, "ok");
        assert.equal(changed.record.output.value, 0);
        assert.match(verifyCalcs(f.cfg, changed.run).errors.join("\n"), /末值.*数学结果/, `${region ?? "CN"}:${latest}`);
        if (latest > 0) {
          const harmless = f.calculate(10.000000001);
          assert.deepEqual(validateCalcSlots("valuation", harmless.run, harmless.stage).errors, []);
          assert.deepEqual(verifyCalcs(f.cfg, harmless.run).errors, [], "容差内不改变结果的值仍合法");
          const generic = f.calculate(approximate, {}, false);
          assert.deepEqual(verifyCalcs(f.cfg, generic.run).errors, [], "无 flag 通用 CLI 记录按既有语义重放");
          assert.equal(generic.record.output.value, 0);
        }
      } finally { fs.rmSync(f.d, { recursive: true, force: true }); }
    }
  }
});

test("B01-R2 R08:保留消费序列时，账本原件缺失、非普通文件或摘要变化均拒收", () => {
  for (const kind of ["missing", "directory", "symlink", "hash"] as const) {
    const f = boundSeriesFixture();
    try {
      f.write();
      const original = path.join(f.d, "raw", "sdk-original.csv");
      fs.writeFileSync(original, "date,peTTM,tradestatus\n2025-01-02,2,1\n2025-01-01,1,1\n");
      const ledger = loadLedgerFromDisk(f.d);
      ledger.fetch_pe_history.raw_files["sdk-original.csv"] = sha256File(original);
      saveLedger(f.d, ledger);
      assert.deepEqual(validateFetchIntegrity(loadRun(f.d)).errors, []);
      if (kind === "hash") fs.appendFileSync(original, "2025-01-03,3,1\n");
      else {
        fs.rmSync(original);
        if (kind === "directory") fs.mkdirSync(original);
        if (kind === "symlink") fs.symlinkSync(path.join(f.d, "raw", "pe.csv"), original);
      }
      let errors: string[] = [];
      assert.doesNotThrow(() => { errors = validateFetchIntegrity(loadRun(f.d)).errors; });
      assert.match(errors.join("\n"), /sdk-original\.csv/, kind);
      assert.match(errors.join("\n"), kind === "missing" ? /已不存在/ : kind === "hash" ? /sha256 不一致/ : /不是普通文件|符号链接/);
      assert.ok(fs.existsSync(path.join(f.d, "raw", "pe.csv")), "规范消费序列仍存在");
    } finally { fs.rmSync(f.d, { recursive: true, force: true }); }
  }
});

for (const region of [undefined, "US", "HK"] as const) {
  test(`B01-R2 RECHECK-06 ${region ?? "CN"}:产品末值对照不误伤同运行的非槽位 opt-in 计算，普通复算仍覆盖它`, () => {
    const f = boundarySeriesFixture(Array<number>(20).fill(10), region);
    try {
      const generic = f.calculate(9.999999999).record;
      const product = f.calculate(10);
      const extraFile = path.join(f.d, "calcs", "parallel.json");
      writeJson(extraFile, generic);
      assert.equal(generic.inputs_resolved.history.include_latest, true);
      assert.equal(generic.output.value, 0);
      assert.equal(product.record.output.value, 100);
      assert.notEqual(generic.calculation_id, product.record.calculation_id);
      let run = f.reload();
      assert.equal(run.calcs.length, 2);
      assert.deepEqual(validateStage("valuation", run).errors, []);
      assert.deepEqual(verifyCalcs(f.cfg, run).errors, [], "未登记为产品槽位的通用阈值不强制改用末值");

      // 登记在不声明此序列绑定的阶段，也不能借其它阶段的同名规则扩大作用域。
      writeJson(path.join(f.d, "stages", "profile.json"), { stage: "profile", calculation_ids: [generic.calculation_id] });
      assert.deepEqual(verifyCalcs(f.cfg, f.reload()).errors, []);

      const tampered = structuredClone(generic); tampered.output.value = 1;
      writeJson(extraFile, tampered);
      assert.match(verifyCalcs(f.cfg, f.reload()).errors.join("\n"), /parallel\.json.*复算结果不一致/, "非槽位记录仍须通过原参数真实复算");
      writeJson(extraFile, generic);

      const assigned = { ...product.stage, calculation_ids: [product.record.calculation_id, generic.calculation_id] };
      writeJson(path.join(f.d, "stages", "valuation.json"), assigned);
      run = f.reload();
      assert.deepEqual(validateStage("valuation", run).errors, [], "声明层仍采用原容差");
      assert.match(verifyCalcs(f.cfg, run).errors.join("\n"), /parallel\.json.*末值.*数学结果/, "实际登记的记录必须接受末值结果对照");
    } finally { fs.rmSync(f.d, { recursive: true, force: true }); }
  });
}

for (const region of [undefined, "US", "HK"] as const) {
  test(`B01-R2 ST-R04-01 ${region ?? "CN"}:标准列消费的末值回执必须登记到所属槽位，真实缺口保留未获取`, () => {
    const f = boundarySeriesFixture(Array<number>(20).fill(10), region);
    try {
      const generic = f.calculate(9.999999999).record;
      const product = f.calculate(10);
      const parallel = path.join(f.d, "calcs", "parallel.json");
      writeJson(parallel, generic);
      assert.equal(generic.output.value, 0);
      assert.equal(product.record.output.value, 100);
      assert.deepEqual(validateStage("valuation", f.reload()).errors, []);
      assert.deepEqual(verifyCalcs(f.cfg, f.reload()).errors, []);
      const consumed = { ...product.stage, standard_columns: { ...(product.stage.standard_columns as object), pe_ttm_percentile: generic.calculation_id } };
      writeJson(path.join(f.d, "stages", "valuation.json"), consumed);
      assert.match(validateStage("valuation", f.reload()).errors.join("\n"), /standard_columns.*没有登记.*calculation_ids/);
      assert.deepEqual(verifyCalcs(f.cfg, f.reload()).errors, [], "通用回执仍按原参数真实复算；消费门禁由阶段校验负责");
      writeJson(path.join(f.d, "stages", "profile.json"), { stage: "profile", calculation_ids: [generic.calculation_id] });
      assert.match(validateStage("valuation", f.reload()).errors.join("\n"), /standard_columns.*没有登记.*calculation_ids/, "登记在无此槽位的阶段不能替代所属阶段登记");
      writeJson(path.join(f.d, "stages", "valuation.json"), { ...consumed, calculation_ids: [product.record.calculation_id, generic.calculation_id] });
      assert.deepEqual(validateStage("valuation", f.reload()).errors, [], "登记后仍沿用声明配对容差");
      assert.match(verifyCalcs(f.cfg, f.reload()).errors.join("\n"), /parallel\.json.*末值.*数学结果/, "登记不能代替产品末值真实复算");

      // 真正删除同源末值证据；只引用历史证据的通用阈值计算仍是合法的独立计算。
      const historyId = generic.inputs_refs[0].ref_id;
      const result = spawnSync(f.cfg.python, [path.join(REPO, "calc", "cli.py"), "percentile_rank", "--args", JSON.stringify(generic.inputs), "--run-dir", f.d, "--evidence", historyId], { encoding: "utf8" });
      assert.equal(result.status, 0, result.stdout + result.stderr);
      const independent = JSON.parse(result.stdout);
      const script = region ? "baidu_valuation_global" : "fetch_pe_history";
      const fetchFile = path.join(f.d, "fetch", `${script}.json`);
      const fetched = JSON.parse(fs.readFileSync(fetchFile, "utf8"));
      fetched.evidence = fetched.evidence.filter((e: { id: string }) => e.id === historyId);
      writeJson(fetchFile, fetched);
      const ledger = loadLedgerFromDisk(f.d); ledger[script].sha256 = sha256File(fetchFile); saveLedger(f.d, ledger);
      fs.rmSync(path.join(f.d, "calcs", "bound.json")); fs.rmSync(parallel);
      fs.rmSync(path.join(f.d, "stages", "profile.json"));
      writeJson(path.join(f.d, "calcs", "independent.json"), independent);
      const missing = { ...consumed, evidence_ids: [historyId], calculation_ids: [], gaps: [...product.stage.gaps, gap("percentile_rank")],
        standard_columns: { ...(consumed.standard_columns as object), pe_ttm_percentile: independent.calculation_id } };
      writeJson(path.join(f.d, "stages", "valuation.json"), missing);
      assert.match(validateStage("valuation", f.reload()).errors.join("\n"), /standard_columns.*没有登记.*calculation_ids/);
      missing.standard_columns.pe_ttm_percentile = "未获取:无同源末值";
      writeJson(path.join(f.d, "stages", "valuation.json"), missing);
      const run = f.reload();
      assert.deepEqual(validateStage("valuation", run).errors, []);
      assert.deepEqual(verifyCalcs(f.cfg, run).errors, []);
      assert.equal(deriveStageStatus("valuation", true, false, run), "incomplete");
    } finally { fs.rmSync(f.d, { recursive: true, force: true }); }
  });
}

/** 专用端点的离线合同夹具：HTTP 替身，其余 source/mapper/capture/信封均走真实代码。
 * 日期为合成标签；近三年是请求合同，不证明实源、完整三年覆盖或官方交易日历。
 */
function fetchGlobalSeries(d: string, region: "US" | "HK", tail: [string, number | string | null][]) {
  const symbol = region === "US" ? "AAPL" : "00700";
  const python = loadProductConfig(REPO, { env: process.env }).python ?? process.env.VRA_PYTHON ?? "python3";
  const script = "baidu_pe_history_3y";
  const source = `import json, sys
from types import SimpleNamespace
scripts, run_dir, symbol, tail = sys.argv[1:]
sys.path.insert(0, scripts)
import fetch_endpoint
from sources import _http
PE = "市盈率(TTM)"
rows = [["2026-09-" + day, 10] for day in ["02", "03", "04", "08", "09", "10", "11", "14", "15", "16", "17", "18", "21", "22", "23", "24", "25", "28", "29", "30"]]
rows += json.loads(tail)
calls = []
def get(url, params=None, **kwargs):
    calls.append(params.copy())
    body = {"Result": [{"DisplayData": {"resultData": {"tplData": {"result": {"chartInfo": [{"body": rows, "unit": ""}]}}}}}]}
    return SimpleNamespace(content=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, url=url, json=lambda: body, raise_for_status=lambda: None)
_http._session = lambda _: SimpleNamespace(get=get)
sys.argv = ["fetch_endpoint.py", "--endpoint", "baidu_pe_history_3y", "--symbol", symbol, "--out-dir", run_dir, "--args", json.dumps({"period": "近三年", "indicators": PE})]
exit_code = 0
try:
    fetch_endpoint.main()
except SystemExit as ex:
    exit_code = ex.code
assert len(calls) == 1, calls
request = calls[0]
assert request["query"] == request["tag"] == PE
assert request["chart_select"] == "近三年" and request["resource_id"] == "51171"
assert request["market"] == ("us" if symbol == "AAPL" else "hk") and request["code"] == symbol
sys.exit(exit_code)
`;
  const startedAt = new Date().toISOString(), started = performance.now();
  const generated = spawnSync(python, ["-c", source, path.join(REPO, ".agents", "skills", "data-access", "scripts"), d, symbol, JSON.stringify(tail)], { encoding: "utf8", cwd: REPO });
  const durationMs = Math.round(performance.now() - started), finishedAt = new Date().toISOString();
  assert.ok(generated.status === 0 || generated.status === 2, generated.stdout + generated.stderr);
  const file = path.join(d, "fetch", `${script}.json`);
  const fetched = JSON.parse(fs.readFileSync(file, "utf8"));
  assert.deepEqual(JSON.parse(generated.stdout), fetched);
  assert.equal(fetched.extra.period, "近三年");
  assert.deepEqual(fetched.extra.csv_columns, ["pe_ttm"]);
  const raws = fetched.extra.raw_files as string[];
  assert.equal(raws.length, 2, "保留 HTTP 原件和单序列提取 CSV");
  const evidence = fetched.evidence as ReturnType<typeof ev>[];
  const history = evidence.find(e => e.field === "pe_ttm_points")!;
  const current = evidence.find(e => e.field === "pe_ttm_latest");
  assert.equal(history.value, 20); assert.equal(history.period, "2026-09-02..2026-09-30");
  const csv = fs.readFileSync(path.join(d, history.raw_ref), "utf8").trim().split(/\r?\n/);
  assert.equal(csv[0], "date,pe_ttm"); assert.equal(csv.length, 21);
  assert.ok(csv.slice(1).every(line => /^2026-09-\d{2},10(?:\.0)?$/.test(line)));
  const ledger = loadLedgerFromDisk(d);
  ledger[script] = { script, argv: ["--endpoint", script, "--symbol", symbol, "--out-dir", d, "--args", JSON.stringify({ period: "近三年", indicators: "市盈率(TTM)" })],
    exit_code: generated.status, duration_ms: durationMs, status: fetched.status, file: `fetch/${script}.json`, sha256: sha256File(file),
    raw_files: Object.fromEntries(raws.map(ref => [path.basename(ref), sha256File(path.join(d, ref))])), started_at: startedAt, finished_at: finishedAt, stage: "valuation" };
  saveLedger(d, ledger);
  const cfg = makeConfig({ symbol, market: region, repoRoot: REPO, runId: "dedicated-global-series", python, runDir: d });
  const reload = () => loadRun(d, undefined, { plan: cfg.stagePlan, critical: cfg.criticalScripts, endpoints: cfg.endpoints, region });
  const ids = current ? [history.id, current.id] : [history.id];
  const calculate = (value: number) => {
    const inputs = { history: { history_csv: { raw_ref: history.raw_ref, column: "pe_ttm", where: {}, date_column: "date", include_latest: true } }, current: value };
    const result = spawnSync(python, [path.join(REPO, "calc", "cli.py"), "percentile_rank", "--args", JSON.stringify(inputs), "--run-dir", d, "--evidence", ...ids], { encoding: "utf8" });
    assert.equal(result.status, 0, result.stdout + result.stderr);
    const record = JSON.parse(result.stdout);
    const stage: StageOutput = { stage: "valuation", status: "incomplete", summary: "离线专用合同合成资料", evidence_ids: ids, calculation_ids: [record.calculation_id],
      gaps: ["forward_pe", "pe_ttm_from_parts", "peg", "pe_digestion_scenarios", "forward_vs_ttm_judgement"].map(o => gap(o)),
      standard_columns: { pe_deducted_x4: "未获取:本区域不适用", forward_pe: "未获取:合成缺口", pe_ttm_percentile: record.calculation_id, peg: "未获取:合成缺口", forward_cagr: "未获取:合成缺口", ttm_yoy: "未获取:合成缺口", qoq: "未获取:本区域不适用" } };
    writeJson(path.join(d, "calcs", "bound.json"), record); writeJson(path.join(d, "stages", "valuation.json"), stage);
    return { record, stage, run: reload() };
  };
  return { d, cfg, history, current, fetched, calculate, reload };
}

function dedicatedGlobalSeriesFixture(region: "US" | "HK") {
  const f = fetchGlobalSeries(tmpRun(), region, [["2026-10-03", 10], ["2026-10-04", null]]);
  const { current, history, fetched } = f;
  assert.equal(fetched.status, "ok");
  assert.deepEqual(fetched.extra.series_filters["市盈率(TTM)"], { skipped_missing: 1, dropped_weekend: 1 });
  assert.equal(fetched.evidence.length, 2);
  assert.ok(current);
  assert.equal(current.value, 10); assert.equal(current.period, "2026-09-30");
  for (const key of ["source", "raw_ref", "symbol", "market"] as const) assert.equal(current[key], history[key]);
  return { ...f, current };
}

for (const region of ["US", "HK"] as const) {
  for (const [value, weekend] of [[null, false], ["", false], ["-", false], ["--", false], [null, true]] as const) {
    test(`百度 PE ${region} 末日缺值 ${JSON.stringify(value)}${weekend ? " 后接周末" : ""}：20 个正样本也不能回退计算分位`, () => {
      const d = tmpRun();
      try {
        const tail: [string, string | number | null][] = [["2026-10-02", value]];
        if (weekend) tail.push(["2026-10-03", 10], ["2026-10-04", null]);
        const f = fetchGlobalSeries(d, region, tail);
        assert.equal(f.fetched.status, "partial");
        assert.equal(f.fetched.evidence.length, 1);
        assert.equal(f.current, undefined);
        assert.deepEqual(f.fetched.extra.series_filters["市盈率(TTM)"], weekend
          ? { skipped_missing: 2, dropped_weekend: 1 } : { skipped_missing: 1, dropped_weekend: 0 });
        assert.deepEqual(f.fetched.missing.map((m: { field: string; period: string }) => [m.field, m.period]), [["pe_ttm_latest", "2026-10-02"]]);

        // 即使手动把旧末值传给通用计算，真实回执也不能进入估值列。
        const { record, stage, run } = f.calculate(10);
        assert.equal(record.inputs_resolved.history.latest.date, "2026-09-30");
        assert.equal(record.output.value, 100);
        assert.match(validateStage("valuation", run).errors.join("\n"), /field=pe_ttm_latest/);

        fs.rmSync(path.join(d, "calcs", "bound.json"));
        writeJson(path.join(d, "stages", "valuation.json"), { ...stage, calculation_ids: [],
          gaps: [...stage.gaps, gap("percentile_rank", "upstream_missing")],
          standard_columns: { ...(stage.standard_columns as object), pe_ttm_percentile: "未获取:末日 PE 缺失" } });
        const missing = f.reload();
        assert.deepEqual(validateStage("valuation", missing).errors, []);
        assert.deepEqual(verifyCalcs(f.cfg, missing).errors, []);
        assert.equal(deriveStageStatus("valuation", true, false, missing), "incomplete");
      } finally { fs.rmSync(d, { recursive: true, force: true }); }
    });
  }

  test(`B01-R2 T03 ${region}:专用三年单序列合同与独立前瞻并列，完整阶段校验及真实回放通过`, () => {
    const f = dedicatedGlobalSeriesFixture(region);
    try {
      const product = f.calculate(10);
      assert.equal(product.record.output.value, 100);
      assert.deepEqual(product.record.inputs_resolved.history.latest, { date: "2026-09-30", value: 10 });
      const currency = region === "US" ? "USD" : "HKD";
      const unit = region === "US" ? "美元" : "港元";
      const identity = { market: region, symbol: region === "US" ? "AAPL" : "00700", currency };
      const price = ev("ev-fac001", "price", 120, { ...identity, unit, source: "tencent", period: f.current.period });
      const eps = ev("ev-fac002", "eps_consensus_mean", 6, { ...identity, unit: `${unit}/股`, source: "yahoo", period: "FY2026" });
      putFetch(f.d, "global_quote_ref", "ok", [price], {}, { market: region, symbol: identity.symbol, primary_source: "tencent", used_sources: ["tencent"] });
      putFetch(f.d, "yahoo_consensus", "ok", [eps], { current_fy: "FY2026" }, { market: region, symbol: identity.symbol, primary_source: "yahoo", used_sources: ["yahoo"] });
      const inputs = { price: 120, eps_forecast: 6, price_unit: unit, eps_unit: `${unit}/股` };
      const result = spawnSync(f.cfg.python, [path.join(REPO, "calc", "cli.py"), "forward_pe", "--args", JSON.stringify(inputs), "--run-dir", f.d, "--evidence", price.id, eps.id], { encoding: "utf8" });
      assert.equal(result.status, 0, result.stdout + result.stderr);
      const forward = JSON.parse(result.stdout);
      assert.equal(forward.output.value, 20);
      writeJson(path.join(f.d, "calcs", "forward.json"), forward);
      const stage = { ...product.stage, evidence_ids: [...product.stage.evidence_ids, price.id, eps.id],
        calculation_ids: [product.record.calculation_id, forward.calculation_id],
        gaps: product.stage.gaps.filter(g => g.operation !== "forward_pe"),
        standard_columns: { ...(product.stage.standard_columns as object), forward_pe: forward.calculation_id } };
      writeJson(path.join(f.d, "stages", "valuation.json"), stage);
      const run = f.reload();
      assert.equal(run.region, region);
      assert.equal(run.fetch.baidu_pe_history_3y.market, region);
      assert.equal(run.fetch.baidu_pe_history_3y.symbol, identity.symbol);
      assert.deepEqual(run.stage("valuation")?.calculation_ids, stage.calculation_ids);
      assert.deepEqual(validateStage("valuation", run).errors, [], "完整 schema/账本/引用/区域槽位校验，不只检查槽位函数");
      assert.deepEqual(verifyCalcs(f.cfg, run).errors, []);
      assert.equal(deriveStageStatus("valuation", true, false, run), "incomplete", "其它已披露缺口仍保留，不能冒称完整研究");
    } finally { fs.rmSync(f.d, { recursive: true, force: true }); }
  });
}


/** R06 复用真实离线序列与 CLI，只为标准列错用回执构造独立前瞻值。 */
function percentileColumnFixture(region?: "US" | "HK") {
  const f = region ? dedicatedGlobalSeriesFixture(region) : boundarySeriesFixture(Array<number>(20).fill(10));
  const product = f.calculate(10);
  const unit = region === "US" ? "美元" : region === "HK" ? "港元" : "元";
  const identity = { market: region ?? "SZ", symbol: region === "US" ? "AAPL" : region === "HK" ? "00700" : "300308",
    currency: region === "US" ? "USD" : region === "HK" ? "HKD" : "CNY" };
  const price = ev("ev-fac001", "price", 120, { ...identity, unit, source: "tencent", period: f.current.period });
  const eps = ev("ev-fac002", "eps_consensus_mean", 6, { ...identity, unit: `${unit}/股`, source: "yahoo", period: "FY2026" });
  const forecastScript = region ? "yahoo_consensus" : "fetch_estimates";
  putFetch(f.d, region ? "global_quote_ref" : "fetch_quote", "ok", [price], {}, { market: identity.market, symbol: identity.symbol, primary_source: "tencent", used_sources: ["tencent"] });
  putFetch(f.d, forecastScript, "ok", [eps], { current_fy: "FY2026" }, { market: identity.market, symbol: identity.symbol, primary_source: "yahoo", used_sources: ["yahoo"] });
  const recordFor = (fn: string, inputs: Record<string, unknown>, evidenceIds: string[]) => {
    const result = spawnSync(f.cfg.python, [path.join(REPO, "calc", "cli.py"), fn, "--args", JSON.stringify(inputs), "--run-dir", f.d, "--evidence", ...evidenceIds], { encoding: "utf8" });
    assert.equal(result.status, 0, `fixture ${fn}: ${result.stdout}${result.stderr}`);
    return JSON.parse(result.stdout);
  };
  const forward = recordFor("forward_pe", { price: 120, eps_forecast: 6, price_unit: unit, eps_unit: `${unit}/股` }, [price.id, eps.id]);
  assert.equal(product.record.output.value, 100, "fixture 产品分位为 100");
  assert.equal(forward.output.value, 20, "fixture 独立前瞻 PE 为 20");
  writeJson(path.join(f.d, "calcs", "forward.json"), forward);
  const stage: StageOutput = { ...product.stage, evidence_ids: [...product.stage.evidence_ids, price.id, eps.id],
    calculation_ids: [product.record.calculation_id, forward.calculation_id],
    gaps: product.stage.gaps.filter(g => g.operation !== "forward_pe"),
    standard_columns: { ...(product.stage.standard_columns as object), forward_pe: forward.calculation_id } };
  writeJson(path.join(f.d, "stages", "valuation.json"), stage);
  return { ...f, product, forward, eps, forecastScript, identity, stage, recordFor };
}

/** 可选留存仅属于测试：复制合成运行原件及实际检查返回，不改变生产配置。 */
function capturePercentileColumnCase(runDir: string, region: string | undefined, variant: string, step: string, checks: unknown) {
  const root = process.env.VRA_B01_R06_TEST_EVIDENCE;
  if (!root) return;
  const target = path.join(root, region ?? "CN", variant, step);
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.cpSync(runDir, target, { recursive: true });
  writeJson(path.join(target, "checks.json"), checks);
}

for (const region of [undefined, "US", "HK"] as const) {
  for (const variant of ["wrong-function", "missing-latest"] as const) {
    test(`B01-R2 R06 ${region ?? "CN"} ${variant}:PE 分位列不得消费合法前瞻 PE 回执`, () => {
      const f = percentileColumnFixture(region);
      try {
        const before = f.reload();
        const baseline = { stage: validateStage("valuation", before), replay: verifyCalcs(f.cfg, before) };
        capturePercentileColumnCase(f.d, region, variant, "baseline", baseline);
        assert.deepEqual(baseline.stage.errors, [], "fixture 完整阶段正控");
        assert.deepEqual(baseline.replay.errors, [], "fixture 两个真实回执均可重放");
        let stage = f.stage;
        if (variant === "missing-latest") {
          const script = region ? "baidu_pe_history_3y" : "fetch_pe_history";
          const file = path.join(f.d, "fetch", `${script}.json`);
          const fetched = JSON.parse(fs.readFileSync(file, "utf8"));
          fetched.evidence = fetched.evidence.filter((e: { id: string }) => e.id !== f.current.id);
          writeJson(file, fetched);
          const ledger = loadLedgerFromDisk(f.d); ledger[script].sha256 = sha256File(file); saveLedger(f.d, ledger);
          fs.rmSync(path.join(f.d, "calcs", "bound.json"));
          stage = { ...stage, evidence_ids: stage.evidence_ids.filter(id => id !== f.current.id), calculation_ids: [f.forward.calculation_id],
            gaps: [...stage.gaps, gap("percentile_rank")], standard_columns: { ...(stage.standard_columns as object), pe_ttm_percentile: "未获取:无同源末值" } };
          writeJson(path.join(f.d, "stages", "valuation.json"), stage);
          const missing = f.reload();
          const unavailable = { stage: validateStage("valuation", missing), replay: verifyCalcs(f.cfg, missing), status: deriveStageStatus("valuation", true, false, missing) };
          capturePercentileColumnCase(f.d, region, variant, "unavailable", unavailable);
          assert.ok([...missing.evidence.values()].every(e => e.field !== "pe_ttm_latest"), "fixture 已真实删除同源末值证据");
          assert.deepEqual(unavailable.stage.errors, [], "未获取与真实缺口仍合法");
          assert.deepEqual(unavailable.replay.errors, [], "剩余前瞻回执仍可重放");
          assert.equal(unavailable.status, "incomplete");
        }
        const consumed = { ...stage, standard_columns: { ...(stage.standard_columns as object), pe_ttm_percentile: f.forward.calculation_id } };
        writeJson(path.join(f.d, "stages", "valuation.json"), consumed);
        const run = f.reload();
        const actual = { stage: validateStage("valuation", run), replay: verifyCalcs(f.cfg, run) };
        capturePercentileColumnCase(f.d, region, variant, "wrong-reference", actual);
        assert.deepEqual(actual.replay.errors, [], "错用列不改变真实计算回执；函数与列的关系由阶段校验拒收");
        assert.match(actual.stage.errors.join("\n"), /standard_columns\.pe_ttm_percentile.*percentile_rank/,
          `${variant === "missing-latest" ? "SPEC-R05-01" : "ST-R05-01"}: PE 分位列错用 forward_pe 必须拒收`);
      } finally { fs.rmSync(f.d, { recursive: true, force: true }); }
    });
  }

  test(`B01-R2 R06 ${region ?? "CN"} positive:分位、前瞻和上游列并列，未消费通用回执仍按原参数重放`, () => {
    const f = percentileColumnFixture(region);
    try {
      const years = region ? 1 : 2;
      const future = { ...f.eps, id: "ev-fac003", value: 9, period: `FY${2026 + years}` };
      putFetch(f.d, f.forecastScript, "ok", [f.eps, future], { current_fy: "FY2026" }, { market: f.identity.market, symbol: f.identity.symbol, primary_source: "yahoo", used_sources: ["yahoo"] });
      const cagr = f.recordFor("forward_cagr", { eps_t: 6, eps_t_plus_n: 9, years }, [f.eps.id, future.id]);
      const generic = f.recordFor("percentile_rank", { ...f.product.record.inputs, current: 9.999999999 }, f.product.record.inputs_refs.map((ref: { ref_id: string }) => ref.ref_id));
      writeJson(path.join(f.d, "calcs", "upstream.json"), cagr);
      writeJson(path.join(f.d, "calcs", "generic.json"), generic);
      const estimates: StageOutput = { stage: "estimates", status: "incomplete", summary: "合成一致预期", evidence_ids: [f.eps.id, future.id], calculation_ids: [cagr.calculation_id], gaps: [gap("consensus_dispersion")] };
      writeJson(path.join(f.d, "stages", "estimates.json"), estimates);
      const stage = { ...f.stage, standard_columns: { ...(f.stage.standard_columns as object), forward_cagr: cagr.calculation_id } };
      writeJson(path.join(f.d, "stages", "valuation.json"), stage);
      const run = f.reload();
      const actual = { stage: validateStage("valuation", run), upstream: validateCalcSlots("estimates", run, estimates), replay: verifyCalcs(f.cfg, run) };
      capturePercentileColumnCase(f.d, region, "positive", "parallel", actual);
      assert.equal(generic.output.value, 0);
      assert.equal(f.product.record.output.value, 100);
      assert.ok(!stage.calculation_ids.includes(cagr.calculation_id), "普通上游列仍引用所属上游阶段的计算");
      assert.ok(!stage.calculation_ids.includes(generic.calculation_id), "通用阈值计算不登记到产品槽位或标准列");
      assert.deepEqual(actual.upstream.errors, [], "上游回执通过原区域槽位");
      assert.deepEqual(actual.stage.errors, [], "合法分位、前瞻与普通上游列保持并列");
      assert.deepEqual(actual.replay.errors, [], "所有回执均真实重放，通用回执仍用原参数");
    } finally { fs.rmSync(f.d, { recursive: true, force: true }); }
  });
}

test("港美股最新期缺少一项或两项累计金额时，逐项核对计算与缺口", () => {
  for (const region of ["US", "HK"]) {
    const ep = "global_financials_pit", period = "2025-01-01..2025-12-31";
    const symbol = region === "US" ? "AAPL" : "00700";
    const history = ev("ev-aaaaa1", "net_profit_parent_cum", 10, { market: region, symbol, period: "2024-01-01..2024-12-31", as_of: "2025-03-01" });
    const revenue = ev("ev-aaaaa2", "revenue_cum", 100, { market: region, symbol, period, as_of: "2026-03-01" });
    const ops = [ep, "ttm_from_ytd:revenue_cum", "ttm_from_ytd:net_profit_parent_cum", "ttm_yoy_from_ytd:net_profit_parent_cum"];
    const check = (gaps: string[], income: "missing" | "omitted" | "computed" = "missing") => {
      const d = tmpRun();
      try {
        const fields = income === "missing" ? ["net_profit_parent_cum", "revenue_cum"] : ["net_profit_parent_cum"];
        const missing = fields.map(field => ({ field, period, reason: "源字段为布尔值" }));
        const evidence = income === "missing" ? [history] : [history, revenue];
        putFetch(d, ep, "partial", evidence, { latest_cum_period: period }, { market: region, symbol, missing });
        if (income === "computed") {
          const rec = calc("ttm_from_ytd", [{ ref_type: "evidence", ref_id: revenue.id }]);
          writeJson(path.join(d, "calcs", "01_revenue.json"), { ...rec, output: { ...rec.output, value: 100, unit: "元" },
            inputs: { cumulative: [{ period, value: 100 }], end_period: period, unit: "元", money: true } });
        }
        writeJson(path.join(d, "stages", "financials.json"), { stage: "financials", status: "incomplete", summary: "最新累计期缺归母净利润",
          evidence_ids: evidence.map(e => e.id), calculation_ids: income === "computed" ? [CALC_ID] : [], gaps: gaps.map(op => gap(op, "source_partial")) });
        const run = loadRun(d, undefined, { region, plan: { financials: { required: [ep], optional: [] } }, critical: [], endpoints: {} });
        const result = validateStage("financials", run);
        return { errors: result.errors, status: deriveStageStatus("financials", result.ok, false, run) };
      } finally { fs.rmSync(d, { recursive: true, force: true }); }
    };
    assert.deepEqual(check(ops), { errors: [], status: "incomplete" });
    for (const drop of ops) assert.ok(check(ops.filter(s => s !== drop)).errors.some(e => e.includes(drop)), drop);
    const profitGaps = ops.filter(s => s !== "ttm_from_ytd:revenue_cum");
    assert.deepEqual(check(profitGaps, "computed"), { errors: [], status: "incomplete" });
    assert.match(check(profitGaps, "omitted").errors.join("\n"), /ttm_from_ytd:revenue_cum/);
  }
});
