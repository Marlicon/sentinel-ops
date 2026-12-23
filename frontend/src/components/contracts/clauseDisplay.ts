/**
 * 条款解析质量的展示口径：置信度分级、编号来源、告警码的中文说法。
 *
 * 分级阈值与后端解析器的取值对齐：显式编号 0.95 / 合成编号 0.80 / 编号与容器不符 0.70 /
 * 无编号段落 0.55。低于 0.7 的条款必须提示人工核对——这类条款的编号是推断出来的。
 */
import type { ContractClause } from '@/api/contracts'

export type ConfidenceLevel = 'ok' | 'warn' | 'low' | 'unknown'

export const CONFIDENCE_OK = 0.9
export const CONFIDENCE_WARN = 0.7

function isScore(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value)
}

export function confidenceLevel(confidence: number | null | undefined): ConfidenceLevel {
  if (!isScore(confidence)) return 'unknown'
  if (confidence >= CONFIDENCE_OK) return 'ok'
  if (confidence >= CONFIDENCE_WARN) return 'warn'
  return 'low'
}

export function confidencePercent(confidence: number | null | undefined): string {
  return isScore(confidence) ? `${Math.round(confidence * 100)}%` : '未评分'
}

export const CONFIDENCE_TEXT: Record<ConfidenceLevel, string> = {
  ok: '置信度高',
  warn: '建议抽查',
  low: '需要人工核对',
  unknown: '未评分',
}

export const SOURCE_LABEL: Record<string, string> = {
  explicit: '显式编号',
  paren: '括号编号',
  arabic: '阿拉伯编号',
  decimal_mismatch: '编号与容器不符',
  implicit: '无编号段落',
}

export function sourceLabel(source: string | null | undefined): string {
  if (!source) return '未知来源'
  return SOURCE_LABEL[source] ?? source
}

const CLAUSE_WARNING_LABEL: Record<string, string> = {
  SHORT_TEXT: '正文过短',
  UNKNOWN_PAGE: '页码缺失',
  OCR_DERIVED: 'OCR 识别所得，请核对原文',
}

export function clauseWarningLabel(raw: string): string {
  return CLAUSE_WARNING_LABEL[raw] ?? raw
}

const PARSE_WARNING_LABEL: Record<string, string> = {
  CONTAINER_NO_REUSED: '容器号重复，已顺延',
  IMPLICIT_CLAUSE: '无编号段落被识别为条款',
  CLAUSE_NO_MISMATCH: '条款编号与容器号不符',
  UNRECOGNIZED_LINE: '未能识别的行',
  TABLE_WITHOUT_CAPTION: '表格没有标题',
  ORPHAN_CAPTION: '标题没有对应内容',
  ATTACHMENT_SECTION: '附件章节',
  THIN_TEXT_PAGE: '文本层过薄的页',
  OCR_PAGE: '经 OCR 识别的扫描页',
  OCR_ENGINE: 'OCR 引擎',
  OCR_TABLE_STRUCTURE_LOST: '扫描页的表格结构无法还原，只识别出文字行',
  OCR_UNAVAILABLE: 'OCR 不可用',
  OCR_FAILED: 'OCR 识别失败',
  OCR_SKIPPED: 'OCR 已跳过',
}

/** 版本级告警形如 ``CODE:细节``，拆成中文说明加细节。 */
export function parseWarningLabel(raw: string): string {
  const index = raw.indexOf(':')
  const code = index >= 0 ? raw.slice(0, index) : raw
  const detail = index >= 0 ? raw.slice(index + 1) : ''
  const label = PARSE_WARNING_LABEL[code] ?? code
  return detail ? `${label}：${detail}` : label
}

export function isReviewed(clause: ContractClause): boolean {
  return Boolean(clause.reviewed_by)
}

export function needsManualCheck(clause: ContractClause): boolean {
  return confidenceLevel(clause.confidence) === 'low'
}
