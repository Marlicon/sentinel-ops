<script setup lang="ts">
/**
 * 会话工作台：chat-first 主入口。
 *
 * 一个窗口完成「提问 → 看过程 → 拿产物 → 批准」：
 * - 左侧会话列表，刷新后按 localStorage 里的 conversation_id 恢复消息流；
 * - 右侧消息流，assistant 回复按 Markdown 渲染，内嵌可折叠步骤、合同引用与工件卡；
 * - 待批准草案直接在气泡里批准/拒绝，后端用同一 thread_id 恢复被 interrupt 挂起的图；
 * - 工具返回待补充输入（如缺业务日期）时，消息内给一键日期选项，点击即以该日期重发本轮；
 * - 流式期间按钮变「停止」，调用服务端取消接口等终态，而不是只断开本地读取。
 */
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import type { ComponentPublicInstance } from 'vue'
import { useRoute } from 'vue-router'

import ArtifactCard from '@/components/chat/ArtifactCard.vue'
import Icon from '@/components/ui/Icon.vue'
import { contractsApi, type ContractListItem } from '@/api/contracts'
import { chatApi, resumeMessageStream, streamMessage } from '@/api/chat'
import type {
  ChatArtifact,
  ChatMessage,
  ChatStep,
  ContractScope,
  Conversation,
  ConversationListResult,
  EvidenceCitation,
  StreamHandlers,
} from '@/api/chat'
import { layerLabel } from '@/utils/labels'
import { renderMarkdown } from '@/utils/markdown'

const STORAGE_KEY = 'sentinel.conversationId'
const PAGE_SIZE = 20
const SEARCH_DEBOUNCE_MS = 250
const TITLE_MAX_LENGTH = 60
const STEP_DETAIL_VALUE_LIMIT = 700
const route = useRoute()

const conversations = ref<Conversation[]>([])
const conversationId = ref<string | null>(null)
const activeTitle = ref('')
const conversationSearch = ref('')
const appliedQuery = ref('')
const listLoading = ref(false)
const loadingMore = ref(false)
const listTotal = ref<number | null>(null)
const listHasMore = ref(false)
const listError = ref<string | null>(null)
const renamingId = ref<string | null>(null)
const renameDraft = ref('')
const renameBusy = ref(false)
const deletingId = ref<string | null>(null)
const renameInput = ref<HTMLInputElement | null>(null)
const messages = ref<ChatMessage[]>([])
const artifacts = ref<ChatArtifact[]>([])
const stepsByMessage = ref<Record<string, ChatStep[]>>({})
const expanded = ref<Record<string, boolean>>({})
const expandedCitations = ref<Record<string, boolean>>({})
const expandedEvidence = ref<Record<string, boolean>>({})
const expandedStepDetails = ref<Record<string, boolean>>({})
const text = ref('')
const contractOptions = ref<ContractListItem[]>([])
const selectedContractNo = ref('')
const businessDate = ref('')
const contractError = ref<string | null>(null)
const contractNotice = ref<string | null>(null)
const contractUploadBusy = ref(false)
const reportBusy = ref(false)
const contractFileInput = ref<HTMLInputElement | null>(null)
const composerInput = ref<HTMLTextAreaElement | null>(null)
const streaming = ref(false)
const cancelling = ref(false)
const error = ref<string | null>(null)
const streamRef = ref<HTMLElement | null>(null)
const editingMessageId = ref<string | null>(null)
const copiedMessageId = ref<string | null>(null)

let controller: AbortController | null = null
let copyTimer: ReturnType<typeof setTimeout> | null = null
let openToken = 0
let listSeq = 0
let nextOffset = 0
let searchTimer: ReturnType<typeof setTimeout> | null = null

const lastUserMessageId = computed(
  () => [...messages.value].reverse().find((message) => message.role === 'user')?.message_id ?? null,
)
const lastAssistantMessageId = computed(
  () => [...messages.value].reverse().find((message) => message.role === 'assistant')?.message_id ?? null,
)
const canEditLatestTurn = computed(() => {
  const user = [...messages.value].reverse().find((message) => message.role === 'user')
  if (!user || user.message_id.startsWith('local-')) return false
  const userIndex = messages.value.findIndex((message) => message.message_id === user.message_id)
  const assistant = messages.value.slice(userIndex + 1).find((message) => message.role === 'assistant')
  return Boolean(
    assistant && !['running', 'cancelling', 'awaiting_approval'].includes(assistant.status),
  )
})

/** 存在待批准草案时后端会拒绝新消息：发送、编辑、重试与补充日期全部锁定。 */
const awaitingApproval = computed(() =>
  messages.value.some((message) => message.role === 'assistant' && message.status === 'awaiting_approval'),
)

const currentTitle = computed(() => {
  const current = conversations.value.find((conv) => conv.conversation_id === conversationId.value)
  return current?.title || activeTitle.value || '新会话'
})

const conversationCount = computed(() => listTotal.value ?? conversations.value.length)

const listStatusText = computed(() => {
  if (listLoading.value) return '加载中…'
  if (conversationCount.value > 0) return `共 ${conversationCount.value} 个会话`
  return ''
})

const renameLocked = computed(() => renameBusy.value || deletingId.value !== null)

/** 流式进行中 / 待审批 / 有删除或重命名保存进行中时，禁用删除按钮；后端 409 仍为最终兜底。 */
const deleteLocked = computed(
  () =>
    streaming.value ||
    awaitingApproval.value ||
    deletingId.value !== null ||
    renameBusy.value,
)

const suggestions = [
  { icon: 'search', label: '排查异常', text: '为什么华南 IOT 工单激增？排查根因', hint: '查看归因过程与依据' },
  { icon: 'chart', label: '查指标口径', text: '查一下华南的工单数量', hint: '按指标口径取数' },
  { icon: 'file', label: '解读合同条款', text: '解释所选合同的月度可用性和赔付条款', hint: '附条款原文与页码' },
  { icon: 'report', label: '生成运营月报', text: '生成一份本月运营月报', hint: '一句话生成报告，可直接导出 Word / Markdown' },
]

const isEmpty = computed(() => messages.value.length === 0)

const statusLabel: Record<string, string> = {
  running: '执行中',
  cancelling: '取消中…',
  cancelled: '已取消',
  awaiting_approval: '待批准',
  rejected: '已拒绝',
  failed: '执行失败',
  clarify: '待补充',
}

interface ContractCitation {
  contract_no: string
  version: string
  clause_no?: string | null
  article_title?: string
  table_caption?: string
  page?: number
  text: string
}

interface ContractTicketRef {
  ticket_no: string
  status?: string
  sla_state?: string
}

interface PendingInput {
  name: string
  label?: string
  message?: string
  options?: string[]
  validity?: { from?: string; to?: string } | null
}

function isContractCitation(value: unknown): value is ContractCitation {
  if (typeof value !== 'object' || value === null) return false
  const item = value as Record<string, unknown>
  return (
    typeof item.contract_no === 'string' &&
    typeof item.version === 'string' &&
    typeof item.text === 'string'
  )
}

function isContractTicketRef(value: unknown): value is ContractTicketRef {
  if (typeof value !== 'object' || value === null) return false
  const item = value as Record<string, unknown>
  return typeof item.ticket_no === 'string'
}

function isPendingInput(value: unknown): value is PendingInput {
  if (typeof value !== 'object' || value === null) return false
  const item = value as Record<string, unknown>
  return typeof item.name === 'string'
}

function contractCitationsOf(message: ChatMessage): ContractCitation[] {
  const raw = message.meta?.['contract_citations']
  return Array.isArray(raw) ? raw.filter(isContractCitation) : []
}

function contractTicketRefsOf(message: ChatMessage): ContractTicketRef[] {
  const raw = message.meta?.['contract_ticket_refs']
  return Array.isArray(raw) ? raw.filter(isContractTicketRef) : []
}

