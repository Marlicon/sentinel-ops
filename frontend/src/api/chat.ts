/**
 * 会话 API（批次 1）：会话 CRUD、SSE 发消息、HITL 恢复。
 *
 * 事件契约与后端 app/api/chat.py 对齐：
 * message（assistant 消息已创建）/ step（逐层 trace）/ artifact（工件卡）/
 * interrupt（等待人工批准）/ done / error。每个事件带 message_id，前端按消息归并。
 */

import { authHeaders, client, notifyUnauthorized } from './client'
import type { CreateReportPayload, ReportCardPayload } from './reports'
import type { SqlResultPayload } from './types'

export type {
  SqlResultAttempt,
  SqlResultColumn,
  SqlResultPayload,
  SqlResultStatus,
} from './types'

export type MessageStatus =
  | 'running'
  | 'cancelling'
  | 'cancelled'
  | 'done'
  | 'awaiting_approval'
  | 'clarify'
  | 'rejected'
  | 'failed'

export type ArtifactType =
  | 'metric'
  | 'attribution'
  | 'plan'
  | 'compose'
  | 'evidence'
  | 'report'
  | 'sql_result'

export interface Conversation {
  conversation_id: string
  title: string
  session_id: string
  thread_id: string | null
  turn: number
  status: string
  created_at: string
  updated_at: string
}

export interface ConversationListParams {
  limit?: number
  offset?: number
  /** 关键字同时匹配会话标题与消息内容；空串等价于不筛选。 */
  q?: string
}

/**
 * 会话列表分页信封。
 * 兼容旧后端只返回 `{ items }`：`total` / `has_more` 等字段缺失时由调用方优雅降级。
 */
export interface ConversationListResult {
  items: Conversation[]
  total?: number
  limit?: number
  offset?: number
  has_more?: boolean
}

export interface DeleteConversationResult {
  conversation_id: string
  deleted: boolean
}

export interface ChatMessage {
  message_id: string
  conversation_id: string
  seq: number
  role: 'user' | 'assistant'
  content: string
  status: MessageStatus
  meta: Record<string, unknown> | null
  created_at: string
}

/** 工件载荷：普通工件为字段字典；`sql_result` 可按 SqlResultPayload 读取（字段宽容可选）。 */
export type ChatArtifactPayload = Record<string, unknown> | SqlResultPayload

export interface ChatArtifact {
  artifact_id: string
  conversation_id: string
  message_id: string
  type: ArtifactType
  title: string
  payload: ChatArtifactPayload
  evidence_refs: string[] | null
  created_at: string
}

export interface ConversationDetail {
  conversation: Conversation
  messages: ChatMessage[]
  artifacts: ChatArtifact[]
  current_scope?: {
    contract_no?: string
    business_date?: string
  }
}

export interface ContractScope {
  contract_no: string | null
  business_date: string | null
}

export interface SendResult {
  conversation_id: string
  message: ChatMessage
  artifacts: ChatArtifact[]
  awaiting_approval?: boolean
  approved?: boolean
  ticket?: unknown
}

export interface ChatProgressEvent {
  message_id: string
  conversation_id: string
  seq: number
  node: string
  layer: string
  summary: string
  detail: Record<string, unknown>
}

export interface ChatStep {
  conversation_id: string
  message_id: string
  seq: number
  node: string
  layer: string
  summary: string
  detail: Record<string, unknown>
}

/** 每轮用量（assistant message.meta.metrics，字段可能缺失或为 0）。 */
export interface ChatUsageMetrics {
  iterations?: number
  tool_call_count?: number
  prompt_tokens?: number
  completion_tokens?: number
  latency_ms?: number
  model?: string | null
  [key: string]: unknown
}

/**
 * 结构化通用依据（assistant message.meta.evidence_citations 元素）。
 *
 * 旧消息可能没有该字段；元素字段也可能缺失，前端展示时宽容降级，不猜值。
 */
