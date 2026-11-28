import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { mock, test } from "node:test";
import { fileURLToPath } from "node:url";

import "../src/finance/register.ts";   // 测试文件也是入口:插件要先注册(writeReport 要读 reportStage)
import { RUN_TOOLS, RunToolsError, callRunTool, discardBrokenStageCalcs, runToolsAsFunctionSpecs, type RunToolsContext } from "../src/run_tools.ts";
import { calcRecordSchema } from "../src/schemas.ts";

/**
 * **工具 registry 的一致性棘轮**(双引擎方案 v2 第 3 步)。
 *
 * 受控工具是模型在一次运行里能做的**全部**动作。Codex 走 MCP、直连走 function calling ——
 * 两条路如果各自维护一份工具表,迟早有一边漏掉入参校验,而**漏掉的那边不会报错**,
 * 只会开始接受本该被拒的参数。
 *
 * 🔴 所以这里钉的不是"两个分发器碰巧调了同一个函数"(那挡不住 schema 分叉),
 *    而是**两条路都必须从同一份 registry 生成、经同一个 callRunTool 入口执行**。
 */

const HERE = path.dirname(fileURLToPath(import.meta.url));
const MCP_ENTRY = path.join(HERE, "..", "src", "finance", "run_tools_mcp.ts");
/** 产品根:calc/cli.py 在它下面 */
const REPO = path.resolve(HERE, "..", "..");

/** 不碰磁盘:参数校验发生在触碰文件系统之前 */
const fakeCtx: RunToolsContext = { runDir: path.join(HERE, "__no_such_run__"), repoRoot: HERE, python: "python3" };

