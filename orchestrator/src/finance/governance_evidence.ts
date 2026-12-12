import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import path from "node:path";
import { fetchEnv } from "../config.ts";
import type { EvidenceItem, FetchEnvelope } from "../merge.ts";
import { safePath, ServiceError, type ServiceContext } from "../service.ts";

const amendmentField = "amends_accession_number";
const missingAmendment = "amendment_filing";
const pairedSymbol = "NVDA";
const secEndpoint = "gve_us_form4a_offline";

const accessionPattern = /^\d{10}-\d{2}-\d{6}$/;
const datePattern = /^\d{4}-\d{2}-\d{2}$/;
const ownerPath = "/ownershipDocument/reportingOwner[1]";
const transactionPath = "/ownershipDocument/nonDerivativeTable/nonDerivativeTransaction[1]";

function objectRecord(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined;
}

function secEvidenceIdsMatch(doc: FetchEnvelope): boolean {
  if (doc.script !== secEndpoint || doc.market !== "US") return false;
  const ids = new Set<string>();
  for (const row of doc.evidence) {
    if (row.symbol !== doc.symbol || row.market !== doc.market || row.endpoint !== "read_sample"
        || (row.source !== "sec" && row.source !== "gve_v5_ro") || typeof row.period !== "string"
        || typeof row.record_key !== "string" || !row.record_key || ids.has(row.id)) return false;
    // Keep in sync with the deterministic filing evidence produced by common.evidence.
    const key = [doc.script, row.source, row.endpoint, row.symbol, row.field, row.period, row.record_key].join("|");
    if (row.id !== "ev-" + createHash("sha1").update(key, "utf8").digest("hex").slice(0, 12)) return false;
    ids.add(row.id);
  }
  return true;
}

function filingStatusMatches(doc: FetchEnvelope & { missing: unknown[] }, exitCode: number, missing?: string) {
  if (missing === undefined) return exitCode === 0 && doc.status === "ok" && doc.missing.length === 0;
  return exitCode === 2 && doc.status === "partial" && doc.missing.length === 1 && doc.missing[0] === missing;
}

function secFilingFields(evidence: EvidenceItem[], accession: string, filed: string, invalidSource: () => ServiceError) {
  const fields = new Map(evidence.map(row => [row.field, row]));
  const form = fields.get("form");
  const role = fields.get("role_director");
  const owner = fields.get("reporting_owner_cik");
  const name = fields.get("reporting_owner_name");
  const shares = fields.get("transaction_shares");
  const amendment = fields.get(amendmentField);
  if (!form || (form.value !== "4" && form.value !== "4/A") || form.record_key !== accession
      || typeof owner?.value !== "string" || !/^\d{10}$/.test(owner.value)
      || typeof name?.value !== "string" || !name.value.trim() || typeof role?.value !== "boolean") throw invalidSource();

  const ownerKey = accession + "|" + owner.value;
  if ([role, owner, name].some(row => row.record_key !== ownerKey)
      || evidence.length !== fields.size || fields.size !== 4 + Number(!!shares) + Number(!!amendment)
      || evidence.some(row => row.as_of !== filed || (row.field !== "transaction_shares" && row.period !== filed))
      || (form.value === "4/A") !== (amendment !== undefined)) throw invalidSource();

  let amends: string | undefined;
  if (amendment) {
    if (amendment.record_key !== accession || typeof amendment.value !== "string") throw invalidSource();
    amends = amendment.value;
  }

  return { form: form.value, evidenceId: role.id, isDirector: role.value, ownerCik: owner.value, ownerName: name.value, shares, amends };
}

