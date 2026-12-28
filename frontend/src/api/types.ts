/**
 * 与后端共享的 DTO 与 SSE 事件类型。
 *
 * 本文件是前端侧 API 契约锚点（前端信息架构 §4）。后端 openapi.yaml 就绪后，
 * 由 schema 生成替换手写类型，保持单一来源。
 */

/** 运行形态：lite（快照 + 评测）/ full（项目一容器 + 全栈）。 */
export type RunMode = 'lite' | 'full'

/** 数据源：snapshot（快照）/ project_one（项目一实时 API）。 */
export type DataSource = 'snapshot' | 'project_one'

/** 结构化错误体，统一含 reason / retryable / traceId。 */
export interface ErrorDetail {
  reason: string
  message: string
  retryable: boolean
  trace_id: string
  layer?: FailureLayer | null
}

/** 失败所在层，用于 trace 定位与评测归因。 */
export type FailureLayer = 'route' | 'plan' | 'retrieve' | 'drill' | 'tool' | 'verify' | 'auth'

/** 统一响应包装。 */
export interface ApiResponse<T> {
  data: T
  trace_id: string
  error: ErrorDetail | null
}

/** 健康检查返回。 */
export interface HealthStatus {
  status: string
  version: string
  mode: RunMode
  data_source: DataSource
  auth_required: boolean
  llm_configured: boolean
}

export interface AuthUser {
  user_id: string
  username: string
  display_name: string
  enterprise_id: string | null
  roles: string[]
}

export interface AuthSession {
  auth_required: boolean
  authenticated: boolean
  user: AuthUser | null
  csrf_token: string | null
}

/** 任务类型：对应 Router 一级分类与四类任务。 */
export type TaskType = 'knowledge' | 'query' | 'diagnose' | 'compose' | 'action'

/** 提交任务的响应。 */
export interface TaskAccepted {
  task_id: string
  task_type: TaskType
  confidence: number
  route_basis: string
}

/** SSE 事件名（前端信息架构 §4.2）。 */
export type SseEventName =
  | 'route'
  | 'plan'
  | 'retrieve'
  | 'drill'
  | 'tool'
  | 'delta'
  | 'evidence'
  | 'plan_draft'
  | 'clarify'
  | 'error'
  | 'done'

/** 事件序号，用于断线重连去重。 */
export interface SseEnvelope<T = unknown> {
  seq: number
  trace_id: string
  payload: T
}

/** 驾驶舱指标卡。 */
export interface KpiCard {
  metric_id: string
  label: string
  value: number
  unit: string
}

/** 趋势点。 */
export interface TrendPoint {
  date: string
  value: number
}

/** 异常事件（事件流条目）。 */
export interface AnomalyItem {
  case_id: string
  detected_at: string
  metric_id: string
  metric_name: string
  symptom_text: string
  scope: Record<string, string>
  deviation_ratio: number
  zscore: number
}

/** 区域热力条目。 */
export interface HeatmapItem {
  region: string
  value: number
}

/** 订阅渠道。 */
export interface SubscriptionChannel {
  id: string
  name: string
  scope: string
  frequency: string
  enabled: boolean
}

/** 路由结果。 */
export interface RouteResult {
  task_type: TaskType | null
  complexity: 'single' | 'composite'
  confidence: number
  decision: 'route' | 'clarify' | 'fallback'
  evidence: string[]
  clarify_question: string | null
  scores: Record<string, number>
}

/** 归因假设。 */
export interface Hypothesis {
  label: string
  family: string
  score: number
  rationale: string
  evidence_refs: string[]
  verified: boolean
}

/** 一次维度跳转（含跨子树标记）。 */
export interface JumpStep {
  step: number
  dim: string
  subtree: string
  observation: string
  decision: string
  cross_subtree: boolean
  from_subtree: string | null
}

/** 冻结整改草案（HITL）。 */
export interface FrozenPlan {
  case_id: string
  root_cause_label: string
  owner_role: string
  sop_ref: string
  actions: string[]
  evidence_refs: string[]
  impact: Record<string, unknown>
  digest: string
}

/** 取数降维摘要。 */
export interface ResultSummary {
  metric_id: string
  total: number
  slices: Array<{ key: string; value: number; share: number }>
  others_share: number
  stats: Record<string, number>
  raw_ref: string
}

