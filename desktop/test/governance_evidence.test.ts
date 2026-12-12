import assert from "node:assert/strict";
import test from "node:test";
import { createRequire } from "node:module";
import { createElement, act } from "react";
import { createRoot } from "react-dom/client";
import { withRenderer } from "./helpers/render.ts";

// The repository already ships this DOM implementation through its document reader.
// Give React real event targets for the root and elements with native events.
const requireDocument = createRequire(new URL("../../orchestrator/package.json", import.meta.url));
const { DOMImplementation, DOMParser } = requireDocument("@xmldom/xmldom");
function documentForReact() {
  const document = new DOMImplementation().createDocument("http://www.w3.org/1999/xhtml", "html", null);
  const createDomElement = document.createElement.bind(document);
  document.createElement = (name: string) => {
    const element = createDomElement(name);
    const events = new EventTarget();
    element.addEventListener = events.addEventListener.bind(events);
    element.removeEventListener = events.removeEventListener.bind(events);
    element.dispatchEvent = events.dispatchEvent.bind(events);
    return element;
  };
  const container = document.createElement("div");
  document.documentElement.appendChild(container);
  document.addEventListener = () => {};
  document.defaultView = { document, HTMLIFrameElement: class {} };
  return { container, window: document.defaultView, click(element: object) {
    const event = new Event("click", { bubbles: true });
    Object.defineProperty(event, "target", { value: element });
    container.dispatchEvent(event);
  } };
}
const item = { evidence_id: "ev-000000000001", accession_number: "0002152188-26-000007",
  filing_date: "2026-10-13", form_type: "4/A", reporting_owner_name: "Parker Nicholas P.", reporting_owner_cik: "0002152188",
  raw_sha256: "a".repeat(64), role_director: false, amends_accession_number: "UNKNOWN" };
const list = { status: "partial", items: [item], missing: ["amends_accession_number"] };
const detail = { accession_number: item.accession_number, xpath: "/ownershipDocument/reportingOwner[1]",
  reporting_owner_name: item.reporting_owner_name, raw_sha256: item.raw_sha256,
  node_text: "<reportingOwner><reportingOwnerRelationship><isDirector>0</isDirector><isOfficer>1</isOfficer>" +
    "<isTenPercentOwner>0</isTenPercentOwner><isOther>0</isOther><officerTitle>EVP, Worldwide Field Ops</officerTitle>" +
    "</reportingOwnerRelationship></reportingOwner>" };
const msftItem = { evidence_id: "ev-000000000002", accession_number: "0000789019-26-000157",
  filing_date: "2026-09-01", form_type: "4", reporting_owner_name: "Nadella Satya", reporting_owner_cik: "0001513142",
  raw_sha256: "b".repeat(64), role_director: true };
const msftList = { status: "ok", items: [msftItem], missing: [] };
const msftDetail = { accession_number: msftItem.accession_number, xpath: "/ownershipDocument/reportingOwner[1]",
  reporting_owner_name: msftItem.reporting_owner_name, raw_sha256: msftItem.raw_sha256,
  node_text: "<reportingOwner><reportingOwnerRelationship><isDirector>1</isDirector><isOfficer>1</isOfficer>" +
    "<officerTitle>Chief Executive Officer</officerTitle></reportingOwnerRelationship></reportingOwner>" };

