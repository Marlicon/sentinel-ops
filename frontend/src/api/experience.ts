/**
 * 经验回流 API（`/api/v1/experience`）：经验卡列表/详情、审核发布、编辑、停用、回滚、
 * 草稿重建与有/无经验验收读取。
 *
 * 契约与 `backend/app/api/experience.py` 对齐；所有请求统一走 `@/api/client` 的
 * `client`（响应已解包 `data`，业务异常抛 `ApiError`）。字段全部宽容可选：页面渲染
 * 对缺失值一律显示 “—”，不猜数字、不补假数据。
 */

import { client } from './client'

/* ------------------------------------------------------------------ */
/* 基础枚举与目录                                                       */
/* ------------------------------------------------------------------ */

export type ExperienceCardStatus = 'draft' | 'active' | 'archived' | 'disabled'

export type ExperienceAcceptanceStatus = 'ok' | 'skipped' | 'missing' | 'failed'

export interface ExperienceActionCatalogItem {
  code: string
  name: string
  description?: string
  cost?: number | string | null
  is_recommended?: boolean
  covers_mechanism_id?: string | null
  [key: string]: unknown
}

export interface ExperienceRecommendedAction {
  action_code: string
  action_name?: string
  is_primary?: boolean
  reason?: string
}

/* ------------------------------------------------------------------ */
/* 列表 / 机制概览 / 数据包                                             */
/* ------------------------------------------------------------------ */

export interface ExperienceCounts {
  draft: number
  active: number
  disabled: number
  archived: number
  total: number
}

export interface ExperienceCardSummary {
  id: string
  card_id: string
  mechanism_id: string
  title: string
  applicable_scenario: string
  version: number
  status: ExperienceCardStatus | (string & {})
  recommended_actions?: ExperienceRecommendedAction[]
  updated_at?: string
  published_at?: string | null
  source_case_count?: number
  outcome_count?: number
  data_insufficient?: boolean
  /** 列表便捷字段（由 single_cause 统计派生，后端已附带，无需 N+1 详情请求）。 */
  preferred_action_code?: string | null
  preferred_action_name?: string | null
  preferred_success_rate?: number | null
  preferred_n_approved?: number | null
}

export interface ExperienceMechanismSummary {
  mechanism_id: string
  title: string
  current_status?: ExperienceCardStatus | string | null
  active_version?: number | null
  draft_version?: number | null
  latest_version?: number | null
  data_insufficient?: boolean
}

export interface ExperiencePack {
  dataset_version: string
  as_of: string
}

export interface ExperienceCardsResponse {
  items: ExperienceCardSummary[]
  counts?: Partial<ExperienceCounts>
  mechanisms?: ExperienceMechanismSummary[]
  action_catalog?: ExperienceActionCatalogItem[]
  pack?: Partial<ExperiencePack>
}

/* ------------------------------------------------------------------ */
/* 完整卡：动作统计 / 来源                                              */
/* ------------------------------------------------------------------ */

export interface ExperienceActionStatRow {
  action_code: string
  action_name?: string
  n_trials?: number
  n_not_approved?: number
  n_approved?: number
  n_approved_success?: number
  success_rate?: number | null
  metric_recovery_rate?: number | null
  avg_recovery_days?: number | null
  reopen_rate?: number | null
  avg_satisfaction_delta?: number | null
  avg_cost?: number | null
  insufficient_sample?: boolean
  eligible_for_preferred?: boolean
  rank?: number | null
  is_preferred?: boolean
  preferred?: boolean
  [key: string]: unknown
}

export interface ExperienceCooccurrenceItem {
  mechanism_id: string
  title?: string
  count?: number
  [key: string]: unknown
}

export interface ExperienceActionStatsBlock {
  n_cases?: number
  n_outcomes?: number
  n_actions?: number
  preferred_action_code?: string | null
  preferred_action_name?: string | null
  data_insufficient?: boolean
  selection_rule?: string
  note?: string
  cooccurrence?: ExperienceCooccurrenceItem[]
  actions?: ExperienceActionStatRow[]
  [key: string]: unknown
}

export interface ExperienceActionStats {
  min_approved?: number
  single_cause?: ExperienceActionStatsBlock
  dual_cause?: ExperienceActionStatsBlock
  methodology?: Record<string, string>
  [key: string]: unknown
}

export interface ExperienceSourceCause {
  mechanism_id?: string
  label?: string
  family?: string
  share?: number
}

export interface ExperienceSourceCase {
  case_id?: string
  metric_id?: string
  metric_name?: string
  scope?: Record<string, string> | null
  window_start?: string
  window_end?: string
  detected_at?: string
  observed_value?: number | null
  baseline_value?: number | null
  deviation_ratio?: number | null
  zscore?: number | null
  primary_mechanism_id?: string
  cause_count?: number
  causes?: ExperienceSourceCause[]
  expected_actions?: string[]
  [key: string]: unknown
}

