import type { ToolCite } from "../assistant_bridge.ts";

const DISCLOSURE_ORIGIN = "https://www.cninfo.com.cn";
const DISCLOSURE_PATH = "/new/disclosure/detail";

export function governanceCitationLinks(
  endpoint: string, symbol: string, envelope: Readonly<Record<string, unknown>>,
): ToolCite["links"] {
  if (endpoint !== "cninfo_cn_ownership_offline"
      || (envelope.status !== "ok" && envelope.status !== "partial")
      || (Array.isArray(envelope.errors) && envelope.errors.length > 0)
      || !Array.isArray(envelope.evidence) || !envelope.evidence.length) return;

  const match = /^(\d{6})(?:\.(SH|SZ|BJ))?$/.exec(symbol.trim().toUpperCase());
  if (!match || envelope.symbol !== match[1]) return;
  const [, code, market] = match;
  if (market && (envelope.market !== market
      || envelope.evidence.some((row) => row?.market !== market))) return;

  const extra = envelope.extra as Record<string, unknown> | undefined;
  if (!extra || typeof extra.official_disclosure_url !== "string"
      || typeof extra.announcementId !== "string" || !/^\d{10}$/.test(extra.announcementId)
      || typeof extra.issuer_announcement_number !== "string" || !/^\d{4}-\d+$/.test(extra.issuer_announcement_number)
      || envelope.evidence.some((row) => row?.record_key !== extra.announcementId)) return;

  let url: URL;
  try { url = new URL(extra.official_disclosure_url); } catch { return; }
  if (url.origin !== DISCLOSURE_ORIGIN || url.pathname !== DISCLOSURE_PATH
      || url.username || url.password || url.hash) return;
  const stockCodes = url.searchParams.getAll("stockCode");
  const announcementIds = url.searchParams.getAll("announcementId");
  if (stockCodes.length !== 1 || stockCodes[0] !== code
      || announcementIds.length !== 1 || announcementIds[0] !== extra.announcementId) return;

  const page = typeof extra.page === "number" && Number.isSafeInteger(extra.page) && extra.page > 0
    ? " · 原文第 " + extra.page + " 页" : "";
  return [{ title: "公告 " + extra.issuer_announcement_number + page, url: url.href }];
}
