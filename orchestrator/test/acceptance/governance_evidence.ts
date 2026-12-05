// Run explicitly against the authorized offline samples in the product data root.
import assert from "node:assert/strict";
import test from "node:test";
import path from "node:path";
import fs from "node:fs";
import os from "node:os";
import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";
import type { AddressInfo } from "node:net";
import { createApiServer } from "../../src/api.ts";
import { governanceEvidence } from "../../src/finance/governance_evidence.ts";
import { detectPython } from "../../src/init.ts";
import { fetchEndpoint } from "../../src/service.ts";

const repoRoot = fileURLToPath(new URL("../../../", import.meta.url));
const ctx = { repoRoot, dataRoot: path.join(repoRoot, ".local"), python: detectPython(repoRoot, process.env.VRA_PYTHON) ?? "python3", node: process.execPath };
const posix = { skip: process.platform === "win32" ? "offline ownership reads require POSIX directory descriptors" : false };
const accession = "0002152188-26-000007";
const digest = "2ac0f16ab6661c9ccd85c35f476657b9dbdc4b4109b15607709522e45de92f56";
const noPaths = (value: unknown) => assert.doesNotMatch(JSON.stringify(value), /\/(?:Users|tmp|private)\//);
test("direct view rejects an invalid id and returns an empty list for an uncovered symbol", posix, async () => {
  const signal = new AbortController().signal;
  await assert.rejects(governanceEvidence(ctx, { symbol: "NVDA", evidence_id: "invalid" }, signal), { code: "bad_evidence_id" });
  assert.deepEqual(await governanceEvidence(ctx, { symbol: "AAPL" }, signal), { symbol: "AAPL", status: "empty", items: [], missing: [] });
});

test("governance view over the loopback HTTP API", posix, async t => {
  const token = "governance-local-test-token";
  const server = createApiServer(ctx, { token });
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise<void>((resolve, reject) => server.close(err => err ? reject(err) : resolve())));
  const base = `http://127.0.0.1:${(server.address() as AddressInfo).port}/view/governance_evidence`;
  async function query(symbol: string, id?: string, status = 200) {
    const params = new URLSearchParams({ symbol });
    if (id !== undefined) params.set("evidence_id", id);
    const response = await fetch(`${base}?${params}`, { headers: { Authorization: `Bearer ${token}` } });
    const body = await response.json();
    assert.equal(response.status, status, JSON.stringify(body));
    noPaths(body);
    return body;
  }
  const list = await query("NVDA");
  assert.equal(list.status, "partial");
  assert.deepEqual(list.missing, ["amends_accession_number"]);
  assert.equal(list.items.length, 1);
  const [item] = list.items;
  assert.equal(item.role_director, false);
  assert.equal(item.amends_accession_number, "UNKNOWN");
  assert.equal(item.reporting_owner_cik, "0002152188");
  assert.equal(item.snapshot_version, "v5-2026-11-26");
  assert.equal(item.filing_date, "2026-10-13");
  assert.equal(item.form_type, "4/A");
  const source = await query("NVDA", item.evidence_id);
  assert.equal(source.raw_sha256, digest);
  assert.equal(source.accession_number, accession);
  assert.equal(source.xpath, "/ownershipDocument/reportingOwner[1]");
  assert.equal(source.reporting_owner_name, "Parker Nicholas P.");
  assert.match(source.node_text, /<rptOwnerName>Parker Nicholas P\.<\/rptOwnerName>/);
  assert.match(source.node_text, /<isDirector>0<\/isDirector>/);
  assert.equal(item.evidence_id, "ev-a26458153859");

  const msft = await query("MSFT");
  assert.equal(msft.status, "ok");
  assert.deepEqual(msft.missing, []);
  assert.equal(msft.items.length, 1);
  const [original] = msft.items;
  assert.equal(original.form_type, "4");
  assert.equal(original.filing_date, "2026-09-01");
  assert.equal(original.reporting_owner_cik, "0001513142");
  assert.equal(original.reporting_owner_name, "Nadella Satya");
  assert.equal(original.role_director, true);
  assert.equal(Object.hasOwn(original, "amends_accession_number"), false);
  assert.equal(Object.hasOwn(original, "snapshot_version"), false);
  const msftSource = await query("MSFT", original.evidence_id);
  assert.equal(msftSource.accession_number, "0000789019-26-000157");
  assert.equal(msftSource.xpath, "/ownershipDocument/reportingOwner[1]");
  assert.equal(msftSource.raw_sha256, "c71fd4237b551e70fd8054cfd54b9d101e63d689d0a26b10bb8bd123a0a4c810");
  assert.match(msftSource.node_text, /<rptOwnerName>Nadella Satya<\/rptOwnerName>/);
  assert.match(msftSource.node_text, /<isDirector>1<\/isDirector>/);
  assert.equal((await query("MSFT", item.evidence_id, 400)).error, "evidence_not_found");
  assert.equal((await query("NVDA", original.evidence_id, 400)).error, "evidence_not_found");
  assert.deepEqual(await query("AAPL"), { symbol: "AAPL", status: "empty", items: [], missing: [] });
  assert.equal((await query("AAPL", item.evidence_id, 400)).error, "evidence_not_found");
  assert.equal((await query("NVDA", "invalid", 400)).error, "bad_evidence_id");
  assert.equal((await query("NVDA", "ev-000000000000", 400)).error, "evidence_not_found");

  const cn = await query("688041");
  assert.equal(cn.status, "partial");
  assert.equal(cn.symbol, "688041");
  assert.deepEqual(cn.missing, ["average_price", "per_trade_details"]);
  assert.equal(cn.items.length, 1);
  const [announcement] = cn.items;
  assert.equal(announcement.kind, "cn_ownership_change");
  assert.equal(announcement.stockCode, "688041");
  assert.equal(announcement.secName, "海光信息");
  assert.equal(announcement.announcementId, "1225124326");
  assert.equal(announcement.issuer_announcement_number, "2026-014");
  assert.equal(announcement.disclosure_date, "2026-04-20");
  assert.equal(announcement.disclosure_timezone, "Asia/Shanghai");
  assert.equal(announcement.shareholder_name, "成都蓝海轻舟企业管理合伙企业（有限合伙）");
  assert.equal(announcement.change_direction, "减持");
  assert.equal(announcement.change_method, "大宗交易");
  assert.deepEqual(announcement.change_period, { start: "2026-04-08", end: "2026-04-17" });
  assert.equal(announcement.change_shares, 11_620_000);
  assert.equal(announcement.average_price, "UNKNOWN");
  assert.equal(announcement.per_trade_details, "UNKNOWN");
  assert.deepEqual(await query("688041.SH"), cn);
  const pdfSource = await query("688041", announcement.evidence_id);
  assert.equal(pdfSource.kind, "cn_ownership_change");
  assert.equal(pdfSource.page, 2);
  assert.equal(pdfSource.section, "二、减持计划的实施结果");
  assert.match(pdfSource.source_excerpt, /减持数量\s+11,620,000股/);
  assert.equal(new URL(pdfSource.official_disclosure_url).searchParams.get("announcementId"), "1225124326");
  assert.equal(pdfSource.raw_sha256, "1faea43560fac2d78fc967750a7451b185456899e03572c5dc0c52b72b243a5c");
  assert.deepEqual(await query("688041.SH", announcement.evidence_id), pdfSource);
  for (const emptySymbol of ["688256", "688256.SH"]) {
    assert.deepEqual(await query(emptySymbol), { symbol: "688256", status: "empty", items: [], missing: [] });
    assert.equal((await query(emptySymbol, announcement.evidence_id, 400)).error, "evidence_not_found");
  }
  assert.equal((await query("NVDA", announcement.evidence_id, 400)).error, "evidence_not_found");
  assert.equal((await query("688041", item.evidence_id, 400)).error, "evidence_not_found");

  const hk = await query("01691.HK");
  assert.equal(hk.symbol, "01691.HK");
  assert.equal(hk.status, "ok");
  assert.deepEqual(hk.missing, []);
  assert.equal(hk.items.length, 1);
  const [notification] = hk.items;
  assert.equal(notification.kind, "hk_form3a");
  assert.equal(notification.form_type, "3A");
  assert.equal(notification.serial_number, "DA20240131E00499");
  assert.equal(notification.director_name_zh, "楊現祥");
  assert.equal(notification.event_date, "2024-01-26");
  assert.equal(notification.filing_date, "2024-01-31");
  assert.equal(notification.awareness_date, null);
  assert.equal(notification.shares_involved, 100_000);
  assert.equal(notification.currency, "HKD");
  assert.equal(notification.highest_price_per_share, "1.2800");
  assert.equal(notification.average_price_per_share, "1.2800");
  assert.equal(notification.long_before_shares, 100_000);
  assert.equal(notification.long_before_percent, "0.00");
  assert.equal(notification.long_after_shares, 200_000);
  assert.equal(notification.long_after_percent, "0.01");
  assert.equal(notification.beneficial_long_shares, 200_000);
  assert.deepEqual(notification.short_position, { event: null, before: null, after: null });
  const hkSource = await query("01691.HK", notification.evidence_id);
  assert.equal(hkSource.kind, "hk_form3a");
  assert.equal(hkSource.symbol, "01691.HK");
  assert.deepEqual(hkSource.boxes, [24, 25, 26, 27]);
  assert.match(hkSource.source_excerpt, /Box 24.*On Exchange.*1\.2800/s);
  assert.doesNotMatch(hkSource.source_excerpt, /__VIEWSTATE|<script/i);
  assert.equal(new URL(hkSource.official_disclosure_url).searchParams.get("fn"), notification.serial_number);
  assert.equal(hkSource.raw_sha256, "f3dc8f513be049e9ae1ad50d30aa05ed261a13348f27ca44cb6ce9e2b58faff2");
  for (const alias of ["1691.HK", "hk01691"]) {
    assert.deepEqual(await query(alias), hk);
    assert.deepEqual(await query(alias, notification.evidence_id), hkSource);
  }
  for (const symbol of ["00700.HK", "700.HK", "hk00700"]) {
    assert.deepEqual(await query(symbol), { symbol: "00700.HK", status: "empty", items: [], missing: [] });
    assert.equal((await query(symbol, notification.evidence_id, 400)).error, "evidence_not_found");
  }
  assert.equal((await query("01691.HK", "invalid", 400)).error, "bad_evidence_id");
  for (const [symbol, foreignId] of [
    ["NVDA", notification.evidence_id], ["688041", notification.evidence_id],
    ["01691.HK", item.evidence_id], ["01691.HK", announcement.evidence_id],
  ]) {
    assert.equal((await query(symbol, foreignId, 400)).error, "evidence_not_found");
  }
});

