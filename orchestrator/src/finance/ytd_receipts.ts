/** 港美股 TTM 交付只使用财务阶段登记且可回查到本轮 PIT 证据的回执。 */
import type { EvidenceItem } from "../merge.ts";

type CalculationLinks = { inputs_refs: readonly { ref_type: string; ref_id: string }[] };
type CalculationReceipt = CalculationLinks & { calculation_id: string | null; inputs: Record<string, unknown> | null };
type PitEvidence = Pick<EvidenceItem, "id" | "field" | "period" | "value" | "unit">;
type PitFetch = { status?: string; evidence?: readonly PitEvidence[]; extra?: Record<string, unknown> };

const CUMULATIVE_FIELDS = new Set(["revenue_cum", "net_profit_parent_cum", "eps_basic_cum"]);

export function isYtdCalculation(fn: string | undefined): boolean {
  return fn === "ttm_from_ytd" || fn === "ttm_yoy_from_ytd";
}

export function listedCalculationIds(ids: unknown): string[] {
  return Array.isArray(ids) ? ids.filter((id): id is string => typeof id === "string") : [];
}

export function upstreamCalculationIds(c: CalculationLinks | undefined): string[] {
  if (!Array.isArray(c?.inputs_refs)) return [];
  return c.inputs_refs.flatMap(r => r?.ref_type === "calculation" && typeof r.ref_id === "string" ? [r.ref_id] : []);
}

/** 包含根和全部上游；重复引用、缺记录与环不会中断追溯。 */
export function calculationLineage(roots: Iterable<string>, byId: ReadonlyMap<string, CalculationLinks>): Set<string> {
  const ids = new Set(roots);
  for (const id of ids) for (const up of upstreamCalculationIds(byId.get(id))) ids.add(up);
  return ids;
}

export function ytdReceiptProblem(c: CalculationReceipt, pit: PitFetch | null | undefined, registered: ReadonlySet<string>, requiredField?: string): string | null {
  const evidence = pit?.evidence ?? [];
  const announced = pit?.extra?.latest_cum_period;
  const end = c.inputs?.end_period;
  if (typeof announced === "string" && announced && end !== announced) {
    return `截止期必须为最新累计期 ${announced}，该期缺值时写字段缺口`;
  }
  if (!c.calculation_id || !registered.has(c.calculation_id)) return "没有登记在 financials 阶段的 calculation_ids";
  const byId = new Map(evidence.map(e => [e.id, e]));
  const refs = (Array.isArray(c.inputs_refs) ? c.inputs_refs : [])
    .filter(r => r?.ref_type === "evidence").map(r => byId.get(r.ref_id));
  if (pit?.status === "failed" || !refs.length || refs.some(e => !e)) return "必须引用本轮 global_financials_pit 的累计证据";
  const rows = refs.filter((e): e is PitEvidence => e !== undefined);
  const field = rows[0].field;
  if (!CUMULATIVE_FIELDS.has(field) || rows.some(e => e.field !== field) || (requiredField && field !== requiredField)) {
    return requiredField ? `只能引用同一字段 ${requiredField} 的累计证据` : "必须引用同一字段的累计证据，不能使用单季值或混用字段";
  }
  // 仅旧信封没有公告期时，沿用该字段在本轮 PIT 里可核对的最新一期。
  const latest = typeof announced === "string" && announced ? announced : evidence
    .filter(e => e.field === field).map(e => e.period)
    .sort((a, b) => a.slice(-10).localeCompare(b.slice(-10)) || a.localeCompare(b)).at(-1);
  if (end !== latest) return `截止期必须为最新累计期 ${latest}，该期缺值时写字段缺口`;
  const items = c.inputs?.cumulative;
  if (!Array.isArray(items) || !items.length) return "cumulative 必须是非空列表";
  if (!items.some(it => it?.period === end)) return `cumulative 缺少最新累计期 ${latest}`;
  for (const it of items) {
    const hits = rows.filter(e => e.period === it?.period && typeof e.value === "number" && Number.isFinite(e.value) && e.value === it?.value);
    if (!hits.length) return `cumulative 的 ${String(it?.period)} 在所引 ${field} 证据中找不到同期同值的一项`;
    if (!hits.some(e => e.unit === c.inputs?.unit)) return `cumulative 的 ${String(it?.period)} 单位与所引 ${field} 证据不一致`;
  }
  return null;
}
