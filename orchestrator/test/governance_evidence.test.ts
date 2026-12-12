import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import path from "node:path";
import fs from "node:fs";
import os from "node:os";
import { createHash } from "node:crypto";
import type { AddressInfo } from "node:net";
import { fileURLToPath } from "node:url";
import { createApiServer } from "../src/api.ts";
import { governanceEvidence } from "../src/finance/governance_evidence.ts";
import { detectPython } from "../src/init.ts";
import { ServiceError, type ServiceContext } from "../src/service.ts";
import { validateFetchEnvelope } from "../src/schemas.ts";
import { detectSourceConflicts, mergeEvidence, type EvidenceItem, type FetchEnvelope } from "../src/merge.ts";

const repoRoot = fileURLToPath(new URL("../../", import.meta.url));
// The real offline reader requires POSIX directory descriptors.
const posix = { skip: process.platform === "win32" ? "offline ownership reads require POSIX directory descriptors" : false };
const msft = {
  issuer_cik: "0000789019", accession_number: "0000789019-26-000157", form: "4", filing_date: "2026-09-01",
  directory: "sec-form4-msft-0000789019-26-000157", file: "0000789019-26-000157.xml",
  bytes: 8214, sha256: "c71fd4237b551e70fd8054cfd54b9d101e63d689d0a26b10bb8bd123a0a4c810",
  source: "sec", metadata_source: "Fixture manifest",
};
function testPython(root: string) {
  return detectPython(root, process.env.VRA_PYTHON) ?? (process.platform === "win32" ? "python" : "python3");
}
function setup(t: TestContext, manifest?: unknown) {
  const dataRoot = fs.mkdtempSync(path.join(os.tmpdir(), "vra-governance-view-"));
  t.after(() => fs.rmSync(dataRoot, { recursive: true, force: true }));
  fs.mkdirSync(path.join(dataRoot, "inputs"));
  if (manifest !== undefined) {
    fs.writeFileSync(path.join(dataRoot, "inputs/sec-ownership-samples.json"),
      typeof manifest === "string" ? manifest : JSON.stringify({ schema_version: 1, samples: manifest }));
  }
  return { repoRoot, node: process.execPath, python: testPython(repoRoot), dataRoot };
}

