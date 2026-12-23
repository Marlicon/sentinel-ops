import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import {
  ChatStreamError,
  chatApi,
  parseChatErrorInfo,
  resumeMessageStream,
  streamMessage,
  type ChatArtifact,
  type ChatMessage,
  type Conversation,
  type StreamRecovery,
} from '@/api/chat'

const assistantMessage: ChatMessage = {
  message_id: 'msg-1',
  conversation_id: 'conv-1',
  seq: 2,
  role: 'assistant',
  content: '最终答案',
  status: 'done',
  meta: null,
  created_at: '2026-01-01T00:00:00',
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('chat SSE', () => {
  it('parses progress and text deltas from a live stream', async () => {
    const message = {
      message_id: 'msg-1',
      conversation_id: 'conv-1',
      seq: 1,
      status: 'running',
    }
    const done = {
      message_id: 'msg-1',
      conversation_id: 'conv-1',
      seq: 4,
      status: 'done',
      message: assistantMessage,
    }
    const body = [
      `event: message\ndata: ${JSON.stringify(message)}\n\n`,
      `event: route\ndata: ${JSON.stringify({ ...message, seq: 2, summary: '查询路由' })}\n\n`,
      `event: delta\ndata: ${JSON.stringify({ ...message, seq: 3, text: '实时片段' })}\n\n`,
      `event: done\ndata: ${JSON.stringify(done)}\n\n`,
    ].join('')
    vi.stubGlobal('crypto', { randomUUID: () => 'request-id' })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body, { status: 200 })))
    const received: string[] = []
    const routed: string[] = []

    await streamMessage('问题', undefined, {
      onDelta: (event) => received.push(event.text),
      onRoute: (event) => routed.push(event.summary),
    })

    expect(received).toEqual(['实时片段'])
    expect(routed).toEqual(['查询路由'])
  })

  it('delivers sql_result artifact events with payload intact', async () => {
    const artifact: ChatArtifact = {
      artifact_id: 'artifact-sql-1',
      conversation_id: 'conv-1',
      message_id: 'msg-1',
      type: 'sql_result',
      title: 'SQL 查询结果 · 2 行',
      payload: {
        status: 'answered',
        sql: 'SELECT order_id, amount FROM sales_order LIMIT 2',
        columns: [{ name: 'order_id', type: 'VARCHAR' }, { name: 'amount', type: 'DECIMAL' }],
        rows: [['SO-001', 120.5], ['SO-002', null]],
        row_count: 2,
        truncated: false,
        query_id: 't2s-20261221-sql01',
        dataset_version: 'sentinelops_data_v2',
        data_as_of: '2026-09-30',
        execution_ms: 31,
        attempts: [{ attempt: 1, stage: 'upstream', ok: true }],
        usage: { prompt_tokens: 100 },
        request_ids: ['t2s-req-a1'],
        message: '查询完成，共返回 2 行。',
      },
      evidence_refs: [],
      created_at: '2026-12-21T10:00:00',
    }
    const base = { message_id: 'msg-1', conversation_id: 'conv-1', seq: 1, status: 'running' }
    const done = { ...base, seq: 4, status: 'done', message: assistantMessage }
    const body = [
      `event: message\ndata: ${JSON.stringify(base)}\n\n`,
      `event: artifact\ndata: ${JSON.stringify({ message_id: 'msg-1', artifact })}\n\n`,
      `event: done\ndata: ${JSON.stringify(done)}\n\n`,
    ].join('')
    vi.stubGlobal('crypto', { randomUUID: () => 'request-id' })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body, { status: 200 })))
    const received: ChatArtifact[] = []

    await streamMessage('查询订单金额', undefined, {
      onArtifact: (event) => received.push(event.artifact),
    })

    expect(received).toHaveLength(1)
    expect(received[0]!.type).toBe('sql_result')
    expect(received[0]!.payload).toMatchObject({
      status: 'answered',
      query_id: 't2s-20261221-sql01',
      row_count: 2,
    })
  })

  it('replays durable events after refresh until the turn is terminal', async () => {
    const recovery: StreamRecovery = {
      events: [
        {
          event: 'delta',
          payload: {
            message_id: 'msg-1',
            conversation_id: 'conv-1',
            seq: 3,
            text: '恢复片段',
          },
        },
        {
          event: 'done',
          payload: {
            message_id: 'msg-1',
            conversation_id: 'conv-1',
            seq: 4,
            status: 'done',
            message: assistantMessage,
          },
        },
      ],
      last_seq: 4,
      active: false,
      terminal: true,
      message: assistantMessage,
    }
    vi.spyOn(chatApi, 'replayEvents').mockResolvedValue(recovery)
    const received: string[] = []
    const completed: string[] = []

    const terminal = await resumeMessageStream('conv-1', 'msg-1', {
      onDelta: (event) => received.push(event.text),
      onDone: (event) => completed.push(event.message.content),
    })

    expect(terminal).toBe(true)
    expect(received).toEqual(['恢复片段'])
    expect(completed).toEqual(['最终答案'])
  })

  it('surfaces backend error envelope (reason/message/retryable/trace_id) on non-2xx responses', async () => {
    const envelope = {
      data: null,
      trace_id: 'trace-http',
      error: {
        reason: 'STREAM_LIMIT',
        message: '当前流式会话并发已满，请稍后重试',
        retryable: true,
        trace_id: 'trace-http',
      },
    }
    vi.stubGlobal('crypto', { randomUUID: () => 'request-id' })
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify(envelope), {
          status: 429,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    )
    const errors: ChatStreamError[] = []
    const done = vi.fn()

    await streamMessage('问题', 'conv-1', {
      onError: (error) => errors.push(error as ChatStreamError),
      onDone: done,
    })

    expect(done).not.toHaveBeenCalled()
    expect(errors).toHaveLength(1)
    const error = errors[0]!
    expect(error).toBeInstanceOf(ChatStreamError)
    expect(error.reason).toBe('STREAM_LIMIT')
    expect(error.retryable).toBe(true)
    expect(error.traceId).toBe('trace-http')
    expect(error.httpStatus).toBe(429)
    expect(error.message).toContain('当前流式会话并发已满，请稍后重试')
    expect(error.message).toContain('原因：STREAM_LIMIT')
    expect(error.message).toContain('可重试')
    expect(error.message).toContain('追踪号：trace-http')
    expect(error.message).not.toBe('会话请求失败（HTTP 429）')
  })

  it('falls back to readable HTTP status when a non-2xx error body is empty', async () => {
    vi.stubGlobal('crypto', { randomUUID: () => 'request-id' })
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response('', { status: 502, statusText: 'Bad Gateway' }),
      ),
    )
    const errors: ChatStreamError[] = []

    await streamMessage('问题', 'conv-1', {
      onError: (error) => errors.push(error as ChatStreamError),
    })

    expect(errors).toHaveLength(1)
    expect(errors[0]!.httpStatus).toBe(502)
    expect(errors[0]!.message).toContain('HTTP 502')
    expect(errors[0]!.message).toContain('Bad Gateway')
  })

  it('surfaces reason/message/retryable/trace_id from an SSE error event and still delivers done', async () => {
    const base = { message_id: 'msg-1', conversation_id: 'conv-1', seq: 1, status: 'running' }
    const failedMessage: ChatMessage = {
      ...assistantMessage,
      status: 'failed',
      content: '工具调用超时，请稍后重试。',
    }
    const body = [
      `event: message\ndata: ${JSON.stringify(base)}\n\n`,
      `event: error\ndata: ${JSON.stringify({
        ...base,
        seq: 2,
        reason: 'TOOL_TIMEOUT',
        message: '工具调用超时，请稍后重试。',
        retryable: true,
        trace_id: 'trace-sse',
      })}\n\n`,
      `event: done\ndata: ${JSON.stringify({
        message_id: 'msg-1',
        conversation_id: 'conv-1',
        seq: 3,
        status: 'failed',
        message: failedMessage,
      })}\n\n`,
    ].join('')
    vi.stubGlobal('crypto', { randomUUID: () => 'request-id' })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body, { status: 200 })))
    const errors: ChatStreamError[] = []
    const completed: ChatMessage[] = []

    await streamMessage('问题', 'conv-1', {
      onError: (error) => errors.push(error as ChatStreamError),
      onDone: (payload) => completed.push(payload.message),
    })

    expect(errors).toHaveLength(1)
    expect(errors[0]!.reason).toBe('TOOL_TIMEOUT')
    expect(errors[0]!.retryable).toBe(true)
    expect(errors[0]!.traceId).toBe('trace-sse')
    expect(errors[0]!.message).toBe(
      '工具调用超时，请稍后重试。（原因：TOOL_TIMEOUT · 可重试 · 追踪号：trace-sse）',
    )
    expect(completed).toEqual([failedMessage])
  })

  it('dispatches cancelled as a terminal status and lets the following done keep it cancelled', async () => {
    const cancelledMessage: ChatMessage = {
      ...assistantMessage,
      status: 'cancelled',
      content: '本轮已取消',
    }
    const base = { message_id: 'msg-1', conversation_id: 'conv-1', seq: 1, status: 'running' }
    const body = [
      `event: message\ndata: ${JSON.stringify(base)}\n\n`,
      `event: cancelled\ndata: ${JSON.stringify({
        message_id: 'msg-1',
        conversation_id: 'conv-1',
        seq: 2,
        status: 'cancelled',
      })}\n\n`,
      `event: done\ndata: ${JSON.stringify({
        message_id: 'msg-1',
        conversation_id: 'conv-1',
        seq: 3,
        status: 'cancelled',
        message: cancelledMessage,
      })}\n\n`,
    ].join('')
    vi.stubGlobal('crypto', { randomUUID: () => 'request-id' })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body, { status: 200 })))
    const seen: string[] = []
    const statuses: string[] = []
    const completed: ChatMessage[] = []

    await streamMessage('问题', 'conv-1', {
      onCancelled: (payload) => {
        seen.push('cancelled')
        statuses.push(payload.status)
      },
      onDone: (payload) => {
        seen.push('done')
        statuses.push(payload.status)
        completed.push(payload.message)
      },
    })

    expect(seen).toEqual(['cancelled', 'done'])
    expect(statuses).toEqual(['cancelled', 'cancelled'])
    expect(completed[0]!.status).toBe('cancelled')
  })
})

