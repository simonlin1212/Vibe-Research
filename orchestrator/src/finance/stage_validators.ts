/**
 * 金融包的**阶段专属校验**(Plugin.stageValidators)。
 *
 * 🔴 这两段原本写死在 Core 的 `validator.ts` 里:`if (stage === "profile")` 核报价新鲜度、
 * `if (stage === "risk")` 核权威冲突覆盖与反证引用。它们是彻头彻尾的垂类规则 ——
 * 换个垂类既拿不到自己该有的核验,Core 又会对不存在的阶段名空跑(全审 r4-P2)。
 * ⚠️ 纯净度词表**看不见**这类耦合(英文阶段名 + 英文字段名),所以它在"0 分"下藏了很久。
 */
import { stageSlots } from "../config.ts";
import { referencedIds } from "../gate.ts";
import type { StageValidationContext } from "../plugin.ts";
import type { RunView, Slot } from "../validator.ts";
import { financeQuoteDecision } from "./quote_freshness.ts";
import { identityCheck } from "./identity.ts";
import { inferenceTierErrors } from "./inference_tiers.ts";
import { reportPreludeErrors, reportPreludeForRun } from "./report_prelude.ts";
import { calculationLineage, isYtdCalculation, listedCalculationIds, ytdReceiptProblem } from "./ytd_receipts.ts";

type SourceConflictEntry = { field?: string; period?: string; kind?: string; values?: { ref_id?: string }[] };

/** 单字段最新证据可能早于最新公告的累计期。缺金额时留缺口，不能退到旧期计算。 */
function validateYtdPeriods(ctx: StageValidationContext, ids: unknown): string[] {
  const run = ctx.run as RunView;
  if (!Array.isArray(ids)) return [];
  if (run.region !== "US" && run.region !== "HK") return [];
  const pit = run.fetch.global_financials_pit;
  const errors: string[] = [];
  // 只沿交付用到的计算链回查，Set 去重，也避免循环引用导致死循环。
  // 和报告阶段用同一套核对：这里放过、到报告才拒绝的话，模型那时已经不能补登记，流程就走不完了。
  const registered = new Set(listedCalculationIds(ids));
  for (const id of calculationLineage(registered, run.calcById)) {
    const c = run.calcById.get(id);
    if (!c || !isYtdCalculation(c.function)) continue;
    const problem = ytdReceiptProblem(c, pit, registered);
    if (problem) errors.push(`${c.function}(${id}) ${problem}`);
  }
  const latest = pit?.extra?.latest_cum_period;
  if (typeof latest !== "string" || !latest) return errors;
  // 整个函数都没算时，通用槽位校验不逐字段检查，不能让一个字段的缺口代替另一个。
  if (ctx.stage === "financials" && pit.status === "partial" && Array.isArray(pit.missing)) {
    const missing = (pit.missing as { period?: string; field?: string }[]).filter(m => m?.period === latest);
    const gaps = new Set(Array.isArray(ctx.output.gaps) ? ctx.output.gaps.map(g => g?.operation) : []);
    for (const slot of stageSlots("financials", run.region) as readonly Slot[]) {
      const fields = slot.requiredGroups;
      if (!fields?.some(field => missing.some(m => m.field === field))) continue;
      if (ids.some(id => run.calcById.get(id)?.function === slot.fn)) continue; // 已有回执时由通用槽位校验逐项核对
      for (const field of fields) {
        const op = `${slot.fn}:${field}`;
        if (!gaps.has(op)) errors.push(`最新累计期 ${latest} 未计算 ${op}，请补算或写缺口 operation=${op}`);
      }
    }
  }
  return errors;
}

/** 标准列只消费契约允许的回执，缺值保留「未获取」。 */
function validateValuation(ctx: StageValidationContext): string[] {
  const run = ctx.run as RunView;
  const columns = ctx.output.standard_columns as Record<string, unknown> | undefined;
  const errors: string[] = [];
  const pe = columns?.pe_ttm_percentile;
  if (typeof pe === "string" && pe.startsWith("calc-") && run.calcById.get(pe)?.function !== "percentile_rank") {
    errors.push(`standard_columns.pe_ttm_percentile 引用的 ${pe} 必须是 percentile_rank 计算回执`);
  }
  const yoy = columns?.ttm_yoy;
  if ((run.region === "US" || run.region === "HK") && typeof yoy === "string" && yoy.startsWith("calc-")) {
    const c = run.calcById.get(yoy);
    const registered = new Set(listedCalculationIds(run.stage("financials")?.calculation_ids));
    const problem = c?.function !== "ttm_yoy_from_ytd" || c.output?.status !== "ok" || !Number.isFinite(c.output.value)
      ? "必须引用有效的归母 ttm_yoy_from_ytd 回执"
      : ytdReceiptProblem(c, run.fetch.global_financials_pit, registered, "net_profit_parent_cum");
    if (problem) errors.push(`standard_columns.ttm_yoy (${yoy}) ${problem}，没有可用回执时填「未获取:原因」`);
  }
  return errors;
}

