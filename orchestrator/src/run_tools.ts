/**
 * **受控工具运行时**(Core):一次运行里,模型能做的全部动作就这五件。
 *
 * 列产物 / 读产物 / 调确定性计算器 / 写当前阶段 / 写报告 —— 没有 Shell、没有网络、没有任意文件访问。
 * 换个垂类(餐饮、法务…)这五件事一行都不用重写,所以它们属于 Core;
 * 具体能算什么(calc 函数)、阶段叫什么名字,才是垂类的事。
 *
 * 🔴 **为什么要有 registry,而不是两个引擎各写一套分发**:
 *    入参 schema 必须**只有一份**。本机 Agent 走 MCP、模型 API 走 function calling,
 *    如果各自手写一套工具表,迟早有一边漏掉校验 —— 而漏掉的那边**不会报错**,
 *    只会开始接受本该被拒的参数。测试断言"两个分发器恰好调了同一个函数"挡不住这个,
 *    只有**共同生成**才是结构性保证:两条路都必须经 `callRunTool()` 这一个入口。
 *
 * ⚠️ 本文件从 finance/run_tools_mcp.ts 搬来;那个路径仍然存在(本机 Agent 按路径把它当 MCP 服务器拉起),现在是一层薄入口。
 */
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

import { z } from "zod";

import { NOFOLLOW_FLAG, atomicWrite, readJsonIfExists, writeJson } from "./fsutil.ts";
import { loadCalcs, loadFetch, mergeEvidence } from "./merge.ts";
import { readTurnContext } from "./turn_context.ts";
import { currentPlugin } from "./plugin.ts";
import { calcRecordSchema, validateCalcRecord, validateStageOutput } from "./schemas.ts";

export const MAX_READ_CHARS = 1_000_000;
const CALC_FILE_RE = /^\d{2}_[a-z0-9][a-z0-9_]{0,80}\.json$/;
const CALC_FUNCTION_RE = /^[a-z][a-z0-9_]{0,80}$/;
const CALC_OWNERS_REL = path.join(".vibe", "calc-owners.json");

/** 与落盘契约共用引用格式，让模型在工具调用时修正，而不是等整个阶段结束。 */
function referenceIdSchema(kind: "evidence" | "calculation") {
  const variant = calcRecordSchema.properties.inputs_refs.items.oneOf.find(v => v.properties.ref_type.const === kind);
  if (!variant) throw new Error(`计算契约缺少引用类型:${kind}`);
  return z.string().regex(new RegExp(variant.properties.ref_id.pattern));
}

export interface RunToolsContext {
  runDir: string;
  repoRoot: string;
  python: string;
}

export class RunToolsError extends Error {
  readonly code: string;
  constructor(code: string, message: string) { super(message); this.name = "RunToolsError"; this.code = code; }
}

/**
 * 当前阶段来自磁盘上的 turn 上下文,**不是**函数入参 —— 编排器每个 turn 前写一次。
 * 这样模型无法自称在别的阶段:它连"我是哪个阶段"都不是自己说了算。
 */
function currentStage(ctx: RunToolsContext): string {
  // 上下文在 .vibe/ 里:它若被换成指向外部的链接,一份伪造的上下文就能让模型冒充别的阶段
  const turn = runSubdir(ctx, ".vibe") ? readTurnContext(ctx.runDir) : null;
  if (!turn?.stage || path.resolve(turn.run_dir) !== path.resolve(ctx.runDir)) {
    throw new RunToolsError("turn_context_missing", "当前阶段上下文缺失或与运行目录不一致");
  }
  return turn.stage;
}

type RunSubdir = "fetch" | "calcs" | "stages" | ".vibe";

/**
 * 运行目录子目录的边界(读、列、算、写共用)。只查末级文件不够:`fetch/` 本身被换成指向外部的符号链接时,
 * `fetch/x.json` 字面上仍在 RUN 内、末级也是普通文件,读写却落到了运行目录外。
 * 这里要求子目录是真目录(不是链接),且真实路径就是「运行目录的真实路径/子目录名」。
 * 不存在时:`create` 为真就建这一层,否则返回 null。
 */
