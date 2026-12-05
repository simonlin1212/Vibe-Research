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
import { ServiceError } from "../src/service.ts";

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