type Harness = {
  show: (symbol: string) => Promise<void>;
  text: () => string;
  click: (label?: string, index?: number) => Promise<void>;
  field: (name: string) => string | undefined;
  xmlDisclosure: () => { open: boolean; label: string; xml: string; codeBlocks: number } | null;
};
async function exercise(reply: (url: URL, signal: AbortSignal) => unknown, check: (h: Harness) => Promise<void>) {
  await withRenderer(async renderer => {
    const { GovernanceEvidenceCard } = await renderer.load("/src/verticals/finance/components/GovernanceEvidenceCard.tsx");
    const dom = documentForReact();
    const oldWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
    const oldAct = Object.getOwnPropertyDescriptor(globalThis, "IS_REACT_ACT_ENVIRONMENT");
    const oldParser = Object.getOwnPropertyDescriptor(globalThis, "DOMParser");
    const oldFetch = globalThis.fetch;
    Object.defineProperty(globalThis, "window", { configurable: true, value: dom.window });
    Object.defineProperty(globalThis, "IS_REACT_ACT_ENVIRONMENT", { configurable: true, value: true });
    Object.defineProperty(globalThis, "DOMParser", { configurable: true, value: DOMParser });
    globalThis.fetch = async (url, init) => Response.json(await reply(new URL(String(url), "http://localhost"), init!.signal!));
    const root = createRoot(dom.container);
    try {
      await check({ show: async symbol => { await act(() => root.render(createElement(GovernanceEvidenceCard, { symbol }))); },
        text: () => dom.container.textContent,
        click: async (label = "查看申报详情", index = 0) => { const button = dom.container.getElementsByTagName("button").item(index);
          assert.equal(button?.textContent, label); await act(() => dom.click(button)); },
        field: name => {
          const terms = Array.from(dom.container.getElementsByTagName("dt") as ArrayLike<HTMLElement>);
          return terms.find(term => term.textContent === name)?.nextSibling?.textContent ?? undefined;
        },
        xmlDisclosure: () => {
          const disclosure = dom.container.getElementsByTagName("details").item(0);
          if (!disclosure) return null;
          return { open: disclosure.hasAttribute("open"), label: disclosure.getElementsByTagName("summary").item(0)?.textContent,
            xml: disclosure.getElementsByTagName("pre").item(0)?.textContent, codeBlocks: dom.container.getElementsByTagName("pre").length };
        },
      });
    } finally {
      await act(() => root.unmount());
      globalThis.fetch = oldFetch;
      if (oldWindow) Object.defineProperty(globalThis, "window", oldWindow); else Reflect.deleteProperty(globalThis, "window");
      if (oldAct) Object.defineProperty(globalThis, "IS_REACT_ACT_ENVIRONMENT", oldAct); else Reflect.deleteProperty(globalThis, "IS_REACT_ACT_ENVIRONMENT");
      if (oldParser) Object.defineProperty(globalThis, "DOMParser", oldParser); else Reflect.deleteProperty(globalThis, "DOMParser");
    }
  });
}