test("service fetchEndpoint reads the authorized export from its custom data root", posix, async t => {
  const dataRoot = fs.mkdtempSync(path.join(os.tmpdir(), "vra-governance-root-"));
  t.after(() => fs.rmSync(dataRoot, { recursive: true, force: true }));
  const relative = `inputs/gve-nvda-form4a-${accession}/${accession}.xml`;
  const bytes = fs.readFileSync(path.join(ctx.dataRoot, relative));
  assert.equal(bytes.length, 4189);
  assert.equal(createHash("sha256").update(bytes).digest("hex"), digest);
  fs.mkdirSync(path.dirname(path.join(dataRoot, relative)), { recursive: true });
  fs.writeFileSync(path.join(dataRoot, relative), bytes);
  const manifest = "inputs/sec-ownership-samples.json";
  fs.copyFileSync(path.join(ctx.dataRoot, manifest), path.join(dataRoot, manifest));
  const customCtx = { ...ctx, dataRoot };
  const result = await fetchEndpoint(customCtx, { endpoint: "gve_us_form4a_offline", symbol: "NVDA", session: "custom-root", refresh: true });
  const envelope = result.envelope as { status: string; errors: unknown[]; evidence: { field: string; value: unknown; raw_ref: string }[] };
  assert.equal(result.exit_code, 2, JSON.stringify(envelope.errors));
  assert.equal(envelope.status, "partial");
  assert.equal(envelope.evidence.length, 5);
  const role = envelope.evidence.find(item => item.field === "role_director")!;
  assert.equal(role.value, false);
  const raw = fs.readFileSync(path.join(dataRoot, result.out_dir, role.raw_ref));
  assert.deepEqual(raw, bytes);
  // Removing only the custom-root input must fail, even though the repository still has its sample.
  fs.unlinkSync(path.join(dataRoot, relative));
  const missing = await fetchEndpoint(customCtx, { endpoint: "gve_us_form4a_offline", symbol: "NVDA", session: "missing-root", refresh: true });
  const failed = missing.envelope as { status: string; evidence: unknown[]; errors: { error: string }[] };
  assert.equal(missing.exit_code, 3);
  assert.equal(failed.status, "failed");
  assert.deepEqual(failed.evidence, []);
  assert.deepEqual(failed.errors.map(error => error.error), ["ValueError: INVALID_SAMPLE"]);
});

