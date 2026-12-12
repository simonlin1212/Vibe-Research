import { useEffect, useMemo, useSyncExternalStore } from "react";
import { ApiError, governanceSource, governanceList, type GovernanceItem, type GovernanceSource,
  type CnOwnershipItem, type CnOwnershipSource, type HkForm3aItem, type HkForm3aSource,
  type SecGovernanceItem, type SecGovernanceSource } from "../lib/backend";

interface CardState {
  items: GovernanceItem[];
  detail?: { id: string; source: GovernanceSource };
  message: string;
}

const AMENDMENT_UNKNOWN = "尚未确认这份修订对应的原申报。";

export class GovernanceRequest {
  private controller?: AbortController;
  private sequence = 0;
  private listeners = new Set<() => void>();
  state: CardState = { items: [], message: "" };
  readonly snapshot = () => this.state;
  readonly subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };
  private publish(value: CardState) {
    this.state = value;
    this.listeners.forEach(listener => listener());
  }
  cancel() {
    this.sequence++;
    this.controller?.abort();
  }
  toggleDetail(symbol: string, id: string) {
    if (this.state.detail?.id === id) {
      this.publish({ items: this.state.items, message: "" });
    } else {
      void this.load(symbol, id);
    }
  }
  async load(symbol: string, id?: string) {
    this.cancel();
    const request = this.sequence;
    this.controller = new AbortController();
    const signal = this.controller.signal;
    this.publish({ items: id ? this.state.items : [], message: id ? "正在核验申报原文…" : "" });
    try {
      if (id) {
        const source = await governanceSource(symbol, id, signal);
        if (request !== this.sequence) return;
        const item = this.state.items.find(item => item.evidence_id === id);
        const matches = item && typeof item.raw_sha256 === "string" && /^[a-f0-9]{64}$/.test(item.raw_sha256)
          && source.raw_sha256 === item.raw_sha256
          && (item.kind === "cn_ownership_change"
            ? source.kind === item.kind && source.announcementId === item.announcementId
            : item.kind === "hk_form3a"
              ? source.kind === item.kind && source.serial_number === item.serial_number
              : source.kind === undefined && source.accession_number === item.accession_number && source.source === item.source);
        if (!matches) {
          this.publish({ items: this.state.items, message: "申报原件与列表不一致，请刷新页面后重试。" });
          return;
        }
        this.publish({ ...this.state, detail: { id, source }, message: "" });
      } else {
        const result = await governanceList(symbol, signal);
        if (request === this.sequence) this.publish({ items: result.items, message: "" });
      }
    } catch (error) {
      if (request === this.sequence) {
        const unavailable = error instanceof ApiError && error.code === "unsupported_local_platform";
        this.publish({ ...this.state, message: unavailable ? "当前系统不支持安全的离线原件读取；请使用支持目录句柄的 macOS 或 Linux 环境。"
          : id ? "暂时无法读取申报详情，请重试。" : "暂时无法读取治理证据。" });
      }
    }
  }
}

function reportedFlag(value: string | boolean | null | undefined) {
  if (value === true || value === "1" || value === "true") return "是";
  if (value === false || value === "0" || value === "false") return "否";
  return value == null || value === "" ? "未提供" : "未确认";
}