test("NVDA shows the reported false role alongside the amendment gap", async () => {
  await exercise(() => list, async h => {
    await h.show("NVDA");
    for (const text of ["2026-10-13", "4/A", "Parker Nicholas P.", "董事标志为否", "尚未确认这份修订对应的原申报"]) {
      assert.ok(h.text().includes(text), h.text());
    }
    assert.doesNotMatch(h.text(), /UNKNOWN|读取失败/);
  });
});
test("filing details read like a report and keep the original XML collapsed", async () => {
  await exercise(url => url.searchParams.get("evidence_id") === item.evidence_id ? detail : list, async h => {
    await h.show("NVDA"); await h.click();
    for (const text of ["SEC 持股变动申报摘要", "原文已核验", "申报人与发行人的关系", detail.xpath]) {
      assert.ok(h.text().includes(text), h.text());
    }
    const fields = {
      "发行人代码": "NVDA", "申报人": item.reporting_owner_name, "申报人 CIK": item.reporting_owner_cik,
      "申报日期": item.filing_date, "申报号": item.accession_number, "董事": "否",
      "高管": "是", "10% 股东": "否", "其他关系": "否", "高管职务": "EVP, Worldwide Field Ops",
      "修订说明": "尚未确认这份修订对应的原申报。",
    };
    for (const [label, value] of Object.entries(fields)) assert.equal(h.field(label), value, label);
    assert.deepEqual(h.xmlDisclosure(), { open: false, label: "核对原始 XML 片段", xml: detail.node_text, codeBlocks: 1 });
    await h.click("收起申报详情");
    assert.equal(h.xmlDisclosure(), null);
    assert.match(h.text(), /董事标志为否/);
  });
});
test("a failed source read has a retry message and omitted relationship flags stay unknown", async () => {
  let attempts = 0;
  await exercise(url => {
    if (!url.searchParams.has("evidence_id")) return list;
    if (++attempts === 1) throw new Error("fixture connection unavailable");
    return { ...detail, node_text: detail.node_text.replace("<isOther>0</isOther>", "") };
  }, async h => {
    await h.show("NVDA"); await h.click();
    assert.match(h.text(), /暂时无法读取申报详情，请重试/);
    assert.doesNotMatch(h.text(), /原文已核验/);
    assert.match(h.text(), /董事标志为否/);
    await h.click();
    assert.equal(h.field("其他关系"), "未提供");
    assert.doesNotMatch(h.text(), /请重试/);
  });
});
test("MSFT shows the original filing and omits the amendment notice in list and detail", async () => {
  await exercise(url => url.searchParams.has("evidence_id") ? msftDetail : msftList, async h => {
    await h.show("MSFT");
    assert.match(h.text(), /2026-09-01 · Form 4 · Nadella Satya 在本次申报中的董事标志为是/);
    assert.doesNotMatch(h.text(), /修订|原申报号/);
    await h.click();
    assert.equal(h.field("申报号"), "0000789019-26-000157");
    assert.equal(h.field("董事"), "是");
    assert.equal(h.field("高管职务"), "Chief Executive Officer");
    assert.doesNotMatch(h.text(), /修订|原申报号/);
    assert.equal(h.xmlDisclosure()?.xml.includes("<isDirector>1</isDirector>"), true);
  });
});

test("NVDA → MSFT → AAPL ignores late detail and list responses even when fetch ignores abort", async () => {
  const lateNvda = Promise.withResolvers<typeof detail>();
  const lateMsft = Promise.withResolvers<typeof msftList>();
  let nvdaSignal: AbortSignal | undefined;
  let msftSignal: AbortSignal | undefined;
  let msftRequests = 0;
  await exercise((url, signal) => {
    const symbol = url.searchParams.get("symbol");
    if (symbol === "NVDA") {
      if (!url.searchParams.has("evidence_id")) return list;
      nvdaSignal = signal;
      return lateNvda.promise;
    }
    if (symbol === "MSFT" && ++msftRequests === 1) return msftList;
    if (symbol === "MSFT") { msftSignal = signal; return lateMsft.promise; }
    return { status: "empty", items: [], missing: [] };
  }, async h => {
    await h.show("NVDA"); await h.click();
    assert.match(h.text(), /正在核验申报原文/);
    await h.show("MSFT");
    assert.equal(nvdaSignal?.aborted, true);
    await act(() => { lateNvda.resolve(detail); });
    assert.match(h.text(), /Nadella Satya/);
    assert.doesNotMatch(h.text(), /Parker Nicholas P\.|0002152188-26-000007/);
    await h.show("AAPL");
    assert.doesNotMatch(h.text(), /治理证据|Nadella Satya/);

    // A subsequent switch also discards a list still in flight.
    await h.show("MSFT"); await h.show("AAPL");
    assert.equal(msftSignal?.aborted, true);
    await act(() => { lateMsft.resolve(msftList); });
    assert.doesNotMatch(h.text(), /治理证据|Parker Nicholas P\.|Nadella Satya|0000789019-26-000157/);
  });
});