function pendingInputsOf(message: ChatMessage): PendingInput[] {
  const raw = message.meta?.['pending_inputs']
  return Array.isArray(raw) ? raw.filter(isPendingInput) : []
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/* ---------- 通用依据（meta.evidence_citations） ---------- */

const EVIDENCE_SOURCE_LABEL: Record<string, string> = {
  knowledge: '知识库',
  policy: '制度',
  evidence: '证据',
}

function isEvidenceCitation(value: unknown): value is EvidenceCitation {
  if (!isRecord(value)) return false
  const textKeys = [
    'source',
    'ref',
    'title',
    'snippet',
    'location',
    'doc_id',
    'policy_no',
    'version',
    'section_no',
    'clause_no',
  ]
  if (textKeys.some((key) => typeof value[key] === 'string' && (value[key] as string).trim() !== '')) {
    return true
  }
  return typeof value.page === 'number' && Number.isFinite(value.page)
}

function evidenceCitationsOf(message: ChatMessage): EvidenceCitation[] {
  const raw = message.meta?.['evidence_citations']
  return Array.isArray(raw) ? raw.filter(isEvidenceCitation) : []
}

function shownEvidence(message: ChatMessage): EvidenceCitation[] {
  const all = evidenceCitationsOf(message)
  return expandedEvidence.value[message.message_id] ? all : all.slice(0, 2)
}

function toggleEvidence(messageId: string): void {
  expandedEvidence.value = {
    ...expandedEvidence.value,
    [messageId]: !expandedEvidence.value[messageId],
  }
}

function evidenceSourceLabel(citation: EvidenceCitation): string {
  const raw = (citation.source ?? '').trim()
  if (!raw) return '依据'
  return EVIDENCE_SOURCE_LABEL[raw.toLowerCase()] ?? raw
}

function evidenceTitle(citation: EvidenceCitation): string {
  return (citation.title || citation.ref || citation.doc_id || citation.policy_no || '通用依据').trim()
}

function evidencePage(citation: EvidenceCitation): number | null {
  const page = citation.page
  return typeof page === 'number' && Number.isFinite(page) && page > 0 ? page : null
}

function evidenceMeta(citation: EvidenceCitation): string {
  const parts: string[] = []
  const policyNo = (citation.policy_no ?? '').trim()
  const docId = (citation.doc_id ?? '').trim()
  const version = (citation.version ?? '').trim()
  const clauseNo = (citation.clause_no ?? '').trim()
  const sectionNo = (citation.section_no ?? '').trim()
  const location = (citation.location ?? '').trim()
  const ref = (citation.ref ?? '').trim()
  const title = evidenceTitle(citation)
  if (location) {
    // 后端已给出拼接好的定位串（如「POL-007 · v2 · 4.2」），不再重复拼 policy_no/version/section_no。
    parts.push(location)
    if (docId && !location.includes(docId) && docId !== policyNo) parts.push(`文档 ${docId}`)
    if (clauseNo) parts.push(`条款 ${clauseNo}`)
  } else {
    if (policyNo) parts.push(`制度 ${policyNo}`)
    if (docId && docId !== policyNo) parts.push(`文档 ${docId}`)
    if (version) parts.push(`版本 ${version}`)
    if (clauseNo) parts.push(`条款 ${clauseNo}`)
    if (sectionNo) parts.push(`第 ${sectionNo} 节`)
  }
  const refIsRedundant =
    ref === title ||
    ref === docId ||
    ref === policyNo ||
    (location !== '' && location.includes(ref))
  if (ref && !refIsRedundant) parts.push(`引用 ${ref}`)
  return parts.join(' · ')
}

function evidenceRefs(citation: EvidenceCitation): string {
  if (!Array.isArray(citation.evidence_refs)) return ''
  return citation.evidence_refs
    .filter((item): item is string => typeof item === 'string' && item.trim() !== '')
    .map((item) => item.trim())
    .join('、')
}

/* ---------- 每轮用量（meta.metrics） ---------- */

function metricsOf(message: ChatMessage): Record<string, unknown> {
  const raw = message.meta?.['metrics']
  return isRecord(raw) ? raw : {}
}

function positiveNumber(value: unknown): number | null {
  const num =
    typeof value === 'number'
      ? value
      : typeof value === 'string' && value.trim() !== ''
        ? Number(value)
        : Number.NaN
  return Number.isFinite(num) && num > 0 ? num : null
}

function compactNumber(value: number): string {
  return Number.isInteger(value) ? String(value) : value.toFixed(1).replace(/\.0$/, '')
}

function tokenText(tokens: number): string {
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(1).replace(/\.0$/, '')}m`
  if (tokens >= 1000) return `${(tokens / 1000).toFixed(1).replace(/\.0$/, '')}k`
  return String(Math.round(tokens))
}

function latencyText(ms: number): string {
  if (ms >= 60_000) {
    const minutes = Math.floor(ms / 60_000)
    const seconds = Math.round((ms % 60_000) / 1000)
    return seconds ? `${minutes}m ${seconds}s` : `${minutes}m`
  }
  if (ms >= 1000) return `${(ms / 1000).toFixed(1).replace(/\.0$/, '')}s`
  return `${Math.round(ms)}ms`
}

/** 一行紧凑用量：缺失或为 0 的指标直接省略；模型名存在时附在末尾。 */
function usageText(message: ChatMessage): string {
  const metrics = metricsOf(message)
  const parts: string[] = []
  const iterations = positiveNumber(metrics['iterations'])
  if (iterations !== null) parts.push(`${compactNumber(iterations)} 轮`)
  const toolCalls = positiveNumber(metrics['tool_call_count'])
  if (toolCalls !== null) parts.push(`${compactNumber(toolCalls)} 次工具`)
  const tokens =
    (positiveNumber(metrics['prompt_tokens']) ?? 0) +
    (positiveNumber(metrics['completion_tokens']) ?? 0)
  if (tokens > 0) parts.push(`${tokenText(tokens)} tokens`)
  const latency = positiveNumber(metrics['latency_ms'])
  if (latency !== null) parts.push(latencyText(latency))
  const model = typeof metrics['model'] === 'string' ? metrics['model'].trim() : ''
  if (model) parts.push(model)
  return parts.join(' · ')
}

/* ---------- 执行步骤（meta.trace 优先，兼容事件回放） ---------- */

function isActiveStatus(message: ChatMessage): boolean {
  return (
    message.role === 'assistant' &&
    (message.status === 'running' || message.status === 'cancelling')
  )
}

/**
 * 只有已经落终态的消息才回放事件补步骤。
 * running/cancelling 由 resumeMessageStream 接管；awaiting_approval 尚未结束，
 * 既不主动回放（避免对未完成轮次产生副作用），也没有必要展示旧的执行过程。
 */
function supportsStepFallback(message: ChatMessage): boolean {
  return (
    message.role === 'assistant' &&
    !['running', 'cancelling', 'awaiting_approval'].includes(message.status)
  )
}

function traceStepsOf(message: ChatMessage): ChatStep[] {
  const raw = message.meta?.['trace']
  if (!Array.isArray(raw)) return []
  const steps: ChatStep[] = []
  raw.forEach((item, index) => {
    if (!isRecord(item)) return
    const summary = typeof item['summary'] === 'string' ? item['summary'].trim() : ''
    const layer = typeof item['layer'] === 'string' ? item['layer'].trim() : ''
    const node = typeof item['node'] === 'string' ? item['node'].trim() : ''
    if (!summary && !layer && !node) return
    const rawSeq = item['seq']
    const seq =
      typeof rawSeq === 'number' && Number.isFinite(rawSeq) ? rawSeq : index + 1
    steps.push({
      conversation_id: message.conversation_id,
      message_id: message.message_id,
      seq,
      node,
      layer,
      summary,
      detail: isRecord(item['detail']) ? item['detail'] : {},
    })
  })
  return steps.sort((a, b) => a.seq - b.seq)
}

/** 打开会话时的初始步骤：已完成消息优先取 meta.trace；running/cancelling 留给事件回放。 */
function initialSteps(source: ChatMessage[]): Record<string, ChatStep[]> {
  const next: Record<string, ChatStep[]> = {}
  for (const message of source) {
    if (message.role !== 'assistant' || isActiveStatus(message)) continue
    const trace = traceStepsOf(message)
    if (trace.length) next[message.message_id] = trace
  }
  return next
}

function stepFromEvent(payload: Record<string, unknown>, message: ChatMessage): ChatStep | null {
  const summary = typeof payload['summary'] === 'string' ? payload['summary'].trim() : ''
  const layer = typeof payload['layer'] === 'string' ? payload['layer'].trim() : ''
  const node = typeof payload['node'] === 'string' ? payload['node'].trim() : ''
  if (!summary && !layer && !node) return null
  const rawSeq = payload['seq']
  return {
    conversation_id:
      typeof payload['conversation_id'] === 'string'
        ? payload['conversation_id']
        : message.conversation_id,
    message_id:
      typeof payload['message_id'] === 'string' ? payload['message_id'] : message.message_id,
    seq: typeof rawSeq === 'number' && Number.isFinite(rawSeq) ? rawSeq : 0,
    node,
    layer,
    summary,
    detail: isRecord(payload['detail']) ? payload['detail'] : {},
  }
}

/* ---------- 步骤 detail 展开：可读字段标签 + 值格式化 + 截断 ---------- */

/** 隐藏推理字段：即使后端 detail 误带也不渲染（含嵌套对象内）。 */
const HIDDEN_REASONING_KEYS = new Set([
  'reasoning',
  'reasoning_content',
  'reasoning_text',
  'raw_reasoning',
  'hidden_reasoning',
  'internal_reasoning',
  'private_reasoning',
  'thinking',
  'thinking_content',
  'thought',
  'thoughts',
  'hidden_thoughts',
  'chain_of_thought',
  'cot',
  'scratchpad',
])

function isHiddenReasoningKey(key: string): boolean {
  const normalized = key.trim().toLowerCase()
  return (
    HIDDEN_REASONING_KEYS.has(normalized) ||
    normalized.endsWith('_reasoning') ||
    normalized.includes('chain_of_thought')
  )
}

const STEP_DETAIL_LABELS: Record<string, string> = {
  name: '工具',
  tool: '工具',
  tool_name: '工具',
  arguments: '入参',
  args: '入参',
  result_preview: '结果预览',
  result: '结果',
  result_summary: '结果摘要',
  reason: '原因',
  error: '错误',
  error_reason: '错误原因',
  ok: '结果',
  success: '结果',
  status: '状态',
  iteration: '轮次',
  iterations: '轮次',
  attempt: '尝试次数',
  attempt_count: '尝试次数',
  tool_call_count: '工具调用数',
  usage: '用量',
  tokens: 'tokens',
  prompt_tokens: '输入 tokens',
  completion_tokens: '输出 tokens',
  total_tokens: '总 tokens',
  latency_ms: '耗时（ms）',
  traceId: '追踪号',
  trace_id: '追踪号',
  query: '查询',
  sql: 'SQL',
  query_id: '查询 ID',
  row_count: '返回行数',
  truncated: '是否截断',
  dataset_version: '数据集版本',
  data_as_of: '数据截至',
  empty: '空结果',
  drift: '范围偏移',
  user_text: '用户问题',
  confidence: '置信度',
  evidence: '依据',
  has_draft: '已有草案',
  stop_reason: '停止原因',
  action: '动作',
  label: '标签',
  type: '类型',
  detail: '详情',
  model: '模型',
  experience_usage: '经验使用',
  fallback_tool: '降级工具',
  remaining_iterations: '剩余轮次',
  remaining_tool_calls: '剩余工具调用',
  tokens_used: '已用 tokens',
  token_budget: 'token 预算',
  retry_used: '已重试',
  skipped: '跳过工具',
}

const STEP_DETAIL_BOOLEAN: Record<string, [string, string]> = {
  ok: ['成功', '失败'],
  success: ['成功', '失败'],
}

interface StepDetailRow {
  key: string
  label: string
  value: string
}

function stepDetailKey(messageId: string, step: ChatStep): string {
  return `${messageId}:${step.seq}`
}

function isStepDetailOpen(messageId: string, step: ChatStep): boolean {
  return Boolean(expandedStepDetails.value[stepDetailKey(messageId, step)])
}

function toggleStepDetail(messageId: string, step: ChatStep): void {
  const key = stepDetailKey(messageId, step)
  expandedStepDetails.value = {
    ...expandedStepDetails.value,
    [key]: !expandedStepDetails.value[key],
  }
}

function isEmptyDetailValue(value: unknown): boolean {
  if (value === null || value === undefined) return true
  if (typeof value === 'string') return value.trim() === ''
  if (Array.isArray(value)) return value.length === 0
  if (isRecord(value)) return Object.keys(value).length === 0
  return false
}

/** 递归剔除隐藏推理字段；仅含隐藏字段的对象整体丢弃。 */
function sanitizeDetailValue(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value
      .map((item) => sanitizeDetailValue(item))
      .filter((item) => item !== undefined)
  }
  if (isRecord(value)) {
    const cleaned: Record<string, unknown> = {}
    for (const [key, item] of Object.entries(value)) {
      if (isHiddenReasoningKey(key)) continue
      const sanitized = sanitizeDetailValue(item)
      if (sanitized !== undefined) cleaned[key] = sanitized
    }
    if (Object.keys(cleaned).length === 0 && Object.keys(value).length > 0) return undefined
    return cleaned
  }
  if (typeof value === 'function' || typeof value === 'symbol') return undefined
  if (typeof value === 'bigint') return value.toString()
  return value
}

function stringifyDetail(value: unknown): string {
  try {
    const text = JSON.stringify(value)
    return typeof text === 'string' ? text : String(value)
  } catch {
    return String(value)
  }
}

function formatDetailPrimitive(key: string, value: string | number | boolean | null): string {
  if (typeof value === 'boolean') {
    const pair = STEP_DETAIL_BOOLEAN[key]
    if (pair) return value ? pair[0] : pair[1]
    return value ? '是' : '否'
  }
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : '—'
  if (value === null) return '—'
  return value
}

function formatUsageDetail(usage: Record<string, unknown>): string {
  const parts: string[] = []
  for (const [key, value] of Object.entries(usage)) {
    if (isHiddenReasoningKey(key) || isEmptyDetailValue(value)) continue
    const label = STEP_DETAIL_LABELS[key] ?? key
    parts.push(`${label} ${formatDetailScalar(key, value)}`)
  }
  return parts.length ? parts.join(' · ') : stringifyDetail(usage)
}

function formatDetailScalar(key: string, value: unknown): string {
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean' || value === null) {
    return formatDetailPrimitive(key, value)
  }
  if (Array.isArray(value)) {
    const allPrimitive = value.every(
      (item) => item === null || ['string', 'number', 'boolean'].includes(typeof item),
    )
    if (allPrimitive) {
      return value
        .map((item) =>
          typeof item === 'string'
            ? item
            : formatDetailPrimitive(key, item as string | number | boolean | null),
        )
        .join('、')
    }
    return stringifyDetail(value)
  }
  if (isRecord(value)) {
    if (key === 'usage') return formatUsageDetail(value)
    return stringifyDetail(value)
  }
  return String(value)
}

/** 长字符串 / 长对象统一截断到约 700 字，并标注原始长度。 */
function formatStepDetailValue(key: string, raw: unknown): string {
  const full = formatDetailScalar(key, raw)
  // 按码点切分，避免在代理对中间截断产生乱码；与中文「字」的直觉一致。
  const chars = Array.from(full)
  if (chars.length > STEP_DETAIL_VALUE_LIMIT) {
    return `${chars.slice(0, STEP_DETAIL_VALUE_LIMIT).join('')}…（已截断，共 ${chars.length} 字）`
  }
  return full
}

function stepDetailRows(step: ChatStep): StepDetailRow[] {
  const raw = isRecord(step.detail) ? step.detail : {}
  const rows: StepDetailRow[] = []
  for (const [key, value] of Object.entries(raw)) {
    if (isHiddenReasoningKey(key)) continue
    const sanitized = sanitizeDetailValue(value)
    if (sanitized === undefined || isEmptyDetailValue(sanitized)) continue
    rows.push({
      key,
      label: STEP_DETAIL_LABELS[key] ?? key,
      value: formatStepDetailValue(key, sanitized),
    })
  }
  return rows
}

function hasStepDetail(step: ChatStep): boolean {
  return stepDetailRows(step).length > 0
}

/**
 * 旧消息没有 meta.trace 时的兼容路径：用持久化事件流里的 step 事件还原执行步骤。
 * 失败或没有事件日志时静默忽略，不影响消息正文。
 */
async function loadLegacySteps(conversationIdValue: string, source: ChatMessage[]): Promise<void> {
  const targets = source.filter(
    (message) =>
      supportsStepFallback(message) &&
      traceStepsOf(message).length === 0,
  )
  if (!targets.length) return
  await Promise.all(
    targets.map(async (message) => {
      try {
        const recovery = await chatApi.replayEvents(conversationIdValue, message.message_id, 0)
        if (conversationId.value !== conversationIdValue) return
        if ((stepsByMessage.value[message.message_id] ?? []).length) return
        const steps = (recovery?.events ?? [])
          .filter((item) => item.event === 'step')
          .map((item) => stepFromEvent(item.payload ?? {}, message))
          .filter((step): step is ChatStep => step !== null)
          .sort((a, b) => a.seq - b.seq)
        if (steps.length) {
          stepsByMessage.value = { ...stepsByMessage.value, [message.message_id]: steps }
        }
      } catch {
        // 旧消息可能没有持久化事件流；没有 trace 时不显示执行过程即可。
      }
    }),
  )
}

/** 统一可读错误文本：优先保留后端结构化 error.reason / trace_id（ApiError 或流错误）。 */
function errorMessage(err: unknown, fallback: string): string {
  if (!(err instanceof Error)) return fallback
  const direct = err.message.trim()
  const rawDetail = (err as { detail?: unknown }).detail
  const detail = isRecord(rawDetail) ? rawDetail : null
  if (detail) {
    const message = typeof detail['message'] === 'string' ? detail['message'].trim() : ''
    const reason = typeof detail['reason'] === 'string' ? detail['reason'].trim() : ''
    const traceId = typeof detail['trace_id'] === 'string' ? detail['trace_id'].trim() : ''
    if (message || reason || traceId) {
      const base = message || direct || fallback
      const extras: string[] = []
      if (reason) extras.push(`原因：${reason}`)
      if (traceId) extras.push(`追踪号：${traceId}`)
      return extras.length ? `${base}（${extras.join(' · ')}）` : base
    }
  }
  return direct || fallback
}

function statusOf(message: ChatMessage): string {
  if (message.status === 'done') return ''
  return statusLabel[message.status] || ''
}

function artifactsOf(messageId: string): ChatArtifact[] {
  return artifacts.value.filter((item) => item.message_id === messageId)
}

function stepsOf(messageId: string): ChatStep[] {
  return stepsByMessage.value[messageId] ?? []
}

function toggle(messageId: string): void {
  expanded.value = { ...expanded.value, [messageId]: !expanded.value[messageId] }
}

function toggleCitations(messageId: string): void {
  expandedCitations.value = { ...expandedCitations.value, [messageId]: !expandedCitations.value[messageId] }
}

function shownCitations(message: ChatMessage): ContractCitation[] {
  const all = contractCitationsOf(message)
  return expandedCitations.value[message.message_id] ? all : all.slice(0, 2)
}

function impactCaseOf(message: ChatMessage): string | null {
  const raw = message.meta?.['case_id']
  return typeof raw === 'string' && raw.trim() ? raw.trim() : null
}

function renderedContent(message: ChatMessage): string {
  if (message.role === 'assistant') return renderMarkdown(message.content)
  return ''
}

async function scrollToBottom(): Promise<void> {
  await nextTick()
  if (streamRef.value) {
    streamRef.value.scrollTop = streamRef.value.scrollHeight
  }
}

function remember(id: string | null): void {
  conversationId.value = id
  if (id) localStorage.setItem(STORAGE_KEY, id)
  else localStorage.removeItem(STORAGE_KEY)
}

/* ---------- 会话侧栏：搜索 / 分页 / 重命名 / 删除 ---------- */

interface ConversationPage {
  items: Conversation[]
  total: number | null
  hasMore: boolean
  nextOffset: number
}

function dedupeConversations(items: Conversation[]): Conversation[] {
  const seen = new Set<string>()
  const unique: Conversation[] = []
  for (const item of items) {
    if (!item || typeof item.conversation_id !== 'string' || seen.has(item.conversation_id)) continue
    seen.add(item.conversation_id)
    unique.push(item)
  }
  return unique
}

/**
 * 拉取一页会话。兼容旧后端只返回 `{ items }`：
 * - total 缺失时状态回退为当前已加载条数；
 * - has_more 缺失且没有 total 时不再显示「加载更多」，避免重复拉同一页。
 */
async function fetchConversationPage(offset: number): Promise<ConversationPage> {
  const result: ConversationListResult | null | undefined = await chatApi.listConversations({
    limit: PAGE_SIZE,
    offset,
    q: appliedQuery.value,
  })
  const rawItems = Array.isArray(result?.items) ? result.items : []
  const items = dedupeConversations(rawItems)
  const total =
    typeof result?.total === 'number' && Number.isFinite(result.total) ? result.total : null
  const next = offset + rawItems.length
  const hasMore =
    rawItems.length > 0 &&
    (typeof result?.has_more === 'boolean' ? result.has_more : total !== null && next < total)
  return { items, total, hasMore, nextOffset: next }
}

async function loadList(): Promise<void> {
  const seq = ++listSeq
  listLoading.value = true
  loadingMore.value = false
  listError.value = null
  try {
    const page = await fetchConversationPage(0)
    if (seq !== listSeq) return
    conversations.value = page.items
    listTotal.value = page.total
    listHasMore.value = page.hasMore
    nextOffset = page.nextOffset
  } finally {
    if (seq === listSeq) listLoading.value = false
  }
}

/** 刷新列表（搜索、新建、重命名、删除、流式完成、审批恢复后复用当前搜索词）。 */
async function refreshList(): Promise<void> {
  try {
    await loadList()
  } catch (err) {
    listError.value = errorMessage(err, '会话列表刷新失败')
  }
}

async function loadMoreConversations(): Promise<void> {
  if (loadingMore.value || listLoading.value || !listHasMore.value) return
  const seq = listSeq
  loadingMore.value = true
  listError.value = null
  try {
    const page = await fetchConversationPage(nextOffset)
    if (seq !== listSeq) return
    const existing = new Set(conversations.value.map((item) => item.conversation_id))
    const appended = page.items.filter((item) => !existing.has(item.conversation_id))
    conversations.value = [...conversations.value, ...appended]
    listTotal.value = page.total
    listHasMore.value = page.hasMore
    nextOffset = page.nextOffset
  } catch (err) {
    if (seq === listSeq) listError.value = errorMessage(err, '加载更多会话失败')
  } finally {
    if (seq === listSeq) loadingMore.value = false
  }
}

function clearSearchTimer(): void {
  if (searchTimer) {
    clearTimeout(searchTimer)
    searchTimer = null
  }
}

/** Enter 立即搜索，不再等防抖。 */
function applySearchNow(): void {
  clearSearchTimer()
  const query = conversationSearch.value.trim()
  if (query === appliedQuery.value) return
  appliedQuery.value = query
  void refreshList()
}

function onSearchKeydown(event: KeyboardEvent): void {
  if (event.isComposing || event.keyCode === 229) return
  if (event.key === 'Enter') {
    event.preventDefault()
    applySearchNow()
  } else if (event.key === 'Escape' || event.key === 'Esc') {
    event.preventDefault()
    clearSearch()
  }
}

/** 清空搜索立即恢复完整列表（Esc / 清空输入框）。 */
function clearSearch(): void {
  clearSearchTimer()
  conversationSearch.value = ''
  if (appliedQuery.value === '') return
  appliedQuery.value = ''
  void refreshList()
}

watch(conversationSearch, (value) => {
  clearSearchTimer()
  const query = value.trim()
  if (query === appliedQuery.value) return
  if (!query) {
    // 清空输入：不等防抖，立刻回到未筛选列表。
    appliedQuery.value = ''
    void refreshList()
    return
  }
  searchTimer = setTimeout(() => {
    searchTimer = null
    if (query === appliedQuery.value) return
    appliedQuery.value = query
    void refreshList()
  }, SEARCH_DEBOUNCE_MS)
})

function setRenameInput(el: Element | ComponentPublicInstance | null): void {
  renameInput.value = el instanceof HTMLInputElement ? el : null
}

function startRename(conv: Conversation): void {
  if (renameBusy.value || deletingId.value !== null) return
  listError.value = null
  renamingId.value = conv.conversation_id
  renameDraft.value = conv.title ?? ''
  void nextTick(() => {
    renameInput.value?.focus()
    renameInput.value?.select()
  })
}

function cancelRename(): void {
  if (renameBusy.value) return
  renamingId.value = null
  renameDraft.value = ''
}

function onRenameBlur(): void {
  // 失焦只取消草稿，绝不保存；保存/取消按钮通过 mousedown.prevent 避免抢焦点。
  if (renameBusy.value) return
  cancelRename()
}

function onRenameKeydown(event: KeyboardEvent, conv: Conversation): void {
  if (event.isComposing || event.keyCode === 229) return
  if (event.key === 'Enter') {
    event.preventDefault()
    void saveRename(conv)
  } else if (event.key === 'Escape' || event.key === 'Esc') {
    event.preventDefault()
    cancelRename()
  }
}

async function saveRename(conv: Conversation): Promise<void> {
  if (renameBusy.value || renamingId.value !== conv.conversation_id) return
  const title = renameDraft.value.trim()
  // 按 Unicode 码点计数，与后端 Python len(title) 的 1..60 字校验保持一致。
  const titleLength = Array.from(title).length
  if (titleLength < 1) {
    listError.value = '会话标题不能为空（需 1–60 个字符，且不能只有空白）'
    return
  }
  if (titleLength > TITLE_MAX_LENGTH) {
    listError.value = `会话标题不能超过 ${TITLE_MAX_LENGTH} 个字符`
    return
  }
  renameBusy.value = true
  listError.value = null
  try {
    const updated = await chatApi.renameConversation(conv.conversation_id, title)
    const renamed: Conversation = {
      ...conv,
      ...(updated && typeof updated === 'object' ? updated : {}),
      title:
        updated && typeof updated.title === 'string' && updated.title.trim()
          ? updated.title
          : title,
    }
    conversations.value = conversations.value.map((item) =>
      item.conversation_id === conv.conversation_id ? renamed : item,
    )
    if (conversationId.value === conv.conversation_id) activeTitle.value = renamed.title
    renamingId.value = null
    renameDraft.value = ''
    await refreshList()
  } catch (err) {
    // 失败保留行内草稿，方便修正后重试；侧栏展示后端 reason / message。
    listError.value = errorMessage(err, '重命名失败')
  } finally {
    renameBusy.value = false
  }
}

async function removeConversation(conv: Conversation): Promise<void> {
  // 流式 / 待审批时按钮已禁用；这里再早退一次，后端 409 仍是最终兜底。
  if (streaming.value || awaitingApproval.value || deletingId.value !== null || renameBusy.value) {
    return
  }
  const title = conv.title || '未命名会话'
  if (!window.confirm(`确定删除会话「${title}」吗？删除后无法恢复。`)) return
  deletingId.value = conv.conversation_id
  listError.value = null
  try {
    await chatApi.deleteConversation(conv.conversation_id)
  } catch (err) {
    deletingId.value = null
    listError.value = errorMessage(err, '删除会话失败')
    return
  }
  conversations.value = conversations.value.filter(
    (item) => item.conversation_id !== conv.conversation_id,
  )
  if (renamingId.value === conv.conversation_id) {
    renamingId.value = null
    renameDraft.value = ''
  }
  if (conversationId.value === conv.conversation_id) resetConversationWorkspace()
  await refreshList()
  deletingId.value = null
}

/** 清空当前会话工作区（消息 / 工件 / 步骤 / scope / 本地记忆），不影响会话列表与搜索词。 */
function resetConversationWorkspace(): void {
  openToken += 1
  controller?.abort()
  controller = null
  streaming.value = false
  cancelling.value = false
  messages.value = []
  artifacts.value = []
  stepsByMessage.value = {}
  expanded.value = {}
  expandedCitations.value = {}
  expandedEvidence.value = {}
  expandedStepDetails.value = {}
  editingMessageId.value = null
  selectedContractNo.value = ''
  businessDate.value = ''
  contractNotice.value = null
  activeTitle.value = ''
  renamingId.value = null
  renameDraft.value = ''
  error.value = null
  remember(null)
}

async function loadContractOptions(): Promise<void> {
  contractError.value = null
  try {
    contractOptions.value = (await contractsApi.list()).items
  } catch (err) {
    contractError.value = errorMessage(err, '合同列表加载失败')
  }
}

async function openConversation(id: string): Promise<void> {
  const token = ++openToken
  controller?.abort()
  controller = null
  streaming.value = false
  cancelling.value = false
  const detail = await chatApi.getConversation(id)
  if (token !== openToken) return
  activeTitle.value = detail.conversation?.title ?? ''
  messages.value = detail.messages
  artifacts.value = detail.artifacts ?? []
  selectedContractNo.value = detail.current_scope?.contract_no ?? ''
  businessDate.value = detail.current_scope?.business_date ?? ''
  // 已完成轮次优先用 meta.trace 还原步骤；running/cancelling 交给事件回放。
  stepsByMessage.value = initialSteps(detail.messages)
  expanded.value = {}
  expandedCitations.value = {}
  expandedEvidence.value = {}
  expandedStepDetails.value = {}
  editingMessageId.value = null
  renamingId.value = null
  renameDraft.value = ''
  remember(id)
  await scrollToBottom()
  // 旧消息没有 meta.trace：异步用持久化 step 事件回放补齐，不阻塞消息展示。
  void loadLegacySteps(id, detail.messages)
  const active = [...detail.messages]
    .reverse()
    .find((message) => message.role === 'assistant' && ['running', 'cancelling'].includes(message.status))
  if (active) {
    streaming.value = true
    const resumeController = new AbortController()
    controller = resumeController
    void resumeMessageStream(id, active.message_id, createStreamHandlers(), resumeController.signal)
      .catch((err) => {
        if (!resumeController.signal.aborted) {
          error.value = errorMessage(err, '会话恢复失败')
        }
      })
      .finally(() => {
        if (controller === resumeController) {
          streaming.value = false
          cancelling.value = false
          controller = null
        }
      })
  }
}

function startNewConversation(): void {
  if (streaming.value) return
  resetConversationWorkspace()
  // 新建后刷新列表，保持当前搜索词（与应用内其它刷新路径一致）。
  void refreshList()
  void nextTick(() => composerInput.value?.focus())
}

async function uploadContract(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  contractUploadBusy.value = true
  contractError.value = null
  contractNotice.value = null
  try {
    const result = await contractsApi.upload(file)
    await loadContractOptions()
    selectedContractNo.value = result.document.contract_no
    contractNotice.value = result.duplicate
      ? `${result.document.contract_no} ${result.version.version} 已存在，已选择该合同。`
      : `${result.document.contract_no} ${result.version.version} 已上传并解析。`
  } catch (err) {
    contractError.value = errorMessage(err, '合同上传失败')
  } finally {
    contractUploadBusy.value = false
    input.value = ''
  }
}

function addStep(step: ChatStep): void {
  const current = stepsByMessage.value[step.message_id] ?? []
  if (current.some((item) => item.seq === step.seq)) return
  stepsByMessage.value = {
    ...stepsByMessage.value,
    [step.message_id]: [...current, step].sort((a, b) => a.seq - b.seq),
  }
}

/**
 * resume 后后端按 message_id 替换工件集并返回当前 artifacts：
 * 先移除该消息的旧工件，再按 artifact_id 去重合并，避免重复卡片。
 */
function replaceArtifactsForMessage(
  current: ChatArtifact[],
  messageId: string | null,
  incoming: ChatArtifact[],
): ChatArtifact[] {
  const kept = messageId
    ? current.filter((artifact) => artifact.message_id !== messageId)
    : [...current]
  const seen = new Set(kept.map((artifact) => artifact.artifact_id))
  const next = [...kept]
  for (const artifact of incoming) {
    if (!artifact || !artifact.artifact_id || seen.has(artifact.artifact_id)) continue
    seen.add(artifact.artifact_id)
    next.push(artifact)
  }
  return next
}

function createStreamHandlers(): StreamHandlers {
  return {
    onMessage: (payload) => {
      remember(payload.conversation_id)
      const current = messages.value.find((item) => item.message_id === payload.message_id)
      if (current) {
        messages.value = messages.value.map((item) =>
          item.message_id === payload.message_id ? { ...item, status: 'running' } : item,
        )
        return
      }
      const placeholder: ChatMessage = {
        message_id: payload.message_id,
        conversation_id: payload.conversation_id,
        seq: messages.value.length + 1,
        role: 'assistant',
        content: '',
        status: 'running',
        meta: null,
        created_at: new Date().toISOString(),
      }
      messages.value = [...messages.value, placeholder]
      void scrollToBottom()
    },
    onStep: addStep,
    onDelta: (payload) => {
      messages.value = messages.value.map((item) =>
        item.message_id === payload.message_id
          ? { ...item, content: item.content + payload.text, status: 'running' }
          : item,
      )
      void scrollToBottom()
    },
    onArtifact: (payload) => {
      if (!artifacts.value.some((item) => item.artifact_id === payload.artifact.artifact_id)) {
        artifacts.value = [...artifacts.value, payload.artifact]
      }
    },
    onDone: (payload) => {
      messages.value = messages.value.map((item) =>
        item.message_id === payload.message_id ? payload.message : item,
      )
      // done 消息若带完整 meta.trace 且本轮未收到 step 事件，用它兜底还原步骤。
      if (payload.message && !(stepsByMessage.value[payload.message_id] ?? []).length) {
        const trace = traceStepsOf(payload.message)
        if (trace.length) {
          stepsByMessage.value = { ...stepsByMessage.value, [payload.message_id]: trace }
        }
      }
      streaming.value = false
      cancelling.value = false
      void refreshList()
      void scrollToBottom()
    },
    onCancelled: (payload) => {
      // cancelled 是终态事件：立刻显示「已取消」；随后到达的 done 会用最终消息覆盖。
      // 不能写成 cancelling（那会让界面停在「取消中…」）。
      messages.value = messages.value.map((item) =>
        item.message_id === payload.message_id ? { ...item, status: 'cancelled' } : item,
      )
    },
    onError: (err) => {
      error.value = errorMessage(err, '任务执行失败')
      cancelling.value = false
      streaming.value = false
    },
  }
}

async function send(): Promise<void> {
  const value = text.value.trim()
  // 不只依赖按钮禁用：awaiting_approval 时后端会拒绝新消息，这里也必须早退。
  if (!value || streaming.value || awaitingApproval.value) return
  const editMessageId = editingMessageId.value
  streaming.value = true
  error.value = null
  text.value = ''
  resetComposerHeight()

  if (editMessageId) {
    const userIndex = messages.value.findIndex((item) => item.message_id === editMessageId)
    const assistant = messages.value.slice(userIndex + 1).find((item) => item.role === 'assistant')
    messages.value = messages.value.map((item) => {
      if (item.message_id === editMessageId) return { ...item, content: value }
      if (assistant && item.message_id === assistant.message_id) {
        return { ...item, content: '', status: 'running', meta: null }
      }
      return item
    })
    if (assistant) {
      artifacts.value = artifacts.value.filter((item) => item.message_id !== assistant.message_id)
      const remainingSteps = { ...stepsByMessage.value }
      delete remainingSteps[assistant.message_id]
      stepsByMessage.value = remainingSteps
      const remainingDetails = { ...expandedStepDetails.value }
      for (const key of Object.keys(remainingDetails)) {
        if (key.startsWith(`${assistant.message_id}:`)) delete remainingDetails[key]
      }
      expandedStepDetails.value = remainingDetails
    }
  } else {
    const localUser: ChatMessage = {
      message_id: `local-${Date.now()}`,
      conversation_id: conversationId.value ?? '',
      seq: messages.value.length + 1,
      role: 'user',
      content: value,
      status: 'done',
      meta: null,
      created_at: new Date().toISOString(),
    }
    messages.value = [...messages.value, localUser]
  }
  editingMessageId.value = null
  await scrollToBottom()

  const messageController = new AbortController()
  controller = messageController
  const scope: ContractScope = {
    contract_no: selectedContractNo.value || null,
    business_date: businessDate.value || null,
  }
  await streamMessage(
    value,
    conversationId.value ?? undefined,
    createStreamHandlers(),
    messageController.signal,
    scope,
    editMessageId ?? undefined,
  )
  if (editMessageId && error.value && conversationId.value) {
    try {
      await openConversation(conversationId.value)
    } catch (err) {
      const recoveryError = errorMessage(err, '会话恢复失败')
      error.value = `${error.value}；重新加载消息失败：${recoveryError}`
    }
  }
  if (controller === messageController) {
    streaming.value = false
    controller = null
  }
}

function editMessage(message: ChatMessage): void {
  if (
    streaming.value ||
    awaitingApproval.value ||
    !canEditLatestTurn.value ||
    message.message_id !== lastUserMessageId.value
  ) {
    return
  }
  editingMessageId.value = message.message_id
  text.value = message.content
  void nextTick(() => {
    autoGrow()
    composerInput.value?.focus()
  })
}

function previousUserMessage(messageId: string): ChatMessage | undefined {
  const index = messages.value.findIndex((message) => message.message_id === messageId)
  for (let cursor = index - 1; cursor >= 0; cursor -= 1) {
    if (messages.value[cursor].role === 'user') return messages.value[cursor]
  }
  return undefined
}

function retryMessage(message: ChatMessage): void {
  if (message.message_id !== lastAssistantMessageId.value) return
  const source = previousUserMessage(message.message_id)
  if (!source || streaming.value || awaitingApproval.value) return
  editingMessageId.value = source.message_id
  text.value = source.content
  void send()
}

async function copyMessage(message: ChatMessage): Promise<void> {
  if (!message.content) return
  try {
    await navigator.clipboard.writeText(message.content)
    copiedMessageId.value = message.message_id
    if (copyTimer) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => {
      copiedMessageId.value = null
    }, 1600)
  } catch {
    error.value = '复制失败，请手动选择文本'
  }
}

/**
 * 一键补齐缺失范围（如业务日期）并重发本轮问题。
 * 复用「编辑最近一轮」链路：替换最后一条用户消息与对应回复，不叠加重复提问。
 */
function resendWithDate(value: string): void {
  if (!value || streaming.value || awaitingApproval.value) return
  businessDate.value = value
  const lastUser = [...messages.value].reverse().find((message) => message.role === 'user')
  if (!lastUser || lastUser.message_id.startsWith('local-') || !canEditLatestTurn.value) return
  editingMessageId.value = lastUser.message_id
  text.value = lastUser.content
  void send()
}

function onPendingDatePick(event: Event): void {
  const input = event.target as HTMLInputElement
  if (input.value) resendWithDate(input.value)
}

async function stop(): Promise<void> {
  if (cancelling.value) return
  const id = conversationId.value
  if (!id) {
    controller?.abort()
    controller = null
    streaming.value = false
    return
  }
  cancelling.value = true
  try {
    await chatApi.cancel(id)
  } catch (err) {
    error.value = errorMessage(err, '取消失败')
    controller?.abort()
    controller = null
    streaming.value = false
    cancelling.value = false
    if (conversationId.value) await openConversation(conversationId.value)
  }
}

async function resume(approved: boolean): Promise<void> {
  if (!conversationId.value || streaming.value) return
  streaming.value = true
  error.value = null
  try {
    const result = await chatApi.resume(conversationId.value, approved)
    const updated = result.message
    const messageId = updated?.message_id ?? null
    if (updated) {
      messages.value = messages.value.map((item) =>
        item.message_id === messageId ? updated : item,
      )
      const trace = traceStepsOf(updated)
      if (trace.length) {
        stepsByMessage.value = { ...stepsByMessage.value, [updated.message_id]: trace }
      }
    }
    // 后端按 message_id 替换工件集并返回当前 artifacts：先移除该消息旧卡再合并，绝不直接 concat。
    if (Array.isArray(result.artifacts)) {
      artifacts.value = replaceArtifactsForMessage(artifacts.value, messageId, result.artifacts)
    }
    void refreshList()
  } catch (err) {
    error.value = errorMessage(err, approved ? '批准失败' : '拒绝失败')
  } finally {
    streaming.value = false
    await scrollToBottom()
  }
}

async function generateReport(): Promise<void> {
  if (!conversationId.value || streaming.value || reportBusy.value) return
  reportBusy.value = true
  error.value = null
  try {
    const result = await chatApi.createReport(conversationId.value, {
      contract_no: selectedContractNo.value || null,
    })
    messages.value = [
      ...messages.value.filter((item) => item.message_id !== result.message.message_id),
      result.message,
    ]
    if (!artifacts.value.some((item) => item.artifact_id === result.artifact.artifact_id)) {
      artifacts.value = [...artifacts.value, result.artifact]
    }
  } catch (err) {
    error.value = errorMessage(err, '生成报告失败')
  } finally {
    reportBusy.value = false
    await scrollToBottom()
  }
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault()
    void send()
  }
}

function useSuggestion(value: string): void {
  text.value = value
  void nextTick(() => {
    autoGrow()
    composerInput.value?.focus()
  })
}

function autoGrow(): void {
  const el = composerInput.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${Math.min(el.scrollHeight, 180)}px`
}

