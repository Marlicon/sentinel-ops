/**
 * REST 客户端封装。
 *
 * 所有请求带 X-Request-Id；写操作带幂等键。响应按统一包装解析，
 * 结构化错误转成 ApiError 抛出，供视图与 store 统一处理。
 */

import type { ApiResponse, ErrorDetail, GraphData } from './types'

/** 业务异常，携带结构化错误体。 */
export class ApiError extends Error {
  readonly detail: ErrorDetail
  readonly status: number

  constructor(status: number, detail: ErrorDetail) {
    super(detail.message)
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
  }
}

function newRequestId(): string {
  return crypto.randomUUID()
}

let csrfToken: string | null = null
let unauthorizedHandler: (() => void) | null = null

/** 认证会话返回的 CSRF token 只保存在前端内存，不写 localStorage。 */
export function setCsrfToken(token: string | null): void {
  csrfToken = token
}

export function authHeaders(): Record<string, string> {
  return csrfToken ? { 'X-CSRF-Token': csrfToken } : {}
}

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler
}

export function notifyUnauthorized(): void {
  unauthorizedHandler?.()
}

interface RequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
  body?: unknown
  idempotencyKey?: string
  signal?: AbortSignal
}

function isFormBody(body: unknown): body is FormData {
  return typeof FormData !== 'undefined' && body instanceof FormData
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { method = 'GET', body, idempotencyKey, signal } = options

  const headers: Record<string, string> = {
    'X-Request-Id': newRequestId(),
  }
  let requestBody: BodyInit | undefined
  if (body !== undefined && isFormBody(body)) {
    requestBody = body
  } else if (body !== undefined) {
    headers['Content-Type'] = 'application/json'
    requestBody = JSON.stringify(body)
  }
  if (idempotencyKey) {
    headers['Idempotency-Key'] = idempotencyKey
  }
  if (method !== 'GET' && csrfToken) {
    headers['X-CSRF-Token'] = csrfToken
  }

  const response = await fetch(path, {
    method,
    headers,
    body: requestBody,
    signal,
  })

  const payload = (await response.json()) as ApiResponse<T>

  if (response.status === 401 && !path.startsWith('/api/v1/auth/')) {
    notifyUnauthorized()
  }

  if (!response.ok || payload.error) {
    throw new ApiError(
      response.status,
      payload.error ?? {
        reason: 'unknown_error',
        message: `请求失败（HTTP ${response.status}）`,
        retryable: response.status >= 500,
        trace_id: payload.trace_id,
      },
    )
  }

  return payload.data
}

export const client = {
  get: <T>(path: string, signal?: AbortSignal) => request<T>(path, { method: 'GET', signal }),
  post: <T>(path: string, body?: unknown, idempotencyKey?: string) =>
    request<T>(path, { method: 'POST', body, idempotencyKey }),
  put: <T>(path: string, body?: unknown) => request<T>(path, { method: 'PUT', body }),
  patch: <T>(path: string, body?: unknown) => request<T>(path, { method: 'PATCH', body }),
  del: <T>(path: string) => request<T>(path, { method: 'DELETE' }),

  /** 构建传导图（证据边/假设边）。 */
  buildGraph: (caseId?: string, sessionId?: string) =>
    request<GraphData>('/api/v1/governance/graph', {
      method: 'POST',
      body: { case_id: caseId ?? null, session_id: sessionId ?? null },
    }),
}
