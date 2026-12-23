/**
 * 监控报告 API（批次三 T019）。
 *
 * 契约对齐后端 app/api/reports.py：
 * - 生成：冻结快照 → 章节 → 证据附录 → 落库，返回完整 ReportDoc；
 * - 列表：带快照指纹与引用覆盖率，用于版本回溯；
 * - 导出：同报告同格式同指纹幂等，返回 download_url，文件流不走统一包装。
 */

import { client } from './client'

export type ConclusionKind = 'fact' | 'inference' | 'pending'
export type BlockKind = 'paragraph' | 'table' | 'kpi_cards' | 'bullets'
export type ReportFormat = 'markdown' | 'docx'

export interface ReportConclusion {
  text: string
  kind: ConclusionKind
  confidence: number | null
  evidence_refs: string[]
}

export interface ReportBlock {
  kind: BlockKind
  title: string | null
  text: string | null
  columns: string[]
  rows: string[][]
  items: string[]
  cards: Record<string, unknown>[]
  source_ref: string | null
}

export interface ReportChapter {
  key: string
  title: string
  blocks: ReportBlock[]
  conclusions: ReportConclusion[]
}

export interface EvidenceEntry {
  ref: string
  kind: string
  label: string
  locator: Record<string, unknown>
  resolved: boolean
}

export interface ReportDoc {
  report_id: string
  template_id: string
  template_version: string
  title: string
  period_start: string | null
  period_end: string | null
  generated_at: string
  generated_by: string
  session_id: string | null
  trace_id: string | null
  snapshot_digest: string
  chapters: ReportChapter[]
  evidence_appendix: EvidenceEntry[]
  unresolved_refs: string[]
  versions: Record<string, string>
  citation_coverage: number
}

export interface ReportListItem {
  report_id: string
  template_id: string
  template_version: string
  title: string
  period_start: string | null
  period_end: string | null
  generated_at: string
  generated_by: string
  snapshot_digest: string
  citation_coverage: number
  unresolved_count: number
}

export interface ReportExport {
  export_id: string
  report_id: string
  format: ReportFormat
  snapshot_digest: string
  file_name: string
  file_sha256: string
  bytes: number
  created_at: string
  created_by: string
  reused: boolean
  download_url: string
}

export interface CreateReportPayload {
  template_id?: string
  period_start?: string | null
  period_end?: string | null
  case_id?: string | null
  contract_no?: string | null
  unavailable_minutes?: Record<string, number> | null
  session_id?: string | null
  generated_by?: string
}

export interface ReportCardChapter {
  key: string
  title: string
  summary: string
  conclusion_count: number
}

/** 会话内 report 工件卡的载荷：正文留在 /reports，卡片只带目录与摘要。 */
export interface ReportCardPayload {
  report_id: string
  template_id: string
  template_version: string
  title: string
  period_start: string | null
  period_end: string | null
  snapshot_digest: string
  citation_coverage: number
  unresolved_refs: string[]
  conclusion_count: number
  chapters: ReportCardChapter[]
  highlights: string[]
  export_formats: ReportFormat[]
  detail_url: string
}

export const MONTHLY_TEMPLATE_ID = 'monthly_service'
export const ATTRIBUTION_TEMPLATE_ID = 'single_attribution'

export const reportsApi = {
  create: (payload: CreateReportPayload = {}) =>
    client.post<ReportDoc>('/api/v1/reports', payload),

  list: (templateId?: string, limit = 50) =>
    client.get<{ items: ReportListItem[]; total: number }>(
      `/api/v1/reports?limit=${limit}${templateId ? `&template_id=${encodeURIComponent(templateId)}` : ''}`,
    ),

  get: (reportId: string) => client.get<ReportDoc>(`/api/v1/reports/${reportId}`),

  createExport: (reportId: string, format: ReportFormat, createdBy = 'web') =>
    client.post<ReportExport>(`/api/v1/reports/${reportId}/exports`, {
      format,
      created_by: createdBy,
    }),

  listExports: (reportId: string) =>
    client.get<{ items: ReportExport[]; total: number }>(`/api/v1/reports/${reportId}/exports`),
}

/** 触发浏览器下载。服务端已带 Content-Disposition，这里只负责打开。 */
export function openDownload(url: string): void {
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.rel = 'noopener'
  anchor.click()
}