/** 四类任务统一结论。 */
export interface TaskAnswer {
  task_type: TaskType
  headline: string
  narrative: string
  citations: string[]
  result_summary: ResultSummary | null
  hypotheses: Hypothesis[]
  jump_path: JumpStep[]
  frozen_plan: FrozenPlan | null
  pending_questions: string[]
  metrics: Record<string, number | string>
}

/** 单步可回放事件。 */
export interface TraceEvent {
  seq: number
  node: string
  layer: string
  status: string
  summary: string
  detail: Record<string, unknown>
  at: string
}

/** 任务执行完整状态。 */
export interface TaskState {
  session_id: string
  trace_id: string
  turn_id: number
  user_text: string
  status: string
  answer: TaskAnswer | null
  trace: TraceEvent[]
  drift_detected: boolean
  current_scope: Record<string, string>
  error: Record<string, string> | null
}

/** SSE step 事件载荷。 */
export interface SseStep {
  seq: number
  node: string
  layer: string
  summary: string
  detail: Record<string, unknown>
}

/** SSE done 事件载荷。 */
export interface SseDone {
  session_id: string
  trace_id: string
  status: string
  answer: TaskAnswer | null
}

/** 结构化报告。 */
export interface ReportSection {
  evidence_ref: string | null
  [key: string]: unknown
}
export interface Report {
  report_id: string
  session_id: string
  trace_id: string
  task_type: TaskType
  headline: string
  sections: Record<string, ReportSection | Record<string, unknown>>
  narrative: string
  versions: { corpus: string; metric: string }
  citation_coverage: number
  snapshot_digest: string
  saved_to?: string | null
}

/** 图谱节点与边。 */
export interface GraphNode {
  id: string
  label: string
  type: string
  subtree?: string
  observation?: string
  score?: number
  owner?: string
  scope?: Record<string, string>
  family?: string
  verified?: boolean
  digest?: string
  actions?: string[]
}
export interface GraphEdge {
  source: string
  target: string
  marked: 'evidence' | 'hypothesis'
  label: string
  cross_subtree?: boolean
  evidence_ref?: string | null
  kind?: string
}
export interface GraphSummary {
  case_id: string
  metric_id: string
  metric_name: string
  scope: Record<string, string>
  symptom_text: string
  detected_at: string
  deviation_ratio: number
  zscore: number
}
export interface GraphData {
  case_id: string
  summary?: GraphSummary
  nodes: GraphNode[]
  edges: GraphEdge[]
  stats: {
    evidence_edges: number
    hypothesis_edges: number
    evidence_coverage: number
    hypothesis_count?: number
    jump_steps?: number
  }
}

/** 整改工单与有效性复盘。 */
export interface ActionTicket {
  ticket_id: string
  plan_digest: string
  idempotency_key: string
  case_id: string
  root_cause_label: string
  owner_role: string
  sop_ref: string
  actions: string[]
  plan?: {
    root_cause_name?: string
    summary?: string
    action_steps?: Array<{
      action_code?: string
      action_name?: string
      detail?: string
      owner_role?: string
    }>
    expected_outcome?: string
    verification?: string
    precautions?: string[]
    impact?: Record<string, unknown>
  }
  evidence_refs: string[]
  impact: Record<string, unknown>
  status: string
  actor: string | null
  approval_note: string | null
  created_at: string
  submitted_at: string | null
  external_ticket_id: string | null
  satisfaction: number | null
  closed_at: string | null
  duplicate?: boolean
  sla?: { priority: string; due_at: string; remaining_seconds: number; breached: boolean }
  progress?: string[]
}

export interface EffectivenessGate {
  gate: string
  passed: boolean
  detail: Record<string, unknown>
}
export interface Effectiveness {
  ticket_id: string
  found: boolean
  verdict?: string
  eligible_for_experience?: boolean
  gates?: EffectivenessGate[]
  failure_categories?: string[]
}

/** 整改单在项目一的权威业务工单快照。 */
export interface BusinessTicket {
  ticket_id: string
  found: boolean
  available?: boolean
  external_ticket_id?: string | null
  business?: {
    ticket_no?: string | null
    status?: string | null
    priority?: string | null
    sla_deadline?: string | null
    resolved_at?: string | null
    updated_at?: string | null
    satisfied?: boolean | null
    satisfaction_score?: number | null
  }
  sla?: { priority: string; due_at: string; remaining_seconds: number; breached: boolean } | null
  source?: string
  degraded?: boolean
  reason?: string
}