test("A-share announcement displays verified PDF details and clears the old record on symbol change", async () => {
  const item = {
    kind: "cn_ownership_change",
    raw_sha256: "1faea43560fac2d78fc967750a7451b185456899e03572c5dc0c52b72b243a5c",
    evidence_id: "ev-000000000003",
    stockCode: "688041",
    secName: "海光信息",
    announcementId: "1225124326",
    issuer_announcement_number: "2026-014",
    disclosure_date: "2026-04-20",
    shareholder_name: "成都蓝海轻舟企业管理合伙企业（有限合伙）",
    change_direction: "减持",
    change_method: "大宗交易",
    change_period: { start: "2026-04-08", end: "2026-04-17" },
    change_shares: 11_620_000,
    average_price: "UNKNOWN",
    per_trade_details: "UNKNOWN",
  };
  await exercise(url => {
    if (url.searchParams.get("symbol") === "688256") return { status: "empty", items: [], missing: [] };
    assert.equal(url.searchParams.get("symbol"), "688041");
    if (!url.searchParams.has("evidence_id")) return { status: "partial", items: [item], missing: ["average_price", "per_trade_details"] };
    assert.equal(url.searchParams.get("evidence_id"), item.evidence_id);
    return { kind: item.kind, announcementId: item.announcementId, page: 2,
      section: "二、减持计划的实施结果", source_excerpt: "减持数量    11,620,000股；减持均价 233.00元/股；2026-04-08 交易 100股",
      official_disclosure_url: "https://www.cninfo.com.cn/new/disclosure/detail?announcementId=1225124326",
      raw_sha256: "1faea43560fac2d78fc967750a7451b185456899e03572c5dc0c52b72b243a5c" };
  }, async h => {
    await h.show("688041");
    assert.match(h.text(), /海光信息.*减持/);
    await h.click("查看公告详情");
    assert.equal(h.field("披露日"), "2026-04-20");
    assert.equal(h.field("公告编号"), "2026-014");
    assert.equal(h.field("变动主体"), item.shareholder_name);
    assert.equal(h.field("变动方向"), "减持");
    assert.equal(h.field("交易方式"), "大宗交易");
    assert.equal(h.field("变动期间"), "2026-04-08 至 2026-04-17");
    assert.equal(h.field("变动股数"), "11,620,000 股");
    assert.match(h.field("减持均价") ?? "", /未核实（UNKNOWN）/);
    assert.match(h.field("单笔交易日期与股数") ?? "", /未核实（UNKNOWN）/);
    assert.match(h.text(), /原文已核验.*第 2 页.*二、减持计划的实施结果/s);
    assert.match(h.text(), /减持数量\s+11,620,000股/);
    await h.show("688256");
    assert.equal(h.text(), "");
  });
});