function transactionProofMatches(
  proof: Record<string, unknown>,
  original: Record<string, unknown> | undefined,
  amendment: Record<string, unknown> | undefined,
): boolean {
  const transaction = objectRecord(proof.matching_transaction);
  if (!transaction || !original || !amendment) return false;
  const fields = ["security_title", "transaction_date", "transaction_code", "direction", "ownership", "price_per_share"];
  if (fields.some(field => transaction[field] !== original[field] || transaction[field] !== amendment[field])) return false;
  const price = transaction.price_per_share;
  if (transaction.security_title !== "Common Stock" || transaction.transaction_code !== "A"
      || transaction.direction !== "A" || transaction.ownership !== "D"
      || typeof price !== "string" || price.trim() !== price || !/^\+?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)$/.test(price)) return false;

  const correction = objectRecord(proof.share_correction);
  const acquired = objectRecord(correction?.acquired);
  const following = objectRecord(correction?.following_transaction);
  const originalShares = original.transaction_shares;
  const amendedShares = amendment.transaction_shares;
  const before = following?.original;
  const after = following?.amended;
  return typeof originalShares === "number" && typeof amendedShares === "number" && originalShares !== amendedShares
    && acquired?.original === originalShares && acquired?.amended === amendedShares
    && typeof before === "number" && Number.isSafeInteger(before) && before >= 0
    && typeof after === "number" && Number.isSafeInteger(after) && after >= 0
    && before === original.shares_owned_following_transaction && after === amendment.shares_owned_following_transaction
    && before - after === originalShares - amendedShares;
}