export interface EvidenceCitation {
  source?: string
  ref?: string
  title?: string
  snippet?: string
  location?: string
  doc_id?: string
  policy_no?: string
  version?: string
  section_no?: string
  clause_no?: string
  page?: number
  evidence_refs?: string[]
  [key: string]: unknown
}

/** 流式请求 / SSE error 事件可解析出的结构化错误信息。 */
export interface ChatStreamErrorInfo {
  reason?: string
  message?: string
  retryable?: boolean
  trace_id?: string
  http_status?: number
}

/**
 * 会话流错误：Error.message 已是给用户看的中文可读文本（含 reason / trace_id），
 * 同时保留结构化字段，方便调用方记录或做重试判断。
 */
export class ChatStreamError extends Error {
  readonly reason: string | null
  readonly retryable: boolean | null
  readonly traceId: string | null
  readonly httpStatus: number | null

  constructor(info: ChatStreamErrorInfo) {
    const message =
      (info.message ?? '').trim() ||
      (info.http_status ? `会话请求失败（HTTP ${info.http_status}）` : '任务执行失败')
    super(chatErrorText({ ...info, message }))
    this.name = 'ChatStreamError'
    this.reason = info.reason?.trim() || null
    this.retryable = typeof info.retryable === 'boolean' ? info.retryable : null
    this.traceId = info.trace_id?.trim() || null
    this.httpStatus = typeof info.http_status === 'number' ? info.http_status : null
  }
}

/** 把结构化错误拼成一行可读文本：消息（原因：… · 可重试 · 追踪号：…）。 */
export function chatErrorText(info: ChatStreamErrorInfo): string {
  const base =
    (info.message ?? '').trim() ||
    (info.http_status ? `会话请求失败（HTTP ${info.http_status}）` : '任务执行失败')
  const details: string[] = []
  const reason = info.reason?.trim()
  if (reason) details.push(`原因：${reason}`)
  if (info.retryable === true) details.push('可重试')
  const traceId = info.trace_id?.trim()
  if (traceId) details.push(`追踪号：${traceId}`)
  return details.length ? `${base}（${details.join(' · ')}）` : base
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null
}