function resetComposerHeight(): void {
  void nextTick(() => {
    const el = composerInput.value
    if (el) el.style.height = 'auto'
  })
}

watch(streaming, (value) => {
  if (!value) resetComposerHeight()
})

watch(conversations, (list) => {
  const current = list.find((conv) => conv.conversation_id === conversationId.value)
  if (current?.title) activeTitle.value = current.title
})

onMounted(async () => {
  try {
    await loadList()
    await loadContractOptions()
    const caseId = typeof route.query.case === 'string' ? route.query.case : ''
    if (caseId && window.location.pathname === '/chat') {
      text.value = `排查异常 ${caseId}`
    }
    const stored = localStorage.getItem(STORAGE_KEY)
    if (stored) {
      await openConversation(stored)
    }
  } catch (err) {
    error.value = errorMessage(err, '会话加载失败')
  }
})

onUnmounted(() => {
  controller?.abort()
  if (copyTimer) clearTimeout(copyTimer)
  clearSearchTimer()
})
</script>

<template>
  <section class="chat">
    <aside class="conv-sidebar">
      <button class="new-chat" :disabled="streaming" @click="startNewConversation">
        <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
          <path d="M12 5v14M5 12h14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" />
        </svg>
        新建会话
      </button>
      <div class="conv-search">
        <input
          v-model="conversationSearch"
          class="conv-search-input"
          type="search"
          maxlength="80"
          placeholder="搜索会话标题或消息"
          aria-label="搜索会话"
          autocomplete="off"
          @keydown="onSearchKeydown"
        />
      </div>
      <div class="conv-list-head">
        <span class="conv-list-title">{{ appliedQuery ? '搜索结果' : '最近会话' }}</span>
        <span
          v-if="listStatusText"
          class="conv-list-status"
          :role="listLoading ? 'status' : undefined"
        >
          {{ listStatusText }}
        </span>
      </div>
      <p v-if="listError" class="conv-error" role="alert">{{ listError }}</p>
      <ul class="conv-list">
        <li
          v-for="conv in conversations"
          :key="conv.conversation_id"
          class="conv-row"
          :class="{
            'conv-row--active': conv.conversation_id === conversationId,
            'conv-row--editing': renamingId === conv.conversation_id,
          }"
        >
          <template v-if="renamingId === conv.conversation_id">
            <div class="conv-rename">
              <input
                :ref="setRenameInput"
                v-model="renameDraft"
                class="conv-rename-input"
                type="text"
                maxlength="60"
                aria-label="重命名会话"
                :disabled="renameBusy"
                @keydown="onRenameKeydown($event, conv)"
                @blur="onRenameBlur"
              />
              <button
                type="button"
                class="conv-rename-btn conv-rename-btn--save"
                :disabled="renameBusy"
                aria-label="保存重命名"
                title="保存"
                @mousedown.prevent
                @click="saveRename(conv)"
              >
                保存
              </button>
              <button
                type="button"
                class="conv-rename-btn"
                :disabled="renameBusy"
                aria-label="取消重命名"
                title="取消"
                @mousedown.prevent
                @click="cancelRename"
              >
                取消
              </button>
            </div>
          </template>
          <template v-else>
            <button
              class="conv-item"
              :class="{ 'conv-item--active': conv.conversation_id === conversationId }"
              :title="conv.title || '未命名会话'"
              @click="openConversation(conv.conversation_id)"
            >
              <span class="conv-dot" aria-hidden="true"></span>
              <span class="conv-title">{{ conv.title || '未命名会话' }}</span>
              <span class="conv-meta">{{ conv.turn }} 轮</span>
            </button>
            <span class="conv-actions">
              <button
                type="button"
                class="conv-action"
                :disabled="renameLocked"
                :aria-label="`重命名会话：${conv.title || '未命名会话'}`"
                title="重命名"
                @click.stop="startRename(conv)"
              >
                <svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">
                  <path
                    d="M9.8 3.4l2.8 2.8M3.5 12.5l.7-3L10.4 3.3a1 1 0 0 1 1.4 0l.9.9a1 1 0 0 1 0 1.4l-6.2 6.2-3 .7Z"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="1.3"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                  />
                </svg>
              </button>
              <button
                type="button"
                class="conv-action conv-action--danger"
                :disabled="deleteLocked"
                :aria-label="`删除会话：${conv.title || '未命名会话'}`"
                title="删除"
                @click.stop="removeConversation(conv)"
              >
                <svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">
                  <path
                    d="M3.2 4.4h9.6M6 4.4V3h4v1.4M5 4.4l.5 8.2h5l.5-8.2M6.7 6.6v3.7M9.3 6.6v3.7"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="1.3"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                  />
                </svg>
              </button>
            </span>
          </template>
        </li>
        <li v-if="!listLoading && !conversations.length" class="conv-empty">
          {{ appliedQuery ? '没有匹配的会话' : '还没有会话' }}
        </li>
        <li v-if="listLoading && !conversations.length" class="conv-empty conv-empty--loading">
          加载中…
        </li>
      </ul>
      <button
        v-if="listHasMore && !listLoading"
        type="button"
        class="conv-load-more"
        :disabled="loadingMore"
        @click="loadMoreConversations"
      >
        {{ loadingMore ? '加载中…' : '加载更多' }}
      </button>
    </aside>

    <div class="main">
      <header class="chat-header">
        <div class="chat-title-wrap">
          <h2 class="chat-title">{{ currentTitle }}</h2>
        </div>
        <button
          class="header-btn"
          :disabled="streaming || reportBusy || !conversationId"
          @click="generateReport"
        >
          {{ reportBusy ? '生成中…' : '生成月报' }}
        </button>
      </header>

      <div class="context-bar">
        <label class="context-pill" :class="{ 'context-pill--active': selectedContractNo }">
          <span class="context-label">合同</span>
          <select v-model="selectedContractNo" :disabled="streaming">
            <option value="">未选择</option>
            <option v-for="contract in contractOptions" :key="contract.contract_no" :value="contract.contract_no">
              {{ contract.contract_no }} · {{ contract.customer_name || '客户未注明' }}
            </option>
          </select>
        </label>
        <label
          class="context-pill context-pill--date"
          :class="{
            'context-pill--active': businessDate,
            'context-pill--warn': selectedContractNo && !businessDate,
          }"
          title="合同条款问题需要先选择业务日期"
        >
          <span class="context-label">业务日期</span>
          <input v-model="businessDate" type="date" :disabled="streaming" />
        </label>
        <input
          ref="contractFileInput"
          class="visually-hidden"
          type="file"
          accept=".pdf,.docx"
          @change="uploadContract"
        />
        <button
          class="context-btn"
          :disabled="streaming || contractUploadBusy"
          @click="contractFileInput?.click()"
        >
          {{ contractUploadBusy ? '解析中…' : '上传合同' }}
        </button>
        <span v-if="contractNotice" class="scope-notice">{{ contractNotice }}</span>
        <span v-if="contractError" class="scope-error" role="alert">{{ contractError }}</span>
      </div>

      <div ref="streamRef" class="stream">
        <div v-if="isEmpty" class="empty">
          <h3 class="empty-title">今天要处理什么？</h3>
          <p class="empty-subtitle">直接输入问题，或从下面选一个常见任务。</p>
          <div class="suggestion-grid">
            <button
              v-for="item in suggestions"
              :key="item.text"
              class="suggestion-card"
              @click="useSuggestion(item.text)"
            >
              <span class="suggestion-icon" aria-hidden="true"><Icon :name="item.icon" :size="18" /></span>
              <span class="suggestion-body">
                <span class="suggestion-label">{{ item.label }}</span>
                <span class="suggestion-text">{{ item.text }}</span>
                <span class="suggestion-hint">{{ item.hint }}</span>
              </span>
            </button>
          </div>
        </div>

        <div class="message-list">
          <article
            v-for="message in messages"
            :key="message.message_id"
            class="row"
            :class="[`row--${message.role}`, `row--${message.status}`]"
          >
            <template v-if="message.role === 'user'">
              <div class="user-bubble">
                <p class="user-text">{{ message.content }}</p>
                <div class="user-actions">
                  <button
                    v-if="message.message_id === lastUserMessageId && canEditLatestTurn && !streaming && !awaitingApproval"
                    class="msg-action"
                    @click="editMessage(message)"
                  >
                    编辑并重发
                  </button>
                </div>
              </div>
            </template>

            <template v-else>
              <div class="assistant-body">
                <header class="assistant-head">
                  <span class="assistant-name">SentinelOps</span>
                  <span v-if="statusOf(message)" class="status-pill" :class="`status-pill--${message.status}`">
                    {{ statusOf(message) }}
                  </span>
                  <span class="assistant-tools">
                    <button
                      v-if="message.message_id === lastAssistantMessageId && ['failed', 'cancelled'].includes(message.status) && !streaming"
                      class="msg-action"
                      @click="retryMessage(message)"
                    >
                      重试本轮
                    </button>
                    <button
                      v-if="message.content && !streaming"
                      class="msg-action"
                      @click="copyMessage(message)"
                    >
                      {{ copiedMessageId === message.message_id ? '已复制' : '复制' }}
                    </button>
                  </span>
                </header>

                <div v-if="message.content" class="md" v-html="renderedContent(message)"></div>
                <div v-else-if="['running', 'cancelling'].includes(message.status)" class="typing" aria-label="正在思考">
                  <span></span><span></span><span></span>
                </div>
                <p v-else-if="message.status === 'cancelled'" class="msg-empty">本轮已取消，未产生结论。</p>
                <p v-else-if="message.status === 'rejected'" class="msg-empty">草案已被拒绝，本轮未执行写操作。</p>
                <p v-else-if="message.status === 'failed'" class="msg-empty">本轮未产生结论。</p>

                <p v-if="usageText(message)" class="usage-line">
                  <span class="usage-label">本轮用量</span>
                  <span class="usage-items">{{ usageText(message) }}</span>
                </p>

                <section v-if="pendingInputsOf(message).length" class="pending-card">
                  <template v-for="input in pendingInputsOf(message)" :key="input.name">
                    <div class="pending-head">
                      <span class="pending-tag">需要补充</span>
                      <strong>{{ input.label || input.name }}</strong>
                      <span v-if="input.validity?.from && input.validity?.to" class="pending-validity">
                        合同有效期 {{ input.validity.from }} 至 {{ input.validity.to }}
                      </span>
                    </div>
                    <div v-if="input.options?.length" class="pending-options">
                      <button
                        v-for="option in input.options"
                        :key="option"
                        class="option-chip"
                        :disabled="streaming"
                        @click="resendWithDate(option)"
                      >
                        {{ option }}
                      </button>
                    </div>
                    <label class="pending-date">
                      或选择日期
                      <input
                        type="date"
                        :min="input.validity?.from"
                        :max="input.validity?.to"
                        :disabled="streaming"
                        @change="onPendingDatePick"
                      />
                    </label>
                  </template>
                </section>

                <section v-if="contractCitationsOf(message).length" class="citations">
                  <div class="citations-title">合同依据 · {{ contractCitationsOf(message).length }} 条</div>
                  <article
                    v-for="(citation, index) in shownCitations(message)"
                    :key="`${citation.contract_no}-${citation.version}-${citation.clause_no || citation.table_caption}-${index}`"
                    class="citation"
                  >
                    <header class="citation-head">
                      <span class="citation-source">
                        {{ citation.contract_no }} · {{ citation.version }} ·
                        {{ citation.clause_no || citation.table_caption || '条款' }}
                      </span>
                      <span v-if="citation.page" class="citation-page">第 {{ citation.page }} 页</span>
                    </header>
                    <p v-if="citation.article_title || citation.table_caption" class="citation-title">
                      {{ citation.article_title || citation.table_caption }}
                    </p>
                    <p class="citation-text">{{ citation.text }}</p>
                  </article>
                  <button
                    v-if="contractCitationsOf(message).length > 2"
                    class="citations-toggle"
                    type="button"
                    @click="toggleCitations(message.message_id)"
                  >
                    {{ expandedCitations[message.message_id] ? '收起依据' : `展开全部依据（${contractCitationsOf(message).length} 条）` }}
                  </button>
                </section>

                <section v-if="evidenceCitationsOf(message).length" class="citations evidence-citations">
                  <div class="citations-title">通用依据 · {{ evidenceCitationsOf(message).length }} 条</div>
                  <article
                    v-for="(citation, index) in shownEvidence(message)"
                    :key="`${citation.ref || citation.title || citation.doc_id || citation.policy_no || 'evidence'}-${index}`"
                    class="citation evidence-citation"
                  >
                    <header class="citation-head">
                      <span class="citation-source">
                        <span class="evidence-source">{{ evidenceSourceLabel(citation) }}</span>
                        {{ evidenceTitle(citation) }}
                      </span>
                      <span v-if="evidencePage(citation)" class="citation-page">
                        第 {{ evidencePage(citation) }} 页
                      </span>
                    </header>
                    <p v-if="evidenceMeta(citation)" class="citation-title">{{ evidenceMeta(citation) }}</p>
                    <p v-if="citation.snippet" class="citation-text">{{ citation.snippet }}</p>
                    <p v-if="evidenceRefs(citation)" class="evidence-ref">关联证据：{{ evidenceRefs(citation) }}</p>
                  </article>
                  <button
                    v-if="evidenceCitationsOf(message).length > 2"
                    class="citations-toggle"
                    type="button"
                    @click="toggleEvidence(message.message_id)"
                  >
                    {{ expandedEvidence[message.message_id] ? '收起通用依据' : `展开全部通用依据（${evidenceCitationsOf(message).length} 条）` }}
                  </button>
                </section>

                <div v-if="impactCaseOf(message)" class="impact-link">
                  <RouterLink :to="{ path: '/impact', query: { case: impactCaseOf(message) } }">
                    查看异常影响面
                  </RouterLink>
                </div>

                <section v-if="contractTicketRefsOf(message).length" class="ticket-refs">
                  <span class="ticket-label">关联工单</span>
                  <span v-for="ticket in contractTicketRefsOf(message)" :key="ticket.ticket_no" class="ticket-chip">
                    {{ ticket.ticket_no }}<template v-if="ticket.sla_state"> · {{ ticket.sla_state }}</template>
                  </span>
                </section>

                <div v-if="stepsOf(message.message_id).length" class="steps">
                  <button class="steps-toggle" type="button" @click="toggle(message.message_id)">
                    <svg
                      class="chevron"
                      :class="{ 'chevron--open': expanded[message.message_id] }"
                      viewBox="0 0 16 16"
                      width="12"
                      height="12"
                      aria-hidden="true"
                    >
                      <path d="M6 3l5 5-5 5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" />
                    </svg>
                    {{ expanded[message.message_id] ? '收起执行过程' : '查看执行过程' }}（{{ stepsOf(message.message_id).length }} 步）
                  </button>
                  <ol v-if="expanded[message.message_id]" class="steps-list">
                    <li v-for="step in stepsOf(message.message_id)" :key="step.seq" class="step-item">
                      <div class="step-row">
                        <span class="step-layer">{{ layerLabel(step.layer) }}</span>
                        <span class="step-summary">{{ step.summary }}</span>
                        <button
                          v-if="hasStepDetail(step)"
                          class="step-detail-toggle"
                          type="button"
                          :aria-expanded="isStepDetailOpen(message.message_id, step)"
                          :aria-label="`${isStepDetailOpen(message.message_id, step) ? '收起' : '展开'}步骤详情：${step.summary || layerLabel(step.layer)}`"
                          :title="isStepDetailOpen(message.message_id, step) ? '收起详情' : '展开详情'"
                          @click="toggleStepDetail(message.message_id, step)"
                        >
                          <svg
                            class="chevron"
                            :class="{ 'chevron--open': isStepDetailOpen(message.message_id, step) }"
                            viewBox="0 0 16 16"
                            width="10"
                            height="10"
                            aria-hidden="true"
                          >
                            <path
                              d="M6 3l5 5-5 5"
                              fill="none"
                              stroke="currentColor"
                              stroke-width="1.8"
                              stroke-linecap="round"
                              stroke-linejoin="round"
                            />
                          </svg>
                          {{ isStepDetailOpen(message.message_id, step) ? '收起' : '详情' }}
                        </button>
                      </div>
                      <dl
                        v-if="hasStepDetail(step) && isStepDetailOpen(message.message_id, step)"
                        class="step-detail"
                      >
                        <template v-for="row in stepDetailRows(step)" :key="row.key">
                          <dt class="step-detail-label">{{ row.label }}</dt>
                          <dd class="step-detail-value">{{ row.value }}</dd>
                        </template>
                      </dl>
                    </li>
                  </ol>
                </div>

                <ArtifactCard
                  v-for="artifact in artifactsOf(message.message_id)"
                  :key="artifact.artifact_id"
                  :artifact="artifact"
                  :actionable="message.status === 'awaiting_approval' && artifact.type === 'plan'"
                  @approve="resume(true)"
                  @reject="resume(false)"
                />
              </div>
            </template>
          </article>
        </div>

        <p v-if="error" class="error-banner" role="alert">{{ error }}</p>
      </div>

      <div class="composer-wrap">
        <div class="composer" :class="{ 'composer--editing': editingMessageId }">
          <p v-if="awaitingApproval && !streaming" class="approval-lock" role="status">
            当前有待批准草案，请先批准或拒绝草案后再继续发送或编辑。
          </p>
          <p v-if="editingMessageId" class="edit-notice">
            正在编辑最近一轮；发送后将替换该轮问题并重新执行，较早的会话历史会保留。
            <button type="button" @click="editingMessageId = null">取消编辑</button>
          </p>
          <div class="composer-row">
            <textarea
              ref="composerInput"
              v-model="text"
              rows="1"
              placeholder="输入运营问题，Enter 发送，Shift+Enter 换行"
              :disabled="streaming || awaitingApproval"
              @keydown="onKeydown"
              @input="autoGrow"
            ></textarea>
            <button v-if="streaming" class="send-btn send-btn--stop" :disabled="cancelling" title="停止本轮" @click="stop">
              <span class="stop-square" aria-hidden="true"></span>
            </button>
            <button
              v-else
              class="send-btn"
              :disabled="!text.trim() || awaitingApproval"
              :title="awaitingApproval ? '请先批准或拒绝草案' : '发送'"
              @click="send"
            >
              <Icon name="arrow-up" :size="16" />
            </button>
          </div>
        </div>
        <p class="composer-hint">回答会附上出处，可点击引用回查原文。</p>
      </div>
    </div>
  </section>