describe('parseChatErrorInfo', () => {
  it('reads envelope, nested SSE error, and FastAPI validation detail', () => {
    expect(
      parseChatErrorInfo({
        trace_id: 'root-trace',
        error: { reason: 'RATE_LIMITED', message: '请求过于频繁', retryable: true, trace_id: 'inner-trace' },
      }),
    ).toEqual({
      reason: 'RATE_LIMITED',
      message: '请求过于频繁',
      retryable: true,
      trace_id: 'inner-trace',
    })

    expect(
      parseChatErrorInfo({
        error: { reason: 'MODEL_TIMEOUT', message: '模型响应超时', retryable: false },
      }),
    ).toEqual({ reason: 'MODEL_TIMEOUT', message: '模型响应超时', retryable: false })

    expect(parseChatErrorInfo({ detail: [{ msg: 'text 不能为空' }, { msg: 'business_date 格式错误' }] })).toEqual({
      message: 'text 不能为空；business_date 格式错误',
    })
  })

  it('accepts short plain text but ignores HTML error pages', () => {
    expect(parseChatErrorInfo('上游服务暂不可用')).toEqual({ message: '上游服务暂不可用' })
    expect(parseChatErrorInfo('<html><body>502 Bad Gateway</body></html>')).toEqual({})
    expect(parseChatErrorInfo(null, '任务执行失败')).toEqual({ message: '任务执行失败' })
  })
})