function nonEmptyString(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

/**
 * 宽容解析后端错误体：
 * - 统一 envelope：`{ error: { reason, message, retryable, trace_id }, trace_id }`
 * - SSE error 事件：扁平 `{ reason, message, retryable, trace_id }` 或嵌套 `error`
 * - FastAPI 兜底：`{ detail: { ... } }` / `{ detail: "..." }` / `{ detail: [{ msg }] }`
 * 解析失败时返回 fallbackMessage，不把 HTML 错误页当用户提示。
 */
export function parseChatErrorInfo(payload: unknown, fallbackMessage = ''): ChatStreamErrorInfo {
  if (typeof payload === 'string') {
    const text = payload.trim()
    if (text && text.length <= 500 && !text.startsWith('<')) return { message: text }
    return fallbackMessage ? { message: fallbackMessage } : {}
  }
  const root = asRecord(payload) ?? {}
  const errorRecord = asRecord(root.error)
  const detailRecord = asRecord(root.detail)
  const dataRecord = asRecord(root.data)
  const nestedError =
    asRecord(errorRecord?.error) ?? asRecord(detailRecord?.error) ?? asRecord(dataRecord?.error) ?? {}
  const candidates: Record<string, unknown>[] = [
    nestedError,
    errorRecord ?? {},
    detailRecord ?? {},
    dataRecord ?? {},
    root,
  ]
  const detailArrayMessage = Array.isArray(root.detail)
    ? root.detail
        .map((item) => nonEmptyString(asRecord(item)?.msg) || nonEmptyString(item))
        .filter(Boolean)
        .join('；')
    : ''
  const message =
    candidates.map((item) => nonEmptyString(item.message)).find(Boolean) ||
    nonEmptyString(root.error) ||
    nonEmptyString(root.detail) ||
    detailArrayMessage ||
    fallbackMessage
  const reason = candidates.map((item) => nonEmptyString(item.reason)).find(Boolean) ?? ''
  const traceId =
    candidates
      .map((item) => nonEmptyString(item.trace_id) || nonEmptyString(item.traceId))
      .find(Boolean) ?? ''
  const retryable = candidates
    .map((item) => item.retryable)
    .find((value): value is boolean => typeof value === 'boolean')
  const info: ChatStreamErrorInfo = {}
  if (message) info.message = message
  if (reason) info.reason = reason
  if (traceId) info.trace_id = traceId
  if (retryable !== undefined) info.retryable = retryable
  return info
}

async function readStreamError(response: Response): Promise<ChatStreamError> {
  const info: ChatStreamErrorInfo = { http_status: response.status }
  try {
    const raw = (await response.text()).trim()
    if (raw) {
      let payload: unknown = raw
      try {
        payload = JSON.parse(raw) as unknown
      } catch {
        payload = raw
      }
      Object.assign(info, parseChatErrorInfo(payload))
    }
  } catch {
    // 读取错误体失败时退回 HTTP 状态提示
  }
  if (!info.message) {
    info.message =
      `会话请求失败（HTTP ${response.status}` +
      `${response.statusText ? ` ${response.statusText}` : ''}）`
  }
  return new ChatStreamError(info)
}

export interface ChatInterrupt {
  message_id: string
  conversation_id: string
  question: string
  plan: Record<string, unknown> | null
  resume_endpoint: string
}

export interface StreamRecovery {
  events: Array<{ event: string; payload: Record<string, unknown> }>
  last_seq: number
  active: boolean
  terminal: boolean
  message: ChatMessage
}

export interface CancelResult {
  conversation_id: string
  message_id: string
  status: MessageStatus
  signalled: boolean
}

export interface StreamHandlers {
  onMessage?: (payload: {
    message_id: string
    conversation_id: string
    seq: number
    status: string
  }) => void
  onStep?: (step: ChatStep) => void
  onRoute?: (event: ChatProgressEvent) => void
  onRetrieval?: (event: ChatProgressEvent) => void
  onTool?: (event: ChatProgressEvent) => void
  onDelta?: (payload: { message_id: string; conversation_id: string; seq: number; text: string }) => void
  onArtifact?: (payload: { message_id: string; artifact: ChatArtifact }) => void
  onInterrupt?: (payload: ChatInterrupt) => void
  onCancelled?: (payload: { message_id: string; conversation_id: string; status: MessageStatus }) => void
  onDone?: (payload: {
    message_id: string
    conversation_id: string
    status: MessageStatus
    message: ChatMessage
  }) => void
  onError?: (error: Error) => void
}

export const chatApi = {
  /** 会话列表：每页 limit（默认 20）、offset 分页，q 模糊搜索标题与消息内容。 */
  listConversations: (params: ConversationListParams | number = {}) => {
    const options = typeof params === 'number' ? { limit: params } : params
    const limit = options.limit ?? 20
    const offset = options.offset ?? 0
    const q = (options.q ?? '').trim()
    const query = `limit=${limit}&offset=${offset}${q ? `&q=${encodeURIComponent(q)}` : ''}`
    return client.get<ConversationListResult>(`/api/v1/chat/conversations?${query}`)
  },

  createConversation: (title = '') =>
    client.post<Conversation>('/api/v1/chat/conversations', { title }),

  /** 重命名会话：标题由调用方 trim 并校验 1..60 字；返回更新后的会话。 */
  renameConversation: (conversationId: string, title: string) =>
    client.patch<Conversation>(
      `/api/v1/chat/conversations/${encodeURIComponent(conversationId)}`,
      { title },
    ),

  /** 软删除会话；活跃运行或待审批时后端返回 409 CONVERSATION_BUSY。 */
  deleteConversation: (conversationId: string) =>
    client.del<DeleteConversationResult>(
      `/api/v1/chat/conversations/${encodeURIComponent(conversationId)}`,
    ),

  getConversation: (conversationId: string) =>
    client.get<ConversationDetail>(
      `/api/v1/chat/conversations/${encodeURIComponent(conversationId)}`,
    ),

  replayEvents: (
    conversationId: string,
    messageId: string,
    afterSeq: number,
    signal?: AbortSignal,
  ) =>
    client.get<StreamRecovery>(
      `/api/v1/chat/conversations/${conversationId}/events?message_id=${encodeURIComponent(messageId)}&after_seq=${afterSeq}`,
      signal,
    ),

  sendMessage: (text: string, conversationId?: string, scope?: ContractScope) =>
    client.post<SendResult>('/api/v1/chat/messages', {
      text,
      conversation_id: conversationId ?? null,
      ...scope,
    }),

  resume: (conversationId: string, approved: boolean, note = '') =>
    client.post<SendResult>(`/api/v1/chat/conversations/${conversationId}/resume`, {
      approved,
      note,
    }),

  /** 服务端取消本轮执行：断开 SSE 只是停止读取，取消必须显式请求。 */
  cancel: (conversationId: string) =>
    client.post<CancelResult>(`/api/v1/chat/conversations/${conversationId}/cancel`, {}),

  /** 在会话里生成报告并落一张 report 工件卡（报告正文以 /reports 为准）。 */
  createReport: (conversationId: string, payload: CreateReportPayload = {}) =>
    client.post<{
      conversation_id: string
      message: ChatMessage
      artifact: ChatArtifact
      report: ReportCardPayload
    }>(`/api/v1/chat/conversations/${conversationId}/reports`, {
      ...payload,
      generated_by: payload.generated_by ?? 'chat',
    }),
}

function dispatchEvent(
  eventName: string,
  payload: Record<string, unknown>,
  handlers: StreamHandlers,
): void {
  if (eventName === 'message') {
    handlers.onMessage?.(payload as unknown as {
      message_id: string
      conversation_id: string
      seq: number
      status: string
    })
  } else if (eventName === 'step') {
    handlers.onStep?.(payload as unknown as ChatStep)
  } else if (eventName === 'route') {
    handlers.onRoute?.(payload as unknown as ChatProgressEvent)
  } else if (eventName === 'retrieval') {
    handlers.onRetrieval?.(payload as unknown as ChatProgressEvent)
  } else if (eventName === 'tool') {
    handlers.onTool?.(payload as unknown as ChatProgressEvent)
  } else if (eventName === 'delta') {
    handlers.onDelta?.(payload as unknown as {
      message_id: string
      conversation_id: string
      seq: number
      text: string
    })
  } else if (eventName === 'artifact') {
    handlers.onArtifact?.(payload as unknown as { message_id: string; artifact: ChatArtifact })
  } else if (eventName === 'interrupt') {
    handlers.onInterrupt?.(payload as unknown as ChatInterrupt)
  } else if (eventName === 'cancelled') {
    handlers.onCancelled?.(payload as unknown as {
      message_id: string
      conversation_id: string
      status: MessageStatus
    })
  } else if (eventName === 'done') {
    handlers.onDone?.(payload as unknown as {
      message_id: string
      conversation_id: string
      status: MessageStatus
      message: ChatMessage
    })
  } else if (eventName === 'error') {
    handlers.onError?.(new ChatStreamError(parseChatErrorInfo(payload, '任务执行失败')))
  }
}

function parseFrame(frame: string): { eventName: string; payload: Record<string, unknown> } | null {
  let eventName = ''
  let data = ''
  for (const line of frame.split(/\r?\n/)) {
    if (line.startsWith('event: ')) eventName = line.slice(7).trim()
    else if (line.startsWith('data: ')) data += line.slice(6)
  }
  if (!eventName || !data) return null
  return { eventName, payload: JSON.parse(data) as Record<string, unknown> }
}

async function consumeStream(
  response: Response,
  apply: (eventName: string, payload: Record<string, unknown>) => void,
): Promise<void> {
  if (!response.body) throw new Error('会话响应缺少事件流')
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const frames = buffer.split(/\r?\n\r?\n/)
    buffer = frames.pop() ?? ''
    for (const frame of frames) {
      const parsed = parseFrame(frame)
      if (parsed) apply(parsed.eventName, parsed.payload)
    }
  }
  buffer += decoder.decode()
  if (buffer.trim()) {
    const parsed = parseFrame(buffer)
    if (parsed) apply(parsed.eventName, parsed.payload)
  }
}