test("HK HTTP view distinguishes a damaged original and a verified but unsupported Form 3A", posix, async t => {
  const dataRoot = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "vra-hk-source-")));
  t.after(() => fs.rmSync(dataRoot, { recursive: true, force: true }));
  const manifest = "inputs/hk-ownership-samples.json";
  const sample = "inputs/hkex-01691-DA20240131E00499/DA20240131E00499.html";
  const original = fs.readFileSync(path.join(ctx.dataRoot, sample), "utf8");
  const changed = original.replace(/(<span\b[^>]*\bid="lblDSuppInfo"[^>]*>)\s*(<\/span>)/, "$1Original notification amended$2");
  assert.notEqual(changed, original);
  fs.mkdirSync(path.dirname(path.join(dataRoot, sample)), { recursive: true });
  fs.copyFileSync(path.join(ctx.dataRoot, manifest), path.join(dataRoot, manifest));
  fs.writeFileSync(path.join(dataRoot, sample), changed);

  const token = "governance-local-test-token";
  const server = createApiServer({ ...ctx, dataRoot }, { token });
  await new Promise<void>((resolve, reject) => server.listen(0, "127.0.0.1", resolve).once("error", reject));
  t.after(() => new Promise<void>((resolve, reject) => server.close(error => error ? reject(error) : resolve())));
  const url = `http://127.0.0.1:${(server.address() as AddressInfo).port}/view/governance_evidence?symbol=01691.HK`;
  const request = async (code: string) => {
    const response = await fetch(url, { headers: { Authorization: `Bearer ${token}` } });
    const body = await response.json();
    assert.equal(response.status, 400, JSON.stringify(body));
    assert.equal(body.error, code);
    noPaths(body);
    assert.doesNotMatch(JSON.stringify(body), /traceback_tail/);
  };
  await request("source_unavailable");
  const manifestPath = path.join(dataRoot, manifest);
  const doc = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
  doc.samples["01691"].sha256 = createHash("sha256").update(changed).digest("hex");
  doc.samples["01691"].byte_count = Buffer.byteLength(changed);
  fs.writeFileSync(manifestPath, JSON.stringify(doc));
  await request("invalid_source");
});