</template>

<style scoped>
.chat {
  display: flex;
  height: 100%;
  min-height: 0;
  background: var(--so-bg);
}

/* ---------- 会话列表 ---------- */
.conv-sidebar {
  width: 240px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  padding: 14px 10px;
  background: var(--so-surface);
  border-right: 1px solid var(--so-border);
  overflow: auto;
}

.new-chat {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  width: 100%;
  padding: 9px 12px;
  border: 1px solid var(--so-border);
  border-radius: 10px;
  background: var(--so-surface);
  color: var(--so-text);
  font: inherit;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: border-color 0.15s, color 0.15s, box-shadow 0.15s;
}

.new-chat:hover:not(:disabled) {
  border-color: var(--so-brand);
  color: var(--so-brand);
  box-shadow: 0 1px 4px rgba(47, 111, 237, 0.12);
}

.new-chat:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.conv-search {
  position: relative;
  margin-top: 10px;
}

.conv-search-input {
  width: 100%;
  height: 32px;
  padding: 0 10px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
  background: var(--so-surface);
  color: var(--so-text);
  font: inherit;
  font-size: 12px;
  transition: border-color 0.15s;
}

.conv-search-input::placeholder {
  color: var(--so-text-weak);
}

.conv-search-input:focus {
  outline: none;
  border-color: var(--so-brand);
}