test("MCP 入口不得自己写死工具名 —— 必须遍历 registry 生成", () => {
  const code = fs.readFileSync(MCP_ENTRY, "utf8");
  // 写死的注册长这样:registerTool("list_run_files", {...})。允许的只有 registerTool(def.name, ...)。
  const hardcoded = [...code.matchAll(/registerTool\(\s*["'`]([^"'`]+)["'`]/g)].map((m) => m[1]);
  assert.deepEqual(hardcoded, [],
    `run_tools_mcp.ts 里出现了写死工具名的注册:${hardcoded.join(", ")}。\n` +
    "这会让 MCP 与直连各有一份 schema —— 请改成遍历 RUN_TOOLS。");
  assert.match(code, /for\s*\(\s*const\s+\w+\s+of\s+RUN_TOOLS\s*\)/, "MCP 入口没有从 RUN_TOOLS 生成工具");
  assert.match(code, /callRunTool\(/, "MCP handler 没走 callRunTool —— 那就绕开了两条路共用的那次校验");
});

test("registry 的每份 schema 都能转成 function calling 参数表(直连要用)", () => {
  const specs = runToolsAsFunctionSpecs();
  assert.equal(specs.length, RUN_TOOLS.length, "转换后工具数量对不上");
  for (const s of specs) {
    assert.ok(s.name && s.description, `${s.name}:缺名称或描述`);
    assert.equal((s.parameters as { type?: string }).type, "object", `${s.name}:参数表不是 object`);
  }
  // 抽一个有约束的:read_run_file 的 path 必填、offset 是整数
  const read = specs.find((s) => s.name === "read_run_file");
  assert.ok(read, "registry 里没有 read_run_file");
  const p = read.parameters as { required?: string[]; properties?: Record<string, { type?: string }> };
  assert.deepEqual(p.required, ["path"], "read_run_file 的必填项应当只有 path");
  assert.equal(p.properties?.offset?.type, "integer", "offset 应当是整数(约束必须一起带过去,不能只剩键名)");
});

test("callRunTool 按 registry 的 schema 校验参数(谁也别想绕开这次校验)", () => {
  // 类型错:必须在碰磁盘之前就被拒
  assert.throws(() => callRunTool(fakeCtx, "read_run_file", { path: 123 }),
    (e: unknown) => e instanceof RunToolsError && e.code === "bad_arguments",
    "path 传了数字却没被 schema 拦下");
  // 缺必填项
  assert.throws(() => callRunTool(fakeCtx, "read_run_file", {}),
    (e: unknown) => e instanceof RunToolsError && e.code === "bad_arguments");
  // 越界:limit_chars 超上限
  assert.throws(() => callRunTool(fakeCtx, "read_run_file", { path: "fetch/a.json", limit_chars: 999_999_999 }),
    (e: unknown) => e instanceof RunToolsError && e.code === "bad_arguments");
  // 未知工具名要明确报错,不能静默当成别的工具
  assert.throws(() => callRunTool(fakeCtx, "rm_rf", {}),
    (e: unknown) => e instanceof RunToolsError && e.code === "unknown_tool");
  // 参数合法则放行到实现层(这里因为路径不在白名单里被实现层拒 —— 说明确实走过了 schema 这一关)
  assert.throws(() => callRunTool(fakeCtx, "read_run_file", { path: "../../etc/passwd" }),
    (e: unknown) => e instanceof RunToolsError && e.code === "path_not_allowed");
});

test("calculate 引用格式必须在访问运行目录或启动计算器前校验", () => {
  const base = { function: "ratio", args: { numerator: 1, denominator: 4 }, output_file: "01_ratio.json" };
  for (const field of ["evidence_ids", "calculation_ids"] as const) {
    const valid = field === "evidence_ids" ? "ev-abcdef" : "calc-0123456789abcdef";
    const wrongKind = field === "evidence_ids" ? "calc-0123456789abcdef" : "ev-abcdef";
    for (const invalid of ["", "19_tech.json", "--help", " ev-abcdef", "ev-ABCDEf", "calc-0123456789abcde", wrongKind]) {
      assert.throws(() => callRunTool(fakeCtx, "calculate", { ...base, [field]: [valid, invalid] }),
        (e: unknown) => e instanceof RunToolsError && e.code === "bad_arguments" && e.message.includes(field),
        `${field} 中的 ${JSON.stringify(invalid)} 应在触碰文件系统前被拒绝`);
    }
  }
  for (const refs of [{}, { evidence_ids: [], calculation_ids: [] },
    { evidence_ids: ["ev-abcdef", "ev-0123456789ab"], calculation_ids: ["calc-0123456789abcdef"] }]) {
    assert.throws(() => callRunTool(fakeCtx, "calculate", { ...base, ...refs }),
      (e: unknown) => e instanceof RunToolsError && e.code === "turn_context_missing",
      "合法或省略的引用应通过参数校验，才进入运行上下文检查；这里不声明引用已经存在");
  }
  const specs = runToolsAsFunctionSpecs().find(s => s.name === "calculate")!;
  const properties = specs.parameters.properties as Record<string, { items: { pattern: string } }>;
  for (const variant of calcRecordSchema.properties.inputs_refs.items.oneOf) {
    const field = variant.properties.ref_type.const === "evidence" ? "evidence_ids" : "calculation_ids";
    assert.equal(properties[field].items.pattern, variant.properties.ref_id.pattern,
      "MCP/直连共用的输入 schema 必须与落盘计算契约同一口径");
  }
});

test("🔴 calculate 的 function=list 要被拒,并把可用函数清单告诉模型", () => {
  // 2026-09-04 真踩:模型想知道有哪些计算函数,就把 function 传成了 "list"。
  // calc/cli.py 对 list 打印的是**函数清单**(合法 JSON、退出码 0),于是那份"不是计算记录"的
  // 东西被写进 calcs/,validator 读到它直接崩。模型的意图是正当的,缺口在我们这边 ——
  // 所以不是简单拒绝,而是**把清单给它**,只是不写盘。
  const runDir = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), "vra-calclist-"));
  fs.mkdirSync(path.join(runDir, ".vibe"), { recursive: true });
  fs.writeFileSync(path.join(runDir, ".vibe", "hook-context.json"), JSON.stringify({
    stage: "profile", attempt: 1, run_id: "t", repo_root: REPO, data_root: runDir, run_dir: runDir,
    python: "python3", scripts_rel: "scripts", forbidden_path_patterns: [], allowed_path_prefixes: [], written_at: new Date().toISOString(),
  }));
  try {
    const ctx = { runDir, repoRoot: REPO, python: process.env.VRA_PYTHON ?? "python3" };
    assert.throws(
      () => callRunTool(ctx, "calculate", { function: "list", args: {}, output_file: "00_list.json" }),
      (e: unknown) => e instanceof RunToolsError && e.code === "not_a_calculation" && /可用的计算函数/.test(e.message),
      "list 不是计算函数,必须拒绝并给出可用清单");
    assert.ok(!fs.existsSync(path.join(runDir, "calcs", "00_list.json")),
      "被拒的调用不许留下文件 —— 那份文件正是让 validator 崩掉的元凶");
  } finally { fs.rmSync(runDir, { recursive: true, force: true }); }
});

test("🔴 运行目录的子目录被换成指向外部的符号链接:读、列、算、写一律拒绝,外部文件读不到也不被改写", { skip: process.platform === "win32" }, () => {
  const tmp = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), "vra-subdir-link-"));
  const runDir = path.join(tmp, "run");
  const outside = path.join(tmp, "outside");
  const context = (stage: string, dir: string, runDirInContext: string) => fs.writeFileSync(path.join(dir, "hook-context.json"), JSON.stringify({
    stage, attempt: 1, run_id: "t", repo_root: REPO, data_root: runDirInContext, run_dir: runDirInContext,
    python: "python3", scripts_rel: "scripts", forbidden_path_patterns: [], allowed_path_prefixes: [], written_at: new Date().toISOString(),
  }));
  fs.mkdirSync(path.join(runDir, ".vibe"), { recursive: true });
  fs.mkdirSync(outside);
  fs.writeFileSync(path.join(outside, "secret.json"), JSON.stringify({ secret: "OUTSIDE-CANARY" }));
  const ctx = { runDir, repoRoot: REPO, python: process.env.VRA_PYTHON ?? "python3" };
  const blocked = (e: unknown) => e instanceof RunToolsError && e.code === "path_not_allowed";
  try {
    context("profile", path.join(runDir, ".vibe"), runDir);
    for (const dir of ["fetch", "calcs", "stages"]) fs.symlinkSync(outside, path.join(runDir, dir));
    for (const p of ["fetch/secret.json", "calcs/secret.json", "stages/secret.json"]) {
      assert.throws(() => callRunTool(ctx, "read_run_file", { path: p }), blocked, p);
    }
    assert.throws(() => callRunTool(ctx, "list_run_files", {}), blocked);
    assert.throws(() => callRunTool(ctx, "calculate", { function: "ratio", args: { numerator: 1, denominator: 4 }, output_file: "01_ratio.json" }), blocked);
    assert.throws(() => callRunTool(ctx, "write_stage", { stage_output: { stage: "profile" } }), blocked);
    context("report", path.join(runDir, ".vibe"), runDir);
    assert.throws(() => callRunTool(ctx, "write_report", { markdown: "# 报告" }), blocked);
    assert.deepEqual(fs.readdirSync(outside), ["secret.json"], "外部目录不许多出任何文件");

    // 对照:子目录是真目录时照常可读可列;经符号链接到达的运行目录本身(数据根放在别的盘)也照常
    for (const dir of ["fetch", "calcs", "stages"]) { fs.unlinkSync(path.join(runDir, dir)); fs.mkdirSync(path.join(runDir, dir)); }
    fs.writeFileSync(path.join(runDir, "fetch", "a.json"), '{"ok":1}');
    context("profile", path.join(runDir, ".vibe"), runDir);
    assert.equal((callRunTool(ctx, "read_run_file", { path: "RUN/fetch/a.json" }) as { text: string }).text, '{"ok":1}');
    assert.deepEqual((callRunTool(ctx, "list_run_files", {}) as { files: { path: string }[] }).files.map((f) => f.path), ["fetch/a.json"]);
    const viaLink = path.join(tmp, "run-link");
    fs.symlinkSync(runDir, viaLink);
    context("profile", path.join(runDir, ".vibe"), viaLink);
    assert.equal((callRunTool({ ...ctx, runDir: viaLink }, "read_run_file", { path: "fetch/a.json" }) as { text: string }).text, '{"ok":1}');

    // .vibe 被换成链接:外面那份伪造的阶段上下文不能被当成当前阶段
    const forged = path.join(outside, "forged-vibe");
    fs.mkdirSync(forged);
    context("report", forged, runDir);
    fs.rmSync(path.join(runDir, ".vibe"), { recursive: true });
    fs.symlinkSync(forged, path.join(runDir, ".vibe"));
    assert.throws(() => callRunTool(ctx, "list_run_files", {}), blocked);
  } finally { fs.rmSync(tmp, { recursive: true, force: true }); }
});

test("工具集稳定:名字唯一,且只有这五件事", () => {
  const names = RUN_TOOLS.map((t) => t.name);
  assert.equal(new Set(names).size, names.length, "工具名有重复 —— 后注册的会静默覆盖前一个");
  assert.deepEqual([...names].sort(),
    ["calculate", "list_run_files", "read_run_file", "write_report", "write_stage"],
    "受控工具集变了。这是模型在一次运行里能做的**全部**动作,增删都要先想清楚边界。");
  // 写类工具必须声明为独占:它们都是"读—检查—写"多步,异步化之后会真的竞态
  for (const t of RUN_TOOLS) {
    const isWriter = t.name.startsWith("write_") || t.name === "calculate";
    if (isWriter) assert.equal(t.concurrency, "exclusive", `${t.name} 是写类工具,必须声明 exclusive`);
  }
});

/** 建一个最小运行目录:阶段上下文 + 一份带一条证据的取数信封 */
function miniRun(prefix: string, stage = "profile"): { runDir: string; ctx: RunToolsContext } {
  const runDir = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), prefix));
  fs.mkdirSync(path.join(runDir, ".vibe"), { recursive: true });
  fs.writeFileSync(path.join(runDir, ".vibe", "hook-context.json"), JSON.stringify({
    stage, attempt: 1, run_id: "t", repo_root: REPO, data_root: runDir, run_dir: runDir,
    python: "python3", scripts_rel: "scripts", forbidden_path_patterns: [], allowed_path_prefixes: [], written_at: new Date().toISOString(),
  }));
  fs.mkdirSync(path.join(runDir, "fetch"));
  fs.writeFileSync(path.join(runDir, "fetch", "a.json"), JSON.stringify({ script: "a", status: "ok", evidence: [{ id: "ev-abcdef", value: 1 }] }));
  return { runDir, ctx: { runDir, repoRoot: REPO, python: process.env.VRA_PYTHON ?? "python3" } };
}

/** 一条合契约的计算记录 */
function calcRec(id: string, refs: { ref_type: "evidence" | "calculation"; ref_id: string }[], status: "ok" | "error" = "ok") {
  return { calculation_id: id, function: "ratio", calc_version: "t", inputs: {}, inputs_resolved: {}, inputs_refs: refs,
    output: { status, value: status === "ok" ? 0.25 : null, unit: "", reason: "", details: {} } };
}

test("🔴 calculate 引用本次运行里不存在的 id:当场拒绝、不写 calcs/(#62)", () => {
  // 2026-11 用户报:模型给 calculate 传了编出来的 calc-/ev- id,格式对,于是照写进 calcs/;
  // 阶段结束 validator 才报「引用了不存在的 id」,模型删不掉这份文件,四个阶段连环 failed。
  const { runDir, ctx } = miniRun("vra-unknown-ref-");
  const base = { function: "ratio", args: { numerator: 1, denominator: 4 }, output_file: "01_ratio.json" };
  const unknownRef = (id: string) => (e: unknown) =>
    e instanceof RunToolsError && e.code === "unknown_reference" && e.message.includes(id) && /gaps/.test(e.message);
  try {
    assert.throws(() => callRunTool(ctx, "calculate", { ...base, evidence_ids: ["ev-abcdef", "ev-999999"] }), unknownRef("ev-999999"),
      "一条存在、一条不存在:不存在的那条必须点名");
    assert.throws(() => callRunTool(ctx, "calculate", { ...base, evidence_ids: ["ev-abcdef"], calculation_ids: ["calc-0123456789abcdef"] }),
      unknownRef("calc-0123456789abcdef"));
    assert.ok(!fs.existsSync(path.join(runDir, "calcs", "01_ratio.json")), "被拒的调用不许留下计算文件");

    // calcs/ 里真有的计算 id 照常放行(只拦不存在的,不误伤链式计算)
    fs.mkdirSync(path.join(runDir, "calcs"));
    fs.writeFileSync(path.join(runDir, "calcs", "00_up.json"), JSON.stringify(calcRec("calc-0123456789abcdef", [{ ref_type: "evidence", ref_id: "ev-abcdef" }])));
    const rec = callRunTool(ctx, "calculate", { ...base, evidence_ids: ["ev-abcdef"], calculation_ids: ["calc-0123456789abcdef"] }) as
      { calculation_id: string; inputs_refs: { ref_type: string; ref_id: string }[]; output: { status: string } };
    assert.equal(rec.output.status, "ok", "引用都存在:链式计算要真的算成");
    assert.deepEqual(rec.inputs_refs.map((r) => `${r.ref_type}:${r.ref_id}`).sort(), ["calculation:calc-0123456789abcdef", "evidence:ev-abcdef"]);
    const onDisk = JSON.parse(fs.readFileSync(path.join(runDir, "calcs", "01_ratio.json"), "utf8")) as { calculation_id: string };
    assert.equal(onDisk.calculation_id, rec.calculation_id, "算成的结果要写进 calcs/");
  } finally { fs.rmSync(runDir, { recursive: true, force: true }); }
});

test("🔴 calculate 写进去以后引用也得成立:成功却没有输入引用、同名覆盖让别人的引用悬空,都不落盘(#62 审查)", () => {
  const { runDir, ctx } = miniRun("vra-postwrite-");
  const calc = (output_file: string, args: Record<string, unknown>, refs: { evidence_ids?: string[]; calculation_ids?: string[] } = {}) =>
    callRunTool(ctx, "calculate", { function: "ratio", args, output_file, ...refs }) as { calculation_id: string };
  const read = (name: string) => JSON.parse(fs.readFileSync(path.join(runDir, "calcs", name), "utf8")) as { calculation_id: string };
  try {
    // 成功的计算不带任何输入引用:validator 第 4 节必拒 ⇒ 当场告诉模型,不写盘
    assert.throws(() => calc("01_ratio.json", { numerator: 1, denominator: 4 }),
      (e: unknown) => e instanceof RunToolsError && e.code === "missing_inputs" && /gaps/.test(e.message));
    assert.ok(!fs.existsSync(path.join(runDir, "calcs", "01_ratio.json")), "被拒的结果不许留下文件");

    const up = calc("01_ratio.json", { numerator: 1, denominator: 4 }, { evidence_ids: ["ev-abcdef"] });
    const down = calc("02_ratio.json", { numerator: 2, denominator: 4 }, { evidence_ids: ["ev-abcdef"], calculation_ids: [up.calculation_id] });
    const orphan = (who: string) => (e: unknown) =>
      e instanceof RunToolsError && e.code === "would_orphan_reference" && e.message.includes(up.calculation_id) && e.message.includes(who);
    // 01 被 02 引用着:同名改算会让它的 id 消失
    assert.throws(() => calc("01_ratio.json", { numerator: 3, denominator: 4 }, { evidence_ids: ["ev-abcdef"] }), orphan("02_ratio.json"));
    // 对照:02 还引用着 01 时,同样的输入重算得到同一个 id,照常写(id 没变,引用不悬空)
    assert.equal(calc("01_ratio.json", { numerator: 1, denominator: 4 }, { evidence_ids: ["ev-abcdef"] }).calculation_id, up.calculation_id);
    assert.equal(read("01_ratio.json").calculation_id, up.calculation_id);
    // 拿 01 的旧 id 当输入再覆盖 01 自己:写完以后自己就悬空
    fs.rmSync(path.join(runDir, "calcs", "02_ratio.json"));
    assert.throws(() => calc("01_ratio.json", { numerator: 3, denominator: 4 }, { evidence_ids: ["ev-abcdef"], calculation_ids: [up.calculation_id] }),
      orphan("这次的结果本身"));
    assert.equal(read("01_ratio.json").calculation_id, up.calculation_id, "被拒的覆盖不许改动原文件");
    // 对照:没人引用时改算照常写
    const redo = calc("01_ratio.json", { numerator: 3, denominator: 4 }, { evidence_ids: ["ev-abcdef"] });
    assert.equal(read("01_ratio.json").calculation_id, redo.calculation_id);
    assert.ok(down.calculation_id);
  } finally { fs.rmSync(runDir, { recursive: true, force: true }); }
});

test("🔴 同名覆盖:指向这个文件的链接不算另一份副本,硬链接才算(#62 第二轮审查)", { skip: process.platform === "win32" }, () => {
  const { runDir, ctx } = miniRun("vra-postwrite-alias-");
  const calc = (output_file: string, args: Record<string, unknown>, refs: { evidence_ids?: string[]; calculation_ids?: string[] } = {}) =>
    callRunTool(ctx, "calculate", { function: "ratio", args, output_file, ...refs }) as { calculation_id: string };
  const calcs = path.join(runDir, "calcs");
  try {
    const up = calc("01_ratio.json", { numerator: 1, denominator: 4 }, { evidence_ids: ["ev-abcdef"] });
    calc("02_ratio.json", { numerator: 2, denominator: 4 }, { evidence_ids: ["ev-abcdef"], calculation_ids: [up.calculation_id] });
    // 03 是指向 01 的符号链接:读出来 id 一样,可 01 一换内容它也跟着换,旧 id 照样没了 ⇒ 还得拒
    fs.symlinkSync("01_ratio.json", path.join(calcs, "03_alias.json"));
    fs.symlinkSync(path.join(calcs, "01_ratio.json"), path.join(calcs, "04_alias_abs.json"));
    assert.throws(() => calc("01_ratio.json", { numerator: 3, denominator: 4 }, { evidence_ids: ["ev-abcdef"] }),
      (e: unknown) => e instanceof RunToolsError && e.code === "would_orphan_reference" && e.message.includes("02_ratio.json"));
    assert.equal(JSON.parse(fs.readFileSync(path.join(calcs, "01_ratio.json"), "utf8")).calculation_id, up.calculation_id);
    // 对照:硬链接是另一个目录项,01 被换掉后它还留着旧内容,02 的引用照样成立 ⇒ 放行
    fs.unlinkSync(path.join(calcs, "03_alias.json"));
    fs.unlinkSync(path.join(calcs, "04_alias_abs.json"));
    fs.linkSync(path.join(calcs, "01_ratio.json"), path.join(calcs, "05_copy.json"));
    const redo = calc("01_ratio.json", { numerator: 3, denominator: 4 }, { evidence_ids: ["ev-abcdef"] });
    assert.notEqual(redo.calculation_id, up.calculation_id);
    assert.equal(JSON.parse(fs.readFileSync(path.join(calcs, "05_copy.json"), "utf8")).calculation_id, up.calculation_id);
  } finally { fs.rmSync(runDir, { recursive: true, force: true }); }
});

test("🔴 重试前清理:只移走本阶段写坏的计算文件,连带的悬空引用一起清,别的不动(#62)", () => {
  const { runDir, ctx } = miniRun("vra-discard-");
  const calcs = path.join(runDir, "calcs");
  fs.mkdirSync(calcs);
  const put = (name: string, body: unknown) =>
    fs.writeFileSync(path.join(calcs, name), typeof body === "string" ? body : JSON.stringify(body));
  put("01_bad_json.json", "{not json");
  put("02_contract.json", { foo: 1 });
  put("03_dangling.json", calcRec("calc-aaaaaaaaaaaaaaaa", [{ ref_type: "evidence", ref_id: "ev-999999" }]));
  put("04_chained.json", calcRec("calc-bbbbbbbbbbbbbbbb", [{ ref_type: "calculation", ref_id: "calc-aaaaaaaaaaaaaaaa" }]));
  put("05_good.json", calcRec("calc-cccccccccccccccc", [{ ref_type: "evidence", ref_id: "ev-abcdef" }]));
  put("06_error.json", calcRec("calc-dddddddddddddddd", [], "error"));
  put("07_ok_norefs.json", calcRec("calc-eeeeeeeeeeeeeeee", []));
  put("08_other_stage.json", calcRec("calc-ffffffffffffffff", [{ ref_type: "evidence", ref_id: "ev-999999" }]));
  put("09_unowned.json", calcRec("calc-1111111111111111", [{ ref_type: "evidence", ref_id: "ev-999999" }]));
  const owners: Record<string, string> = {};
  for (const n of ["01_bad_json.json", "02_contract.json", "03_dangling.json", "04_chained.json", "05_good.json", "06_error.json", "07_ok_norefs.json"]) owners[n] = "profile";
  owners["08_other_stage.json"] = "financials";
  fs.writeFileSync(path.join(runDir, ".vibe", "calc-owners.json"), JSON.stringify(owners));
  try {
    const { moved, failed } = discardBrokenStageCalcs(ctx, "profile");
    assert.deepEqual(failed, []);
    assert.deepEqual([...moved].sort(),
      ["01_bad_json.json", "02_contract.json", "03_dangling.json", "04_chained.json", "07_ok_norefs.json"],
      "04 引用的是 03 的计算:03 移走后它也悬空,同一次清理要一并移走");
    assert.deepEqual(fs.readdirSync(calcs).sort(), ["05_good.json", "06_error.json", "08_other_stage.json", "09_unowned.json"],
      "合法记录、失败的审计痕迹(status=error)、别的阶段的文件、来历不明的文件都不许动");
    assert.equal(fs.readdirSync(path.join(runDir, ".vibe", "discarded-calcs")).length, 5, "移走的文件要留在 .vibe/discarded-calcs/ 备查,不是删掉");
    const after = JSON.parse(fs.readFileSync(path.join(runDir, ".vibe", "calc-owners.json"), "utf8")) as Record<string, string>;
    assert.deepEqual(after, { "05_good.json": "profile", "06_error.json": "profile", "08_other_stage.json": "financials" },
      "移走的文件要从 owner 表里去掉,否则下一轮同名重写会被当成「已有文件」");
    assert.deepEqual(discardBrokenStageCalcs(ctx, "profile"), { moved: [], failed: [] }, "再清一次应当什么都不动");
    assert.deepEqual(discardBrokenStageCalcs(ctx, "valuation"), { moved: [], failed: [] }, "没有文件的阶段什么都不动");

    // 同名文件在同一毫秒里再坏一次、再挪一次(钟停住,逼出撞名):归档里两份都在,后一份不覆盖前一份
    const bin = path.join(runDir, ".vibe", "discarded-calcs");
    const clock = mock.method(Date, "now", () => 1_700_000_000_000);
    try {
      for (const id of ["calc-2222222222222222", "calc-3333333333333333"]) {
        put("03_dangling.json", calcRec(id, [{ ref_type: "evidence", ref_id: "ev-999999" }]));
        fs.writeFileSync(path.join(runDir, ".vibe", "calc-owners.json"), JSON.stringify({ ...after, "03_dangling.json": "profile" }));
        assert.deepEqual(discardBrokenStageCalcs(ctx, "profile").moved, ["03_dangling.json"]);
      }
    } finally { clock.mock.restore(); }
    const kept = fs.readdirSync(bin).filter((n) => n.startsWith("1700000000000-")).sort();
    assert.deepEqual(kept, ["1700000000000-03_dangling.json", "1700000000000-1-03_dangling.json"]);
    assert.deepEqual(kept.map((n) => JSON.parse(fs.readFileSync(path.join(bin, n), "utf8")).calculation_id),
      ["calc-2222222222222222", "calc-3333333333333333"], "两份内容都在,先挪的那份没被后一份盖掉");
  } finally { fs.rmSync(runDir, { recursive: true, force: true }); }
});

test("🔴 重试前清理守住运行目录:归档目录被换成链接就不挪;挪不动的如实报出来、owner 表照样写回(#62 审查)", { skip: process.platform === "win32" }, () => {
  const { runDir, ctx } = miniRun("vra-discard-guard-");
  const outside = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), "vra-discard-outside-"));
  const calcs = path.join(runDir, "calcs");
  const bin = path.join(runDir, ".vibe", "discarded-calcs");
  const ownersFile = path.join(runDir, ".vibe", "calc-owners.json");
  fs.mkdirSync(calcs);
  const bad = (n: string) => fs.writeFileSync(path.join(calcs, n), JSON.stringify(calcRec(`calc-${n.slice(0, 2).repeat(8)}`, [{ ref_type: "evidence", ref_id: "ev-999999" }])));
  try {
    bad("01_bad.json");
    fs.writeFileSync(ownersFile, JSON.stringify({ "01_bad.json": "profile" }));
    fs.symlinkSync(outside, bin);
    // 不往外抛(它跑在编排器保存阶段记录之前):出错变成 failed 里的一条
    const linked = discardBrokenStageCalcs(ctx, "profile");
    assert.deepEqual(linked.moved, []);
    assert.equal(linked.failed.length, 1);
    assert.ok(linked.failed[0]!.startsWith("path_not_allowed"), linked.failed[0]);
    assert.deepEqual(fs.readdirSync(outside), [], "不许把文件挪到运行目录外");
    assert.ok(fs.existsSync(path.join(calcs, "01_bad.json")));
    fs.unlinkSync(bin);

    // 挪不动(这里用只读的归档目录模拟 Windows 上文件被占用):不崩、不打转,报出没挪成的,owner 表只去掉挪走的
    if (typeof process.getuid === "function" && process.getuid() === 0) return;   // root 不受目录权限限制,模拟不出来
    fs.mkdirSync(bin);
    fs.chmodSync(bin, 0o500);
    const r = discardBrokenStageCalcs(ctx, "profile");
    assert.deepEqual(r.moved, []);
    assert.equal(r.failed.length, 1);
    assert.ok(r.failed[0]!.startsWith("01_bad.json"));
    assert.deepEqual(JSON.parse(fs.readFileSync(ownersFile, "utf8")), { "01_bad.json": "profile" }, "没挪走的还在 calcs/,owner 表不能先把它删了");
  } finally {
    try { fs.chmodSync(bin, 0o700); } catch { /* 可能不存在 */ }
    fs.rmSync(runDir, { recursive: true, force: true });
    fs.rmSync(outside, { recursive: true, force: true });
  }
});

test("🔴 owner 表本身被换成链接:清理不挪、计算不算,外面那份表不被读也不被改(#62 第二轮审查)", { skip: process.platform === "win32" }, () => {
  const { runDir, ctx } = miniRun("vra-owners-link-");
  const outside = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), "vra-owners-outside-"));
  const calcs = path.join(runDir, "calcs");
  fs.mkdirSync(calcs);
  // 05 合法、只是来历不明:伪造的 owner 表把它和一份写坏的都记成本阶段的
  fs.writeFileSync(path.join(calcs, "05_good.json"), JSON.stringify(calcRec("calc-cccccccccccccccc", [{ ref_type: "evidence", ref_id: "ev-abcdef" }])));
  fs.writeFileSync(path.join(calcs, "06_bad.json"), JSON.stringify(calcRec("calc-dddddddddddddddd", [{ ref_type: "evidence", ref_id: "ev-999999" }])));
  const forged = path.join(outside, "owners.json");
  const forgedText = JSON.stringify({ "05_good.json": "profile", "06_bad.json": "profile" });
  fs.writeFileSync(forged, forgedText);
  fs.symlinkSync(forged, path.join(runDir, ".vibe", "calc-owners.json"));
  try {
    const r = discardBrokenStageCalcs(ctx, "profile");
    assert.deepEqual(r.moved, []);
    assert.equal(r.failed.length, 1);
    assert.ok(r.failed[0]!.startsWith("path_not_allowed"), r.failed[0]);
    assert.deepEqual(fs.readdirSync(calcs).sort(), ["05_good.json", "06_bad.json"]);
    assert.throws(() => callRunTool(ctx, "calculate", { function: "ratio", args: { numerator: 1, denominator: 4 }, output_file: "07_ratio.json", evidence_ids: ["ev-abcdef"] }),
      (e: unknown) => e instanceof RunToolsError && e.code === "path_not_allowed");
    assert.ok(!fs.existsSync(path.join(calcs, "07_ratio.json")));
    assert.equal(fs.readFileSync(forged, "utf8"), forgedText, "外面那份表不许被改写");
    assert.ok(fs.lstatSync(path.join(runDir, ".vibe", "calc-owners.json")).isSymbolicLink(), "链接本身也不许被换掉");
  } finally {
    fs.rmSync(runDir, { recursive: true, force: true });
    fs.rmSync(outside, { recursive: true, force: true });
  }
});

test("🔴 清理时一份挪不动:别的照挪,挪完新悬空的也接着清;owner 表只留挪不动的那份(#62 第二轮审查)", () => {
  const { runDir, ctx } = miniRun("vra-discard-partial-");
  const calcs = path.join(runDir, "calcs");
  fs.mkdirSync(calcs);
  const put = (name: string, body: unknown) => fs.writeFileSync(path.join(calcs, name), JSON.stringify(body));
  put("01_busy.json", calcRec("calc-aaaaaaaaaaaaaaaa", [{ ref_type: "evidence", ref_id: "ev-999999" }]));
  put("02_bad.json", calcRec("calc-bbbbbbbbbbbbbbbb", [{ ref_type: "evidence", ref_id: "ev-999999" }]));
  // 03 引用 02:02 挪走以后它才悬空,要在下一遍扫到
  put("03_chained.json", calcRec("calc-cccccccccccccccc", [{ ref_type: "calculation", ref_id: "calc-bbbbbbbbbbbbbbbb" }]));
  put("04_good.json", calcRec("calc-dddddddddddddddd", [{ ref_type: "evidence", ref_id: "ev-abcdef" }]));
  const ownersFile = path.join(runDir, ".vibe", "calc-owners.json");
  fs.writeFileSync(ownersFile, JSON.stringify({ "01_busy.json": "profile", "02_bad.json": "profile", "03_chained.json": "profile", "04_good.json": "profile" }));
  const realRename = fs.renameSync;
  const busy = mock.method(fs, "renameSync", (from: fs.PathLike, to: fs.PathLike) => {
    if (path.basename(String(from)) === "01_busy.json") throw Object.assign(new Error("EBUSY: resource busy or locked"), { code: "EBUSY" });
    return realRename(from, to);
  });
  try {
    const r = discardBrokenStageCalcs(ctx, "profile");
    assert.deepEqual([...r.moved].sort(), ["02_bad.json", "03_chained.json"], "01 挪不动不该挡住 02,也不该让 03 留在原地");
    assert.equal(r.failed.length, 1);
    assert.ok(r.failed[0]!.startsWith("01_busy.json") && r.failed[0]!.includes("EBUSY"), r.failed[0]);
    assert.equal(r.ownersError, undefined);
    assert.deepEqual(fs.readdirSync(calcs).sort(), ["01_busy.json", "04_good.json"]);
    assert.deepEqual(JSON.parse(fs.readFileSync(ownersFile, "utf8")), { "01_busy.json": "profile", "04_good.json": "profile" });
    const tries = busy.mock.calls.filter((c) => path.basename(String(c.arguments[0])) === "01_busy.json").length;
    assert.equal(tries, 1, "挪不动的只试一次,不在同一次清理里反复试");
  } finally {
    busy.mock.restore();
    fs.rmSync(runDir, { recursive: true, force: true });
  }
});

test("🔴 清理时 owner 表写不进去:已挪走的照实报出来,不当成什么都没挪(#62 第二轮审查)", () => {
  const { runDir, ctx } = miniRun("vra-discard-owners-fail-");
  const calcs = path.join(runDir, "calcs");
  fs.mkdirSync(calcs);
  fs.writeFileSync(path.join(calcs, "01_bad.json"), JSON.stringify(calcRec("calc-aaaaaaaaaaaaaaaa", [{ ref_type: "evidence", ref_id: "ev-999999" }])));
  const ownersFile = path.join(runDir, ".vibe", "calc-owners.json");
  fs.writeFileSync(ownersFile, JSON.stringify({ "01_bad.json": "profile" }));
  const realRename = fs.renameSync;
  const fail = mock.method(fs, "renameSync", (from: fs.PathLike, to: fs.PathLike) => {
    if (path.basename(String(to)) === "calc-owners.json") throw Object.assign(new Error("ENOSPC: no space left on device"), { code: "ENOSPC" });
    return realRename(from, to);
  });
  try {
    const r = discardBrokenStageCalcs(ctx, "profile");
    assert.deepEqual(r.moved, ["01_bad.json"]);
    assert.deepEqual(r.failed, []);
    assert.ok(r.ownersError?.includes("ENOSPC"), r.ownersError);
    assert.deepEqual(fs.readdirSync(calcs), [], "文件确实挪走了");
    assert.equal(fs.readdirSync(path.join(runDir, ".vibe", "discarded-calcs")).length, 1);
  } finally {
    fail.mock.restore();
    fs.rmSync(runDir, { recursive: true, force: true });
  }
});