const permissionFixture = {
  skip: posix.skip || (process.getuid?.() === 0 ? "write permission fixture requires non-root" : false),
};
for (const [scenario, fetchWritable, errors] of [
  ["raw-only", true, ["ValueError: RAW_WRITE_FAILED"]],
  ["raw-and-envelope", false, ["ValueError: RAW_WRITE_FAILED", "ValueError: ENVELOPE_WRITE_FAILED"]],
] as const) {
  for (const fixture of [
    { market: "CN", symbol: "688041", endpoint: "cninfo_cn_ownership_offline",
      sample: "inputs/cninfo-688041-1225124326/1225124326.PDF", manifest: "inputs/cn-ownership-samples.json" },
    { market: "CN", symbol: "688041.SH", endpoint: "cninfo_cn_ownership_offline",
      sample: "inputs/cninfo-688041-1225124326/1225124326.PDF", manifest: "inputs/cn-ownership-samples.json" },
    { market: "HK", symbol: "hk01691", endpoint: "hkex_hk_form3a_offline",
      sample: "inputs/hkex-01691-DA20240131E00499/DA20240131E00499.html", manifest: "inputs/hk-ownership-samples.json" },
  ]) {
    const { market, symbol, endpoint, sample, manifest } = fixture;
    test(`${market} POST /fetch ${scenario} returns a path-free failed envelope for ${symbol}`, permissionFixture, async t => {
      const dataRoot = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "g05-http-")));
      t.after(() => fs.rmSync(dataRoot, { recursive: true, force: true }));
      fs.mkdirSync(path.dirname(path.join(dataRoot, sample)), { recursive: true });
      fs.copyFileSync(path.join(ctx.dataRoot, sample), path.join(dataRoot, sample));
      fs.copyFileSync(path.join(ctx.dataRoot, manifest), path.join(dataRoot, manifest));

      const session = "ownership-write";
      const runDir = path.join(dataRoot, "mcp", session);
      const rawDir = path.join(runDir, "raw");
      const fetchDir = path.join(runDir, "fetch");
      fs.mkdirSync(rawDir, { recursive: true, mode: 0o700 });
      fs.mkdirSync(fetchDir, { mode: 0o700 });

      const token = "governance-local-test-token";
      const server = createApiServer({ ...ctx, dataRoot }, { token });
      await new Promise<void>((resolve, reject) => server.listen(0, "127.0.0.1", resolve).once("error", reject));
      t.after(() => new Promise<void>((resolve, reject) => server.close(err => err ? reject(err) : resolve())));
      const port = (server.address() as AddressInfo).port;
      try {
        fs.chmodSync(rawDir, 0o500);
        if (!fetchWritable) fs.chmodSync(fetchDir, 0o500);
        assert.throws(() => fs.accessSync(rawDir, fs.constants.W_OK));
        if (fetchWritable) fs.accessSync(fetchDir, fs.constants.W_OK);
        else assert.throws(() => fs.accessSync(fetchDir, fs.constants.W_OK));

        const response = await fetch("http://127.0.0.1:" + port + "/fetch", {
          method: "POST",
          headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" },
          body: JSON.stringify({ endpoint, symbol, session, refresh: true }),
        });
        const text = await response.text();
        const fetched = JSON.parse(text);
        assert.equal(response.status, 200, JSON.stringify({
          http_status: response.status, error: fetched.error,
          fixture_path_in_response: text.includes(dataRoot),
          raw_write_failed_in_response: text.includes("RAW_WRITE_FAILED"),
        }));
        assert.equal(fetched.exit_code, 3);
        assert.equal(fetched.cached, false);
        assert.equal(typeof fetched.stderr_tail, "string");
        assert.ok(!text.includes(dataRoot));
        noPaths(fetched);
        const { envelope } = fetched;
        assert.equal(envelope.status, "failed");
        assert.deepEqual(envelope.evidence, []);
        assert.deepEqual(envelope.extra.raw_files, []);
        assert.equal(Object.hasOwn(envelope.extra, "traceback_tail"), false);
        assert.deepEqual(envelope.errors.map((error: { error: string }) => error.error), errors);
        assert.deepEqual(fs.readdirSync(rawDir), []);
        if (fetchWritable) {
          assert.deepEqual(JSON.parse(fs.readFileSync(path.join(fetchDir, endpoint + ".json"), "utf8")), envelope);
        } else {
          assert.deepEqual(fs.readdirSync(fetchDir), []);
        }
      } finally {
        fs.chmodSync(rawDir, 0o700);
        fs.chmodSync(fetchDir, 0o700);
      }
    });
  }
}