function FilingReport({ symbol, item, source }: { symbol: string; item: SecGovernanceItem; source: SecGovernanceSource }) {
  // Only the presentation reads extra fields from the verified reportingOwner fragment.
  const owner = new DOMParser().parseFromString(source.node_text, "application/xml").documentElement;
  const relationship = owner?.localName === "reportingOwner"
    ? owner.getElementsByTagName("reportingOwnerRelationship").item(0)
    : null;
  const xmlField = (name: string) => relationship?.getElementsByTagName(name).item(0)?.textContent?.trim();
  const officerTitle = xmlField("officerTitle");
  const otherText = xmlField("otherText");
  const filing = [
    ["发行人代码", symbol],
    ["申报人", source.reporting_owner_name],
    ["申报人 CIK", item.reporting_owner_cik],
    ["申报日期", item.filing_date],
    ["申报号", source.accession_number],
  ];
  if (item.form_type.endsWith("/A")) {
    filing.push(["修订说明", item.amends_accession_number === "UNKNOWN"
      ? AMENDMENT_UNKNOWN : "原申报号 " + item.amends_accession_number]);
    if (item.pairing_evidence) {
      filing.push(["配对依据", "SEC 申报人索引与修订原文对应，交易日期、代码、方向及持有方式一致。"]);
    }
  }
  if (item.transaction_shares !== undefined) {
    filing.push(["交易股数", item.transaction_shares.toLocaleString("zh-CN") + " 股"]);
  }
  if (source.metadata_source) {
    filing.push(["原件来源", source.metadata_source], ["原件 SHA-256", source.raw_sha256]);
  }
  const roles = [
    ["董事", reportedFlag(item.role_director)],
    ["高管", reportedFlag(xmlField("isOfficer"))],
    ["10% 股东", reportedFlag(xmlField("isTenPercentOwner"))],
    ["其他关系", reportedFlag(xmlField("isOther"))],
  ];
  if (officerTitle) roles.push(["高管职务", officerTitle]);
  if (otherText) roles.push(["其他关系说明", otherText]);
  const sections = [
    { title: "申报信息", rows: filing },
    { title: "申报人与发行人的关系", rows: roles },
  ];
  return <section className="rounded-md border bg-background" aria-label="SEC 申报摘要">
    <header className="rounded-t-md border-b bg-muted/40 px-4 py-3">
      <h4 className="font-semibold">SEC 持股变动申报摘要 · Form {item.form_type}</h4>
      <p className="text-xs text-muted-foreground" role="status">原文已核验</p>
    </header>
    <div className="space-y-4 p-4">
      {sections.map(({ title, rows }) => <div key={title}>
        <h5 className="text-sm font-medium">{title}</h5>
        <dl className="mt-2 grid gap-x-6 gap-y-2 text-sm sm:grid-cols-2 lg:grid-cols-3">
          {rows.map(([name, value]) => <div key={name}>
            <dt className="text-xs text-muted-foreground">{name}</dt>
            <dd className="break-words">{value}</dd>
          </div>)}
        </dl>
      </div>)}
    </div>
    <details className="border-t px-4 py-3 text-sm text-muted-foreground">
      <summary className="cursor-pointer select-none hover:text-foreground">核对原始 XML 片段</summary>
      <p className="mt-2 break-all text-xs">原文节点 <code>{source.xpath}</code></p>
      <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap rounded bg-muted p-3 text-xs text-foreground">{source.node_text}</pre>
      {source.transaction_node_text && <>
        <p className="mt-2 break-all text-xs">交易原文节点 <code>{source.transaction_xpath}</code></p>
        <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap rounded bg-muted p-3 text-xs text-foreground">{source.transaction_node_text}</pre>
      </>}
    </details>
  </section>;
}

function CnOwnershipReport({ item, source }: { item: CnOwnershipItem; source: CnOwnershipSource }) {
  const rows = [
    ["证券代码", item.stockCode],
    ["披露日", item.disclosure_date],
    ["公告编号", item.issuer_announcement_number],
    ["变动主体", item.shareholder_name],
    ["变动方向", item.change_direction],
    ["交易方式", item.change_method],
    ["变动期间", item.change_period.start + " 至 " + item.change_period.end],
    ["变动股数", item.change_shares.toLocaleString("zh-CN") + " 股"],
    ["减持均价", "未核实（" + item.average_price + "）"],
    ["单笔交易日期与股数", "未核实（" + item.per_trade_details + "）"],
  ];
  return <section className="rounded-md border bg-background" aria-label="A 股减持结果公告摘要">
    <header className="rounded-t-md border-b bg-muted/40 px-4 py-3">
      <h4 className="font-semibold">{item.secName} · 减持结果公告</h4>
      <p className="text-xs text-muted-foreground" role="status">原文已核验</p>
    </header>
    <dl className="grid gap-x-6 gap-y-2 p-4 text-sm sm:grid-cols-2 lg:grid-cols-3">
      {rows.map(([label, value]) => <div key={label}>
        <dt className="text-xs text-muted-foreground">{label}</dt>
        <dd className="break-words">{value}</dd>
      </div>)}
    </dl>
    <div className="space-y-2 border-t px-4 py-3 text-sm">
      <p className="text-muted-foreground">原文第 {source.page} 页 · {source.section}</p>
      <pre className="max-h-64 overflow-auto whitespace-pre-wrap rounded bg-muted p-3 text-xs">{source.source_excerpt}</pre>
      <a className="text-primary underline" href={source.official_disclosure_url} target="_blank" rel="noreferrer">查看巨潮资讯公告</a>
    </div>
  </section>;
}

function HkForm3aReport({ item, source }: { item: HkForm3aItem; source: HkForm3aSource }) {
  const shares = (count: number) => count.toLocaleString("zh-CN") + " 股";
  const rows = [
    ["证券代码", source.symbol],
    ["申报序列号", source.serial_number],
    ["股份类别", "普通股"],
    ["申报董事", `${item.director_name_zh}（${item.director_name}）`],
    ["事件日", item.event_date],
    ["呈交日", item.filing_date],
    ["知悉日", item.awareness_date ?? "原表未填"],
    ["事件性质", `场内购入（${item.event_code}）`],
    ["涉及股数", shares(item.shares_involved)],
    ["场内每股最高价", `${item.currency} ${item.highest_price_per_share}`],
    ["场内每股平均价", `${item.currency} ${item.average_price_per_share}`],
    ["事件前好仓", `${shares(item.long_before_shares)}（${item.long_before_percent}%）`],
    ["事件后好仓", `${shares(item.long_after_shares)}（${item.long_after_percent}%）`],
    ["好仓归属", `实益拥有人（${item.capacity_code}）· ${shares(item.beneficial_long_shares)}`],
    ["淡仓", item.short_position.after ?? "原表未填"],
  ];
  return <section className="rounded-md border bg-background" aria-label="港交所权益披露摘要">
    <header className="rounded-t-md border-b bg-muted/40 px-4 py-3">
      <h4 className="font-semibold">{item.issuer_name} · Form {item.form_type} 权益披露</h4>
      <p className="text-xs text-muted-foreground" role="status">原文已核验</p>
    </header>
    <dl className="grid gap-x-6 gap-y-2 p-4 text-sm sm:grid-cols-2 lg:grid-cols-3">
      {rows.map(([label, value]) => <div key={label}>
        <dt className="text-xs text-muted-foreground">{label}</dt>
        <dd className="break-words">{value}</dd>
      </div>)}
    </dl>
    <div className="space-y-2 border-t px-4 py-3 text-sm">
      <p>{item.related_interests_note}</p>
      <p className="text-muted-foreground">原文栏位 {source.boxes.join("、")}</p>
      <pre className="max-h-64 overflow-auto whitespace-pre-wrap rounded bg-muted p-3 text-xs">{source.source_excerpt}</pre>
      <a className="text-primary underline" href={source.official_disclosure_url} target="_blank" rel="noreferrer">查看港交所披露原文</a>
    </div>
  </section>;
}

