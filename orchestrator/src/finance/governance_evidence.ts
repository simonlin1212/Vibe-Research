import { execFile } from "node:child_process";
import path from "node:path";
import { fetchEnv } from "../config.ts";
import { safePath, ServiceError, type ServiceContext } from "../service.ts";

const amendmentField = "amends_accession_number";

export async function governanceEvidence(ctx: ServiceContext, query: Record<string, string>, signal: AbortSignal) {
  const symbol = (query.symbol ?? "").trim().toUpperCase();
  const id = query.evidence_id;
  // Align only the maximum length with marketSymbol.ts; this is not its full normalizer.
  if (!/^[A-Z0-9.-]{1,15}$/.test(symbol)) throw new ServiceError("bad_symbol", "标的代码无效");
  if (id !== undefined && !/^ev-[a-f0-9]{12}$/.test(id)) throw new ServiceError("bad_evidence_id", "证据编号无效");
  const cn = /^(\d{6})(?:\.(?:SH|SZ|BJ))?$/.exec(symbol);
  const hk = /^(?:(\d{1,5})\.HK|HK(\d{1,5}))$/.exec(symbol);
  const hkCode = (hk?.[1] ?? hk?.[2])?.padStart(5, "0");
  const canonicalSymbol = hkCode ? hkCode + ".HK" : (cn?.[1] ?? symbol);
  const endpoint = hkCode ? "hkex_hk_form3a_offline" : cn ? "cninfo_cn_ownership_offline" : "gve_us_form4a_offline";
  const manifest = hkCode ? "hk-ownership-samples.json" : cn ? "cn-ownership-samples.json" : "sec-ownership-samples.json";
  const missingId = () => new ServiceError("evidence_not_found", "该标的无此证据");
  const sourceUnavailable = () => new ServiceError("source_unavailable", "离线申报原文未通过核验");
  const invalidSource = () => new ServiceError("invalid_source", "离线治理样本清单或证据不完整");

  // The CLI reads and validates the manifest relative to pinned directory handles.
  // Check the same fixed path under the service data root before delegating.
  try {
    safePath(ctx, "inputs", manifest);
  } catch (error) {
    if (error instanceof ServiceError) throw invalidSource();
    throw error;
  }
  const cli = path.join(ctx.repoRoot, ".agents/skills/data-access/scripts/fetch_endpoint.py");
  const { stdout, exitCode } = await new Promise<{ stdout: string; exitCode: number }>((resolve, reject) => {
    execFile(ctx.python, [cli, "--endpoint", endpoint, "--symbol", hkCode ?? symbol], {
      cwd: ctx.repoRoot, env: fetchEnv({ VRA_DATA_ROOT: path.resolve(ctx.dataRoot), PYTHONDONTWRITEBYTECODE: "1" }),
      signal, timeout: 12_000, maxBuffer: 256 * 1024, encoding: "utf8",
    }, (err, out) => {
      if (!err) resolve({ stdout: out, exitCode: 0 });
      else if (err.code === 2 || err.code === 3) resolve({ stdout: out, exitCode: err.code });
      else reject(sourceUnavailable());
    });
  });
  let doc;
  try {
    doc = JSON.parse(stdout);
  } catch {
    throw invalidSource();
  }
  const matchesSymbol = doc?.symbol === (hkCode ?? canonicalSymbol) || (cn && exitCode === 3 && doc?.symbol === symbol);
  if (!matchesSymbol || !Array.isArray(doc.evidence) || !Array.isArray(doc.missing)
      || !Array.isArray(doc.errors)) throw invalidSource();

  if (exitCode === 3) {
    if (doc.status !== "failed" || doc.evidence.length) throw invalidSource();
    const [failure] = doc.errors;
    const unregistered = failure?.error === "DataNotAvailable: NO_LOCAL_SAMPLE";
    // The overview also queries valid non-US symbols, which this endpoint cannot resolve.
    const outsideMarket = failure?.source === "input" && failure.endpoint === "symbol";
    if (doc.errors.length === 1 && (unregistered || outsideMarket)) {
      if (id !== undefined) throw missingId();
      return { symbol: canonicalSymbol, status: "empty", items: [], missing: [] };
    }
    if (failure?.error === "ValueError: INVALID_SAMPLE_MANIFEST") throw invalidSource();
    if (hkCode && failure?.error === "ValueError: UNSUPPORTED_FORM3A") {
      throw new ServiceError("invalid_source", "这份离线 Form 3A 文档超出当前支持范围");
    }
    throw sourceUnavailable();
  }
  if (doc.errors.length || doc.evidence.some((row: { field?: unknown } | null) => !row || typeof row.field !== "string")) throw invalidSource();
  const fields = new Map<string, { id: string; value: unknown }>(doc.evidence.map((e: { field: string }) => [e.field, e]));
  if (hkCode) {
    const meta = doc.extra;
    const quantity = fields.get("shares_involved");
    const highest = fields.get("highest_price_per_share")?.value;
    const average = fields.get("average_price_per_share")?.value;
    const longBefore = fields.get("long_before_shares")?.value;
    const beforePercent = fields.get("long_before_percent")?.value;
    const longAfter = fields.get("long_after_shares")?.value;
    const afterPercent = fields.get("long_after_percent")?.value;
    const beneficial = fields.get("beneficial_long_shares")?.value;
    const boxed = meta?.boxes;
    const short = meta?.short_position;
    if (exitCode !== 0 || doc.status !== "ok" || doc.primary_source !== "hkex" || doc.missing.length !== 0
        || fields.size !== 8 || doc.evidence.length !== fields.size
        || !quantity || !/^ev-[a-f0-9]{12}$/.test(quantity.id)
        || typeof quantity.value !== "number" || !Number.isSafeInteger(quantity.value) || quantity.value <= 0
        || typeof highest !== "string" || !/^\d+\.\d{4}$/.test(highest)
        || typeof average !== "string" || !/^\d+\.\d{4}$/.test(average)
        || typeof longBefore !== "number" || !Number.isSafeInteger(longBefore) || longBefore < 0
        || typeof longAfter !== "number" || !Number.isSafeInteger(longAfter) || longAfter !== longBefore + quantity.value
        || typeof beforePercent !== "string" || !/^\d{1,3}\.\d{2}$/.test(beforePercent)
        || typeof afterPercent !== "string" || !/^\d{1,3}\.\d{2}$/.test(afterPercent) || beneficial !== longAfter
        || meta?.stock_code !== hkCode || meta.form_type !== "3A"
        || typeof meta.serial_number !== "string" || !/^DA\d{8}[EZ]\d{5}$/.test(meta.serial_number)
        || typeof meta.issuer_name !== "string" || !meta.issuer_name || meta.share_class !== "Ordinary Shares"
        || !Number.isSafeInteger(meta.issued_shares_in_class) || meta.issued_shares_in_class < longAfter
        || typeof meta.director_name !== "string" || !meta.director_name
        || typeof meta.director_name_zh !== "string" || !meta.director_name_zh
        || typeof meta.event_date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(meta.event_date)
        || typeof meta.filing_date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(meta.filing_date)
        || meta.disclosure_timezone !== "Asia/Hong_Kong" || meta.awareness_date !== null
        || meta.event_code !== "1101" || meta.capacity_code !== "2101" || meta.currency !== "HKD"
        || short?.event !== null || short.before !== null || short.after !== null
        || meta.related_interests_note !== "第 28–33 栏本表未列相关权益"
        || !Array.isArray(boxed) || boxed.length !== 4 || ![24, 25, 26, 27].every((box, i) => box === boxed[i])
        || typeof meta.source_excerpt !== "string" || !meta.source_excerpt
        || meta.official_disclosure_url !== "https://di.hkex.com.hk/di/NSForm3A.aspx?fn=" + meta.serial_number + "&lang=EN"
        || typeof meta.raw_sha256 !== "string" || !/^[a-f0-9]{64}$/.test(meta.raw_sha256)) throw invalidSource();

    const kind = "hk_form3a";
    if (id !== undefined) {
      if (id !== quantity.id) throw missingId();
      return { kind, symbol: canonicalSymbol, serial_number: meta.serial_number, boxes: boxed,
        source_excerpt: meta.source_excerpt, official_disclosure_url: meta.official_disclosure_url, raw_sha256: meta.raw_sha256 };
    }
    return { symbol: canonicalSymbol, status: doc.status, missing: doc.missing, items: [{
      kind, evidence_id: quantity.id, stock_code: hkCode, serial_number: meta.serial_number,
      form_type: meta.form_type, issuer_name: meta.issuer_name, share_class: meta.share_class,
      issued_shares_in_class: meta.issued_shares_in_class, director_name: meta.director_name, director_name_zh: meta.director_name_zh,
      event_date: meta.event_date, filing_date: meta.filing_date, disclosure_timezone: meta.disclosure_timezone, awareness_date: null,
      event_code: meta.event_code, capacity_code: meta.capacity_code, shares_involved: quantity.value, currency: meta.currency,
      highest_price_per_share: highest, average_price_per_share: average, long_before_shares: longBefore,
      long_before_percent: beforePercent, long_after_shares: longAfter, long_after_percent: afterPercent,
      beneficial_long_shares: beneficial, short_position: { event: null, before: null, after: null },
      related_interests_note: meta.related_interests_note,
    }] };
  }
  if (cn) {
    const meta = doc.extra;
    const quantity = fields.get("change_shares");
    const shareholder = fields.get("shareholder_name")?.value;
    const direction = fields.get("change_direction")?.value;
    const method = fields.get("change_method")?.value;
    const start = fields.get("change_period_start")?.value;
    const end = fields.get("change_period_end")?.value;
    const averagePrice = fields.get("average_price")?.value;
    const perTradeDetails = fields.get("per_trade_details")?.value;
    if (exitCode !== 2 || doc.status !== "partial" || doc.primary_source !== "cninfo"
        || fields.size !== 8 || doc.evidence.length !== fields.size
        || doc.missing.length !== 2 || doc.missing[0] !== "average_price" || doc.missing[1] !== "per_trade_details"
        || !quantity || !/^ev-[a-f0-9]{12}$/.test(quantity.id)
        || typeof quantity.value !== "number" || !Number.isSafeInteger(quantity.value) || quantity.value <= 0
        || typeof shareholder !== "string" || !shareholder || direction !== "减持" || typeof method !== "string"
        || typeof start !== "string" || typeof end !== "string" || averagePrice !== "UNKNOWN" || perTradeDetails !== "UNKNOWN"
        || meta?.stockCode !== canonicalSymbol || typeof meta.secName !== "string"
        || typeof meta.announcementId !== "string" || typeof meta.issuer_announcement_number !== "string"
        || typeof meta.disclosure_date !== "string" || meta.disclosure_timezone !== "Asia/Shanghai"
        || meta.page !== 2 || meta.section !== "二、减持计划的实施结果"
        || typeof meta.source_excerpt !== "string" || typeof meta.official_disclosure_url !== "string"
        || typeof meta.raw_sha256 !== "string" || !/^[a-f0-9]{64}$/.test(meta.raw_sha256)) throw invalidSource();

    const kind = "cn_ownership_change";
    if (id !== undefined) {
      if (id !== quantity.id) throw missingId();
      return { kind, announcementId: meta.announcementId, page: meta.page, section: meta.section,
        source_excerpt: meta.source_excerpt, official_disclosure_url: meta.official_disclosure_url, raw_sha256: meta.raw_sha256 };
    }
    return { symbol: canonicalSymbol, status: doc.status, missing: doc.missing, items: [{
      kind, evidence_id: quantity.id, stockCode: canonicalSymbol, secName: meta.secName, announcementId: meta.announcementId,
      issuer_announcement_number: meta.issuer_announcement_number, disclosure_date: meta.disclosure_date,
      disclosure_timezone: meta.disclosure_timezone, shareholder_name: shareholder, change_direction: direction,
      change_method: method, change_period: { start, end }, change_shares: quantity.value,
      average_price: averagePrice, per_trade_details: perTradeDetails,
    }] };
  }
  const role = fields.get("role_director");
  const form = fields.get("form")?.value;
  const amendment = fields.get(amendmentField)?.value;
  const meta = doc.extra;
  const validOriginal = form === "4" && exitCode === 0 && doc.status === "ok"
    && doc.missing.length === 0 && !fields.has(amendmentField);
  const validAmendment = form === "4/A" && exitCode === 2 && doc.status === "partial"
    && amendment === "UNKNOWN" && doc.missing.length === 1 && doc.missing[0] === amendmentField;
  if ((!validOriginal && !validAmendment) || !role || typeof role.value !== "boolean"
      || !/^ev-[a-f0-9]{12}$/.test(role.id) || !meta || typeof meta.node_text !== "string") throw invalidSource();

  if (id !== undefined) {
    if (id !== role.id) throw missingId();
    return { accession_number: meta.accession_number, xpath: meta.xpath, reporting_owner_name: fields.get("reporting_owner_name")?.value,
      node_text: meta.node_text, raw_sha256: meta.raw_sha256 };
  }
  return { symbol, status: doc.status, missing: doc.missing, items: [{
    evidence_id: role.id, accession_number: meta.accession_number, filing_date: meta.filing_date,
    form_type: form, reporting_owner_cik: fields.get("reporting_owner_cik")?.value,
    reporting_owner_name: fields.get("reporting_owner_name")?.value, role_director: role.value,
    ...(validAmendment ? { amends_accession_number: amendment } : {}),
    ...(meta.snapshot_version === undefined ? {} : { snapshot_version: meta.snapshot_version }),
    xpath: meta.xpath, metadata_source: meta.metadata_source,
  }] };
}