/* ------------------------------------------------------------------ */
/* 会话管理 API：搜索分页 / 重命名 / 删除                                  */
/* ------------------------------------------------------------------ */

function conversationFixture(overrides: Partial<Conversation> = {}): Conversation {
  return {
    conversation_id: 'conv-1',
    title: '华南 IOT 工单排查',
    session_id: 'conv-1',
    thread_id: 'conv-1',
    turn: 2,
    status: 'done',
    created_at: '2026-12-21T10:00:00',
    updated_at: '2026-12-21T10:00:00',
    ...overrides,
  }
}

function jsonEnvelope(data: unknown, status = 200): Response {
  return new Response(JSON.stringify({ data, trace_id: 'trace-test' }), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('chatApi conversation management', () => {
  beforeEach(() => {
    vi.stubGlobal('crypto', { randomUUID: () => 'request-id' })
  })

  it('lists conversations with limit/offset/q query and returns pagination metadata', async () => {
    const page = {
      items: [conversationFixture()],
      total: 41,
      limit: 20,
      offset: 20,
      has_more: true,
    }
    const fetchMock = vi.fn().mockResolvedValue(jsonEnvelope(page))
    vi.stubGlobal('fetch', fetchMock)

    const result = await chatApi.listConversations({
      limit: 20,
      offset: 20,
      q: '  合同 条款 & 赔付  ',
    })

    expect(result).toEqual(page)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toBe(
      `/api/v1/chat/conversations?limit=20&offset=20&q=${encodeURIComponent('合同 条款 & 赔付')}`,
    )
    expect(init.method).toBe('GET')
  })

  it('defaults to limit=20&offset=0, omits empty q, and keeps legacy items-only payloads intact', async () => {
    const legacy = { items: [conversationFixture()] }
    const fetchMock = vi.fn().mockImplementation(async () => jsonEnvelope(legacy))
    vi.stubGlobal('fetch', fetchMock)

    const result = await chatApi.listConversations()

    expect(result).toEqual(legacy)
    expect((fetchMock.mock.calls[0] as [string])[0]).toBe(
      '/api/v1/chat/conversations?limit=20&offset=0',
    )

    await chatApi.listConversations({ q: '   ' })
    expect((fetchMock.mock.calls[1] as [string])[0]).toBe(
      '/api/v1/chat/conversations?limit=20&offset=0',
    )

    // 兼容旧的数字参数调用（limit）。
    await chatApi.listConversations(5)
    expect((fetchMock.mock.calls[2] as [string])[0]).toBe(
      '/api/v1/chat/conversations?limit=5&offset=0',
    )
  })

  it('renames a conversation via PATCH and returns the updated conversation', async () => {
    const updated = conversationFixture({ title: '新标题' })
    const fetchMock = vi.fn().mockResolvedValue(jsonEnvelope(updated))
    vi.stubGlobal('fetch', fetchMock)

    const result = await chatApi.renameConversation('conv/1', '新标题')

    expect(result).toEqual(updated)
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toBe('/api/v1/chat/conversations/conv%2F1')
    expect(init.method).toBe('PATCH')
    expect(init.body).toBe(JSON.stringify({ title: '新标题' }))
    expect((init.headers as Record<string, string>)['Content-Type']).toBe('application/json')
  })

  it('deletes a conversation via DELETE and returns the deleted marker', async () => {
    const payload = { conversation_id: 'conv-1', deleted: true }
    const fetchMock = vi.fn().mockResolvedValue(jsonEnvelope(payload))
    vi.stubGlobal('fetch', fetchMock)

    const result = await chatApi.deleteConversation('conv-1')

    expect(result).toEqual(payload)
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toBe('/api/v1/chat/conversations/conv-1')
    expect(init.method).toBe('DELETE')
    expect(init.body).toBeUndefined()
  })

  it('propagates backend reason/status for INVALID_TITLE and CONVERSATION_BUSY', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            data: null,
            trace_id: 'trace-title',
            error: {
              reason: 'INVALID_TITLE',
              message: '标题需为 1-60 个字符',
              retryable: false,
              trace_id: 'trace-title',
            },
          }),
          { status: 400, headers: { 'Content-Type': 'application/json' } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            data: null,
            trace_id: 'trace-busy',
            error: {
              reason: 'CONVERSATION_BUSY',
              message: '会话正在执行或待审批，无法删除',
              retryable: true,
              trace_id: 'trace-busy',
            },
          }),
          { status: 409, headers: { 'Content-Type': 'application/json' } },
        ),
      )
    vi.stubGlobal('fetch', fetchMock)

    const renameError = await chatApi.renameConversation('conv-1', '').catch((err: unknown) => err)
    expect(renameError).toBeInstanceOf(ApiError)
    expect((renameError as ApiError).status).toBe(400)
    expect((renameError as ApiError).detail.reason).toBe('INVALID_TITLE')

    const deleteError = await chatApi.deleteConversation('conv-1').catch((err: unknown) => err)
    expect(deleteError).toBeInstanceOf(ApiError)
    expect((deleteError as ApiError).status).toBe(409)
    expect((deleteError as ApiError).detail.reason).toBe('CONVERSATION_BUSY')
  })
})