export interface ExperienceSourceOutcome {
  outcome_id?: string
  case_id?: string
  action_code?: string
  approved?: boolean
  success?: boolean
  metric_recovered?: boolean
  recovery_days?: number | null
  reopened?: boolean
  satisfaction_delta?: number | null
  cost?: number | null
  [key: string]: unknown
}

export interface ExperienceSources {
  dataset_version?: string
  as_of?: string
  split?: string
  case_count?: number
  outcome_count?: number
  single_cause_case_count?: number
  dual_cause_case_count?: number
  cases?: ExperienceSourceCase[]
  outcomes?: ExperienceSourceOutcome[]
  [key: string]: unknown
}

/* ------------------------------------------------------------------ */
/* 完整卡 / 历史 / 使用记录                                             */
/* ------------------------------------------------------------------ */

export interface ExperienceCard {
  id: string
  card_id: string
  mechanism_id: string
  version: number
  status: ExperienceCardStatus | (string & {})
  title: string
  applicable_scenario: string
  diagnosis_hints?: string[]
  recommended_actions?: ExperienceRecommendedAction[]
  precautions?: string[]
  action_stats?: ExperienceActionStats
  metric_ids?: string[]
  sources?: ExperienceSources
  content_hash?: string
  revision?: number
  data_insufficient?: boolean
  created_by?: string
  created_at?: string
  updated_at?: string
  published_by?: string | null
  published_at?: string | null
  data_version?: string
  as_of?: string
  source_case_count?: number
  outcome_count?: number
}

export interface ExperienceHistoryEvent {
  event_id?: number
  card_id?: string
  version_id?: string
  mechanism_id?: string
  version?: number
  action?: string
  actor?: string
  reason?: string
  from_status?: ExperienceCardStatus | string | null
  to_status?: ExperienceCardStatus | string | null
  from_version?: number | null
  to_version?: number | null
  detail?: Record<string, unknown>
  created_at?: string
  [key: string]: unknown
}

export interface ExperienceUsageRecord {
  usage_id?: number
  card_id?: string
  version?: number
  session_id?: string
  turn_id?: number
  trace_id?: string
  query?: string
  returned?: boolean
  disabled?: boolean
  source?: string
  created_at?: string
  [key: string]: unknown
}

export interface ExperienceCardDetail {
  card: ExperienceCard
  history?: ExperienceHistoryEvent[]
  usage?: ExperienceUsageRecord[]
  action_catalog?: ExperienceActionCatalogItem[]
}

/* ------------------------------------------------------------------ */
/* 写操作请求 / 响应                                                    */
/* ------------------------------------------------------------------ */

export interface ExperienceRecommendedActionInput {
  action_code: string
  is_primary?: boolean
  reason?: string
}

export interface ExperiencePatch {
  applicable_scenario?: string
  diagnosis_hints?: string[]
  recommended_actions?: ExperienceRecommendedActionInput[]
  precautions?: string[]
}

export interface ExperiencePatchBody {
  patch: ExperiencePatch
  reason?: string
}

export interface ExperiencePatchResult {
  card: ExperienceCard
  action?: string
}

export interface ExperienceCardResult {
  card: ExperienceCard
}

export interface ExperienceRebuildItem {
  card_id?: string
  mechanism_id?: string
  id?: string
  version?: number
  status?: ExperienceCardStatus | string
  reason?: string
  content_hash?: string
  [key: string]: unknown
}

/**
 * rebuild 返回：`created` / `skipped` / `unchanged` 以后端当前实现为明细数组，
 * 同时宽容旧契约里的纯数字计数。
 */
export interface ExperienceRebuildResult {
  created?: ExperienceRebuildItem[] | number
  skipped?: ExperienceRebuildItem[] | number
  unchanged?: ExperienceRebuildItem[] | number
  items?: ExperienceCardSummary[]
  counts?: Partial<ExperienceCounts>
  mechanisms?: ExperienceMechanismSummary[]
  pack?: Partial<ExperiencePack>
}

/* ------------------------------------------------------------------ */
/* 有/无经验验收                                                        */
/* ------------------------------------------------------------------ */

export interface ExperienceAcceptanceArm {
  n?: number
  primary_hit_rate?: number | null
  evidence_sufficient_rate?: number | null
  action_coverage_rate?: number | null
  avg_tokens?: number | null
  avg_tool_calls?: number | null
  avg_prompt_tokens?: number | null
  avg_completion_tokens?: number | null
  draft_created_rate?: number | null
  search_experience_called_rate?: number | null
  avg_experience_cards_returned?: number | null
  [key: string]: unknown
}