function runSubdir(ctx: Pick<RunToolsContext, "runDir">, dir: RunSubdir, create = false): string | null {
  const base = path.join(ctx.runDir, dir);
  let st: fs.Stats;
  try { st = fs.lstatSync(base); }
  catch (e) {
    if ((e as NodeJS.ErrnoException).code !== "ENOENT") throw e;
    if (!create) return null;
    fs.mkdirSync(base);
    st = fs.lstatSync(base);
  }
  if (st.isSymbolicLink() || !st.isDirectory() || fs.realpathSync(base) !== path.join(fs.realpathSync(ctx.runDir), dir)) {
    throw new RunToolsError("path_not_allowed", `运行目录里的 ${dir}/ 不是普通子目录(可能被换成了符号链接),拒绝访问`);
  }
  return base;
}

function safeReadable(ctx: RunToolsContext, rel: string): string {
  // 施工单与方法手册把运行目录写作 RUN/,模型常原样照抄 ⇒ 去掉这一个前缀再按白名单判(白名单本身不放宽)
  const normalized = String(rel ?? "").replaceAll("\\", "/").replace(/^RUN\//, "");
  const allowed = normalized === "conflicts.json" || normalized === "report.md" ||
    /^(fetch|calcs|stages)\/[A-Za-z0-9._-]+\.json$/.test(normalized);
  if (!allowed || normalized.includes("..")) throw new RunToolsError("path_not_allowed", `不允许读取:${rel}`);
  const parts = normalized.split("/");
  const dir = parts.length === 2 ? runSubdir(ctx, parts[0] as RunSubdir) : ctx.runDir;
  const target = dir === null ? null : path.join(dir, parts[parts.length - 1]!);
  let st: fs.Stats | null = null;
  try { st = target ? fs.lstatSync(target) : null; } catch { st = null; }
  if (!target || !st || !st.isFile() || st.isSymbolicLink()) {
    throw new RunToolsError("file_unavailable", `文件不存在或不是普通文件:${rel}`);
  }
  return target;
}

function boundedText(text: string, offset = 0, limit = 200_000): { text: string; offset: number; next_offset: number | null; total_chars: number } {
  const start = Math.max(0, Math.min(Number.isInteger(offset) ? offset : 0, text.length));
  const size = Math.max(1, Math.min(Number.isInteger(limit) ? limit : 200_000, MAX_READ_CHARS));
  const end = Math.min(text.length, start + size);
  return { text: text.slice(start, end), offset: start, next_offset: end < text.length ? end : null, total_chars: text.length };
}

export function listRunFiles(ctx: RunToolsContext): { files: { path: string; bytes: number }[]; stage: string } {
  const files: { path: string; bytes: number }[] = [];
  for (const dir of ["fetch", "calcs", "stages"] as const) {
    const base = runSubdir(ctx, dir);
    if (!base) continue;
    for (const name of fs.readdirSync(base).filter((x) => /^[A-Za-z0-9._-]+\.json$/.test(x)).sort()) {
      const file = path.join(base, name);
      const st = fs.lstatSync(file);
      if (st.isFile() && !st.isSymbolicLink()) files.push({ path: `${dir}/${name}`, bytes: st.size });
    }
  }
  for (const name of ["conflicts.json", "report.md"]) {
    const file = path.join(ctx.runDir, name);
    if (fs.existsSync(file) && fs.lstatSync(file).isFile() && !fs.lstatSync(file).isSymbolicLink()) files.push({ path: name, bytes: fs.statSync(file).size });
  }
  return { files, stage: currentStage(ctx) };
}

export function readRunFile(ctx: RunToolsContext, rel: string, offset?: number, limit?: number): ReturnType<typeof boundedText> & { path: string } {
  const file = safeReadable(ctx, rel);
  // 末级在检查与打开之间被换成链接也不跟随
  const fd = fs.openSync(file, fs.constants.O_RDONLY | NOFOLLOW_FLAG);
  let text: string;
  try { text = fs.readFileSync(fd, "utf8"); } finally { fs.closeSync(fd); }
  return { path: path.relative(ctx.runDir, file).split(path.sep).join("/"), ...boundedText(text, offset, limit) };
}

/**
 * 本次运行里真实存在的证据 / 计算 id。
 * 🔴 必须与 validator 的 `loadRun` **同一套读法**(取数信封合并去重、calcs/ 下带 calculation_id 的记录):
 *    这里放行而 validator 拒收,模型就又回到「阶段末才知道」;这里拒而 validator 收,就是误伤。
 */
function knownReferenceIds(ctx: Pick<RunToolsContext, "runDir">): { evidence: Set<string>; calculation: Set<string> } {
  const evidence = new Set<string>(runSubdir(ctx, "fetch") ? mergeEvidence(loadFetch(ctx.runDir)).evidence.map((e) => e.id) : []);
  const calculation = new Set<string>(runSubdir(ctx, "calcs")
    ? loadCalcs(ctx.runDir).map((c) => c.record?.calculation_id).filter((id): id is string => typeof id === "string" && id.length > 0)
    : []);
  return { evidence, calculation };
}

/**
 * 阶段**重试前**由编排器调用:把本阶段上一轮写坏的计算文件移出 calcs/。
 *
 * 🔴 为什么要编排器来清:validator 每个阶段都核对 calcs/ 下**全部**计算文件,模型却没有删除工具,
 *    别的阶段又不许覆盖(owner 表)。一份引用了不存在 id 的文件一旦落盘,本阶段重试只能另写 *_new.json,
 *    坏文件原地不动 ⇒ 这个阶段和它后面的每个阶段都被同一条错误判失败(#62:四个阶段连环 failed)。
 * 只动**本阶段创建**、且 validator 必然拒收的文件(不是合法 JSON / 不符计算契约 / 成功却没有输入引用 / 引用了不存在的 id);
 * output.status=error / not_meaningful 的记录是正当的审计痕迹,不动。
 * 移到 .vibe/discarded-calcs/ 而不是删掉:事后还能查它当时写了什么。
 */
export function discardBrokenStageCalcs(ctx: Pick<RunToolsContext, "runDir">, stage: string): DiscardResult {
  const moved: string[] = [];
  const failed: string[] = [];
  let owners: Record<string, string>;
  // 🔴 这里**不往外抛**:它跑在编排器保存阶段记录之前,出错只能变成 failed 里的一条说明(审查第二轮 P2)
  try {
    // .vibe/ 和 owner 表先过边界再读:任一个被换成指向外部的链接,一份伪造的 owner 表就能让这里去挪别的文件
    if (!runSubdir(ctx, "calcs") || !runSubdir(ctx, ".vibe")) return { moved, failed };
    owners = readCalcOwners(ctx);
  } catch (e) {
    failed.push(errorText(e));
    return { moved, failed };
  }
  const ownersFile = path.join(ctx.runDir, CALC_OWNERS_REL);
  let ownersError: string | undefined;
  const stuck = new Set<string>();
  try {
    // 移走一份,可能让本阶段引用它的另一份变成悬空引用 ⇒ 反复扫,直到某一轮一份都没挪成。
    // 挪不动的(Windows 上文件被占用等)记下来跳过,别的照挪:不因一份挪不动,让后面新悬空的那些留在原地
    for (;;) {
      const known = knownReferenceIds(ctx);
      const broken = loadCalcs(ctx.runDir).filter(({ file, record }) => {
        const name = path.basename(file);
        if (owners[name] !== stage || stuck.has(name)) return false;
        if (!record || validateCalcRecord(record).length) return true;
        // 与 validator 第 4 节逐条对应:成功的计算必须有输入引用;引用必须真实存在
        if (record.output.status === "ok" && !(record.inputs_refs ?? []).length) return true;
        return (record.inputs_refs ?? []).some((r) =>
          r.ref_type === "evidence" ? !known.evidence.has(r.ref_id) : !known.calculation.has(r.ref_id));
      });
      if (!broken.length) break;
      const bin = discardBin(ctx);
      let progressed = false;
      for (const { file } of broken) {
        const name = path.basename(file);
        try { fs.renameSync(file, freeTarget(bin, name)); }
        catch (e) { stuck.add(name); failed.push(`${name}(${(e as Error).message})`); continue; }
        delete owners[name];
        moved.push(name);
        progressed = true;
      }
      if (!progressed) break;
    }
  } catch (e) {
    failed.push(errorText(e));
  } finally {
    // 已经挪走的不能还挂在 owner 表上;写表本身失败也只记下,不抹掉已挪走的清单
    if (moved.length) {
      try { writeJson(ownersFile, owners); }
      catch (e) { ownersError = errorText(e); }
    }
  }
  return ownersError === undefined ? { moved, failed } : { moved, failed, ownersError };
}

export type DiscardResult = {
  /** 挪进 .vibe/discarded-calcs/ 的文件名 */
  moved: string[];
  /** 没挪成的文件(带原因),或清理在哪一步出错 */
  failed: string[];
  /** 文件挪走了,但把它们从 owner 表里删掉那一步写盘失败 */
  ownersError?: string;
};

function errorText(e: unknown): string {
  if (e instanceof RunToolsError) return `${e.code}: ${e.message}`;
  return e instanceof Error ? e.message : String(e);
}

/**
 * owner 表(谁创建了哪份计算文件)。`.vibe/` 过了边界还不够:表本身被换成指向外部的链接时,
 * 读到的是一份运行目录外、谁都能改的表。不存在就是空表;是链接或不是普通文件就拒绝。
 */
function readCalcOwners(ctx: Pick<RunToolsContext, "runDir">): Record<string, string> {
  const file = path.join(ctx.runDir, CALC_OWNERS_REL);
  let st: fs.Stats;
  try { st = fs.lstatSync(file); }
  catch (e) { if ((e as NodeJS.ErrnoException).code === "ENOENT") return {}; throw e; }
  if (st.isSymbolicLink() || !st.isFile()) {
    throw new RunToolsError("path_not_allowed", ".vibe/calc-owners.json 不是普通文件(可能被换成了符号链接),拒绝读取");
  }
  return readJsonIfExists<Record<string, string>>(file) ?? {};
}

/** 归档目录:必须是 .vibe/ 下的真目录。它若是链接(或 Windows 目录联接),清理就会把文件挪到运行目录外。 */
function discardBin(ctx: Pick<RunToolsContext, "runDir">): string {
  const vibe = runSubdir(ctx, ".vibe")!;
  const bin = path.join(vibe, "discarded-calcs");
  try { fs.mkdirSync(bin); }
  catch (e) { if ((e as NodeJS.ErrnoException).code !== "EEXIST") throw e; }
  const st = fs.lstatSync(bin);
  if (st.isSymbolicLink() || !st.isDirectory() || fs.realpathSync(bin) !== path.join(fs.realpathSync(vibe), "discarded-calcs")) {
    throw new RunToolsError("path_not_allowed", ".vibe/discarded-calcs/ 不是普通子目录(可能被换成了符号链接),不往里挪文件");
  }
  return bin;
}

/** 归档里不覆盖已有文件:同一毫秒挪两次同名文件,也各留一份 */
function freeTarget(bin: string, name: string): string {
  const stamp = Date.now();
  for (let n = 0; ; n++) {
    const candidate = path.join(bin, n ? `${stamp}-${n}-${name}` : `${stamp}-${name}`);
    try { fs.lstatSync(candidate); }
    catch (e) { if ((e as NodeJS.ErrnoException).code === "ENOENT") return candidate; throw e; }
  }
}

/**
 * 这份结果写进 `output_file` 之后,引用还成不成立。入口那道检查只看「调用前」,两种情况它看不到:
 * - 成功的计算却没有输入引用:validator 第 4 节必拒,落盘就又回到「阶段末才知道、文件删不掉」;
 * - 用同一个文件名重算:旧记录的 id 随之消失,引用它的计算(包括这一份自己)当场悬空。
 * 返回错误码和要告诉模型的话;没问题返回 null。
 */
function postWriteProblem(ctx: Pick<RunToolsContext, "runDir">, outputFile: string, record: Record<string, unknown>): { code: string; message: string } | null {
  const refs = Array.isArray(record.inputs_refs) ? record.inputs_refs as { ref_type?: unknown; ref_id?: unknown }[] : [];
  const status = (record.output as { status?: unknown } | undefined)?.status;
  if (status === "ok" && !refs.length) {
    return { code: "missing_inputs", message: "这次计算成功了,但没有带任何输入引用(evidence_ids / calculation_ids),validator 会拒收这份记录,所以本次没有写入 calcs/。" +
      "请带上它实际用到的 ev- / calc- id 重算;没有可引用的输入,就别算这一项,按方法手册写进当前阶段 stage_output 的 gaps。" };
  }
  const target = path.join(ctx.runDir, "calcs", outputFile);
  const oldId = (readJsonIfExists<{ calculation_id?: unknown }>(target) ?? {}).calculation_id;
  if (typeof oldId !== "string" || !oldId || oldId === record.calculation_id) return null;
  // 🔴 「别的文件」不含指向 output_file 这个目录项的链接:写入是换掉这个目录项,链接跟着指到新内容,
  //    旧 id 照样消失(审查第二轮 P2)。硬链接是另一个目录项,旧内容留着,算真副本。
  const realOf = (f: string) => { try { return fs.realpathSync(f); } catch { return f; } };
  const realTarget = path.join(realOf(path.dirname(target)), outputFile);
  const others = loadCalcs(ctx.runDir).filter(({ file }) => path.basename(file) !== outputFile && realOf(file) !== realTarget);
  if (others.some(({ record: r }) => r?.calculation_id === oldId)) return null;   // 别的文件里还有同一个 id,覆盖不会让它消失
  const cites = (list: unknown) => Array.isArray(list) &&
    list.some((x) => (x as { ref_type?: unknown })?.ref_type === "calculation" && (x as { ref_id?: unknown })?.ref_id === oldId);
  const users = [
    ...(cites(refs) ? ["这次的结果本身"] : []),
    ...others.filter(({ record: r }) => cites(r?.inputs_refs)).map(({ file }) => path.basename(file)),
  ];
  if (!users.length) return null;
  return { code: "would_orphan_reference", message:
    `${outputFile} 里现有的计算 ${oldId} 正被 ${users.join("、")} 引用;用同名文件覆盖后这个 id 就不存在了,引用会悬空,所以本次没有写入。` +
    "请换一个新的 output_file(两位数字 + 下划线 + 名字)写这次的结果。" };
}

export function runCalculation(ctx: RunToolsContext, input: {
  function: string; args: Record<string, unknown>; evidence_ids?: string[]; calculation_ids?: string[]; output_file: string;
}): Record<string, unknown> {
  const stage = currentStage(ctx);
  if (!CALC_FUNCTION_RE.test(input.function)) throw new RunToolsError("bad_function", "计算函数名格式非法");
  // 🔴 `list` 是计算器的**元命令**,不是计算函数:它打印函数清单(合法 JSON、退出码 0),
  //    照写进 calcs/ 就是一份没有 output 字段的假记录,validator 读到它会当场崩。
  //    ⇒ 拒绝写盘,但**把清单给模型** —— 它想知道有哪些函数是正当需求,尤其在拿不到
  //      方法论说明的通道里(2026-09-04 真踩:模型正是这么试探的)。
  if (input.function === "list") {
    let available = "(清单获取失败)";
    try {
      const probe = spawnSync(ctx.python, [path.join(ctx.repoRoot, "calc", "cli.py"), "list"],
        { cwd: ctx.runDir, encoding: "utf8", timeout: 30_000, maxBuffer: 2 * 1024 * 1024, windowsHide: true });
      const fns = (JSON.parse(probe.stdout || "{}") as { functions?: Record<string, string> }).functions;
      if (fns) available = Object.keys(fns).join(", ");
    } catch { /* 拿不到就如实说拿不到,不编 */ }
    throw new RunToolsError("not_a_calculation",
      `list 是计算器的元命令,不产生计算记录,因此不会写入 calcs/。可用的计算函数:${available}。` +
      "请改用其中一个具体函数,并给出它需要的 args 与 evidence_ids。");
  }
  if (!CALC_FILE_RE.test(input.output_file)) throw new RunToolsError("bad_output_file", "output_file 必须形如 NN_name.json(两位数字 + 下划线 + 小写标识符)");
  // 🔴 引用必须**在本次运行里真实存在**,在落盘前就拦(#62)。只查格式时,模型编出来的 calc-/ev- id
  //    照样写进 calcs/,要等阶段结束 validator 才报;那时模型已经没法删掉这份文件,
  //    重试只会另写一份,坏文件一直拖着本阶段和后面所有阶段失败。当场报错,它才能改用真实 id 或写缺口。
  const wantEvidence = [...new Set(input.evidence_ids ?? [])];
  const wantCalcs = [...new Set(input.calculation_ids ?? [])];
  if (wantEvidence.length || wantCalcs.length) {
    const known = knownReferenceIds(ctx);
    const unknown = [...wantEvidence.filter((id) => !known.evidence.has(id)).map((id) => `evidence ${id}`),
      ...wantCalcs.filter((id) => !known.calculation.has(id)).map((id) => `calculation ${id}`)];
    if (unknown.length) {
      throw new RunToolsError("unknown_reference",
        `这些引用在本次运行里不存在:${unknown.slice(0, 8).join("、")}${unknown.length > 8 ? ` 等 ${unknown.length} 个` : ""}。本次没有写入 calcs/。` +
        "请先用 list_run_files / read_run_file 查到真实的 ev- / calc- id 再算;如果需要的输入本次确实没有" +
        "(比如必需取数失败、上游计算没做成),不要编 id,按方法手册把这一项写进当前阶段 stage_output 的 gaps。");
    }
  }
  const calcDir = runSubdir(ctx, "calcs", true)!;
  const scratchDir = runSubdir(ctx, ".vibe", true)!;
  const ownersFile = path.join(ctx.runDir, CALC_OWNERS_REL);
  const owners = readCalcOwners(ctx);
  const target = path.join(calcDir, input.output_file);
  if (fs.existsSync(target) && owners[input.output_file] !== stage) {
    throw new RunToolsError("calc_owned_by_other_stage", `${input.output_file} 已由 ${owners[input.output_file] ?? "先前运行"} 阶段创建，当前 ${stage} 阶段不得覆盖`);
  }
  const argsFile = path.join(scratchDir, `calc-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}.json`);
  writeJson(argsFile, input.args ?? {});
  const cli = path.join(ctx.repoRoot, "calc", "cli.py");
  const argv = [cli, input.function, "--args-file", argsFile, "--run-dir", ctx.runDir];
  if (input.evidence_ids?.length) argv.push("--evidence", ...input.evidence_ids);
  if (input.calculation_ids?.length) argv.push("--calc", ...input.calculation_ids);
  let proc;
  try {
    proc = spawnSync(ctx.python, argv, { cwd: ctx.runDir, encoding: "utf8", timeout: 120_000, maxBuffer: 8 * 1024 * 1024, windowsHide: true });
  } finally {
    try { fs.unlinkSync(argsFile); } catch { /* best effort */ }
  }
  if (proc.error) throw new RunToolsError("calc_start_failed", `计算器无法启动:${proc.error.message}`);
  let record: Record<string, unknown>;
  try { record = JSON.parse(proc.stdout || "") as Record<string, unknown>; }
  catch { throw new RunToolsError("calc_bad_output", `计算器未返回合法 JSON(退出码 ${proc.status ?? "unknown"})`); }
  // ⚠️ **刻意不按退出码拒收**:calc/cli.py 对 `not_meaningful` 退 2、对 error/bad_args 退 3,
  //    但这两种情况都会打印结构完整的记录。它们**应该**落盘 —— 那是审计痕迹,
  //    而 validator 负责不把它们当有效计算(validator.ts:279 起:"只收没有失败的;
  //    output.status=error 的记录也带着合法 calculation_id 与函数名")。
  //    ⇒ 在这里加退出码拦截,反而会让失败的计算在账本上凭空消失。改这段前先读那一段。
  const problem = postWriteProblem(ctx, input.output_file, record);
  if (problem) throw new RunToolsError(problem.code, problem.message);
  atomicWrite(target, `${JSON.stringify(record, null, 2)}\n`);
  owners[input.output_file] = stage;
  writeJson(ownersFile, owners);
  return record;
}

export function writeStageOutput(ctx: RunToolsContext, stageOutput: Record<string, unknown>): { written: string; stage: string } {
  const stage = currentStage(ctx);
  const stagesDir = runSubdir(ctx, "stages", true)!;
  if (stageOutput.stage !== stage) throw new RunToolsError("wrong_stage", `当前阶段是 ${stage}，不能写 ${String(stageOutput.stage)}`);
  const errors = validateStageOutput(stage, stageOutput);
  if (errors.length) throw new RunToolsError("stage_schema_invalid", errors.slice(0, 8).join("; "));
  writeJson(path.join(stagesDir, `${stage}.json`), stageOutput);
  return { written: `stages/${stage}.json`, stage };
}

export function writeReport(ctx: RunToolsContext, markdown: string, stageOutput?: Record<string, unknown>): { written: string[] } {
  const stage = currentStage(ctx);
  // 报告阶段由契约给,Core 不写死阶段名(与 orchestrate.ts 同一条规矩,全审 r4)
  const reportStage = currentPlugin().reportStage;
  if (stage !== reportStage) throw new RunToolsError("wrong_stage", `只有 ${reportStage} 阶段可以写报告`);
  if (!markdown.trim() || markdown.length > 2_000_000) throw new RunToolsError("bad_report", "报告为空或超过 2,000,000 字符");
  const stageRel = `stages/${reportStage}.json`;
  if (stageOutput) writeStageOutput(ctx, stageOutput);
  else {
    const stagesDir = runSubdir(ctx, "stages");
    if (!stagesDir || !readJsonIfExists(path.join(stagesDir, `${reportStage}.json`))) throw new RunToolsError("report_stage_missing", "首次写报告必须同时提交 stage_output");
  }
  atomicWrite(path.join(ctx.runDir, "report.md"), markdown.endsWith("\n") ? markdown : `${markdown}\n`);
  return { written: ["report.md", stageRel] };
}

// ─────────────────────────── 工具 registry ───────────────────────────

export interface RunToolDef {
  name: string;
  title: string;
  description: string;
  /** 入参 schema:**唯一真理源**。MCP 直接用它注册,直连用 z.toJSONSchema 转成 function calling 的参数表。 */
  inputShape: z.ZodRawShape;
  /**
   * 并发策略。
   * `exclusive` = 同一运行内必须串行执行。
   * ⚠️ 当前实现全是**同步**的(spawnSync + 同步 fs),JS 单线程下不可能交错,所以此刻它是声明而非机制。
   *    但 `calculate` 的 owner 表是"读—检查—写目标—写 owner"四步,**一旦有人把它改成异步就会真的竞态**。
   *    改成 async 之前必须先在这里加锁 —— 别以为现在没事就永远没事。
   */
  concurrency: "exclusive" | "parallel_safe";
  run: (ctx: RunToolsContext, args: Record<string, unknown>) => unknown;
}

// 先标成 RunToolDef[] 再冻结:直接 `Object.freeze([...])` 会让 TS 把各条目的 inputShape
// 推成"所有键的可选联合",于是每个 shape 都不再满足 ZodRawShape。
const TOOL_DEFS: RunToolDef[] = [
  {
    name: "list_run_files",
    title: "列出本次运行文件",
    description: "列出本次运行可读的 fetch/calcs/stages JSON、冲突集和报告。",
    inputShape: {},
    concurrency: "parallel_safe",
    run: (ctx: RunToolsContext) => listRunFiles(ctx),
  },
  {
    name: "read_run_file",
    title: "读取本次运行文件",
    description: "只读本次运行的净化 JSON 或报告；大文件可用 offset/limit_chars 分段。",
    inputShape: { path: z.string(), offset: z.number().int().min(0).optional(), limit_chars: z.number().int().min(1).max(MAX_READ_CHARS).optional() },
    concurrency: "parallel_safe",
    run: (ctx: RunToolsContext, a: Record<string, unknown>) => readRunFile(ctx, a.path as string, a.offset as number | undefined, a.limit_chars as number | undefined),
  },
  {
    name: "calculate",
    title: "确定性计算",
    description: "调用产品 calc 纯函数并把结果写入 calcs/。所有输入证据和上游 calculation id 必须完整列出。",
    inputShape: {
      function: z.string(), args: z.record(z.string(), z.unknown()),
      evidence_ids: z.array(referenceIdSchema("evidence")).optional(),
      calculation_ids: z.array(referenceIdSchema("calculation")).optional(), output_file: z.string(),
    },
    concurrency: "exclusive",
    run: (ctx: RunToolsContext, a: Record<string, unknown>) => runCalculation(ctx, a as unknown as Parameters<typeof runCalculation>[1]),
  },
  {
    name: "write_stage",
    title: "写当前阶段产物",
    description: "按当前阶段 schema 写 stages/<stage>.json；不能写别的阶段。",
    inputShape: { stage_output: z.record(z.string(), z.unknown()) },
    concurrency: "exclusive",
    run: (ctx: RunToolsContext, a: Record<string, unknown>) => writeStageOutput(ctx, a.stage_output as Record<string, unknown>),
  },
  {
    name: "write_report",
    title: "写研究报告",
    description: "只在 report 阶段写 report.md；首次调用同时提交 report 阶段 JSON，合规重写时可只传 markdown。",
    inputShape: { markdown: z.string(), stage_output: z.record(z.string(), z.unknown()).optional() },
    concurrency: "exclusive",
    run: (ctx: RunToolsContext, a: Record<string, unknown>) => writeReport(ctx, a.markdown as string, a.stage_output as Record<string, unknown> | undefined),
  },
];

export const RUN_TOOLS: readonly RunToolDef[] = Object.freeze(TOOL_DEFS);

export function runToolByName(name: string): RunToolDef {
  const def = RUN_TOOLS.find((t) => t.name === name);
  if (!def) throw new RunToolsError("unknown_tool", `没有这个工具:${name}(可用:${RUN_TOOLS.map((t) => t.name).join(", ")})`);
  return def;
}

/**
 * **两个引擎共用的唯一调用入口**。
 * 先按 registry 里那份 schema 校验入参,再执行 —— 谁也别想绕开校验自己去调实现函数。
 */
export function callRunTool(ctx: RunToolsContext, name: string, rawArgs: unknown): unknown {
  const def = runToolByName(name);
  const parsed = z.object(def.inputShape).safeParse(rawArgs ?? {});
  if (!parsed.success) {
    const detail = parsed.error.issues.slice(0, 4).map((i) => `${i.path.join(".") || "(根)"}: ${i.message}`).join("; ");
    throw new RunToolsError("bad_arguments", `${name} 的参数不合法:${detail}`);
  }
  return def.run(ctx, parsed.data as Record<string, unknown>);
}

/** 直连引擎用:把 registry 转成 function calling 的工具表(schema 仍出自同一份 inputShape) */
export function runToolsAsFunctionSpecs(): { name: string; description: string; parameters: Record<string, unknown> }[] {
  return RUN_TOOLS.map((t) => ({
    name: t.name,
    description: t.description,
    parameters: z.toJSONSchema(z.object(t.inputShape)) as Record<string, unknown>,
  }));
}