.conv-list-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin: 14px 8px 6px;
}

.conv-list-title {
  font-size: 11px;
  color: var(--so-text-muted);
  letter-spacing: 0.04em;
  white-space: nowrap;
}

.conv-list-status {
  color: var(--so-text-muted);
  font-size: 11px;
  white-space: nowrap;
}

.conv-error {
  margin: 0 4px 6px;
  padding: 6px 8px;
  border-radius: var(--so-radius-sm);
  background: #fdeceb;
  color: #b91c1c;
  font-size: 11.5px;
  line-height: 1.45;
  word-break: break-word;
}

.conv-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.conv-row {
  display: flex;
  align-items: center;
  gap: 2px;
  border-radius: var(--so-radius-sm);
  transition: background 0.12s;
}

.conv-row:hover {
  background: var(--so-bg);
}

.conv-row--active,
.conv-row--active:hover {
  background: var(--so-brand-weak);
}

.conv-row--editing {
  background: var(--so-bg);
}

.conv-item {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 1;
  min-width: 0;
  width: 100%;
  padding: 9px 4px 9px 10px;
  border: none;
  border-radius: 9px;
  background: transparent;
  color: var(--so-text);
  text-align: left;
  font: inherit;
  font-size: 13px;
  cursor: pointer;
  transition: background 0.12s;
}