export function GovernanceContent({ symbol, state, onSource }: { symbol: string; state: CardState; onSource: (id: string) => void }) {
  if (!state.items.length && !state.message) return null;
  return <section className="space-y-2 rounded-lg border p-4" aria-label="治理证据">
    <h3 className="font-semibold">治理证据</h3>
    {state.items.map(item => {
      const source = state.detail?.id === item.evidence_id ? state.detail.source : undefined;
      if (item.kind === "hk_form3a") {
        const detail = source?.kind === item.kind ? source : undefined;
        return <div key={item.evidence_id} className="space-y-2">
          {!detail && <p>{item.issuer_name} · Form {item.form_type} · {item.director_name_zh}本次申报涉及 {item.shares_involved.toLocaleString("zh-CN")} 股</p>}
          <button type="button" className="text-sm text-primary underline" aria-expanded={!!detail} onClick={() => onSource(item.evidence_id)}>
            {detail ? "收起申报详情" : "查看申报详情"}
          </button>
          {detail && <HkForm3aReport item={item} source={detail} />}
        </div>;
      }
      if (item.kind === "cn_ownership_change") {
        const detail = source?.kind === item.kind ? source : undefined;
        return <div key={item.evidence_id} className="space-y-2">
          {!detail && <p>{item.secName} · {item.disclosure_date} · {item.shareholder_name}{item.change_direction} {item.change_shares.toLocaleString("zh-CN")} 股</p>}
          <button type="button" className="text-sm text-primary underline" aria-expanded={!!detail} onClick={() => onSource(item.evidence_id)}>
            {detail ? "收起公告详情" : "查看公告详情"}
          </button>
          {detail && <CnOwnershipReport item={item} source={detail} />}
        </div>;
      }
      const filingSource = source?.kind === undefined && source?.accession_number === item.accession_number
        ? source : undefined;
      const confirmedRevision = item.form_type === "4/A" && item.amends_accession_number
        && item.amends_accession_number !== "UNKNOWN";
      const original = item.form_type === "4" && state.items.some(other =>
        other.kind === undefined && other.amends_accession_number === item.accession_number);
      const label = confirmedRevision ? "修订" : original ? "原申报" : undefined;
      return <div key={item.evidence_id} className="space-y-2">
        {label && <p>{label} · Form {item.form_type} · {item.filing_date}
          {item.transaction_shares === undefined ? "" : " · " + item.transaction_shares.toLocaleString("zh-CN") + " 股"}</p>}
        {!label && !filingSource && <>
          <p>{item.filing_date} · Form {item.form_type} · {item.reporting_owner_name} 在本次申报中的董事标志为{reportedFlag(item.role_director)}</p>
          {item.amends_accession_number === "UNKNOWN" && <p className="text-sm text-muted-foreground">{AMENDMENT_UNKNOWN}</p>}
        </>}
        <button type="button" className="text-sm text-primary underline" aria-expanded={!!filingSource}
          aria-label={label ? (filingSource ? "收起" : "查看") + label + "详情" : undefined}
          onClick={() => onSource(item.evidence_id)}>
          {filingSource ? "收起申报详情" : "查看申报详情"}
        </button>
        {filingSource && <FilingReport symbol={symbol} item={item} source={filingSource} />}
      </div>;
    })}
    {state.message && <p className="text-sm text-muted-foreground" role="status">{state.message}</p>}
  </section>;
}

export function GovernanceEvidenceCard({ symbol }: { symbol: string }) {
  const request = useMemo(() => new GovernanceRequest(), [symbol]);
  const state = useSyncExternalStore(request.subscribe, request.snapshot, request.snapshot);
  useEffect(() => {
    void request.load(symbol);
    return () => request.cancel();
  }, [symbol, request]);
  return <GovernanceContent symbol={symbol} state={state} onSource={id => request.toggleDetail(symbol, id)} />;
}