export interface ExperienceAcceptanceArms {
  no_experience?: ExperienceAcceptanceArm
  with_experience?: ExperienceAcceptanceArm
  [key: string]: ExperienceAcceptanceArm | undefined
}

export interface ExperienceFailureSample {
  case_id?: string
  expected_mechanism_id?: string
  no_experience?: Record<string, unknown>
  with_experience?: Record<string, unknown>
  [key: string]: unknown
}

/**
 * runner 实际产出是 `{counts, samples}`；亦宽容平铺的四个数组
 * （`no_experience_only` / `with_experience_only` / `both` / `neither`）。
 */
export interface ExperienceFailureSamples {
  no_experience_only?: ExperienceFailureSample[]
  with_experience_only?: ExperienceFailureSample[]
  both?: ExperienceFailureSample[]
  neither?: ExperienceFailureSample[]
  counts?: Record<string, number>
  samples?: Record<string, ExperienceFailureSample[]>
  [key: string]: unknown
}

export interface ExperienceActiveCard {
  card_id?: string
  mechanism_id?: string
  version?: number
  content_hash?: string
  [key: string]: unknown
}

export interface ExperienceAcceptanceSummary {
  status?: ExperienceAcceptanceStatus | (string & {})
  generated_at?: string
  dataset_version?: string
  split?: string
  reason?: string
  message?: string
  arms?: ExperienceAcceptanceArms
  failure_samples?: ExperienceFailureSamples
  protocol?: Record<string, unknown>
  locked_cases?: { n?: number; ids_sha256?: string; [key: string]: unknown }
  active_cards?: ExperienceActiveCard[]
  denominator?: string
  scoring?: Record<string, string>
  duration_seconds?: number
  run_id?: string
  [key: string]: unknown
}

export interface ExperienceAcceptanceResponse {
  status: ExperienceAcceptanceStatus | (string & {})
  reason?: string | null
  summary?: ExperienceAcceptanceSummary | null
  report_md?: string | null
  artifacts?: unknown
  message?: string | null
}

/* ------------------------------------------------------------------ */
/* 请求函数                                                             */
/* ------------------------------------------------------------------ */

const BASE = '/api/v1/experience'

export const experienceApi = {
  /** 列表摘要 + 全局计数 + 机制概览 + 动作目录 + 数据包标识；status 省略即全部。 */
  listCards: (status?: ExperienceCardStatus | '') => {
    const query = status ? `?status=${encodeURIComponent(status)}` : ''
    return client.get<ExperienceCardsResponse>(`${BASE}/cards${query}`)
  },

  /** 完整卡（含 action_stats/sources）+ 机制级操作历史 + 本版本最近使用记录。 */
  getCard: (cardVersionId: string) =>
    client.get<ExperienceCardDetail>(`${BASE}/cards/${encodeURIComponent(cardVersionId)}`),

  /** 重新生成草稿：只补草稿，不发布、不覆盖已有草稿。 */
  rebuildDrafts: () => client.post<ExperienceRebuildResult>(`${BASE}/rebuild`, {}),

  /** 编辑 draft；active 会生成下一条草稿（已有草稿时 409 EXPERIENCE_DRAFT_EXISTS）。 */
  patchCard: (cardVersionId: string, body: ExperiencePatchBody) =>
    client.patch<ExperiencePatchResult>(`${BASE}/cards/${encodeURIComponent(cardVersionId)}`, body),

  /** 发布指定版本：version 必须与卡片当前版本一致，reason 必填。 */
  publishCard: (cardVersionId: string, version: number, reason: string) =>
    client.post<ExperienceCardResult>(`${BASE}/cards/${encodeURIComponent(cardVersionId)}/publish`, {
      version,
      reason,
    }),

  /** 停用当前 active 版本：reason 必填。 */
  disableCard: (cardVersionId: string, reason: string) =>
    client.post<ExperienceCardResult>(`${BASE}/cards/${encodeURIComponent(cardVersionId)}/disable`, {
      reason,
    }),

  /** 回滚历史/停用版本为 active：reason 可选。 */
  rollbackCard: (cardVersionId: string, reason?: string) =>
    client.post<ExperienceCardResult>(`${BASE}/cards/${encodeURIComponent(cardVersionId)}/rollback`, {
      reason: reason ?? '',
    }),

  /** 最近一次有/无经验验收摘要（未运行 / 跳过 / 失败均原样返回，不造假数字）。 */
  getAcceptance: () => client.get<ExperienceAcceptanceResponse>(`${BASE}/acceptance`),
}