.conv-item--active {
  color: var(--so-brand);
  font-weight: 500;
}

.conv-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--so-border);
  flex-shrink: 0;
}

.conv-item--active .conv-dot {
  background: var(--so-brand);
}

.conv-title {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.conv-meta {
  color: var(--so-text-muted);
  font-size: 11px;
  flex-shrink: 0;
}

.conv-actions {
  display: inline-flex;
  align-items: center;
  gap: 1px;
  flex-shrink: 0;
  padding-right: 2px;
  opacity: 0.55;
  transition: opacity 0.12s;
}

.conv-row:hover .conv-actions,
.conv-row:focus-within .conv-actions {
  opacity: 1;
}

.conv-action {
  display: grid;
  place-items: center;
  width: 22px;
  height: 22px;
  padding: 0;
  border: none;
  border-radius: 5px;
  background: transparent;
  color: var(--so-text-muted);
  cursor: pointer;
  transition: background 0.12s, color 0.12s;
}

.conv-action:hover:not(:disabled) {
  background: rgba(47, 111, 237, 0.1);
  color: var(--so-brand);
}

.conv-action--danger:hover:not(:disabled) {
  background: #fdeceb;
  color: #b91c1c;
}

.conv-action:disabled {
  opacity: 0.3;
  cursor: not-allowed;
}

.conv-rename {
  display: flex;
  align-items: center;
  gap: 3px;
  flex: 1;
  min-width: 0;
  padding: 3px 2px 3px 4px;
}

.conv-rename-input {
  flex: 1;
  min-width: 0;
  height: 28px;
  padding: 0 6px;
  border: 1px solid var(--so-brand);
  border-radius: 5px;
  background: var(--so-surface);
  color: var(--so-text);
  font: inherit;
  font-size: 12px;
}

.conv-rename-input:focus {
  outline: none;
  box-shadow: 0 0 0 2px rgba(47, 111, 237, 0.15);
}

.conv-rename-input:disabled {
  opacity: 0.6;
}

.conv-rename-btn {
  flex-shrink: 0;
  height: 26px;
  padding: 0 6px;
  border: 1px solid var(--so-border);
  border-radius: 5px;
  background: var(--so-surface);
  color: var(--so-text-muted);
  font: inherit;
  font-size: 11px;
  cursor: pointer;
}

.conv-rename-btn--save {
  border-color: var(--so-brand);
  color: var(--so-brand);
}

.conv-rename-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.conv-load-more {
  margin-top: 8px;
  padding: 7px 10px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
  background: var(--so-surface);
  color: var(--so-text-muted);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: border-color 0.12s, color 0.12s;
}

.conv-load-more:hover:not(:disabled) {
  border-color: var(--so-brand);
  color: var(--so-brand);
}

.conv-load-more:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.conv-empty {
  padding: 18px 8px;
  color: var(--so-text-muted);
  font-size: 12px;
  text-align: center;
}

/* ---------- 主区 ---------- */
.main {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  background: var(--so-bg);
}

.chat-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 24px 10px;
}