function waitForReplay(signal?: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    let timer: number | undefined
    const finish = () => {
      signal?.removeEventListener('abort', onAbort)
      resolve()
    }
    const onAbort = () => {
      if (timer !== undefined) {
        window.clearTimeout(timer)
      }
      finish()
    }
    timer = window.setTimeout(finish, 350)
    signal?.addEventListener('abort', onAbort, { once: true })
  })
}

/** Continue consuming durable events after a page refresh or interrupted SSE connection. */
export async function resumeMessageStream(
  conversationId: string,
  messageId: string,
  handlers: StreamHandlers,
  signal?: AbortSignal,
  afterSeq = 0,
): Promise<boolean> {
  let lastSeq = afterSeq
  let terminal = false
  while (!terminal && !signal?.aborted) {
    const recovery = await chatApi.replayEvents(conversationId, messageId, lastSeq, signal)
    for (const item of recovery.events) {
      const seq = Number(item.payload.seq ?? 0)
      if (seq <= lastSeq) continue
      lastSeq = seq
      dispatchEvent(item.event, item.payload, handlers)
    }
    terminal = recovery.terminal
    if (!terminal) await waitForReplay(signal)
  }
  return terminal
}

/** Stream a message, then replay persisted events if the original connection drops. */
export async function streamMessage(
  text: string,
  conversationId: string | undefined,
  handlers: StreamHandlers,
  signal?: AbortSignal,
  scope?: ContractScope,
  editMessageId?: string,
): Promise<void> {
  let messageId: string | undefined
  let activeConversationId = conversationId
  let lastSeq = 0
  let terminal = false

  const apply = (eventName: string, payload: Record<string, unknown>) => {
    const seq = Number(payload.seq ?? 0)
    if (seq && seq <= lastSeq) return
    if (seq) lastSeq = seq
    if (eventName === 'message') {
      messageId = String(payload.message_id)
      activeConversationId = String(payload.conversation_id)
    }
    if (eventName === 'done') terminal = true
    dispatchEvent(eventName, payload, handlers)
  }

  try {
    const response = await fetch('/api/v1/chat/messages/stream', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Request-Id': crypto.randomUUID(),
        ...authHeaders(),
      },
      body: JSON.stringify({
        text,
        conversation_id: conversationId ?? null,
        edit_message_id: editMessageId ?? null,
        ...scope,
      }),
      signal,
    })
    if (response.status === 401) notifyUnauthorized()
    if (!response.ok) {
      handlers.onError?.(await readStreamError(response))
      return
    }
    if (!response.body) {
      handlers.onError?.(new ChatStreamError({ message: '会话响应缺少事件流', http_status: response.status }))
      return
    }

    try {
      await consumeStream(response, apply)
    } catch (err) {
      if (signal?.aborted) return
      if (!messageId) throw err
    }
    if (!terminal && messageId && activeConversationId && !signal?.aborted) {
      terminal = await resumeMessageStream(
        activeConversationId,
        messageId,
        handlers,
        signal,
        lastSeq,
      )
    }
    if (!terminal && !signal?.aborted) {
      handlers.onError?.(new Error('会话流已结束，但尚未收到完成事件'))
    }
  } catch (err) {
    if (signal?.aborted) return
    handlers.onError?.(err instanceof Error ? err : new Error('会话请求失败'))
  }
}