/** 知识运营台。 */
export interface KnowledgeDoc {
  id: string
  kind: string
  title: string
  body: string
  keywords: string[]
  payload: Record<string, unknown>
  eval_guard?: Record<string, unknown>
}
export interface KnowledgeStatus {
  base_docs: number
  by_kind: Record<string, number>
  overlay_version: number
  patched_docs: string[]
  added_docs: number
  disabled_docs: string[]
  versions: number
}
export interface ImpactPreview {
  doc_id: string
  predicted: { eval_cases: string[]; reports: string[]; subscriptions: string[] }
  actual_rerun: { sampled_cases: number; changed_cases: string[]; rank_changes: number }
  prediction_accuracy: number
}

/** 评测台与门禁。 */
export interface MetricBlock {
  'accuracy@1': number
  owner_hit: number
  sop_hit: number
  jump_hit: number
  cross_subtree_hit: number
  evidence_coverage: number
  avg_jump_steps: number
  n: number
}
export interface EvalSummary {
  available: boolean
  message?: string
  total_records?: number
  by_mode?: Record<string, { in_distribution: MetricBlock; out_of_distribution: MetricBlock }>
  three_numbers?: { in_distribution_accuracy: number; out_of_distribution_accuracy: number; avg_jump_steps: number }
  baseline?: { available: boolean; digest?: string; generated_at?: string }
}
export interface GateResult {
  gate: string
  passed: boolean
  regressions?: Array<{ mode: string; split: string; metric: string; delta: number }>
  build_errors?: string[]
  runtime_leaks?: string[]
  new_passed?: string[]
  violations?: string[]
  no_change?: boolean
}
export interface GateCheck {
  passed: boolean
  checked_at: string
  gates: GateResult[]
  failure_distribution: { counts: Record<string, number>; total: number; note: string }
  summary: Record<string, number>
}

/** agentic 双轨评测：模型 tool-calling 循环的指标块。 */
export interface AgenticGroupBlock {
  n: number
  'accuracy@1': number
  draft_created: number
  avg_tool_calls: number
  avg_iterations: number
  avg_total_tokens: number
  stop_reasons: Record<string, number>
}

export interface AgenticMetricBlock {
  'accuracy@1': number
  owner_hit: number
  sop_hit: number
  evidence_hit: number
  draft_created: number
  tool_call_count: number
  iterations: number
  prompt_tokens: number
  completion_tokens: number
  schema_fail_rate: number
  tool_fail_rate: number
  avg_total_tokens: number
  stop_reasons: Record<string, number>
  empty_result_count?: number
  recovery_event_count?: number
  recovery_by_type?: Record<string, number>
  limit_hit_rate?: number
  limit_hits?: number
  by_family?: Record<string, AgenticGroupBlock>
  by_difficulty?: Record<string, AgenticGroupBlock>
  n: number
}

export interface AgenticRecoverySummary {
  total: number
  by_type: Record<string, number>
  by_split?: Record<string, Record<string, number>>
  records_with_recovery?: number
}

export interface AgenticComparisonBlock {
  'accuracy@1'?: number
  owner_hit?: number
  sop_hit?: number
  evidence_hit?: number
  draft_created?: number
  iterations?: number
  tool_call_count?: number
  prompt_tokens?: number
  completion_tokens?: number
  avg_total_tokens?: number
  schema_fail_rate?: number
  tool_fail_rate?: number
  limit_hit_rate?: number
  empty_result_count?: number
  recovery_event_count?: number
  n?: number
  stop_reasons?: Record<string, number>
}

export interface AgenticComparisonRow {
  before: AgenticComparisonBlock
  after: AgenticComparisonBlock
  delta: {
    'accuracy@1'?: number
    draft_created?: number
    iterations?: number
    tool_call_count?: number
    avg_total_tokens?: number
    limit_hit_rate?: number
  }
}

export interface AgenticComparison {
  available: boolean
  reason?: string
  before_generated_at?: string
  after_generated_at?: string
  before_model?: string
  after_model?: string
  same_protocol?: boolean
  protocol?: AgenticProtocol
  before_recovery_total?: number
  after_recovery_total?: number
  by_split?: Record<string, AgenticComparisonRow>
}

export interface AgenticProtocol {
  model: string
  temperature: number
  max_tokens: number
  max_iterations: number
  max_tool_calls: number
  token_budget: number
}