test("HK Form 3A shows reported values and clears the verified details when switching to Tencent", async () => {
  const item = {
    kind: "hk_form3a",
    raw_sha256: "f3dc8f513be049e9ae1ad50d30aa05ed261a13348f27ca44cb6ce9e2b58faff2",
    evidence_id: "ev-000000000004",
    form_type: "3A",
    stock_code: "01691",
    serial_number: "DA20240131E00499",
    issuer_name: "JS Global Lifestyle Co. Ltd.",
    share_class: "Ordinary Shares",
    issued_shares_in_class: 3_474_571_777,
    director_name: "Yang Xianxiang",
    director_name_zh: "楊現祥",
    event_date: "2024-01-26",
    filing_date: "2024-01-31",
    disclosure_timezone: "Asia/Hong_Kong",
    awareness_date: null,
    event_code: "1101",
    capacity_code: "2101",
    shares_involved: 100_000,
    currency: "HKD",
    highest_price_per_share: "1.2800",
    average_price_per_share: "1.2800",
    long_before_shares: 100_000,
    long_before_percent: "0.00",
    long_after_shares: 200_000,
    long_after_percent: "0.01",
    beneficial_long_shares: 200_000,
    short_position: { event: null, before: null, after: null },
    related_interests_note: "第 28–33 栏本表未列相关权益",
  };
  await exercise(url => {
    const symbol = url.searchParams.get("symbol");
    if (symbol === "00700.HK") return { symbol, status: "empty", items: [], missing: [] };
    assert.equal(symbol, "01691.HK");
    if (!url.searchParams.has("evidence_id")) return { symbol, status: "ok", items: [item], missing: [] };
    assert.equal(url.searchParams.get("evidence_id"), item.evidence_id);
    return {
      kind: item.kind, symbol, serial_number: item.serial_number, boxes: [24, 25, 26, 27],
      source_excerpt: "Box 24 | On Exchange | 100,000 | HKD | 1.2800",
      official_disclosure_url: "https://di.hkex.com.hk/di/NSForm3A.aspx?fn=DA20240131E00499&lang=EN",
      raw_sha256: "f3dc8f513be049e9ae1ad50d30aa05ed261a13348f27ca44cb6ce9e2b58faff2",
    };
  }, async h => {
    await h.show("01691.HK");
    assert.match(h.text(), /Form 3A.*本次申报涉及 100,000 股/);
    await h.click();
    assert.equal(h.field("事件日"), "2024-01-26");
    assert.equal(h.field("呈交日"), "2024-01-31");
    assert.equal(h.field("知悉日"), "原表未填");
    assert.equal(h.field("淡仓"), "原表未填");
    assert.equal(h.field("场内每股最高价"), "HKD 1.2800");
    assert.equal(h.field("事件前好仓"), "100,000 股（0.00%）");
    assert.equal(h.field("事件后好仓"), "200,000 股（0.01%）");
    assert.match(h.text(), /原文已核验.*第 28–33 栏本表未列相关权益.*Box 24.*On Exchange/s);
    await h.show("00700.HK");
    assert.equal(h.text(), "");
  });
});

test("NVDA distinguishes the original and amended filing and expands their own XML", async () => {
  const original = { ...item, evidence_id: "ev-000000000005", accession_number: "0002152188-26-000005",
    filing_date: "2026-09-11", form_type: "4", amends_accession_number: undefined,
    transaction_shares: 172507, source: "sec", metadata_source: "SEC EDGAR", raw_sha256: "1".repeat(64) };
  const revision = { ...item, transaction_shares: 160418, amends_accession_number: original.accession_number,
    source: "gve_v5_ro", metadata_source: "GVE v5", raw_sha256: "2".repeat(64) };
  const compared = [original, revision];
  const requested: string[] = [];
  await exercise(url => {
    const id = url.searchParams.get("evidence_id");
    if (!id) return { status: "ok", items: compared, missing: [] };
    requested.push(id);
    const filing = compared.find(v => v.evidence_id === id)!;
    return { ...detail, accession_number: filing.accession_number, transaction_shares: filing.transaction_shares,
      source: filing.source, metadata_source: filing.metadata_source, raw_sha256: filing.raw_sha256,
      transaction_xpath: "/ownershipDocument/nonDerivativeTable/nonDerivativeTransaction[1]",
      transaction_node_text: `<nonDerivativeTransaction><transactionShares><value>${filing.transaction_shares}</value></transactionShares></nonDerivativeTransaction>` };
  }, async h => {
    await h.show("NVDA");
    assert.match(h.text(), /原申报.*Form 4.*2026-09-11.*172,507 股/);
    assert.match(h.text(), /修订.*Form 4\/A.*2026-10-13.*160,418 股/);
    await h.click("查看申报详情", 0);
    assert.equal(h.field("申报号"), original.accession_number);
    assert.equal(h.field("交易股数"), "172,507 股");
    assert.equal(h.field("原件来源"), "SEC EDGAR");
    assert.match(h.text(), /1{64}/);
    assert.match(h.text(), /<value>172507<\/value>/);
    await h.click("查看申报详情", 1);
    assert.equal(h.field("申报号"), revision.accession_number);
    assert.equal(h.field("交易股数"), "160,418 股");
    assert.equal(h.field("原件来源"), "GVE v5");
    assert.match(h.text(), /2{64}/);
    assert.match(h.text(), /<value>160418<\/value>/);
    assert.doesNotMatch(h.text(), /<value>172507<\/value>/);
    assert.deepEqual(requested, compared.map(x => x.evidence_id));
  });
});


