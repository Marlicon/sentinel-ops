import { client } from './client'

/**
 * 页内坐标：解析器（pdfplumber）产出的是 ``[x0, top, x1, bottom]``，单位是 PDF 点，
 * 原点在页面左上、y 向下。个别调用方可能给对象形式，这里两种都收。
 */
export type ClauseBBox =
  | number[]
  | { x0: number; top: number; x1: number; bottom: number }

/** 把 bbox 归一成 ``[x0, top, x1, bottom]``（左上角在前）；缺失或非法返回 null。 */
export function bboxToRect(
  bbox: ClauseBBox | null | undefined,
): [number, number, number, number] | null {
  if (!bbox) return null
  const values = Array.isArray(bbox) ? bbox : [bbox.x0, bbox.top, bbox.x1, bbox.bottom]
  if (values.length !== 4) return null
  const numbers = values.map((value) => Number(value))
  if (numbers.some((value) => !Number.isFinite(value))) return null
  const [x0, top, x1, bottom] = numbers as [number, number, number, number]
  return [
    Math.min(x0, x1),
    Math.min(top, bottom),
    Math.max(x0, x1),
    Math.max(top, bottom),
  ]
}

export interface ContractListItem {
  contract_no: string
  customer_id: string | null
  customer_name: string
  tenant: string
  confidentiality: string
  version_count: number
  latest_version: string | null
  latest_effective_from: string | null
  latest_parse_status: string | null
}

export interface ContractClause {
  clause_no: string
  article_no: number
  article_title: string
  text: string
  page: number
  /** 原文里的编号写法，如「第三条」「（二）」「2、」。 */
  raw_label?: string
  /** 编号来源：explicit / paren / arabic / decimal_mismatch / implicit。 */
  source?: string
  /** 解析置信度 0~1；老数据可能没有。 */
  confidence?: number | null
  bbox?: ClauseBBox | null
  warnings?: string[] | null
  reviewed_by?: string | null
  reviewed_at?: string | null
  review_note?: string | null
}

export interface ContractTable {
  caption: string
  page: number
  rows: string[][]
  article_no?: number
  article_title?: string
  clause_no?: string
  confidence?: number | null
  bbox?: ClauseBBox | null
}

export interface ContractVersion {
  version: string
  doc_type: 'MAIN' | 'SUPPLEMENT' | string
  effective_from: string | null
  effective_to: string | null
  page_count: number
  source_name: string
  parse_status: string
  parse_errors: string[]
  parse_warnings?: string[] | null
  numbering?: string
  quality?: number
  clause_count?: number
  clauses?: ContractClause[]
  tables?: ContractTable[]
}

export interface ContractDetail {
  document_id: string
  contract_no: string
  customer_id: string | null
  customer_name: string
  tenant: string
  confidentiality: string
  versions: ContractVersion[]
}

export interface ContractVersionDetail extends ContractVersion {
  contract_no: string
  customer_name: string
  clauses: ContractClause[]
  tables: ContractTable[]
}

export interface ContractList {
  items: ContractListItem[]
  total: number
}

export interface ContractUploadResult {
  duplicate: boolean
  created: boolean
  document: Pick<ContractDetail, 'contract_no' | 'customer_name'>
  version: ContractVersion
}

/** 人工校正请求体：只传要改的字段；actor 与 note 必填。 */
export interface ClausePatchPayload {
  text?: string
  page?: number
  clause_no?: string
  article_no?: number
  article_title?: string
  actor: string
  note: string
}

export interface ClauseReview {
  review_id: string
  clause_id: string
  version_id: string
  actor: string
  note: string
  before: Record<string, unknown> | null
  after: Record<string, unknown> | null
  created_at: string
}

export interface ClausePatchResult {
  clause: ContractClause
  reviews: ClauseReview[]
}

export interface ClauseReviewList {
  items: ClauseReview[]
  total: number
}

export interface PageAnnotationClause {
  clause_no: string
  text: string
  bbox: ClauseBBox | null
  confidence: number | null
  source: string | null
}

export interface PageAnnotationTable {
  caption: string | null
  bbox: ClauseBBox | null
  rows: string[][]
}

export interface PageAnnotations {
  contract_no: string
  version: string
  page: number
  page_count: number
  clauses: PageAnnotationClause[]
  tables: PageAnnotationTable[]
}

function versionBase(contractNo: string, version: string): string {
  return `/api/v1/contracts/${encodeURIComponent(contractNo)}/versions/${encodeURIComponent(version)}`
}

export const contractsApi = {
  list: (query = '') =>
    client.get<ContractList>(`/api/v1/contracts?q=${encodeURIComponent(query)}`),

  get: (contractNo: string) =>
    client.get<{ document: ContractDetail }>(
      `/api/v1/contracts/${encodeURIComponent(contractNo)}`,
    ),

  getVersion: (contractNo: string, version: string) =>
    client.get<{ version: ContractVersionDetail }>(versionBase(contractNo, version)),

  /** 人工校正一条条款；成功后返回校正后的条款与全部校正记录。 */
  patchClause: (
    contractNo: string,
    version: string,
    clauseNo: string,
    payload: ClausePatchPayload,
  ) =>
    client.patch<ClausePatchResult>(
      `${versionBase(contractNo, version)}/clauses/${encodeURIComponent(clauseNo)}`,
      payload,
    ),

  listClauseReviews: (contractNo: string, version: string, clauseNo: string) =>
    client.get<ClauseReviewList>(
      `${versionBase(contractNo, version)}/clauses/${encodeURIComponent(clauseNo)}/reviews`,
    ),

  /** 某一页上条款与表格的页内坐标，用来画高亮框。 */
  getPageAnnotations: (contractNo: string, version: string, page: number) =>
    client.get<PageAnnotations>(`${versionBase(contractNo, version)}/pages/${page}`),

  /** 原始文件地址（不走统一响应包装，pdf.js 直接读字节流）。 */
  versionFileUrl: (contractNo: string, version: string) =>
    `${versionBase(contractNo, version)}/file`,

  upload: (file: File, customerId?: string) => {
    const body = new FormData()
    body.append('file', file)
    const trimmed = (customerId ?? '').trim()
    if (trimmed) body.append('customer_id', trimmed)
    return client.post<ContractUploadResult>('/api/v1/contracts/upload', body)
  },
}