function validateReportYtd(ctx: StageValidationContext, run: RunView, report: string): string[] {
  if (run.region !== "US" && run.region !== "HK") return [];
  const roots = [...referencedIds(report).calculation, ...listedCalculationIds(ctx.output.calculation_ids)];
  const registered = new Set(listedCalculationIds(run.stage("financials")?.calculation_ids));
  const errors: string[] = [];
  for (const id of calculationLineage(roots, run.calcById)) {
    const c = run.calcById.get(id);
    if (!c || !isYtdCalculation(c.function)) continue;
    const problem = ytdReceiptProblem(c, run.fetch.global_financials_pit, registered);
    if (problem) errors.push(`${c.function}(${id}) ${problem}`);
  }
  return errors;
}

/** profile:agent 写的报价判定必须与从证据推导出来的一致(不许自己编一个更好看的) */
function validateProfile(ctx: StageValidationContext): string[] {
  const run = ctx.run as unknown as RunView;
  const errors: string[] = [];
  const d = financeQuoteDecision(run);
  const expected = d.decision === "missing" ? "unknown_unverified" : d.decision;
  if (ctx.output.quote_decision !== expected) {
    errors.push(`quote_decision 应为 ${expected}(${d.reason}),agent 写的是 ${String(ctx.output.quote_decision)}`);
  }
  // 港美股:两个来源的公司名对不上(或缺名称)必须明写缺口,不许当作已核实
  if (run.region !== undefined && run.region !== "CN") {
    const id = identityCheck(run);
    const gaps = (ctx.output.gaps as { operation?: unknown }[] | undefined) ?? [];
    if (!id.ok && !gaps.some((g) => g.operation === "identity_check")) {
      errors.push(`公司身份没核实(${id.reason}):profile 必须写一条 operation=identity_check 的缺口`);
    }
  }
  return errors;
}

/** risk:权威冲突必须逐条被 source_conflicts 覆盖;反证引用的 id 必须真实存在 */
function validateRisk(ctx: StageValidationContext): string[] {
  const errors: string[] = [];
  const listed = (ctx.output.source_conflicts as SourceConflictEntry[] | undefined) ?? [];
  for (const c of ctx.run.conflicts) {
    // 同字段同期可能有好几组冲突(按币种分组后,CNY 一组、HKD 一组):按证据 id 找**覆盖这一组**的那条,
    // 只取第一条会让第二组被误报「缺证据 id」(审计第二轮,A8 修复引入)
    const ids = c.values.map((v) => v.id);
    const coverage = (x: SourceConflictEntry) => { const refs = new Set((x.values ?? []).map((v) => v.ref_id)); return ids.filter((id) => refs.has(id)).length; };
    const same = listed.filter((x) => x.field === c.field && x.period === c.period);
    const entry = same.find((x) => coverage(x) === ids.length) ?? same.sort((a, b) => coverage(b) - coverage(a))[0];
    if (!entry) { errors.push(`risk.source_conflicts 未覆盖权威冲突 ${c.field}@${c.period}(见 conflicts.json)`); continue; }
    if (entry.kind !== "source") errors.push(`risk.source_conflicts ${c.field}@${c.period} 是权威冲突,kind 必须为 "source"(实际 ${String(entry.kind)})`);
    const refs = new Set((entry.values ?? []).map((v) => v.ref_id));
    const missing = c.values.map((v) => v.id).filter((id) => !refs.has(id));
    if (missing.length) errors.push(`risk.source_conflicts ${c.field}@${c.period} 的 values 未列出权威冲突全部证据 id(缺 ${missing.join(",")})`);
  }
  for (const ce of (ctx.output.counter_evidence as { evidence_ids?: string[] }[] | undefined) ?? []) {
    for (const id of ce.evidence_ids ?? []) {
      if (!ctx.run.evidenceIds.has(id) && !ctx.run.calcIds.has(id)) errors.push(`risk.counter_evidence 引用了不存在的 id ${id}`);
    }
  }
  return errors;
}

export const FINANCE_STAGE_VALIDATORS: Record<string, (ctx: StageValidationContext) => string[]> = {
  profile: validateProfile,
  financials: (ctx) => validateYtdPeriods(ctx, ctx.output.calculation_ids),
  valuation: validateValuation,
  risk: validateRisk,
  report: (ctx) => {
    const run = ctx.run as RunView;
    const report = run.report ?? "";
    return [
      ...reportPreludeErrors(report, reportPreludeForRun(run)),
      ...inferenceTierErrors(report),
      ...validateReportYtd(ctx, run, report),
    ];
  },
};