export interface AgenticSampleInfo {
  name: string
  method?: string
  pool_size?: number
  n_cases: number
  case_ids?: string[]
  splits?: string[]
  total_records?: number
}

export interface AgenticBeforeSummary {
  generated_at?: string
  model?: string
  protocol?: AgenticProtocol
  sample?: AgenticSampleInfo
  attribution?: Record<string, AgenticMetricBlock>
  recoveries?: AgenticRecoverySummary
  total_records?: number
}

export interface AgenticSummary {
  available: boolean
  status: 'ok' | 'skipped' | 'not_run'
  message?: string
  reason?: string
  generated_at?: string
  model?: string
  router?: {
    total: number
    route_accuracy: number
    clarify_recall: number
    overall_pass_rate: number
    sources: Record<string, number>
  }
  attribution?: Record<string, AgenticMetricBlock>
  protocol?: AgenticProtocol
  sample?: AgenticSampleInfo
  recoveries?: AgenticRecoverySummary
  comparison?: AgenticComparison
  before?: AgenticBeforeSummary | null
  total_records?: number
  baseline_reference?: {
    available: boolean
    in_distribution?: { 'accuracy@1': number; avg_jump_steps: number; n: number }
    out_of_distribution?: { 'accuracy@1': number; avg_jump_steps: number; n: number }
  }
  recent?: Array<Record<string, unknown>>
}

/** 外部方法基线：裸模型与通用 RAG 同题对照。 */
export interface ExternalMethodBlock {
  n: number
  errors: number
  'accuracy@1': number
  owner_hit: number
  sop_hit: number
  abstain_rate: number
  avg_prompt_tokens: number
  avg_completion_tokens: number
  by_family: Record<string, { n: number; 'accuracy@1': number }>
  predicted_distribution: Record<string, number>
}

export interface ExternalBaselineSummary {
  available: boolean
  status?: 'ok' | 'skipped' | 'not_run'
  message?: string
  reason?: string
  generated_at?: string
  model?: string
  note?: string
  methods?: Record<string, ExternalMethodBlock>
  comparison?: {
    biz_rag: {
      available: boolean
      in_distribution?: { 'accuracy@1': number; owner_hit: number; sop_hit: number; avg_jump_steps: number; n: number }
      out_of_distribution?: { 'accuracy@1': number; owner_hit: number; sop_hit: number; avg_jump_steps: number; n: number }
    }
  }
  total_records?: number
}

/** 归因拒答与澄清题。 */
export interface RefusalBlock {
  label?: string
  n: number
  pass_rate: number
  false_answer_count: number
}

export interface RefusalTotals {
  count: number
  errors?: number
  correct_refusals?: number
  refusal_rate: number
  false_answer_count?: number
  by_kind: Record<string, RefusalBlock>
}

export interface RefusalSummary {
  available: boolean
  status?: 'ok' | 'skipped' | 'not_run'
  message?: string
  reason?: string
  generated_at?: string
  mode?: string
  note?: string
  totals?: RefusalTotals
  llm_reference?: {
    status: 'ok' | 'skipped'
    generated_at?: string
    model?: string
    reason?: string
    totals?: RefusalTotals
  } | null
}

/** 块级检索评测：recall/MRR/引用正确率与分块、向量权重、rerank 消融。 */
export interface RagMetricBlock {
  count: number
  'recall@1': number
  'recall@5': number
  'recall@10': number
  'mrr@10': number
  citation_accuracy: number
  doc_version_accuracy: number
  forbidden_top1_rate: number
  version_override_pass_rate: number
  scope_violations: number
}

export interface RagConfig {
  name: string
  chunking: string
  vector_weight: number
  rerank: boolean
  metrics: RagMetricBlock
  by_kind?: Record<string, RagMetricBlock>
}

export interface RagFailure {
  id: string
  kind: string
  query: string
  recall_at_5: number
  citation_accuracy: number
  forbidden_top1: number
  top3: Array<{
    chunk_id?: string
    doc_id?: string
    version?: string
    source_unit?: string
    score?: number
  }>
}

/** 难例集指标：沿用旧集字段，新增拒答/误拒与延迟。 */
export interface RagHardMetricBlock extends RagMetricBlock {
  forbidden_top1_count?: number
  no_answer_count?: number
  no_answer_refusal_rate?: number
  no_answer_refused_count?: number
  false_answer_count?: number
  false_refusal_count?: number
  false_refusal_rate?: number
  answer_gate?: boolean
  rerank_latency_ms_p50?: number
  rerank_latency_ms_p95?: number
  search_latency_ms_p95?: number
  rerank_tokens_total?: number
}