async function listen(t: TestContext, ctx: ReturnType<typeof setup>) {
  const token = "governance-view-test-token";
  const server = createApiServer(ctx, { token });
  await new Promise<void>((resolve, reject) => server.listen(0, "127.0.0.1", resolve).once("error", reject));
  t.after(() => new Promise<void>((resolve, reject) => server.close(error => error ? reject(error) : resolve())));
  const base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  return async (route: string, payload?: object) => {
    const response = await fetch(base + route, {
      method: payload ? "POST" : "GET",
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
      body: payload && JSON.stringify(payload),
    });
    const text = await response.text();
    assert.doesNotMatch(text, /\/(?:Users|tmp|private)\//);
    assert.ok(!text.includes(JSON.stringify(ctx.dataRoot).slice(1, -1)));
    return { status: response.status, body: JSON.parse(text) };
  };
}

test("governance tests discover both venv layouts without VRA_PYTHON", t => {
  const previous = process.env.VRA_PYTHON;
  t.after(() => {
    if (previous === undefined) delete process.env.VRA_PYTHON;
    else process.env.VRA_PYTHON = previous;
  });
  delete process.env.VRA_PYTHON;
  const fixture = fs.mkdtempSync(path.join(os.tmpdir(), "vra-governance-python-"));
  t.after(() => fs.rmSync(fixture, { recursive: true, force: true }));
  for (const [layout, directory, executable] of [["posix", "bin", "python"], ["windows", "Scripts", "python.exe"]] as const) {
    const root = path.join(fixture, layout);
    const expected = path.join(root, ".venv", directory, executable);
    fs.mkdirSync(path.dirname(expected), { recursive: true });
    fs.writeFileSync(expected, "");
    assert.equal(testPython(root), expected);
  }
});

for (const symbol of ["ABCDEFGHIJKLM", "ABCDEFGHIJKLMN", "ABCDEFGHIJKLMNO"]) {
  test(`governance view returns empty for an uncovered ${symbol.length}-character symbol`, posix, async t => {
    assert.deepEqual(await governanceEvidence(setup(t, {}), { symbol }, new AbortController().signal),
      { symbol, status: "empty", items: [], missing: [] });
  });
}

for (const symbol of ["ABCDEFGHIJKLMNOP", "AAPL/.."]) {
  test(`governance view rejects invalid symbol ${symbol}`, async t => {
    await assert.rejects(governanceEvidence(setup(t), { symbol }, new AbortController().signal),
      (error: unknown) => error instanceof ServiceError && error.code === "bad_symbol");
  });
}

test("governance view treats a registered missing XML as unavailable", posix, async t => {
  const current = setup(t, { MSFT: msft });
  const signal = new AbortController().signal;
  assert.deepEqual(await governanceEvidence(current, { symbol: "AAPL" }, signal),
    { symbol: "AAPL", status: "empty", items: [], missing: [] });
  await assert.rejects(governanceEvidence(current, { symbol: "MSFT" }, signal), { code: "source_unavailable" });
});

test("governance view reports an invalid sample manifest", posix, async t => {
  await assert.rejects(governanceEvidence(setup(t, "{"), { symbol: "AAPL" }, new AbortController().signal),
    { code: "invalid_source" });
});

test("governance view resolves empty HK aliases and distinguishes an invalid HK manifest", posix, async t => {
  const context = setup(t, {});
  const signal = new AbortController().signal;
  const manifest = path.join(context.dataRoot, "inputs", "hk-ownership-samples.json");
  fs.writeFileSync(manifest, '{"schema_version":1,"samples":{}}');
  for (const symbol of ["00700.HK", "700.HK", "hk00700"]) {
    assert.deepEqual(await governanceEvidence(context, { symbol }, signal),
      { symbol: "00700.HK", status: "empty", items: [], missing: [] });
  }
  fs.writeFileSync(manifest, '{"schema_version":1,"samples":{},"samples":{}}');
  await assert.rejects(governanceEvidence(context, { symbol: "01691.HK" }, signal), { code: "invalid_source" });
});

const entry = JSON.stringify(msft);
for (const [label, malformed] of [
  ["top-level", `{"schema_version":1,"samples":{"MSFT":${entry}},"samples":{}}`],
  ["symbol", `{"schema_version":1,"samples":{"MSFT":${entry},"MSFT":${entry}}}`],
]) {
  test(`governance HTTP rejects a duplicate ${label} key`, posix, async t => {
    const request = await listen(t, setup(t, malformed));
    const rejected = await request("/view/governance_evidence?symbol=MSFT");
    assert.equal(rejected.body.error, "invalid_source");
    assert.equal(rejected.status, 400);
  });
}

test("a valid manifest yields an empty AAPL response on the governance HTTP route", posix, async t => {
  const request = await listen(t, setup(t, { MSFT: msft }));
  assert.deepEqual(await request("/view/governance_evidence?symbol=AAPL"), {
    status: 200, body: { symbol: "AAPL", status: "empty", items: [], missing: [] },
  });
});

test("input directory failures are safe in both complete HTTP responses", posix, async t => {
  const ctx = setup(t);
  fs.rmdirSync(path.join(ctx.dataRoot, "inputs"));
  fs.writeFileSync(path.join(ctx.dataRoot, "inputs"), "");
  const request = await listen(t, ctx);
  const fetched = await request("/fetch", { endpoint: "gve_us_form4a_offline", symbol: "MSFT", refresh: true });
  assert.equal(fetched.status, 200);
  assert.equal(fetched.body.exit_code, 3);
  assert.equal(fetched.body.envelope.status, "failed");
  assert.deepEqual(fetched.body.envelope.evidence, []);
  assert.equal(Object.hasOwn(fetched.body.envelope.extra, "traceback_tail"), false);
  assert.deepEqual(fetched.body.envelope.errors.map((error: { error: string }) => error.error), ["ValueError: INVALID_DATA_ROOT"]);
  const view = await request("/view/governance_evidence?symbol=MSFT");
  assert.equal(view.status, 400);
  assert.equal(view.body.error, "source_unavailable");
});

function setupWithMsftSample(t: TestContext, metadataSource: string) {
  const xml = Buffer.from("<ownershipDocument><documentType>4</documentType><issuer>" +
    "<issuerCik>0000789019</issuerCik><issuerTradingSymbol>MSFT</issuerTradingSymbol></issuer>" +
    "<reportingOwner><reportingOwnerId><rptOwnerCik>0001513142</rptOwnerCik><rptOwnerName>Fixture Reporter</rptOwnerName>" +
    "</reportingOwnerId><reportingOwnerRelationship><isDirector>1</isDirector></reportingOwnerRelationship>" +
    "</reportingOwner></ownershipDocument>");
  const ctx = setup(t, {
    MSFT: { ...msft, bytes: xml.length, sha256: createHash("sha256").update(xml).digest("hex"),
      metadata_source: metadataSource },
  });
  const dir = path.join(ctx.dataRoot, "inputs", msft.directory);
  fs.mkdirSync(dir);
  fs.writeFileSync(path.join(dir, msft.file), xml);
  return ctx;
}

test("governance HTTP returns the controlled SEC attribution for a local fixture", posix, async t => {
  const ctx = setupWithMsftSample(t, "Fixture local path `/Users/example/snapshot.xml`.");
  const request = await listen(t, ctx);
  const found = await request("/view/governance_evidence?symbol=MSFT");
  assert.equal(found.status, 200);
  assert.equal(found.body.status, "ok");
  const detail = await request("/view/governance_evidence?symbol=MSFT&evidence_id=" + found.body.items[0].evidence_id);
  assert.match(found.body.items[0].raw_sha256, /^[a-f0-9]{64}$/);
  assert.equal(found.body.items[0].raw_sha256, detail.body.raw_sha256);
  assert.equal(found.body.items[0].metadata_source,
    "SEC EDGAR Filing Detail 提供申报号和申报日期。表单类型、姓名及角色字段来自 SEC EDGAR 原始 XML。");
});

test("POST /fetch keeps the complete response path-free when writing raw XML fails",
  { skip: posix.skip || (process.getuid?.() === 0 ? "raw write permission fixture requires non-root" : false) }, async t => {
    const ctx = setupWithMsftSample(t, msft.metadata_source);
    const session = "raw-write-failure";
    const runDir = path.join(ctx.dataRoot, "mcp", session);
    const rawDir = path.join(runDir, "raw");
    const fetchDir = path.join(runDir, "fetch");
    fs.mkdirSync(rawDir, { recursive: true, mode: 0o700 });
    fs.mkdirSync(fetchDir);
    fs.chmodSync(rawDir, 0o500);
    try {
      assert.throws(() => fs.accessSync(rawDir, fs.constants.W_OK));
      fs.accessSync(fetchDir, fs.constants.W_OK);
      const request = await listen(t, ctx);
      const fetched = await request("/fetch", { endpoint: "gve_us_form4a_offline", symbol: "MSFT", session, refresh: true });
      assert.equal(fetched.status, 200);
      assert.equal(fetched.body.exit_code, 3);
      assert.equal(fetched.body.cached, false);
      const envelope = fetched.body.envelope;
      assert.equal(envelope.status, "failed");
      assert.deepEqual(envelope.evidence, []);
      assert.deepEqual(envelope.extra.raw_files, []);
      assert.deepEqual(fs.readdirSync(rawDir), []);
      assert.deepEqual(JSON.parse(fs.readFileSync(path.join(fetchDir, "gve_us_form4a_offline.json"), "utf8")), envelope);
      assert.equal(Object.hasOwn(envelope.extra, "traceback_tail"), false);
      assert.deepEqual(envelope.errors.map((error: { error: string }) => error.error), ["ValueError: RAW_WRITE_FAILED"]);
    } finally {
      fs.chmodSync(rawDir, 0o700);
    }
  });

test("CN governance HTTP distinguishes empty coverage from a broken registered source", posix, async t => {
  const ctx = setup(t, {});
  const request = await listen(t, ctx);
  const route = "/view/governance_evidence?symbol=688041.SH";
  const manifest = path.join(ctx.dataRoot, "inputs/cn-ownership-samples.json");
  assert.deepEqual(await request(route), { status: 200, body: { symbol: "688041", status: "empty", items: [], missing: [] } });

  fs.writeFileSync(manifest, '{"schema_version":1,"samples":{},"samples":{}}');
  const invalid = await request(route);
  assert.equal(invalid.status, 400);
  assert.equal(invalid.body.error, "invalid_source");
  const us = await request("/view/governance_evidence?symbol=AAPL");
  assert.deepEqual(us, { status: 200, body: { symbol: "AAPL", status: "empty", items: [], missing: [] } });

  fs.writeFileSync(manifest, JSON.stringify({ schema_version: 1, samples: { 688041: {
    directory: "cninfo-688041-1225124326", file: "1225124326.PDF", announcementId: "1225124326",
    orgId: "9900048365", disclosure_date: "2026-04-20", bytes: 142528, sha256: "0".repeat(64),
  } } }));
  const missing = await request(route);
  assert.equal(missing.status, 400);
  assert.equal(missing.body.error, "source_unavailable");
});

const originalAccession = "0002152188-26-000005";
const amendmentAccession = "0002152188-26-000007";
function setupWithNvdaPair(t: TestContext, price = "0", priorBalance = 0) {
  const filings = [
    { accession_number: originalAccession, form: "4", filing_date: "2026-09-11", source: "sec", shares: 172507 },
    { accession_number: amendmentAccession, form: "4/A", filing_date: "2026-10-13", source: "gve_v5_ro", shares: 160418 },
  ].map(({ shares, ...info }) => {
    const xml = Buffer.from(`<ownershipDocument><documentType>${info.form}</documentType>
<issuer><issuerCik>0001045810</issuerCik><issuerTradingSymbol>NVDA</issuerTradingSymbol></issuer>
<periodOfReport>2026-09-09</periodOfReport>
<reportingOwner><reportingOwnerId><rptOwnerCik>0002152188</rptOwnerCik><rptOwnerName>Parker Nicholas P.</rptOwnerName></reportingOwnerId>
<reportingOwnerRelationship><isDirector>0</isDirector></reportingOwnerRelationship></reportingOwner>
<nonDerivativeTable><nonDerivativeTransaction>
<securityTitle><value>Common Stock</value></securityTitle><transactionDate><value>2026-09-09</value></transactionDate>
<transactionCoding><transactionCode>A</transactionCode></transactionCoding>
<transactionAmounts><transactionShares><value>${shares}</value></transactionShares><transactionPricePerShare><value>${price}</value></transactionPricePerShare>
<transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode></transactionAmounts>
<postTransactionAmounts><sharesOwnedFollowingTransaction><value>${shares + priorBalance}</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
<ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
</nonDerivativeTransaction></nonDerivativeTable>${info.form === "4/A" ? `
<dateOfOriginalSubmission>2026-09-11</dateOfOriginalSubmission>
<remarks>This amendment is being filed solely to correct an administrative error in the number of acquired shares on the Reporting Person's Form 4 filed on September 11, 2026.</remarks>` : ""}
</ownershipDocument>`);
    const entry = {
      ...info, bytes: xml.length, sha256: createHash("sha256").update(xml).digest("hex"),
      directory: "nvda-" + info.accession_number, file: info.accession_number + ".xml",
      issuer_cik: "0001045810", metadata_source: "Fixture authorized index entry.",
      ...(info.form === "4/A" ? { sec_original_filings: [{ accession_number: originalAccession,
        form: "4", filing_date: "2026-09-11", period_of_report: "2026-09-09" }] } : {}),
    };
    return { entry, xml, shares };
  });
  const ctx = setup(t, { NVDA: filings.map(f => f.entry) });
  for (const filing of filings) {
    const directory = path.join(ctx.dataRoot, "inputs", filing.entry.directory);
    fs.mkdirSync(directory);
    fs.writeFileSync(path.join(directory, filing.entry.file), filing.xml);
  }
  return { ctx, filings };
}

test("NVDA governance lists both filings and independently reopens each verified source", posix, async t => {
  const { ctx, filings } = setupWithNvdaPair(t);
  const request = await listen(t, ctx);
  const nvdaView = "/view/governance_evidence?symbol=NVDA";
  const result = await request(nvdaView);
  assert.equal(result.status, 200, JSON.stringify(result.body));
  assert.equal(result.body.status, "ok");
  assert.deepEqual(result.body.missing, []);
  assert.equal(result.body.items.length, 2);
  const [original, amendment] = result.body.items;
  assert.notEqual(original.evidence_id, amendment.evidence_id);
  assert.equal(amendment.evidence_id, "ev-a26458153859");
  assert.equal(amendment.amends_accession_number, originalAccession);
  assert.equal(amendment.pairing_evidence.original_filing.accession_number, originalAccession);
  for (const [i, item] of result.body.items.entries()) {
    const { entry, shares } = filings[i]!;
    assert.equal(item.accession_number, entry.accession_number);
    assert.equal(item.source, entry.source);
    assert.equal(item.filing_date, entry.filing_date);
    assert.equal(item.raw_sha256, entry.sha256);
    assert.equal(item.transaction_shares, shares);
    const lookedUp = await request(nvdaView + "&evidence_id=" + item.evidence_id);
    assert.equal(lookedUp.status, 200);
    assert.equal(lookedUp.body.accession_number, entry.accession_number);
    assert.equal(lookedUp.body.raw_sha256, entry.sha256);
    assert.equal(lookedUp.body.source, entry.source);
    assert.match(lookedUp.body.transaction_node_text, new RegExp("<value>" + shares + "</value>"));
  }
  for (const route of [nvdaView + "&evidence_id=ev-111111111111",
    "/view/governance_evidence?symbol=AAPL&evidence_id=" + amendment.evidence_id]) {
    const missing = await request(route);
    assert.equal(missing.body.error, "evidence_not_found");
  }
  assert.deepEqual((await request("/view/governance_evidence?symbol=AAPL")).body,
    { symbol: "AAPL", status: "empty", items: [], missing: [] });
});

test("NVDA detail rejects a verified envelope with the two raw bindings interchanged", posix, async t => {
  const { ctx } = setupWithNvdaPair(t);
  const first = await listen(t, ctx);
  const fetchResult = await first("/fetch", { endpoint: "gve_us_form4a_offline", symbol: "NVDA", refresh: true });
  assert.equal(fetchResult.body.exit_code, 0);
  const envelope = fetchResult.body.envelope;
  const [original, amendment] = envelope.extra.filings;
  assert.notEqual(original.raw_ref, amendment.raw_ref);
  for (const k of ["raw_ref", "raw_sha256"]) {
    [original[k], amendment[k]] = [amendment[k], original[k]];
  }
  const request = await listenWithEnvelope(t, ctx, envelope);
  const target = envelope.evidence.find((e: { field: string }) => e.field === "role_director").id;
  const rejected = await request("/view/governance_evidence?symbol=NVDA&evidence_id=" + target);
  assert.equal(rejected.status, 400);
  assert.equal(rejected.body.error, "invalid_source");
});

test("filing-specific transaction evidence coexists in the same report period without conflict", posix, async t => {
  const { ctx } = setupWithNvdaPair(t);
  const request = await listen(t, ctx);
  const { body } = await request("/fetch", { endpoint: "gve_us_form4a_offline", symbol: "NVDA", refresh: true });
  assert.equal(body.exit_code, 0);
  const envelope: FetchEnvelope = body.envelope;
  assert.deepEqual(validateFetchEnvelope(envelope), []);
  const transactions = envelope.evidence.filter(e => e.field === "transaction_shares");
  assert.deepEqual(transactions.map(e => [e.source, e.period, e.record_key, e.value]), [
    ["sec", "2026-09-09", originalAccession, 172507],
    ["gve_v5_ro", "2026-09-09", amendmentAccession, 160418],
  ]);
  assert.deepEqual(mergeEvidence({ filings: envelope }).idConflicts, []);
  assert.deepEqual(detectSourceConflicts({ filings: envelope }), []);
});


async function listenWithEnvelope(t: TestContext, ctx: ServiceContext, envelope: FetchEnvelope, exitCode: 0 | 2 = 0) {
  const python = path.join(ctx.dataRoot, "stub-cli");
  fs.writeFileSync(path.join(ctx.dataRoot, "stub-envelope.json"), JSON.stringify(envelope));
  fs.writeFileSync(python, '#!/bin/sh\n/bin/cat "$VRA_DATA_ROOT/stub-envelope.json"\nexit ' + exitCode + '\n', { mode: 0o700 });
  return listen(t, { ...ctx, python });
}

test("NVDA rejects interchanged valid role IDs in the list and both detail requests", posix, async t => {
  const { ctx } = setupWithNvdaPair(t);
  const endpoint = await listen(t, ctx);
  const { body } = await endpoint("/fetch", { endpoint: "gve_us_form4a_offline", symbol: "NVDA", refresh: true });
  assert.equal(body.exit_code, 0);
  const envelope: FetchEnvelope = body.envelope;
  const roles = envelope.evidence.filter(row => row.field === "role_director");
  const [original, amendment] = roles;
  assert.equal(roles.length, 2);
  assert.equal(amendment!.id, "ev-a26458153859");
  const ids = roles.map(role => role.id);
  assert.notEqual(ids[0], ids[1]);
  [original!.id, amendment!.id] = [amendment!.id, original!.id];
  const request = await listenWithEnvelope(t, ctx, envelope);
  const view = "/view/governance_evidence?symbol=NVDA";
  const responses = await Promise.all([request(view), ...ids.map(id => request(view + "&evidence_id=" + id))]);
  assert.deepEqual(responses.map(r => [r.status, r.body.error]),
    [[400, "invalid_source"], [400, "invalid_source"], [400, "invalid_source"]]);
});

function setupWithNvdaOriginals(t: TestContext, shape: "object" | "array" | "multiple") {
  const { ctx, filings } = setupWithNvdaPair(t);
  const input = path.join(ctx.dataRoot, "inputs");
  const [{ entry, xml }] = filings;
  const copies = [entry];
  if (shape === "multiple") {
    const accession = "0002152188-26-000004";
    const extraXml = xml.toString().replaceAll("2026-09-09", "2026-09-08");
    const extra = { ...entry, accession_number: accession, file: accession + ".xml",
      filing_date: "2026-09-10", sha256: createHash("sha256").update(extraXml).digest("hex") };
    fs.writeFileSync(path.join(input, extra.directory, extra.file), extraXml);
    copies.push(extra);
  }
  fs.writeFileSync(path.join(input, "sec-ownership-samples.json"), JSON.stringify({
    schema_version: 1, samples: { NVDA: shape === "object" ? entry : copies },
  }));
  return { ctx, copies };
}

for (const shape of ["object", "array", "multiple"] as const) {
  test("NVDA " + shape + " with only Form 4 keeps verified records but reports a missing amendment", posix, async t => {
    const { ctx, copies } = setupWithNvdaOriginals(t, shape);
    const request = await listen(t, ctx);
    const view = "/view/governance_evidence?symbol=NVDA";
    const result = await request(view);
    const { body } = await request("/fetch", { endpoint: "gve_us_form4a_offline", symbol: "NVDA", refresh: true });
    assert.deepEqual([body.exit_code, result.status, result.body.status, result.body.missing],
      [2, 200, "partial", ["amendment_filing"]]);
    assert.deepEqual(result.body.items.map((item: { accession_number: string }) => item.accession_number).sort(),
      copies.map(f => f.accession_number).sort());
    for (const { accession_number, evidence_id } of result.body.items) {
      const detail = await request(view + "&evidence_id=" + evidence_id);
      assert.equal(detail.status, 200);
      assert.equal(detail.body.accession_number, accession_number);
    }
  });
}

for (const shape of ["object", "multiple"] as const) {
  test("NVDA " + shape + " refuses an unjustified OK envelope even if all listed originals are valid", posix, async t => {
    const { ctx } = setupWithNvdaOriginals(t, shape);
    const endpoint = await listen(t, ctx);
    const { body } = await endpoint("/fetch", { endpoint: "gve_us_form4a_offline", symbol: "NVDA", refresh: true });
    const envelope: FetchEnvelope = { ...body.envelope, status: "ok", missing: [] };
    const request = await listenWithEnvelope(t, ctx, envelope);
    const result = await request("/view/governance_evidence?symbol=NVDA");
    assert.deepEqual([result.status, result.body.error], [400, "invalid_source"]);
  });
}


async function assertFilingEnvelopeRejected(
  request: Awaited<ReturnType<typeof listen>>, symbol: string, ids: string[],
) {
  const view = "/view/governance_evidence?symbol=" + symbol;
  const responses = await Promise.all([request(view), ...ids.map(id => request(view + "&evidence_id=" + id))]);
  assert.deepEqual(responses.map(r => [r.status, r.body.error]),
    Array.from({ length: ids.length + 1 }, () => [400, "invalid_source"]));
}

test("NVDA paired views reject incomplete or inconsistent transaction proof", posix, async t => {
  const { ctx } = setupWithNvdaPair(t);
  const local = await listen(t, ctx);
  const { body } = await local("/fetch", { endpoint: "gve_us_form4a_offline", symbol: "NVDA", refresh: true });
  assert.equal(body.exit_code, 0);
  assert.equal(body.envelope.extra.filings[1].pairing_evidence.matching_transaction.security_title, "Common Stock");
  const ids = (body.envelope as FetchEnvelope).evidence.filter(row => row.field === "role_director").map(row => row.id);
  assert.equal(ids.length, 2);

  const controls = [
    { section: "matching_transaction", field: "security_title", invalid: "Preferred Stock" },
    { section: "matching_transaction", field: "transaction_code", invalid: "M" },
    { section: "matching_transaction", field: "direction", invalid: "D" },
    { section: "matching_transaction", field: "ownership", invalid: "I" },
    { section: "matching_transaction", field: "price_per_share", invalid: "1e2" },
    { section: "matching_transaction", field: "price_per_share", invalid: "-0.25" },
    { section: "matching_transaction", field: "price_per_share", invalid: "0\n" },
    { section: "matching_transaction", field: "price_per_share", invalid: 0 },
    { section: "matching_transaction", field: "price_per_share", invalid: "0.25" },
    { section: "share_correction", field: "following_transaction", invalid: { original: 172507, amended: 160417 } },
    { section: "share_correction", field: "following_transaction", invalid: { original: 172508, amended: 160419 } },
    { section: "share_correction", field: "following_transaction", invalid: { original: 12087, amended: -2 } },
    { section: "share_correction", field: "following_transaction", invalid: { original: 172507.5, amended: 160418.5 } },
    { section: "share_correction", field: "following_transaction", invalid: { original: "172507", amended: "160418" } },
    { section: "share_correction", field: "following_transaction", invalid: { original: 172507 } },
  ];
  for (const { section, field, invalid } of controls) {
    await t.test("rejects " + field + " = " + JSON.stringify(invalid), async sub => {
      const envelope = structuredClone(body.envelope);
      envelope.extra.filings[1].pairing_evidence[section][field] = invalid;
      await assertFilingEnvelopeRejected(await listenWithEnvelope(sub, ctx, envelope), "NVDA", ids);
    });
  }

  for (const [section, field] of [
    ["matching_transaction", "security_title"], ["matching_transaction", "transaction_code"],
    ["matching_transaction", "direction"], ["matching_transaction", "ownership"],
    ["matching_transaction", "price_per_share"], ["share_correction", "following_transaction"],
  ] as const) {
    await t.test("rejects missing " + field, async sub => {
      const envelope = structuredClone(body.envelope);
      delete envelope.extra.filings[1].pairing_evidence[section][field];
      await assertFilingEnvelopeRejected(await listenWithEnvelope(sub, ctx, envelope), "NVDA", ids);
    });
  }
});

test("NVDA paired views accept a changed price and balance when both verified originals support them", posix, async t => {
  const { ctx } = setupWithNvdaPair(t, "0.25", 1);
  const request = await listen(t, ctx);
  const view = "/view/governance_evidence?symbol=NVDA";
  const list = await request(view);
  assert.equal(list.status, 200, JSON.stringify(list.body));
  assert.equal(list.body.status, "ok");
  const [original, amendment] = list.body.items;
  assert.equal(amendment.pairing_evidence.matching_transaction.price_per_share, "0.25");
  assert.deepEqual(amendment.pairing_evidence.share_correction.following_transaction, { original: 172508, amended: 160419 });
  for (const item of [original, amendment]) {
    const detail = await request(view + "&evidence_id=" + item.evidence_id);
    assert.equal(detail.status, 200, JSON.stringify(detail.body));
    assert.equal(detail.body.raw_sha256, item.raw_sha256);
  }
});

function recalculateFixtureId(envelope: FetchEnvelope, row: EvidenceItem) {
  const identity = [envelope.script, row.source, row.endpoint, row.symbol, row.field, row.period, row.record_key].join("|");
  row.id = "ev-" + createHash("sha1").update(identity, "utf8").digest("hex").slice(0, 12);
}

test("single-filing views bind otherwise valid evidence IDs to the filing, owner and date", posix, async t => {
  const ctx = setupWithMsftSample(t, "Fixture manifest");
  const local = await listen(t, ctx);
  const { body } = await local("/fetch", { endpoint: "gve_us_form4a_offline", symbol: "MSFT", refresh: true });
  assert.equal(body.exit_code, 0);
  const verified: FetchEnvelope = body.envelope;
  const roleId = verified.evidence.find(row => row.field === "role_director")!.id;

  const cases: [string, (envelope: FetchEnvelope, role: EvidenceItem) => void][] = [
    ["role accession", (_, role) => {
      role.record_key = "0000789019-26-000158|0001513142";
    }],
    ["role owner CIK", (_, role) => {
      role.record_key = "0000789019-26-000157|0001513143";
    }],
    ["form accession", envelope => {
      const form = envelope.evidence.find(row => row.field === "form")!;
      form.record_key = "0000789019-26-000158";
      recalculateFixtureId(envelope, form);
    }],
    ["role period", (_, role) => { role.period = "2026-09-02"; }],
    ["role as_of", (_, role) => { role.as_of = "2026-09-02"; }],
    ["duplicate role field", (envelope, role) => {
      const duplicate = { ...role, record_key: "0000789019-26-000157|0001513143" };
      recalculateFixtureId(envelope, duplicate);
      envelope.evidence.unshift(duplicate);
    }],
  ];
  for (const [label, mutate] of cases) {
    await t.test("rejects inconsistent " + label, async sub => {
      const envelope = structuredClone(verified);
      const role = envelope.evidence.find(row => row.field === "role_director")!;
      mutate(envelope, role);
      recalculateFixtureId(envelope, role);
      await assertFilingEnvelopeRejected(await listenWithEnvelope(sub, ctx, envelope), "MSFT", [...new Set([roleId, role.id])]);
    });
  }
});

test("isolated NVDA amendment rejects a recomputed amendment ID with the wrong filing key", posix, async t => {
  const { ctx, filings } = setupWithNvdaPair(t);
  fs.writeFileSync(path.join(ctx.dataRoot, "inputs/sec-ownership-samples.json"),
    JSON.stringify({ schema_version: 1, samples: { NVDA: filings[1]!.entry } }));
  const local = await listen(t, ctx);
  const { body } = await local("/fetch", { endpoint: "gve_us_form4a_offline", symbol: "NVDA", refresh: true });
  assert.equal(body.exit_code, 2);
  const envelope: FetchEnvelope = body.envelope;
  const amendment = envelope.evidence.find(row => row.field === "amends_accession_number")!;
  assert.equal(amendment.value, "UNKNOWN");
  amendment.record_key = originalAccession;
  recalculateFixtureId(envelope, amendment);
  const request = await listenWithEnvelope(t, ctx, envelope, 2);
  await assertFilingEnvelopeRejected(request, "NVDA", ["ev-a26458153859"]);
});

test("NVDA paired views reject correctly rehashed non-transaction evidence with another period", posix, async t => {
  const { ctx } = setupWithNvdaPair(t);
  const local = await listen(t, ctx);
  const { body } = await local("/fetch", { endpoint: "gve_us_form4a_offline", symbol: "NVDA", refresh: true });
  assert.equal(body.exit_code, 0);
  const envelope: FetchEnvelope = body.envelope;
  const role = envelope.evidence.find(row => row.id === "ev-a26458153859")!;
  role.period = "2026-10-14";
  recalculateFixtureId(envelope, role);
  const request = await listenWithEnvelope(t, ctx, envelope);
  await assertFilingEnvelopeRejected(request, "NVDA", [role.id, "ev-a26458153859"]);
});


test("Windows capability is explicit before invoking the reader", async t => {
  const descriptor = Object.getOwnPropertyDescriptor(process, "platform")!;
  Object.defineProperty(process, "platform", { value: "win32" });
  try {
    const ctx = { ...setup(t), python: "must-not-execute" };
    await assert.rejects(governanceEvidence(ctx, { symbol: "MSFT" }, new AbortController().signal),
      { code: "unsupported_local_platform" });
  } finally { Object.defineProperty(process, "platform", descriptor); }
});