function secFilingsView(
  doc: FetchEnvelope & { missing: unknown[] },
  exitCode: number,
  id: string | undefined,
  invalidSource: () => ServiceError,
  missingId: () => ServiceError,
) {
  const metadata = doc.extra.filings;
  const bindings = objectRecord(doc.extra.filing_raw_bindings);
  if (!Array.isArray(metadata) || metadata.length < 2 || !bindings
      || Object.keys(bindings).length !== metadata.length) throw invalidSource();

  type Filing = ReturnType<typeof filingRecord>;
  const filings = new Map<string, Filing>();
  const accessions = new Set<string>();
  const hashes = new Set<string>();
  const refs = new Set<string>();
  const rows = new Map<string, EvidenceItem[]>();
  for (const row of doc.evidence) {
    const accession = typeof row.record_key === "string" ? row.record_key.split("|")[0]! : "";
    if (!accessionPattern.test(accession)) throw invalidSource();
    const filingRows = rows.get(accession) ?? [];
    filingRows.push(row);
    rows.set(accession, filingRows);
  }
  if (rows.size !== metadata.length) throw invalidSource();

  function filingRecord(value: unknown) {
    const meta = objectRecord(value);
    if (!meta) throw invalidSource();
    const { accession_number: accession, filing_date: filed, raw_ref: ref, raw_sha256: hash,
      source, xpath, node_text, metadata_source, snapshot_version, transaction_xpath, transaction_node_text } = meta;
    if (typeof accession !== "string" || !accessionPattern.test(accession) || accessions.has(accession)
        || typeof filed !== "string" || !datePattern.test(filed)
        || (source !== "sec" && source !== "gve_v5_ro") || (ref !== null && (typeof ref !== "string" || refs.has(ref)))
        || typeof hash !== "string" || !/^[a-f0-9]{64}$/.test(hash) || hashes.has(hash)
        || xpath !== ownerPath || typeof node_text !== "string" || !node_text
        || typeof metadata_source !== "string" || !metadata_source
        || (snapshot_version !== undefined && typeof snapshot_version !== "string")) throw invalidSource();
    const receipt = objectRecord(bindings?.[accession]);
    const evidence = rows.get(accession);
    if (!receipt || receipt.sha256 !== hash || receipt.raw_ref !== ref || receipt.source !== source
        || !evidence || evidence.some(row => row.raw_ref !== ref || row.source !== source)) {
      throw invalidSource();
    }
    accessions.add(accession);
    hashes.add(hash);
    if (ref !== null) refs.add(ref);

    const { form, evidenceId, ownerCik, ownerName, isDirector, shares, amends } = secFilingFields(evidence, accession, filed, invalidSource);
    const proof = objectRecord(meta.pairing_evidence);
    const verifiedTransaction = objectRecord(meta.verified_transaction);
    if (amends !== undefined && amends !== "UNKNOWN" ? !proof : meta.pairing_evidence !== undefined) throw invalidSource();
    if (shares ? shares.record_key !== accession || typeof shares.value !== "number"
        || !Number.isSafeInteger(shares.value) || shares.value <= 0 || shares.unit !== "shares"
        || !datePattern.test(shares.period) || transaction_xpath !== transactionPath
        || typeof transaction_node_text !== "string" || !transaction_node_text
        || !verifiedTransaction || verifiedTransaction.transaction_shares !== shares.value
        || verifiedTransaction.transaction_date !== shares.period
      : transaction_xpath !== undefined || transaction_node_text !== undefined
        || meta.verified_transaction !== undefined) throw invalidSource();

    const binding = { accession_number: accession, source, raw_sha256: hash, xpath, metadata_source, filing_date: filed };
    return {
      item: {
        ...binding, evidence_id: evidenceId, form_type: form, reporting_owner_cik: ownerCik,
        reporting_owner_name: ownerName, role_director: isDirector,
        ...(amends === undefined ? {} : { amends_accession_number: amends }),
        ...(proof ? { pairing_evidence: proof } : {}),
        ...(shares ? { transaction_shares: shares.value } : {}),
        ...(snapshot_version === undefined ? {} : { snapshot_version }),
      },
      detail: {
        ...binding, reporting_owner_name: ownerName, node_text,
        ...(shares ? { transaction_xpath, transaction_node_text } : {}),
      },
      transactionDate: shares?.period,
      verifiedTransaction,
    };
  }

  for (const value of metadata) {
    const filing = filingRecord(value);
    filings.set(filing.item.accession_number, filing);
  }
  if (new Set([...filings.values()].map(({ item }) => item.reporting_owner_cik)).size !== 1) throw invalidSource();

  const amendments = [...filings.values()].filter(({ item }) => item.form_type === "4/A");
  let needsOriginal = false;
  for (const { item, transactionDate, verifiedTransaction } of amendments) {
    if (item.amends_accession_number === "UNKNOWN") {
      needsOriginal = true;
      continue;
    }
    if (doc.symbol !== pairedSymbol || filings.size !== 2 || amendments.length !== 1) throw invalidSource();
    const key = item.amends_accession_number;
    const original = typeof key === "string" ? filings.get(key) : undefined;
    const proof = item.pairing_evidence;
    const indexed = objectRecord(proof?.original_filing);
    if (!original || original.item.form_type !== "4" || original.item.source !== "sec"
        || !transactionDate || original.transactionDate !== transactionDate
        || original.item.filing_date >= item.filing_date
        || indexed?.accession_number !== key || indexed?.form !== "4"
        || indexed.filing_date !== original.item.filing_date || indexed.period_of_report !== transactionDate
        || proof?.date_of_original_submission !== original.item.filing_date
        || typeof proof.remarks !== "string" || !proof.remarks
        || proof.sec_index_url !== "https://data.sec.gov/submissions/CIK" + item.reporting_owner_cik + ".json"
        || !transactionProofMatches(proof, original.verifiedTransaction, verifiedTransaction)) {
      throw invalidSource();
    }
  }
  const missing = needsOriginal ? amendmentField
    : doc.symbol === pairedSymbol && amendments.length === 0 ? missingAmendment : undefined;
  if (!filingStatusMatches(doc, exitCode, missing)) throw invalidSource();

  if (id !== undefined) {
    const found = [...filings.values()].find(({ item }) => item.evidence_id === id);
    if (!found) throw missingId();
    return found.detail;
  }
  return { symbol: doc.symbol, status: doc.status, missing: doc.missing, items: [...filings.values()].map(({ item }) => item) };
}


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
  const endpoint = hkCode ? "hkex_hk_form3a_offline" : cn ? "cninfo_cn_ownership_offline" : secEndpoint;
  const manifest = hkCode ? "hk-ownership-samples.json" : cn ? "cn-ownership-samples.json" : "sec-ownership-samples.json";
  const missingId = () => new ServiceError("evidence_not_found", "该标的无此证据");
  const sourceUnavailable = () => new ServiceError("source_unavailable", "离线申报原文未通过核验");
  const invalidSource = () => new ServiceError("invalid_source", "离线治理样本清单或证据不完整");

  if (process.platform === "win32") {
    throw new ServiceError("unsupported_local_platform", "当前系统不支持安全的离线原件读取");
  }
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
    if (failure?.error === "ValueError: UNSUPPORTED_LOCAL_PLATFORM") {
      throw new ServiceError("unsupported_local_platform", "当前系统不支持安全的离线原件读取");
    }
    if (failure?.error === "ValueError: INVALID_SAMPLE_MANIFEST") throw invalidSource();
    if (hkCode && failure?.error === "ValueError: UNSUPPORTED_FORM3A") {
      throw new ServiceError("invalid_source", "这份离线 Form 3A 文档超出当前支持范围");
    }
    throw sourceUnavailable();
  }
  if (doc.errors.length || doc.evidence.some((row: { field?: unknown } | null) => !row || typeof row.field !== "string")) throw invalidSource();
  if (endpoint === secEndpoint) {
    if (!secEvidenceIdsMatch(doc)) throw invalidSource();
    if (doc.extra?.filings !== undefined) return secFilingsView(doc, exitCode, id, invalidSource, missingId);
  }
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
      kind, raw_sha256: meta.raw_sha256, evidence_id: quantity.id, stock_code: hkCode, serial_number: meta.serial_number,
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
      kind, raw_sha256: meta.raw_sha256, evidence_id: quantity.id, stockCode: canonicalSymbol, secName: meta.secName, announcementId: meta.announcementId,
      issuer_announcement_number: meta.issuer_announcement_number, disclosure_date: meta.disclosure_date,
      disclosure_timezone: meta.disclosure_timezone, shareholder_name: shareholder, change_direction: direction,
      change_method: method, change_period: { start, end }, change_shares: quantity.value,
      average_price: averagePrice, per_trade_details: perTradeDetails,
    }] };
  }
  const meta = objectRecord(doc.extra);
  if (!meta || typeof meta.node_text !== "string" || typeof meta.accession_number !== "string"
      || !accessionPattern.test(meta.accession_number) || typeof meta.filing_date !== "string"
      || !datePattern.test(meta.filing_date) || typeof meta.raw_sha256 !== "string"
      || !/^[a-f0-9]{64}$/.test(meta.raw_sha256)) throw invalidSource();
  const { form, evidenceId, isDirector, ownerCik, ownerName, shares, amends } =
    secFilingFields(doc.evidence, meta.accession_number, meta.filing_date, invalidSource);
  const missing = form === "4/A" ? amendmentField : symbol === pairedSymbol ? missingAmendment : undefined;
  if (shares || (form === "4/A" && amends !== "UNKNOWN") || !filingStatusMatches(doc, exitCode, missing)) throw invalidSource();

  if (id !== undefined) {
    if (id !== evidenceId) throw missingId();
    return { accession_number: meta.accession_number, xpath: meta.xpath, reporting_owner_name: ownerName,
      node_text: meta.node_text, raw_sha256: meta.raw_sha256 };
  }
  return { symbol, status: doc.status, missing: doc.missing, items: [{
    evidence_id: evidenceId, raw_sha256: meta.raw_sha256, accession_number: meta.accession_number, filing_date: meta.filing_date,
    form_type: form, reporting_owner_cik: ownerCik, reporting_owner_name: ownerName, role_director: isDirector,
    ...(amends === undefined ? {} : { amends_accession_number: amends }),
    ...(meta.snapshot_version === undefined ? {} : { snapshot_version: meta.snapshot_version }),
    xpath: meta.xpath, metadata_source: meta.metadata_source,
  }] };
}