export interface RagHardConfig {
  name: string
  status?: 'ok' | 'skipped'
  reason?: string
  requested_mode?: string
  vector_weight?: number
  rerank_mode?: string
  rerank?: boolean
  decompose?: boolean
  table_routing?: boolean
  answer_gate?: boolean
  rerank_applied_queries?: number
  rerank_fallback_queries?: number
  metrics?: RagHardMetricBlock
  by_kind?: Record<string, RagHardMetricBlock>
}

export interface RagHardSummary {
  available: boolean
  status?: 'ok' | 'skipped' | 'not_run' | 'error'
  message?: string
  generated_at?: string
  split?: string
  model?: string
  backend?: string
  elapsed_seconds?: number
  baseline_config?: string
  configs?: RagHardConfig[]
  failure_by_kind?: Record<string, number>
  failures?: RagFailure[]
  failure_examples?: RagFailure[]
  cases?: {
    total: number
    scored: number
    borderline?: number
    ambiguous?: number
    no_answer?: number
    unique_query_ratio?: number
    no_contract_no_filter_ratio?: number
    by_kind?: Record<string, number>
    by_doc_type?: Record<string, number>
    pool_size?: { min: number; median: number; mean: number; max: number }
    query_target_overlap?: { mean: number; median: number; share_ge_0_5: number }
  }
  no_answer_definition?: string
}

export interface RagSummary {
  available: boolean
  status?: 'ok' | 'skipped' | 'not_run'
  message?: string
  generated_at?: string
  model?: string
  backend?: string
  elapsed_seconds?: number
  configs?: RagConfig[]
  answers?: Record<string, string>
  failures?: RagFailure[]
  incremental_resync?: Record<string, number>
  corpus?: {
    structured?: { chunk_count: number; by_doc_type: Record<string, number> }
    fixed_window?: { chunk_count: number; by_doc_type: Record<string, number> }
  }
  cases?: {
    total: number
    by_kind: Record<string, number>
    by_doc_type: Record<string, number>
    by_tenant?: Record<string, number>
  }
  metric_definitions?: Record<string, string>
  hard?: RagHardSummary
}

/* ------------------------------------------------------------------ */
/* Text2SQL `sql_result` 工件（ChatArtifact.type === 'sql_result'）    */
/* ------------------------------------------------------------------ */

/** 查询业务状态：只有 answered 产结果卡；clarify/refused 只展示说明消息。 */
export type SqlResultStatus = 'answered' | 'clarify' | 'refused'

/** 结果列元数据（来自项目一 sql-query，列名保持服务端原样）。 */
export interface SqlResultColumn {
  name: string
  type?: string | null
}

/** 单次生成/预检/执行尝试（失败轮保留；仅用于折叠的技术详情）。 */
export interface SqlResultAttempt {
  attempt?: number
  stage?: string
  sql?: string | null
  ok?: boolean
  error_reason?: string | null
  upstream_reason?: string | null
  request_id?: string | null
  query_id?: string | null
  execution_ms?: number | null
  latency_ms?: number | null
  message_safe?: string | null
  [key: string]: unknown
}

/**
 * `sql_result` 工件载荷（后端 build_artifacts 的 payload）。
 *
 * 字段宽容可选：展示层对缺失/类型不符的字段一律降级为 “—”，不猜值。
 */
export interface SqlResultPayload {
  status?: SqlResultStatus | (string & {})
  /** 模型最终候选 SQL 原文（最后一次尝试），主视图只展示这一份。 */
  sql?: string
  /** 契约是 [{name,type?}]；展示层亦宽容纯列名字符串。 */
  columns?: Array<SqlResultColumn | string>
  rows?: unknown[][]
  row_count?: number
  truncated?: boolean
  query_id?: string | null
  dataset_version?: string | null
  data_as_of?: string | null
  execution_ms?: number | null
  /** 服务端执行 SQL（含截断探针）；仅作技术详情，不冒充主 SQL。 */
  normalized_sql?: string | null
  attempts?: SqlResultAttempt[]
  usage?: Record<string, unknown>
  request_ids?: string[]
  message?: string
  /** 模型生成轮的口径/时间窗说明；数值以结果表为准。 */
  explanation?: string
  missing?: string[]
  refusal_code?: string
  [key: string]: unknown
}