.chat-title-wrap {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.chat-title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chat-subtitle {
  color: var(--so-text-muted);
  font-size: 12px;
}

.header-btn {
  flex-shrink: 0;
  padding: 7px 12px;
  border: 1px solid var(--so-border);
  border-radius: 8px;
  background: var(--so-surface);
  color: var(--so-text);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: border-color 0.15s, color 0.15s;
}

.header-btn:hover:not(:disabled) {
  border-color: var(--so-brand);
  color: var(--so-brand);
}

.header-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.context-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 0 24px 12px;
}

.context-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 32px;
  padding: 0 10px;
  border: 1px solid var(--so-border);
  border-radius: 999px;
  background: var(--so-surface);
  color: var(--so-text-muted);
  font-size: 12px;
  transition: border-color 0.15s, background 0.15s;
}

.context-pill--active {
  border-color: rgba(47, 111, 237, 0.4);
  background: rgba(47, 111, 237, 0.06);
  color: var(--so-brand);
}

.context-pill--warn {
  border-color: #e8a33d;
  background: #fff8ec;
  color: #b45309;
}

.context-label {
  font-size: 11px;
  white-space: nowrap;
}

.context-pill select,
.context-pill input[type='date'] {
  max-width: 190px;
  border: none;
  outline: none;
  background: transparent;
  color: var(--so-text);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}

.context-pill input[type='date'] {
  width: 115px;
}

.context-btn {
  height: 32px;
  padding: 0 12px;
  border: 1px solid var(--so-border);
  border-radius: 999px;
  background: var(--so-surface);
  color: var(--so-text);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: border-color 0.15s, color 0.15s;
}

.context-btn:hover:not(:disabled) {
  border-color: var(--so-brand);
  color: var(--so-brand);
}

.context-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.scope-notice {
  color: #15803d;
  font-size: 12px;
}

.scope-error {
  color: #dc2626;
  font-size: 12px;
}

/* ---------- 消息流 ---------- */
.stream {
  flex: 1;
  overflow-y: auto;
  padding: 8px 24px 16px;
  scroll-behavior: smooth;
}

.empty {
  max-width: 760px;
  margin: 6vh auto 0;
  text-align: center;
}

.hero-badge {
  width: 44px;
  height: 44px;
  margin: 0 auto 16px;
  border-radius: 14px;
  background: linear-gradient(135deg, #2f6fed, #5b8ff9);
  color: #fff;
  font-size: 14px;
  font-weight: 700;
  display: grid;
  place-items: center;
  box-shadow: 0 6px 16px rgba(47, 111, 237, 0.25);
}

.empty-title {
  margin: 0 0 8px;
  font-size: 22px;
  font-weight: 600;
  letter-spacing: -0.01em;
}

.empty-subtitle {
  margin: 0 auto 24px;
  max-width: 440px;
  color: var(--so-text-muted);
  font-size: 13px;
}

.suggestion-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  text-align: left;
}

.suggestion-card {
  display: flex;
  gap: 10px;
  padding: 13px 14px;
  border: 1px solid var(--so-border);
  border-radius: 14px;
  background: var(--so-surface);
  color: var(--so-text);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: border-color 0.15s, box-shadow 0.15s, transform 0.15s;
}

.suggestion-card:hover {
  border-color: rgba(47, 111, 237, 0.45);
  box-shadow: 0 4px 14px rgba(31, 45, 61, 0.08);
  transform: translateY(-1px);
}

.suggestion-icon {
  font-size: 17px;
  line-height: 1.2;
}

.suggestion-body {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.suggestion-label {
  font-size: 11px;
  color: var(--so-brand);
  font-weight: 600;
}

.suggestion-text {
  font-size: 13px;
  line-height: 1.45;
}

.suggestion-hint {
  font-size: 11px;
  color: var(--so-text-muted);
}

.message-list {
  max-width: 820px;
  margin: 0 auto;
}

.row {
  display: flex;
  gap: 10px;
  margin-bottom: 22px;
}

.row--user {
  justify-content: flex-end;
}

.user-bubble {
  max-width: 78%;
  padding: 10px 14px;
  border: 1px solid rgba(47, 111, 237, 0.16);
  border-radius: 16px 16px 4px 16px;
  background: rgba(47, 111, 237, 0.08);
  color: var(--so-text);
}

.user-text {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 14px;
  line-height: 1.6;
}

.user-actions {
  display: flex;
  justify-content: flex-end;
  margin-top: 4px;
}

.row--user .msg-action {
  color: var(--so-text-muted);
}

.row--user .msg-action:hover {
  color: var(--so-brand);
}

.row--assistant {
  align-items: flex-start;
}

.assistant-avatar {
  width: 30px;
  height: 30px;
  flex-shrink: 0;
  margin-top: 2px;
  border-radius: 9px;
  background: linear-gradient(135deg, #1f2d3d, #3b4b5f);
  color: #fff;
  font-size: 12px;
  font-weight: 700;
  display: grid;
  place-items: center;
}

.assistant-body {
  flex: 1;
  min-width: 0;
}

.assistant-head {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 24px;
  margin-bottom: 4px;
}

.assistant-name {
  font-size: 12px;
  font-weight: 600;
  color: var(--so-text-muted);
}

.status-pill {
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--so-bg);
  color: var(--so-text-muted);
  font-size: 11px;
}

.status-pill--failed {
  background: #fdeceb;
  color: #b91c1c;
}

.status-pill--awaiting_approval {
  background: #fff4e0;
  color: #b45309;
}

.status-pill--clarify {
  background: #eef4ff;
  color: var(--so-brand);
}

.assistant-tools {
  margin-left: auto;
  display: inline-flex;
  gap: 8px;
  opacity: 0;
  transition: opacity 0.15s;
}

.row:hover .assistant-tools,
.row:focus-within .assistant-tools {
  opacity: 1;
}

.msg-action {
  border: none;
  background: transparent;
  color: var(--so-text-muted);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  padding: 2px 4px;
  border-radius: 4px;
}

.msg-action:hover {
  color: var(--so-brand);
}

.msg-empty {
  margin: 0;
  color: var(--so-text-muted);
  font-size: 13px;
}

/* ---------- Markdown ---------- */
.md {
  font-size: 14px;
  line-height: 1.72;
  color: var(--so-text);
  word-break: break-word;
}

.md :deep(> :first-child) {
  margin-top: 0;
}

.md :deep(> :last-child) {
  margin-bottom: 0;
}

.md :deep(p) {
  margin: 0 0 10px;
}

.md :deep(h1),
.md :deep(h2),
.md :deep(h3),
.md :deep(h4) {
  margin: 18px 0 8px;
  font-weight: 600;
  line-height: 1.4;
}

.md :deep(h1) {
  font-size: 19px;
}

.md :deep(h2) {
  font-size: 16px;
  padding-bottom: 4px;
  border-bottom: 1px solid var(--so-border);
}

.md :deep(h3) {
  font-size: 14.5px;
}

.md :deep(h4) {
  font-size: 13.5px;
}

.md :deep(ul),
.md :deep(ol) {
  margin: 0 0 10px;
  padding-left: 22px;
}

.md :deep(li) {
  margin: 3px 0;
}

.md :deep(li > p) {
  margin: 4px 0;
}

.md :deep(strong) {
  font-weight: 650;
  color: #101a26;
}

.md :deep(code) {
  padding: 1px 5px;
  border-radius: 5px;
  background: rgba(31, 45, 61, 0.07);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12.5px;
}

.md :deep(pre) {
  margin: 0 0 10px;
  padding: 12px 14px;
  border-radius: 10px;
  background: #1f2d3d;
  color: #f1f5f9;
  overflow-x: auto;
}

.md :deep(pre code) {
  padding: 0;
  background: transparent;
  color: inherit;
}

.md :deep(blockquote) {
  margin: 0 0 10px;
  padding: 6px 12px;
  border-left: 3px solid rgba(47, 111, 237, 0.45);
  border-radius: 0 8px 8px 0;
  background: rgba(47, 111, 237, 0.05);
  color: #3c4a5a;
}

.md :deep(hr) {
  margin: 14px 0;
  border: none;
  border-top: 1px solid var(--so-border);
}

.md :deep(table) {
  width: 100%;
  margin: 0 0 12px;
  border-collapse: collapse;
  font-size: 13px;
  background: var(--so-surface);
  border-radius: 10px;
  overflow: hidden;
  box-shadow: 0 0 0 1px var(--so-border);
}

.md :deep(th),
.md :deep(td) {
  padding: 8px 11px;
  border-bottom: 1px solid var(--so-border);
  text-align: left;
  vertical-align: top;
}

.md :deep(th) {
  background: #f8fafc;
  font-weight: 600;
  color: #344050;
}

.md :deep(tr:last-child td) {
  border-bottom: none;
}

.md :deep(a) {
  color: var(--so-brand);
  text-decoration: underline;
  text-underline-offset: 2px;
}

/* ---------- 输入 / 状态 ---------- */
.typing {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 8px 2px;
}

.typing span {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #9aa6b5;
  animation: typing-bounce 1.2s infinite ease-in-out;
}

.typing span:nth-child(2) {
  animation-delay: 0.15s;
}

.typing span:nth-child(3) {
  animation-delay: 0.3s;
}

@keyframes typing-bounce {
  0%,
  60%,
  100% {
    opacity: 0.35;
    transform: translateY(0);
  }
  30% {
    opacity: 1;
    transform: translateY(-3px);
  }
}

.pending-card {
  margin-top: 10px;
  padding: 12px 14px;
  border: 1px solid rgba(232, 163, 61, 0.5);
  border-radius: 12px;
  background: #fffbf2;
}

.pending-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 13px;
}

