import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import test from "node:test";
import { fileURLToPath } from "node:url";
import "../src/finance/register.ts";
import { detectPython } from "../src/init.ts";
import { detectSourceConflicts, mergeEvidence, type FetchEnvelope } from "../src/merge.ts";
import { validateFetchEnvelope } from "../src/schemas.ts";

const repo = fileURLToPath(new URL("../../", import.meta.url));
const fixture = fileURLToPath(new URL("./helpers/filing_form_samples.py", import.meta.url));
const samples: Record<string, FetchEnvelope> = JSON.parse(execFileSync(
  process.env.VRA_PYTHON ?? detectPython(repo) ?? "python3", [fixture], { encoding: "utf8" },
));
// An explicit local acceptance run can use the untouched envelope from the real CLI.
const samplePath = process.env.VRA_TEST_GVE_ENVELOPE;
const gve: FetchEnvelope = samplePath ? JSON.parse(readFileSync(samplePath, "utf8")) : samples.gve!;

for (const [name, expectedForm, legacyText, count] of [
  ["same", "4/A", "4/A", 0],
  ["different", "4", "4", 1],
  ["described", "4/A", "4/A Example description", 0],
  ["other", "4", "4", 0],
] as const) {
  test(`SEC and GVE filing type comparison: ${name}`, () => {
    const sec = samples[name]!;
    for (const env of [gve, sec]) assert.deepEqual(validateFetchEnvelope(env), []);
    assert.equal(gve.evidence.length, 5);
    assert.ok(gve.evidence.every(e => e.currency === "n/a"));
    const gveForm = gve.evidence.find(e => e.field === "form");
    const secForm = sec.evidence.find(e => e.field === "form");
    assert.equal(gveForm?.value, "4/A");
    assert.equal(secForm?.value, expectedForm);
    assert.equal(sec.evidence.find(e => e.field === "sec_filing")?.value, legacyText);
    const merged = mergeEvidence({ sec, gve });
    assert.deepEqual(merged.idConflicts, []);
    assert.equal(merged.evidence.length, sec.evidence.length + gve.evidence.length);
    const conflicts = detectSourceConflicts({ sec, gve });
    assert.equal(conflicts.length, count);
    if (count) {
      assert.equal(conflicts[0]!.field, "form");
      assert.deepEqual(new Map(conflicts[0]!.values.map(v => [v.source, v.value])),
        new Map([["sec", expectedForm], ["gve_v5_ro", "4/A"]]));
    }
  });
}

test("a filing description alone supplies no structured form type", () => {
  const sec = samples.untyped!;
  assert.deepEqual(sec.missing, ["form"]);
  assert.equal(sec.evidence.some(e => e.field === "form"), false);
  assert.equal(sec.evidence.find(e => e.field === "sec_filing")?.value, "4/A mentioned in a title");
  assert.deepEqual(detectSourceConflicts({ sec, gve }), []);
});