for (const changed of ["accession_number", "source", "raw_sha256"] as const) {
  test("NVDA hides an XML detail that disagrees with the loaded " + changed, async () => {
    const first = { ...item, evidence_id: "ev-000000000005", accession_number: "0002152188-26-000005",
      filing_date: "2026-09-11", form_type: "4", amends_accession_number: undefined,
      transaction_shares: 172507, source: "sec", raw_sha256: "1".repeat(64) };
    const second = { ...item, transaction_shares: 160418, amends_accession_number: first.accession_number,
      source: "gve_v5_ro", raw_sha256: "2".repeat(64) };
    const changedValues = { accession_number: first.accession_number, source: "sec", raw_sha256: "3".repeat(64) };
    await exercise(url => {
      const id = url.searchParams.get("evidence_id");
      if (!id) return { status: "ok", items: [first, second], missing: [] };
      const filing = id === first.evidence_id ? first : second;
      return { ...detail, accession_number: filing.accession_number, source: filing.source,
        raw_sha256: filing.raw_sha256, metadata_source: filing.source,
        ...(id === second.evidence_id ? { [changed]: changedValues[changed] } : {}) };
    }, async h => {
      await h.show("NVDA");
      await h.click();
      assert.match(h.text(), /原文已核验/);
      await h.click("查看申报详情", 1);
      assert.doesNotMatch(h.text(), /原文已核验/);
      assert.equal(h.xmlDisclosure(), null);
      assert.match(h.text(), /刷新/);
    });
  });
}

for (const kind of [undefined, "cn_ownership_change", "hk_form3a"] as const) {
  for (const changed of ["hash", "identity", "kind", "missing_hash"] as const) {
    test(`detail binding rejects ${String(kind)} ${changed}`, async () => {
      await withRenderer(async renderer => {
        const { GovernanceRequest } = await renderer.load("/src/verticals/finance/components/GovernanceEvidenceCard.tsx");
        const record = { kind, evidence_id: "ev-000000000001", raw_sha256: "a".repeat(64),
          accession_number: "0000000001-26-000001", announcementId: "fixture", serial_number: "DA20240131E00499" };
        const source = { ...record };
        if (changed === "hash") source.raw_sha256 = "b".repeat(64);
        if (changed === "missing_hash") Reflect.deleteProperty(source, "raw_sha256");
        if (changed === "kind") source.kind = kind === undefined ? "cn_ownership_change" : undefined;
        if (changed === "identity") {
          source.accession_number = "0000000001-26-000002";
          source.announcementId = "other";
          source.serial_number = "DA20240131E00498";
        }
        const previous = globalThis.fetch;
        globalThis.fetch = async url => Response.json(new URL(String(url), "http://localhost").searchParams.has("evidence_id")
          ? source : { items: [record], status: "ok", missing: [] });
        try {
          const request = new GovernanceRequest();
          await request.load("MSFT");
          await request.load("MSFT", record.evidence_id);
          assert.equal(request.state.detail, undefined);
          assert.match(request.state.message, /原件与列表不一致/);
        } finally { globalThis.fetch = previous; }
      });
    });
  }
}

test("unsupported local platform gets an actionable card status", async () => {
  await withRenderer(async renderer => {
    const { GovernanceRequest } = await renderer.load("/src/verticals/finance/components/GovernanceEvidenceCard.tsx");
    const previous = globalThis.fetch;
    globalThis.fetch = async () => Response.json({error: "unsupported_local_platform", message: "local platform unavailable"}, {status: 400});
    try {
      const request = new GovernanceRequest(); await request.load("MSFT");
      assert.match(request.state.message, /当前系统不支持.*离线原件读取/);
    } finally { globalThis.fetch = previous; }
  });
});