.pending-tag {
  padding: 1px 7px;
  border-radius: 999px;
  background: #fdecc8;
  color: #92400e;
  font-size: 11px;
  font-weight: 600;
}

.pending-validity {
  color: var(--so-text-muted);
  font-size: 12px;
}

.pending-options {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 10px;
}

.option-chip {
  padding: 5px 12px;
  border: 1px solid rgba(47, 111, 237, 0.35);
  border-radius: 999px;
  background: var(--so-surface);
  color: var(--so-brand);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: background 0.15s, border-color 0.15s;
}

.option-chip:hover:not(:disabled) {
  background: rgba(47, 111, 237, 0.08);
  border-color: var(--so-brand);
}

.option-chip:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.pending-date {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  margin-top: 10px;
  color: var(--so-text-muted);
  font-size: 12px;
}

.pending-date input {
  padding: 4px 8px;
  border: 1px solid var(--so-border);
  border-radius: 7px;
  background: var(--so-surface);
  color: var(--so-text);
  font: inherit;
  font-size: 12px;
}

/* ---------- 引用卡片 ---------- */
.citations {
  margin-top: 12px;
  border: 1px solid var(--so-border);
  border-radius: 12px;
  background: var(--so-surface);
  overflow: hidden;
}

.citations-title {
  padding: 8px 14px;
  background: #f8fafc;
  border-bottom: 1px solid var(--so-border);
  color: var(--so-text-muted);
  font-size: 12px;
  font-weight: 600;
}

.citation {
  padding: 10px 14px;
  border-bottom: 1px solid var(--so-border);
}

.citation:last-child {
  border-bottom: none;
}

.citation-head {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
}

.citation-source {
  color: var(--so-brand);
  font-weight: 600;
}

.citation-page {
  color: var(--so-text-muted);
  flex-shrink: 0;
}

.citation-title {
  margin: 4px 0 0;
  color: var(--so-text-muted);
  font-size: 12px;
}

.citation-text {
  margin: 5px 0 0;
  white-space: pre-wrap;
  font-size: 12.5px;
  line-height: 1.65;
  color: #344050;
}

.ticket-refs {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-top: 10px;
  font-size: 12px;
}

.ticket-label {
  color: var(--so-text-muted);
}

.ticket-chip {
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--so-surface);
  border: 1px solid var(--so-border);
  color: var(--so-text-muted);
  font-size: 11px;
}

/* ---------- 执行过程 ---------- */
.steps {
  margin-top: 8px;
}

.steps-toggle {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 8px;
  border: 1px solid transparent;
  border-radius: 7px;
  background: transparent;
  color: var(--so-text-muted);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}

.steps-toggle:hover {
  background: rgba(31, 45, 61, 0.05);
  color: var(--so-text);
}

.chevron {
  transition: transform 0.15s;
}

.chevron--open {
  transform: rotate(90deg);
}

.steps-list {
  list-style: none;
  margin: 6px 0 0;
  padding: 0 0 0 4px;
  border-left: 2px solid var(--so-border);
}

.step-item {
  padding: 3px 0 3px 10px;
  font-size: 12px;
  color: var(--so-text-muted);
}

.step-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}

.step-layer {
  flex-shrink: 0;
  min-width: 44px;
  padding: 0 6px;
  border-radius: 5px;
  background: var(--so-surface);
  border: 1px solid var(--so-border);
  color: #4b5a6b;
  font-size: 11px;
  text-align: center;
}

.step-summary {
  flex: 1;
  min-width: 0;
  line-height: 1.5;
}

.step-detail-toggle {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  flex-shrink: 0;
  margin-left: auto;
  padding: 0 5px;
  border: 1px solid transparent;
  border-radius: 5px;
  background: transparent;
  color: var(--so-text-muted);
  font: inherit;
  font-size: 11px;
  line-height: 18px;
  cursor: pointer;
}

.step-detail-toggle:hover {
  border-color: var(--so-border);
  background: var(--so-surface);
  color: var(--so-brand);
}

.step-detail {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 3px 10px;
  margin: 5px 0 2px;
  padding: 7px 9px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
  background: var(--so-surface);
  color: var(--so-text);
  font-size: 11.5px;
  line-height: 1.5;
}

.step-detail-label {
  margin: 0;
  color: var(--so-text-muted);
  white-space: nowrap;
}

.step-detail-value {
  margin: 0;
  min-width: 0;
  white-space: pre-wrap;
  word-break: break-word;
  overflow-wrap: anywhere;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px;
}

.error-banner {
  max-width: 820px;
  margin: 12px auto 0;
  padding: 9px 12px;
  border-radius: 9px;
  background: #fdeceb;
  color: #b91c1c;
  font-size: 13px;
}

/* ---------- 输入区 ---------- */
.composer-wrap {
  padding: 10px 24px 16px;
  background: linear-gradient(to top, var(--so-bg) 72%, rgba(245, 247, 250, 0));
}

.composer {
  max-width: 820px;
  margin: 0 auto;
  padding: 10px 10px 8px 16px;
  border: 1px solid var(--so-border);
  border-radius: 18px;
  background: var(--so-surface);
  box-shadow: 0 4px 18px rgba(31, 45, 61, 0.07);
  transition: border-color 0.15s, box-shadow 0.15s;
}

.composer:focus-within {
  border-color: rgba(47, 111, 237, 0.55);
  box-shadow: 0 4px 20px rgba(47, 111, 237, 0.13);
}

.composer--editing {
  border-color: var(--so-warning);
}

.edit-notice {
  margin: 0 0 6px;
  color: #b45309;
  font-size: 12px;
}

.edit-notice button {
  margin-left: 8px;
  border: 0;
  background: transparent;
  color: var(--so-brand);
  font: inherit;
  cursor: pointer;
}

.composer-row {
  display: flex;
  align-items: flex-end;
  gap: 8px;
}

.composer textarea {
  flex: 1;
  min-height: 26px;
  max-height: 180px;
  padding: 5px 0;
  border: none;
  outline: none;
  resize: none;
  background: transparent;
  color: var(--so-text);
  font: inherit;
  font-size: 14px;
  line-height: 1.55;
}

.composer textarea::placeholder {
  color: #95a2b3;
}

.send-btn {
  width: 34px;
  height: 34px;
  flex-shrink: 0;
  display: grid;
  place-items: center;
  border: none;
  border-radius: 50%;
  background: var(--so-brand);
  color: #fff;
  cursor: pointer;
  transition: background 0.15s, opacity 0.15s, transform 0.1s;
}

.send-btn:hover:not(:disabled) {
  background: #235cd6;
}

.send-btn:active:not(:disabled) {
  transform: scale(0.95);
}

.send-btn:disabled {
  background: #c8d3e1;
  cursor: not-allowed;
}

.send-btn--stop {
  background: #d93026;
}

.send-btn--stop:hover:not(:disabled) {
  background: #b91c1c;
}

.stop-square {
  width: 10px;
  height: 10px;
  border-radius: 2px;
  background: #fff;
}

.composer-hint {
  margin: 8px auto 0;
  max-width: 820px;
  text-align: center;
  color: #9aa6b5;
  font-size: 11px;
}

.visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
}

@media (max-width: 860px) {
  .conv-sidebar {
    width: 176px;
  }

  .suggestion-grid {
    grid-template-columns: 1fr;
  }

  .chat-header,
  .context-bar,
  .stream,
  .composer-wrap {
    padding-left: 14px;
    padding-right: 14px;
  }
}

/* ---------- 整改后的克制样式（覆盖早期模板化视觉） ---------- */
.empty {
  max-width: 680px;
  margin: 12vh auto 0;
  text-align: left;
}

.empty-title {
  margin: 0 0 4px;
  font-size: 20px;
}

.empty-subtitle {
  margin: 0 0 18px;
  max-width: none;
  font-size: 13px;
}

.suggestion-grid {
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.suggestion-card {
  align-items: flex-start;
  padding: 12px;
  border-radius: var(--so-radius);
  transition: border-color 0.12s, background 0.12s;
}

.suggestion-card:hover {
  border-color: var(--so-brand);
  background: var(--so-brand-weak);
  box-shadow: none;
  transform: none;
}

.suggestion-icon {
  display: grid;
  place-items: center;
  width: 26px;
  height: 26px;
  border-radius: var(--so-radius-sm);
  background: var(--so-bg);
  color: var(--so-brand);
  font-size: 0;
}

.suggestion-label {
  color: var(--so-text);
  font-size: 13px;
  font-weight: 600;
}

.suggestion-text {
  color: var(--so-text-muted);
  font-size: 12px;
}

.suggestion-hint {
  color: var(--so-text-weak);
  font-size: 11px;
}

.new-chat {
  border-radius: var(--so-radius-sm);
}

.new-chat:hover:not(:disabled) {
  box-shadow: none;
}

.conv-item {
  border-radius: var(--so-radius-sm);
}

.conv-item--active {
  background: transparent;
  color: var(--so-brand);
}

.conv-item--active .conv-dot {
  background: var(--so-brand);
}

.chat-header {
  padding: 12px 24px 8px;
}

.context-pill,
.context-btn {
  border-radius: var(--so-radius-sm);
}

.context-pill--active {
  border-color: var(--so-brand);
  background: var(--so-brand-weak);
}

.context-pill--warn {
  border-color: var(--so-warning);
  background: var(--so-warning-weak);
  color: var(--so-warning);
}

.status-pill {
  border-radius: var(--so-radius-sm);
}

.status-pill--clarify {
  background: var(--so-brand-weak);
}

.user-bubble {
  border-color: var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-brand-weak);
}

.steps-toggle {
  border-color: var(--so-border);
  border-radius: var(--so-radius-sm);
}

.step-layer {
  border-radius: var(--so-radius-sm);
}

.citations-toggle {
  display: block;
  width: 100%;
  padding: 8px 14px;
  border: 0;
  border-top: 1px solid var(--so-border);
  background: transparent;
  color: var(--so-brand);
  font: inherit;
  font-size: 12px;
  text-align: left;
  cursor: pointer;
}

.citations-toggle:hover {
  background: var(--so-bg);
}

.impact-link {
  margin-top: 8px;
  font-size: 12px;
}

.composer-wrap {
  padding: 8px 24px 14px;
  background: var(--so-bg);
}

.composer {
  padding: 8px 8px 8px 12px;
  border-radius: var(--so-radius-lg);
  box-shadow: none;
}

.composer:focus-within {
  border-color: var(--so-brand);
  box-shadow: none;
}

.send-btn {
  width: 32px;
  height: 32px;
  border-radius: var(--so-radius-sm);
}

.send-btn:hover:not(:disabled) {
  background: var(--so-brand-hover);
}

.composer-hint {
  margin-top: 6px;
  color: var(--so-text-weak);
  text-align: left;
  max-width: 820px;
  margin-left: auto;
  margin-right: auto;
}

/* ---------- 本轮用量 / 通用依据 / 审批锁 ---------- */
.status-pill--rejected {
  background: #eef2f6;
  color: #475569;
}

.usage-line {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px;
  margin: 8px 0 0;
  color: var(--so-text-muted);
  font-size: 12px;
  line-height: 1.5;
  font-variant-numeric: tabular-nums;
}

.usage-label {
  color: var(--so-text-weak);
  font-size: 11px;
}

.usage-items {
  word-break: break-word;
}

.evidence-source {
  display: inline-block;
  margin-right: 6px;
  padding: 0 5px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
  background: var(--so-bg);
  color: var(--so-text-muted);
  font-size: 11px;
  font-weight: 500;
}

.evidence-ref {
  margin: 4px 0 0;
  color: var(--so-text-weak);
  font-size: 11.5px;
  word-break: break-all;
}

.approval-lock {
  margin: 0 0 8px;
  padding: 6px 10px;
  border: 1px solid var(--so-warning);
  border-radius: var(--so-radius-sm);
  background: var(--so-warning-weak);
  color: var(--so-warning);
  font-size: 12px;
  line-height: 1.5;
}
</style>
