// @vitest-environment jsdom
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'
import { createMemoryHistory, createRouter, type Router } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/client', () => {
  class ApiError extends Error {
    detail: { reason?: string; message: string; retryable?: boolean; trace_id?: string }
    status: number
    constructor(
      status: number,
      detail: { reason?: string; message: string; retryable?: boolean; trace_id?: string },
    ) {
      super(detail.message)
      this.name = 'ApiError'
      this.status = status
      this.detail = detail
    }
  }
  return {
    ApiError,
    authHeaders: () => ({}),
    notifyUnauthorized: vi.fn(),
    client: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), del: vi.fn() },
  }
})

import { ApiError, client } from '@/api/client'
import type {
  ChatArtifact,
  ChatMessage,
  Conversation,
  ConversationDetail,
  SendResult,
  StreamRecovery,
} from '@/api/chat'
import ChatView from './ChatView.vue'

/* ------------------------------------------------------------------ */
/* 测试夹具                                                             */
/* ------------------------------------------------------------------ */

const STORAGE_KEY = 'sentinel.conversationId'

function conversation(overrides: Partial<Conversation> = {}): Conversation {
  return {
    conversation_id: 'conv-1',
    title: '华南 IOT 工单排查',
    session_id: 'conv-1',
    thread_id: 'conv-1',
    turn: 1,
    status: 'done',
    created_at: '2026-12-21T10:00:00',
    updated_at: '2026-12-21T10:00:00',
    ...overrides,
  }
}

function userMessage(messageId: string, content: string, seq = 1): ChatMessage {
  return {
    message_id: messageId,
    conversation_id: 'conv-1',
    seq,
    role: 'user',
    content,
    status: 'done',
    meta: null,
    created_at: '2026-12-21T10:00:00',
  }
}

function assistantMessage(overrides: Partial<ChatMessage> = {}): ChatMessage {
  return {
    message_id: 'msg-a1',
    conversation_id: 'conv-1',
    seq: 2,
    role: 'assistant',
    content: '这是结论。',
    status: 'done',
    meta: {},
    created_at: '2026-12-21T10:00:00',
    ...overrides,
  }
}

type ArtifactSeed = Pick<ChatArtifact, 'artifact_id' | 'message_id' | 'type' | 'title'> &
  Partial<ChatArtifact>

function artifact(seed: ArtifactSeed): ChatArtifact {
  return {
    conversation_id: 'conv-1',
    payload: {},
    evidence_refs: [],
    created_at: '2026-12-21T10:00:00',
    ...seed,
  }
}

function planArtifact(artifactId = 'art-plan', messageId = 'msg-a2'): ChatArtifact {
  return artifact({
    artifact_id: artifactId,
    message_id: messageId,
    type: 'plan',
    title: '整改草案：固件发布叠加新客上线',
    payload: {
      root_cause_label: '固件发布叠加新客上线',
      owner_role: 'service-ops',
      sop_ref: 'SOP-FW-001',
      actions: ['暂停固件灰度发布', '回滚异常批次'],
      digest: 'digest-abc123',
      needs_approval: true,
      status: 'AWAITING_APPROVAL',
    },
    evidence_refs: ['evidence://fw-release'],
  })
}

function metricArtifact(
  artifactId: string,
  messageId: string,
  title: string,
  total = 1280,
): ChatArtifact {
  return artifact({
    artifact_id: artifactId,
    message_id: messageId,
    type: 'metric',
    title,
    payload: {
      total,
      agg: 'sum',
      slices: [{ region: '华南', value: total }],
      raw_ref: 'metric://ticket_count',
    },
    evidence_refs: ['metric://ticket_count'],
  })
}

/* ------------------------------------------------------------------ */
/* API mock / 挂载辅助                                                   */
/* ------------------------------------------------------------------ */

interface MockApiOptions {
  messages?: ChatMessage[]
  artifacts?: ChatArtifact[]
  conversations?: Conversation[]
  contracts?: Array<{ contract_no: string; customer_name?: string }>
  events?: Record<string, StreamRecovery>
  currentScope?: { contract_no?: string; business_date?: string }
  onPost?: (url: string, body?: unknown) => unknown
  onList?: (url: string) => unknown
  onPatch?: (url: string, body?: unknown) => unknown
  onDelete?: (url: string) => unknown
}

let fetchMock: ReturnType<typeof vi.fn>

function setupApi(options: MockApiOptions = {}): void {
  const conversations = options.conversations ?? [conversation()]
  const messages = options.messages ?? []
  const artifacts = options.artifacts ?? []
  const events = options.events ?? {}

  vi.mocked(client.get).mockImplementation(async (url: string) => {
    if (url.startsWith('/api/v1/chat/conversations?')) {
      if (options.onList) return options.onList(url)
      return { items: conversations }
    }
    if (url.startsWith('/api/v1/contracts?q=')) {
      return { items: options.contracts ?? [] }
    }
    if (url.includes('/events?')) {
      const query = new URLSearchParams(url.split('?')[1] ?? '')
      const messageId = query.get('message_id') ?? ''
      const recovery = events[messageId]
      if (recovery) return recovery
      return {
        events: [],
        last_seq: 0,
        active: false,
        terminal: false,
        message: messages[0]!,
      } satisfies StreamRecovery
    }
    if (/^\/api\/v1\/chat\/conversations\/[^/?]+$/.test(url)) {
      return {
        conversation: conversations[0]!,
        messages,
        artifacts,
        current_scope: options.currentScope ?? {},
      } satisfies ConversationDetail
    }
    throw new Error(`unexpected GET ${url}`)
  })

  vi.mocked(client.post).mockImplementation(async (url: string, body?: unknown) => {
    if (options.onPost) return options.onPost(url, body)
    throw new Error(`unexpected POST ${url}`)
  })
  vi.mocked(client.patch).mockImplementation(async (url: string, body?: unknown) => {
    if (options.onPatch) return options.onPatch(url, body)
    throw new Error(`unexpected PATCH ${url}`)
  })
  vi.mocked(client.del).mockImplementation(async (url: string) => {
    if (options.onDelete) return options.onDelete(url)
    throw new Error(`unexpected DELETE ${url}`)
  })
}

async function createTestRouter(): Promise<Router> {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: { template: '<div />' } },
      { path: '/chat', component: { template: '<div />' } },
      { path: '/impact', component: { template: '<div />' } },
    ],
  })
  await router.push('/chat')
  await router.isReady()
  return router
}

async function settle(): Promise<void> {
  await flushPromises()
  await new Promise((resolve) => setTimeout(resolve, 0))
  await flushPromises()
}

async function mountChat(
  options: MockApiOptions = {},
  storedConversationId: string | null = 'conv-1',
): Promise<{ wrapper: VueWrapper; router: Router }> {
  setupApi(options)
  if (storedConversationId) localStorage.setItem(STORAGE_KEY, storedConversationId)
  const router = await createTestRouter()
  const wrapper = mount(ChatView, { global: { plugins: [router] } })
  await settle()
  return { wrapper, router }
}

function sse(events: Array<{ event: string; data: Record<string, unknown> }>): Response {
  const body = events
    .map(({ event, data }) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`)
    .join('')
  return new Response(body, {
    status: 200,
    headers: { 'Content-Type': 'text/event-stream' },
  })
}

function findButton(wrapper: VueWrapper, label: string) {
  return wrapper.findAll('button').find((button) => button.text() === label)
}

async function typeAndSend(wrapper: VueWrapper, text: string): Promise<void> {
  const textarea = wrapper.find('textarea')
  await textarea.setValue(text)
  await wrapper.find('.send-btn').trigger('click')
  await settle()
}

/** 构造带 detail 的 ApiError（对齐后端统一错误 envelope）。 */
function apiFailure(
  status: number,
  detail: { reason: string; message: string; retryable?: boolean; trace_id?: string },
): ApiError {
  return new ApiError(status, {
    reason: detail.reason,
    message: detail.message,
    retryable: detail.retryable ?? false,
    trace_id: detail.trace_id ?? 'trace-test',
  })
}

async function wait(ms: number): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, ms))
}

/** 解析会话列表请求中的分页 / 搜索参数。 */
function listQuery(url: string): { limit: number; offset: number; q: string } {
  const params = new URLSearchParams(url.split('?')[1] ?? '')
  return {
    limit: Number(params.get('limit') ?? 20),
    offset: Number(params.get('offset') ?? 0),
    q: params.get('q') ?? '',
  }
}

/** 模拟后端会话列表：按 q 过滤标题、按 limit/offset 分页并返回分页元数据。 */
function paginate(
  all: Conversation[],
  url: string,
): { items: Conversation[]; total: number; limit: number; offset: number; has_more: boolean } {
  const { limit, offset, q } = listQuery(url)
  const keyword = q.toLowerCase()
  const matched = keyword
    ? all.filter((conv) => `${conv.title} ${conv.conversation_id}`.toLowerCase().includes(keyword))
    : all
  const items = matched.slice(offset, offset + limit)
  return {
    items,
    total: matched.length,
    limit,
    offset,
    has_more: offset + items.length < matched.length,
  }
}

beforeEach(() => {
  localStorage.clear()
  vi.mocked(client.get).mockReset()
  vi.mocked(client.post).mockReset()
  vi.mocked(client.patch).mockReset()
  vi.mocked(client.del).mockReset()
  fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
  vi.stubGlobal('crypto', { randomUUID: () => 'test-request-id' })
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  localStorage.clear()
})

/* ------------------------------------------------------------------ */
/* 1. 打开已完成会话：meta.trace 步骤 + 中文层标签 + 用量/依据               */
/* ------------------------------------------------------------------ */

const FULL_TRACE = [
  { seq: 1, node: 'router', layer: '路由', summary: '识别为归因诊断任务' },
  { seq: 2, node: 'model', layer: '模型', summary: '生成根因假设' },
  { seq: 3, node: 'tool', layer: '工具', summary: '查询工单与固件发布数据' },
  { seq: 4, node: 'recovery', layer: '恢复', summary: '补齐缺失时间窗后重试' },
  { seq: 5, node: 'finalize', layer: '结论', summary: '汇总结论与依据' },
  { seq: 6, node: 'governance', layer: '治理', summary: '检查证据覆盖与审批门禁' },
  { seq: 7, node: 'plan', layer: '规划', summary: '生成整改草案' },
]

function completedConversationMessages(): ChatMessage[] {
  return [
    userMessage('msg-u1', '为什么华南 IOT 工单激增？排查根因', 1),
    assistantMessage({
      message_id: 'msg-a1',
      seq: 2,
      content: '## 结论\n\n华南 IOT 工单激增主要来自固件发布叠加新客上线。',
      meta: {
        trace: FULL_TRACE,
        metrics: {
          iterations: 4,
          tool_call_count: 3,
          prompt_tokens: 1500,
          completion_tokens: 600,
          latency_ms: 1800,
          model: 'deepseek-v4.1-flash',
        },
        evidence_citations: [
          {
            source: 'knowledge',
            ref: 'KB-001',
            title: '固件发布叠加新客上线',
            snippet: '第一段依据摘要',
            doc_id: 'DOC-KB-001',
            version: 'v2',
            section_no: '3.1',
          },
          {
            source: 'policy',
            title: 'SLA 超期处置规范',
            snippet: '第二段依据摘要',
            policy_no: 'POL-007',
            clause_no: '4.2',
            page: 6,
          },
          {
            source: 'evidence',
            ref: 'EV-009',
            title: '工单量异常事实',
            snippet: '第三段依据摘要',
            evidence_refs: ['ticket://CASE-027'],
          },
        ],
        contract_citations: [
          {
            contract_no: 'CT-00001',
            version: 'V1.1',
            clause_no: '第七条',
            article_title: '月度可用性',
            page: 3,
            text: '月度可用性不低于 99.5%。',
          },
        ],
        case_id: 'CASE-027',
      },
    }),
  ]
}

describe('ChatView · 打开已完成会话', () => {
  it('从 meta.trace 恢复步骤并映射中文层标签，展示用量、通用依据、合同依据与影响面链接', async () => {
    const { wrapper } = await mountChat({ messages: completedConversationMessages() })

    // meta.trace 优先：不再请求 /events 回放
    const getUrls = vi.mocked(client.get).mock.calls.map(([url]) => String(url))
    expect(getUrls.some((url) => url.includes('/events'))).toBe(false)

    // 步骤默认折叠，展开后显示 7 个中文层标签 + 摘要，不再回落成「处理步骤」
    expect(wrapper.find('.steps-toggle').text()).toContain('查看执行过程（7 步）')
    expect(wrapper.find('.steps-list').exists()).toBe(false)
    await wrapper.find('.steps-toggle').trigger('click')
    expect(wrapper.findAll('.step-layer').map((node) => node.text())).toEqual([
      '路由',
      '模型',
      '工具',
      '恢复',
      '结论',
      '治理',
      '规划',
    ])
    expect(wrapper.findAll('.step-summary').map((node) => node.text())).toEqual(
      FULL_TRACE.map((step) => step.summary),
    )
    expect(wrapper.text()).not.toContain('处理步骤')

    // 一行紧凑用量：迭代轮数、工具次数、token 合计、耗时、模型
    const text = wrapper.text()
    expect(text).toContain('本轮用量')
    expect(text).toContain('4 轮 · 3 次工具 · 2.1k tokens · 1.8s · deepseek-v4.1-flash')

    // 通用依据默认只显示前 2 条，可展开全部；来源标签与位置信息可读
    expect(text).toContain('通用依据 · 3 条')
    expect(wrapper.findAll('.evidence-citations .citation')).toHaveLength(2)
    expect(text).toContain('固件发布叠加新客上线')
    expect(text).toContain('SLA 超期处置规范')
    expect(text).not.toContain('工单量异常事实')
    expect(text).toContain('知识库')
    expect(text).toContain('制度')
    expect(text).toContain('第一段依据摘要')
    expect(text).toContain('文档 DOC-KB-001')
    expect(text).toContain('版本 v2')
    expect(text).toContain('第 3.1 节')
    expect(text).toContain('制度 POL-007')
    expect(text).toContain('条款 4.2')
    expect(text).toContain('第 6 页')

    const toggle = wrapper.find('.evidence-citations .citations-toggle')
    expect(toggle.text()).toBe('展开全部通用依据（3 条）')
    await toggle.trigger('click')
    expect(wrapper.findAll('.evidence-citations .citation')).toHaveLength(3)
    expect(wrapper.text()).toContain('工单量异常事实')
    expect(wrapper.text()).toContain('第三段依据摘要')
    expect(wrapper.text()).toContain('证据')
    expect(wrapper.text()).toContain('引用 EV-009')
    expect(wrapper.text()).toContain('关联证据：ticket://CASE-027')
    expect(wrapper.find('.evidence-citations .citations-toggle').text()).toBe('收起通用依据')

    // 保留既有合同引用块
    expect(wrapper.text()).toContain('合同依据 · 1 条')
    expect(wrapper.text()).toContain('CT-00001 · V1.1 · 第七条')
    expect(wrapper.text()).toContain('月度可用性')
    expect(wrapper.text()).toContain('月度可用性不低于 99.5%。')

    // case_id 存在时才显示异常影响面链接
    const link = wrapper.find('.impact-link a')
    expect(link.exists()).toBe(true)
    expect(link.text()).toBe('查看异常影响面')
    expect(link.attributes('href')).toContain('/impact')
    expect(link.attributes('href')).toContain('case=CASE-027')

    wrapper.unmount()
  })

  it('旧消息缺少 meta.trace 时回退 step 事件回放；缺少依据/用量/case_id 时不渲染空块或死链', async () => {
    const oldMessage = assistantMessage({
      message_id: 'msg-a1',
      content: '旧消息结论',
      meta: {
        metrics: {
          iterations: 0,
          tool_call_count: 0,
          prompt_tokens: 0,
          completion_tokens: 0,
          latency_ms: 0,
        },
      },
    })
    const recovery: StreamRecovery = {
      events: [
        {
          event: 'step',
          payload: {
            message_id: 'msg-a1',
            conversation_id: 'conv-1',
            seq: 2,
            node: 'router',
            layer: '路由',
            summary: '回放：识别问题',
            detail: {},
          },
        },
        {
          event: 'step',
          payload: {
            message_id: 'msg-a1',
            conversation_id: 'conv-1',
            seq: 3,
            node: 'model',
            layer: '模型',
            summary: '回放：生成结论',
            detail: {},
          },
        },
      ],
      last_seq: 3,
      active: false,
      terminal: true,
      message: oldMessage,
    }
    const { wrapper } = await mountChat({
      messages: [userMessage('msg-u1', '旧问题', 1), oldMessage],
      events: { 'msg-a1': recovery },
    })

    const getUrls = vi.mocked(client.get).mock.calls.map(([url]) => String(url))
    expect(getUrls.some((url) => url.includes('/events') && url.includes('message_id=msg-a1'))).toBe(true)

    expect(wrapper.find('.steps-toggle').text()).toContain('查看执行过程（2 步）')
    await wrapper.find('.steps-toggle').trigger('click')
    expect(wrapper.findAll('.step-layer').map((node) => node.text())).toEqual(['路由', '模型'])
    expect(wrapper.find('.steps-list').text()).toContain('回放：生成结论')

    expect(wrapper.find('.evidence-citations').exists()).toBe(false)
    expect(wrapper.find('.impact-link').exists()).toBe(false)
    expect(wrapper.find('.usage-line').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('待补充')
    wrapper.unmount()
  })

  it('running 会话仍走事件回放恢复步骤与终态（不直接采用未完成 meta.trace）', async () => {
    const runningMessage = assistantMessage({
      message_id: 'msg-run',
      status: 'running',
      content: '',
      meta: { trace: [{ seq: 1, layer: '路由', summary: '未完成 trace 不应直接展示' }] },
    })
    const finished = assistantMessage({
      message_id: 'msg-run',
      status: 'done',
      content: '恢复后的最终结论',
    })
    const recovery: StreamRecovery = {
      events: [
        {
          event: 'step',
          payload: {
            message_id: 'msg-run',
            conversation_id: 'conv-1',
            seq: 1,
            node: 'router',
            layer: '路由',
            summary: '回放路由步骤',
            detail: {},
          },
        },
        {
          event: 'step',
          payload: {
            message_id: 'msg-run',
            conversation_id: 'conv-1',
            seq: 2,
            node: 'tool',
            layer: '工具',
            summary: '回放工具步骤',
            detail: {},
          },
        },
        {
          event: 'done',
          payload: {
            message_id: 'msg-run',
            conversation_id: 'conv-1',
            seq: 3,
            status: 'done',
            message: finished,
          },
        },
      ],
      last_seq: 3,
      active: false,
      terminal: true,
      message: finished,
    }
    const { wrapper } = await mountChat({
      messages: [userMessage('msg-u1', '运行中的问题', 1), runningMessage],
      events: { 'msg-run': recovery },
    })

    const eventUrl = vi
      .mocked(client.get)
      .mock.calls.map(([url]) => String(url))
      .find((url) => url.includes('/events'))
    expect(eventUrl).toContain('message_id=msg-run')
    expect(eventUrl).toContain('after_seq=0')

    expect(wrapper.text()).toContain('恢复后的最终结论')
    expect(wrapper.text()).not.toContain('未完成 trace 不应直接展示')
    expect(wrapper.find('.steps-toggle').text()).toContain('查看执行过程（2 步）')
    await wrapper.find('.steps-toggle').trigger('click')
    expect(wrapper.findAll('.step-layer').map((node) => node.text())).toEqual(['路由', '工具'])
    expect(wrapper.find('.send-btn--stop').exists()).toBe(false)
    wrapper.unmount()
  })
})

/* ------------------------------------------------------------------ */
/* 2. awaiting_approval：锁发送/编辑 + 提示                               */
/* ------------------------------------------------------------------ */

function awaitingConversation(): MockApiOptions {
  return {
    messages: [
      userMessage('msg-u1', '华南 IOT 工单激增，帮我排查并给整改方案', 1),
      assistantMessage({
        message_id: 'msg-a2',
        seq: 2,
        status: 'awaiting_approval',
        content: '已生成整改草案，等待你的批准。',
        meta: {
          trace: [{ seq: 1, node: 'approval', layer: '治理', summary: '等待人工批准' }],
        },
      }),
    ],
    artifacts: [planArtifact('art-plan-old', 'msg-a2')],
  }
}

describe('ChatView · awaiting_approval 锁定', () => {
  it('显示审批提示并禁用输入/发送/编辑，send 对 Enter 与点击都早退', async () => {
    const { wrapper } = await mountChat(awaitingConversation())

    expect(wrapper.find('.status-pill').text()).toBe('待批准')
    expect(wrapper.find('.approval-lock').text()).toContain('请先批准或拒绝草案')
    const textarea = wrapper.find('textarea')
    expect(textarea.attributes('disabled')).toBeDefined()
    expect(wrapper.find('.send-btn').attributes('disabled')).toBeDefined()
    expect(findButton(wrapper, '编辑并重发')).toBeUndefined()
    // 草案仍在消息内可操作
    expect(findButton(wrapper, '批准并提交')).toBeDefined()
    expect(findButton(wrapper, '拒绝')).toBeDefined()

    // 即使绕过按钮禁用（程序化写入 + Enter/点击），send() 也必须 early return
    const element = textarea.element as HTMLTextAreaElement
    element.value = '审批前偷偷发一条新消息'
    await textarea.trigger('input')
    await textarea.trigger('keydown', { key: 'Enter' })
    await wrapper.find('.send-btn').trigger('click')
    await settle()

    expect(fetchMock).not.toHaveBeenCalled()
    expect(vi.mocked(client.post)).not.toHaveBeenCalled()
    expect(wrapper.findAll('.user-bubble')).toHaveLength(1)
    expect((wrapper.find('textarea').element as HTMLTextAreaElement).value).toBe('审批前偷偷发一条新消息')
    wrapper.unmount()
  })
})

/* ------------------------------------------------------------------ */
/* 3. resume：按 message_id 替换工件去重 + rejected 终态                   */
/* ------------------------------------------------------------------ */

function resumeConversation(): MockApiOptions {
  return {
    messages: [
      userMessage('msg-u0', '先看下历史指标', 1),
      assistantMessage({
        message_id: 'msg-a0',
        seq: 2,
        content: '历史指标结论',
        meta: { trace: [{ seq: 1, node: 'finalize', layer: '结论', summary: '历史结论' }] },
      }),
      userMessage('msg-u1', '华南 IOT 工单激增，帮我排查并给整改方案', 3),
      assistantMessage({
        message_id: 'msg-a2',
        seq: 4,
        status: 'awaiting_approval',
        content: '已生成整改草案，等待你的批准。',
        meta: {},
      }),
    ],
    artifacts: [
      metricArtifact('art-metric-old', 'msg-a0', '历史指标卡'),
      planArtifact('art-plan-old', 'msg-a2'),
      artifact({
        artifact_id: 'art-attr-old',
        message_id: 'msg-a2',
        type: 'attribution',
        title: '旧归因假设',
        payload: {
          hypotheses: [{ label: '旧假设', family: 'SLA_BREACH', score: 0.4 }],
          jump_path: [],
        },
      }),
    ],
  }
}

describe('ChatView · resume 审批结果', () => {
  it('批准后按 message_id 替换旧工件并去重，不重复追加已有工件', async () => {
    const approvedMessage = assistantMessage({
      message_id: 'msg-a2',
      seq: 4,
      status: 'done',
      content: '已批准并提交整改工单。',
    })
    const newMetric = metricArtifact('art-metric-new', 'msg-a2', '最新指标卡', 1280)
    const postCalls: Array<{ url: string; body: unknown }> = []
    const { wrapper } = await mountChat({
      ...resumeConversation(),
      onPost: (url, body) => {
        postCalls.push({ url, body })
        return {
          conversation_id: 'conv-1',
          message: approvedMessage,
          // 故意重复一条 artifact_id，验证前端按 artifact_id 去重
          artifacts: [newMetric, { ...newMetric }],
          approved: true,
          ticket: { ticket_id: 'RECT-1' },
        } satisfies SendResult
      },
    })

    await findButton(wrapper, '批准并提交')!.trigger('click')
    await settle()

    expect(postCalls).toEqual([
      { url: '/api/v1/chat/conversations/conv-1/resume', body: { approved: true, note: '' } },
    ])
    // 原 msg-a2 的 plan / attribution 旧卡被替换；其它消息的历史卡保留
    expect(wrapper.findAll('.card--plan')).toHaveLength(0)
    expect(wrapper.findAll('.card--attribution')).toHaveLength(0)
    expect(wrapper.findAll('.card--metric .title').map((node) => node.text())).toEqual([
      '历史指标卡',
      '最新指标卡',
    ])
    expect(wrapper.findAll('.card')).toHaveLength(2)
    expect(wrapper.text()).not.toContain('旧整改草案')
    expect(wrapper.text()).toContain('已批准并提交整改工单。')
    expect(wrapper.find('.status-pill').exists()).toBe(false)
    wrapper.unmount()
  })

  it('拒绝后消息显示「已拒绝」而非「待补充」，解锁编辑/发送并替换工件', async () => {
    const rejectedMessage = assistantMessage({
      message_id: 'msg-a2',
      seq: 4,
      status: 'rejected',
      content: '已拒绝本次整改草案，未执行写操作。',
    })
    const newAttribution = artifact({
      artifact_id: 'art-attr-new',
      message_id: 'msg-a2',
      type: 'attribution',
      title: '新归因假设',
      payload: {
        hypotheses: [{ label: '固件发布叠加新客上线', family: 'FIRMWARE_ONBOARDING', score: 0.86 }],
        jump_path: [],
      },
    })
    const postCalls: Array<{ url: string; body: unknown }> = []
    const { wrapper } = await mountChat({
      ...resumeConversation(),
      onPost: (url, body) => {
        postCalls.push({ url, body })
        return {
          conversation_id: 'conv-1',
          message: rejectedMessage,
          artifacts: [newAttribution],
          approved: false,
          ticket: { ticket_id: 'RECT-1', status: 'REJECTED' },
        } satisfies SendResult
      },
    })

    await findButton(wrapper, '拒绝')!.trigger('click')
    await settle()

    expect(postCalls).toEqual([
      { url: '/api/v1/chat/conversations/conv-1/resume', body: { approved: false, note: '' } },
    ])
    expect(wrapper.find('.status-pill').text()).toBe('已拒绝')
    expect(wrapper.find('.row--rejected').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('待补充')
    expect(wrapper.text()).toContain('已拒绝本次整改草案')

    // 工件按 message_id 替换：旧 plan/旧 attribution 消失，新 attribution 仅 1 张，历史 metric 保留
    expect(wrapper.findAll('.card--plan')).toHaveLength(0)
    expect(wrapper.findAll('.card--attribution')).toHaveLength(1)
    expect(wrapper.text()).toContain('新归因假设')
    expect(wrapper.text()).not.toContain('旧归因假设')
    expect(wrapper.findAll('.card--metric')).toHaveLength(1)
    expect(wrapper.findAll('.card')).toHaveLength(2)

    // rejected 是终态：解锁输入、隐藏审批提示，并允许编辑最近一轮
    expect(wrapper.find('.approval-lock').exists()).toBe(false)
    expect(wrapper.find('textarea').attributes('disabled')).toBeUndefined()
    expect(findButton(wrapper, '编辑并重发')).toBeDefined()
    expect(findButton(wrapper, '批准并提交')).toBeUndefined()
    wrapper.unmount()
  })
})

/* ------------------------------------------------------------------ */
/* 4. 空态建议 / 流式发送 / 错误 / 取消                                    */
/* ------------------------------------------------------------------ */

describe('ChatView · 空态与发送流式回归', () => {
  it('空态建议卡可直接发起一句话月报生成', async () => {
    const { wrapper } = await mountChat({}, null)

    expect(wrapper.findAll('.suggestion-card')).toHaveLength(4)
    expect(wrapper.text()).toContain('生成运营月报')
    expect(wrapper.text()).toContain('一句话生成报告，可直接导出 Word / Markdown')
    expect(wrapper.text()).toContain('生成一份本月运营月报')

    const card = wrapper.findAll('.suggestion-card').find((node) => node.text().includes('一句话生成报告'))
    expect(card).toBeDefined()
    await card!.trigger('click')
    expect((wrapper.find('textarea').element as HTMLTextAreaElement).value).toBe(
      '生成一份本月运营月报',
    )
    expect(fetchMock).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('发送流式请求：实时增量、步骤、工件与 done 落库，中文层标签与流式过程正常', async () => {
    const artifactPayload = metricArtifact('art-metric-stream', 'msg-new', '指标 ticket_count 合计 1280')
    const doneMessage = assistantMessage({
      message_id: 'msg-new',
      conversation_id: 'conv-new',
      seq: 2,
      content: '华南工单数量为 1,280 单。',
      status: 'done',
      meta: {
        metrics: { iterations: 2, tool_call_count: 1, prompt_tokens: 800, completion_tokens: 200, latency_ms: 950 },
      },
    })
    const base = { message_id: 'msg-new', conversation_id: 'conv-new' }
    fetchMock.mockResolvedValue(
      sse([
        { event: 'message', data: { ...base, seq: 1, status: 'running' } },
        {
          event: 'step',
          data: {
            ...base,
            seq: 2,
            node: 'router',
            layer: '路由',
            summary: '识别为指标查询任务',
            detail: {},
          },
        },
        { event: 'delta', data: { ...base, seq: 3, text: '华南工单数量为 ' } },
        { event: 'delta', data: { ...base, seq: 4, text: '1,280 单。' } },
        { event: 'artifact', data: { ...base, seq: 5, artifact: artifactPayload } },
        { event: 'done', data: { ...base, seq: 6, status: 'done', message: doneMessage } },
      ]),
    )

    const { wrapper } = await mountChat({}, null)
    await typeAndSend(wrapper, '查一下华南的工单数量')

    // 请求体回归
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toBe('/api/v1/chat/messages/stream')
    expect(init.method).toBe('POST')
    expect(JSON.parse(String(init.body))).toEqual({
      text: '查一下华南的工单数量',
      conversation_id: null,
      edit_message_id: null,
      contract_no: null,
      business_date: null,
    })

    // 用户消息 + assistant 正文/增量合并
    expect(wrapper.findAll('.user-bubble')).toHaveLength(1)
    expect(wrapper.find('.user-text').text()).toBe('查一下华南的工单数量')
    expect(wrapper.find('.md').text()).toContain('华南工单数量为 1,280 单。')
    expect(wrapper.find('.error-banner').exists()).toBe(false)
    expect(wrapper.find('.send-btn--stop').exists()).toBe(false)

    // 步骤来自 step 事件，中文层标签正常
    expect(wrapper.find('.steps-toggle').text()).toContain('查看执行过程（1 步）')
    await wrapper.find('.steps-toggle').trigger('click')
    expect(wrapper.find('.step-layer').text()).toBe('路由')
    expect(wrapper.find('.step-summary').text()).toBe('识别为指标查询任务')
    expect(wrapper.text()).not.toContain('处理步骤')

    // 工件卡渲染，会话 ID 落 localStorage
    expect(wrapper.find('.card--metric').exists()).toBe(true)
    expect(wrapper.find('.card--metric').text()).toContain('取数结果')
    expect(wrapper.find('.card--metric').text()).toContain('1280')
    expect(wrapper.find('.card--metric').text()).toContain('metric://ticket_count')
    expect(localStorage.getItem(STORAGE_KEY)).toBe('conv-new')

    // 用量来自 done 消息 meta.metrics（缺失/0 字段省略）
    expect(wrapper.text()).toContain('2 轮 · 1 次工具 · 1k tokens · 950ms')
    expect(wrapper.find('.status-pill').exists()).toBe(false)

    // done 后会话列表刷新
    const listCalls = vi
      .mocked(client.get)
      .mock.calls.filter(([calledUrl]) => String(calledUrl).startsWith('/api/v1/chat/conversations?'))
    expect(listCalls.length).toBeGreaterThanOrEqual(2)
    wrapper.unmount()
  })

  it('非 2xx 流式请求解析后端 envelope，错误横幅保留 message / reason / retryable / trace_id', async () => {
    fetchMock.mockResolvedValue(
      new Response(
        JSON.stringify({
          data: null,
          trace_id: 'trace-http',
          error: {
            reason: 'STREAM_LIMIT',
            message: '当前流式会话并发已满，请稍后重试',
            retryable: true,
            trace_id: 'trace-http',
          },
        }),
        { status: 429, headers: { 'Content-Type': 'application/json' } },
      ),
    )
    const { wrapper } = await mountChat({}, null)
    await typeAndSend(wrapper, '帮我查指标')

    expect(fetchMock).toHaveBeenCalledTimes(1)
    const banner = wrapper.find('.error-banner')
    expect(banner.exists()).toBe(true)
    const text = banner.text()
    expect(text).toContain('当前流式会话并发已满，请稍后重试')
    expect(text).toContain('原因：STREAM_LIMIT')
    expect(text).toContain('可重试')
    expect(text).toContain('追踪号：trace-http')
    expect(text).not.toBe('会话请求失败（HTTP 429）')

    expect(wrapper.find('.row--user').exists()).toBe(true)
    expect(wrapper.find('.row--assistant').exists()).toBe(false)
    expect(wrapper.find('.send-btn--stop').exists()).toBe(false)
    wrapper.unmount()
  })

  it('SSE error 事件的可读信息保留到 done 之后，并渲染失败终态与已执行步骤', async () => {
    const failedMessage = assistantMessage({
      message_id: 'msg-fail',
      conversation_id: 'conv-new',
      seq: 2,
      status: 'failed',
      content: '工具调用超时，请稍后重试。',
      meta: {},
    })
    const base = { message_id: 'msg-fail', conversation_id: 'conv-new' }
    fetchMock.mockResolvedValue(
      sse([
        { event: 'message', data: { ...base, seq: 1, status: 'running' } },
        {
          event: 'step',
          data: {
            ...base,
            seq: 2,
            node: 'tool',
            layer: '工具',
            summary: '调用 query_metric',
            detail: {},
          },
        },
        {
          event: 'error',
          data: {
            ...base,
            seq: 3,
            reason: 'TOOL_TIMEOUT',
            message: '工具调用超时，请稍后重试。',
            retryable: true,
            trace_id: 'trace-sse',
          },
        },
        { event: 'done', data: { ...base, seq: 4, status: 'failed', message: failedMessage } },
      ]),
    )

    const { wrapper } = await mountChat({}, null)
    await typeAndSend(wrapper, '查一下华南的工单数量')

    const banner = wrapper.find('.error-banner')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('工具调用超时，请稍后重试。')
    expect(banner.text()).toContain('原因：TOOL_TIMEOUT')
    expect(banner.text()).toContain('可重试')
    expect(banner.text()).toContain('追踪号：trace-sse')

    expect(wrapper.find('.status-pill').text()).toBe('执行失败')
    expect(wrapper.find('.row--failed').exists()).toBe(true)
    expect(wrapper.find('.md').text()).toContain('工具调用超时，请稍后重试。')
    expect(wrapper.find('.steps-toggle').text()).toContain('查看执行过程（1 步）')
    await wrapper.find('.steps-toggle').trigger('click')
    expect(wrapper.find('.step-layer').text()).toBe('工具')
    expect(wrapper.find('.step-summary').text()).toBe('调用 query_metric')
    wrapper.unmount()
  })

  it('onCancelled 后状态列显示「已取消」而不是「取消中…」，并允许重试本轮', async () => {
    const cancelledMessage = assistantMessage({
      message_id: 'msg-cancel',
      conversation_id: 'conv-new',
      status: 'cancelled',
      content: '部分输出',
    })
    const base = { message_id: 'msg-cancel', conversation_id: 'conv-new' }
    // 模拟流在 cancelled 后断开（没有 done）：前端必须把 cancelled 显示成终态，
    // 后续由持久化事件回放确认 terminal，而不应误写成 cancelling。
    fetchMock.mockResolvedValue(
      sse([
        { event: 'message', data: { ...base, seq: 1, status: 'running' } },
        { event: 'delta', data: { ...base, seq: 3, text: '部分输出' } },
        { event: 'cancelled', data: { ...base, seq: 5, status: 'cancelled' } },
      ]),
    )
    const events: Record<string, StreamRecovery> = {
      'msg-cancel': {
        events: [],
        last_seq: 5,
        active: false,
        terminal: true,
        message: cancelledMessage,
      },
    }
    const { wrapper } = await mountChat({ events }, null)

    await typeAndSend(wrapper, '查一下华南的工单数量')

    expect(wrapper.find('.status-pill').text()).toBe('已取消')
    expect(wrapper.text()).not.toContain('取消中')
    expect(wrapper.find('.row--cancelled').exists()).toBe(true)
    expect(wrapper.text()).toContain('部分输出')
    expect(wrapper.find('.error-banner').exists()).toBe(false)
    expect(wrapper.find('.send-btn--stop').exists()).toBe(false)
    expect(findButton(wrapper, '重试本轮')).toBeDefined()
    expect(localStorage.getItem(STORAGE_KEY)).toBe('conv-new')

    const eventUrl = vi
      .mocked(client.get)
      .mock.calls.map(([url]) => String(url))
      .find((url) => url.includes('/events'))
    expect(eventUrl).toContain('message_id=msg-cancel')
    expect(eventUrl).toContain('after_seq=5')
    wrapper.unmount()
  })
})

/* ------------------------------------------------------------------ */
/* 5. 会话侧栏：搜索防抖 / 分页加载更多 / 空结果 / 旧响应兼容               */
/* ------------------------------------------------------------------ */

describe('ChatView · 会话搜索与分页', () => {
  it('搜索输入防抖约 250ms 后带 q 请求，清空立即恢复，空结果显示“没有匹配的会话”', async () => {
    const all = [
      conversation({ conversation_id: 'conv-1', title: '华南 IOT 工单排查' }),
      conversation({ conversation_id: 'conv-2', title: '合同条款解读' }),
    ]
    const requested: string[] = []
    const { wrapper } = await mountChat(
      {
        onList: (url) => {
          requested.push(url)
          return paginate(all, url)
        },
      },
      null,
    )

    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual([
      '华南 IOT 工单排查',
      '合同条款解读',
    ])
    expect(wrapper.find('.conv-list-status').text()).toBe('共 2 个会话')
    expect(requested).toEqual(['/api/v1/chat/conversations?limit=20&offset=0'])

    vi.useFakeTimers()
    const input = wrapper.find('.conv-search-input')
    await input.setValue('IOT')
    await vi.advanceTimersByTimeAsync(240)
    // 防抖窗口内不发起搜索请求
    expect(requested).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(9)
    expect(requested).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(1)
    await vi.advanceTimersByTimeAsync(0)
    await nextTick()
    expect(requested).toHaveLength(2)
    expect(listQuery(requested[1]!)).toEqual({ limit: 20, offset: 0, q: 'IOT' })
    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual(['华南 IOT 工单排查'])
    expect(wrapper.find('.conv-list-status').text()).toBe('共 1 个会话')

    // 连续输入：中间停顿不足 250ms 不请求，只按最后一次停顿搜索
    await input.setValue('不存在的会话')
    await vi.advanceTimersByTimeAsync(120)
    await input.setValue('不存在')
    await vi.advanceTimersByTimeAsync(249)
    expect(requested).toHaveLength(2)
    await vi.advanceTimersByTimeAsync(1)
    await vi.advanceTimersByTimeAsync(0)
    await nextTick()
    expect(requested).toHaveLength(3)
    expect(listQuery(requested[2]!).q).toBe('不存在')
    expect(wrapper.findAll('.conv-title')).toHaveLength(0)
    expect(wrapper.find('.conv-empty').text()).toBe('没有匹配的会话')

    // 清空搜索：不等待防抖，立即恢复完整列表
    await input.setValue('')
    await vi.advanceTimersByTimeAsync(0)
    await nextTick()
    expect(requested).toHaveLength(4)
    expect(listQuery(requested[3]!)).toEqual({ limit: 20, offset: 0, q: '' })
    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual([
      '华南 IOT 工单排查',
      '合同条款解读',
    ])
    expect(wrapper.find('.conv-empty').exists()).toBe(false)

    wrapper.unmount()
  })

  it('加载更多按 offset 追加并按 conversation_id 去重；旧响应缺失 total/has_more 时优雅降级', async () => {
    const all = Array.from({ length: 25 }, (_, index) =>
      conversation({ conversation_id: `conv-${index + 1}`, title: `会话 ${index + 1}` }),
    )
    const requested: string[] = []
    const { wrapper } = await mountChat(
      {
        onList: (url) => {
          requested.push(url)
          const { limit, offset } = listQuery(url)
          const page = all.slice(offset, offset + limit)
          // 第二页故意混入第一页已有的一条，验证前端按 conversation_id 去重。
          const items = offset === 20 && page.length ? [all[0]!, ...page] : page
          return {
            items,
            total: all.length,
            limit,
            offset,
            has_more: offset + page.length < all.length,
          }
        },
      },
      null,
    )

    expect(wrapper.findAll('.conv-title')).toHaveLength(20)
    expect(wrapper.find('.conv-list-status').text()).toBe('共 25 个会话')
    const more = wrapper.find('.conv-load-more')
    expect(more.exists()).toBe(true)
    expect(more.text()).toBe('加载更多')

    await more.trigger('click')
    await settle()
    expect(requested).toHaveLength(2)
    expect(listQuery(requested[1]!)).toEqual({ limit: 20, offset: 20, q: '' })
    expect(wrapper.findAll('.conv-title')).toHaveLength(25)
    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual(
      all.map((conv) => conv.title),
    )
    expect(wrapper.find('.conv-load-more').exists()).toBe(false)
    expect(wrapper.find('.conv-list-status').text()).toBe('共 25 个会话')
    wrapper.unmount()

    // 旧后端只返回 { items }：仍正常展示，不出现死循环的「加载更多」，也不报错。
    const legacy = await mountChat(
      { onList: () => ({ items: [all[0]!, all[1]!] }) },
      null,
    )
    expect(legacy.wrapper.findAll('.conv-title').map((node) => node.text())).toEqual([
      '会话 1',
      '会话 2',
    ])
    expect(legacy.wrapper.find('.conv-list-status').text()).toBe('共 2 个会话')
    expect(legacy.wrapper.find('.conv-load-more').exists()).toBe(false)
    expect(legacy.wrapper.find('.conv-error').exists()).toBe(false)
    legacy.wrapper.unmount()
  })

  it('搜索词在重命名、删除、新建会话后的列表刷新中保持', async () => {
    let server = [
      conversation({ conversation_id: 'conv-1', title: '华南 IOT 工单排查' }),
      conversation({ conversation_id: 'conv-2', title: '华南 IOT 月报' }),
      conversation({ conversation_id: 'conv-3', title: '合同条款解读' }),
    ]
    const requested: string[] = []
    const patches: Array<{ url: string; body: unknown }> = []
    const deletes: string[] = []
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const { wrapper } = await mountChat(
      {
        onList: (url) => {
          requested.push(url)
          return paginate(server, url)
        },
        onPatch: (url, body) => {
          patches.push({ url, body })
          const title = (body as { title: string }).title
          server = server.map((conv) => (conv.conversation_id === 'conv-1' ? { ...conv, title } : conv))
          return server.find((conv) => conv.conversation_id === 'conv-1')!
        },
        onDelete: (url) => {
          deletes.push(url)
          const deletedId = url.split('/').pop()
          server = server.filter((conv) => conv.conversation_id !== deletedId)
          return { conversation_id: 'conv-2', deleted: true }
        },
      },
      null,
    )

    const input = wrapper.find('.conv-search-input')
    await input.setValue('IOT')
    await wait(300)
    await settle()
    expect(requested).toHaveLength(2)
    expect(listQuery(requested[1]!).q).toBe('IOT')
    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual([
      '华南 IOT 工单排查',
      '华南 IOT 月报',
    ])

    // 行内重命名 → 刷新列表仍带 q=IOT
    await wrapper.findAll('button[title="重命名"]')[0]!.trigger('click')
    const renameInput = wrapper.find('.conv-rename-input')
    await renameInput.setValue('  华南 IOT 工单激增  ')
    await renameInput.trigger('keydown', { key: 'Enter' })
    await settle()
    expect(patches).toEqual([
      { url: '/api/v1/chat/conversations/conv-1', body: { title: '华南 IOT 工单激增' } },
    ])
    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual([
      '华南 IOT 工单激增',
      '华南 IOT 月报',
    ])
    expect(listQuery(requested.at(-1)!).q).toBe('IOT')
    expect(wrapper.find('.conv-search-input').element).toHaveProperty('value', 'IOT')
    expect(wrapper.findAll('.conv-title')).toHaveLength(2)

    // 删除（非当前会话）→ 刷新列表仍带 q=IOT
    const beforeDelete = requested.length
    await wrapper.findAll('button[title="删除"]')[1]!.trigger('click')
    await settle()
    expect(deletes).toEqual(['/api/v1/chat/conversations/conv-2'])
    expect(requested.length).toBeGreaterThan(beforeDelete)
    expect(listQuery(requested.at(-1)!).q).toBe('IOT')
    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual(['华南 IOT 工单激增'])

    // 新建会话 → 刷新列表仍带 q=IOT，搜索框内容不变
    const beforeNew = requested.length
    await wrapper.find('.new-chat').trigger('click')
    await settle()
    expect(requested.length).toBe(beforeNew + 1)
    expect(listQuery(requested.at(-1)!).q).toBe('IOT')
    expect(wrapper.find('.conv-search-input').element).toHaveProperty('value', 'IOT')
    wrapper.unmount()
  })

  it('搜索词在流式 done 后的会话列表刷新中保持', async () => {
    const all = [conversation({ conversation_id: 'conv-1', title: '华南 IOT 工单排查' })]
    const requested: string[] = []
    const { wrapper } = await mountChat(
      {
        onList: (url) => {
          requested.push(url)
          return paginate(all, url)
        },
      },
      null,
    )

    await wrapper.find('.conv-search-input').setValue('华南')
    await wait(300)
    await settle()
    expect(listQuery(requested.at(-1)!).q).toBe('华南')

    const base = { message_id: 'msg-new', conversation_id: 'conv-new' }
    const doneMessage = assistantMessage({
      message_id: 'msg-new',
      conversation_id: 'conv-new',
      seq: 2,
      content: '月报已生成。',
      status: 'done',
      meta: {},
    })
    fetchMock.mockResolvedValue(
      sse([
        { event: 'message', data: { ...base, seq: 1, status: 'running' } },
        { event: 'delta', data: { ...base, seq: 2, text: '月报已生成。' } },
        { event: 'done', data: { ...base, seq: 3, status: 'done', message: doneMessage } },
      ]),
    )

    await typeAndSend(wrapper, '生成月报')
    expect(listQuery(requested.at(-1)!).q).toBe('华南')
    expect(wrapper.find('.conv-search-input').element).toHaveProperty('value', '华南')
    wrapper.unmount()
  })

  it('搜索词在审批 resume 后的会话列表刷新中保持', async () => {
    const all = [conversation({ conversation_id: 'conv-1', title: '华南 IOT 工单排查' })]
    const requested: string[] = []
    const { wrapper } = await mountChat(
      {
        ...awaitingConversation(),
        onList: (url) => {
          requested.push(url)
          return paginate(all, url)
        },
        onPost: () => ({
          conversation_id: 'conv-1',
          message: assistantMessage({
            message_id: 'msg-a2',
            seq: 2,
            status: 'done',
            content: '已批准并提交。',
          }),
          artifacts: [],
        }),
      },
      'conv-1',
    )

    await wrapper.find('.conv-search-input').setValue('华南')
    await wait(300)
    await settle()
    const beforeResume = requested.length
    expect(listQuery(requested.at(-1)!).q).toBe('华南')

    await findButton(wrapper, '批准并提交')!.trigger('click')
    await settle()
    expect(requested.length).toBeGreaterThan(beforeResume)
    expect(listQuery(requested.at(-1)!).q).toBe('华南')
    expect(wrapper.find('.conv-search-input').element).toHaveProperty('value', '华南')
    wrapper.unmount()
  })
})

/* ------------------------------------------------------------------ */
/* 6. 会话行内重命名                                                     */
/* ------------------------------------------------------------------ */

describe('ChatView · 会话行内重命名', () => {
  it('Enter 保存：trim 后 PATCH，保存中禁用，成功后同步当前标题与列表并刷新', async () => {
    const all = [
      conversation({ conversation_id: 'conv-1', title: '华南 IOT 工单排查' }),
      conversation({ conversation_id: 'conv-2', title: '合同条款解读' }),
    ]
    let releasePatch: (value: Conversation) => void = () => {}
    const patchGate = new Promise<Conversation>((resolve) => {
      releasePatch = resolve
    })
    const patches: Array<{ url: string; body: unknown }> = []
    const requested: string[] = []
    const { wrapper } = await mountChat(
      {
        messages: [
          userMessage('msg-u1', '你好', 1),
          assistantMessage({ message_id: 'msg-a1', content: '你好，有什么可以帮你？' }),
        ],
        onList: (url) => {
          requested.push(url)
          return paginate(all, url)
        },
        onPatch: (url, body) => {
          patches.push({ url, body })
          return patchGate
        },
      },
      'conv-1',
    )
    expect(wrapper.find('.chat-title').text()).toBe('华南 IOT 工单排查')

    // 主按钮与重命名/删除按钮是兄弟节点，不存在嵌套 button。
    expect(wrapper.findAll('.conv-row')[0]!.element.querySelector('button button')).toBeNull()
    await wrapper.findAll('button[title="重命名"]')[0]!.trigger('click')

    const input = wrapper.find('.conv-rename-input')
    expect(input.exists()).toBe(true)
    expect((input.element as HTMLInputElement).value).toBe('华南 IOT 工单排查')
    expect(input.element.closest('button')).toBeNull()
    expect(wrapper.find('button[aria-label="保存重命名"]').exists()).toBe(true)
    expect(wrapper.find('button[aria-label="取消重命名"]').exists()).toBe(true)

    await input.setValue('  新标题  ')
    await input.trigger('keydown', { key: 'Enter' })
    expect(patches).toEqual([
      { url: '/api/v1/chat/conversations/conv-1', body: { title: '新标题' } },
    ])
    await nextTick()

    // 保存中：输入与保存/取消/删除按钮禁用；重复 Enter 不重复 PATCH。
    expect(wrapper.find('.conv-rename-input').attributes('disabled')).toBeDefined()
    expect(wrapper.find('button[aria-label="保存重命名"]').attributes('disabled')).toBeDefined()
    expect(wrapper.find('button[aria-label="取消重命名"]').attributes('disabled')).toBeDefined()
    expect(wrapper.findAll('button[title="删除"]')[0]!.attributes('disabled')).toBeDefined()
    await wrapper.find('.conv-rename-input').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(patches).toHaveLength(1)

    all[0] = { ...all[0]!, title: '新标题' }
    releasePatch({ ...all[0]! })
    await settle()

    expect(wrapper.find('.conv-rename-input').exists()).toBe(false)
    expect(wrapper.find('.chat-title').text()).toBe('新标题')
    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual([
      '新标题',
      '合同条款解读',
    ])
    expect(requested.length).toBeGreaterThanOrEqual(2)
    expect(requested.at(-1)).toContain('/api/v1/chat/conversations?')
    expect(wrapper.find('.conv-error').exists()).toBe(false)
    wrapper.unmount()
  })

  it('Esc 取消与失焦不保存，均不调用 PATCH 且保持原标题', async () => {
    const all = [conversation({ conversation_id: 'conv-1', title: '华南 IOT 工单排查' })]
    const patches: Array<{ url: string; body: unknown }> = []
    const { wrapper } = await mountChat(
      {
        onList: (url) => paginate(all, url),
        onPatch: (url, body) => {
          patches.push({ url, body })
          return { ...all[0]!, title: (body as { title: string }).title }
        },
      },
      'conv-1',
    )

    await wrapper.find('button[title="重命名"]').trigger('click')
    const input = wrapper.find('.conv-rename-input')
    await input.setValue('这个标题不应保存')
    await input.trigger('keydown', { key: 'Escape' })
    expect(wrapper.find('.conv-rename-input').exists()).toBe(false)
    expect(patches).toHaveLength(0)
    expect(wrapper.find('.chat-title').text()).toBe('华南 IOT 工单排查')
    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual(['华南 IOT 工单排查'])

    // 失焦只取消，不误保存。
    await wrapper.find('button[title="重命名"]').trigger('click')
    const input2 = wrapper.find('.conv-rename-input')
    await input2.setValue('失焦也不应保存')
    await input2.trigger('blur')
    expect(wrapper.find('.conv-rename-input').exists()).toBe(false)
    expect(patches).toHaveLength(0)
    expect(wrapper.find('.chat-title').text()).toBe('华南 IOT 工单排查')
    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual(['华南 IOT 工单排查'])
    expect(wrapper.find('.conv-error').exists()).toBe(false)
    wrapper.unmount()
  })

  it('空标题/超长标题不提交并提示；后端失败展示 reason 且保留草稿可重试', async () => {
    const all = [conversation({ conversation_id: 'conv-1', title: '华南 IOT 工单排查' })]
    const patches: Array<{ url: string; body: unknown }> = []
    const { wrapper } = await mountChat(
      {
        onList: (url) => paginate(all, url),
        onPatch: (url, body) => {
          patches.push({ url, body })
          throw apiFailure(400, {
            reason: 'INVALID_TITLE',
            message: '标题需为 1-60 个字符',
            trace_id: 'trace-rename',
          })
        },
      },
      'conv-1',
    )

    await wrapper.find('button[title="重命名"]').trigger('click')
    const input = wrapper.find('.conv-rename-input')

    await input.setValue('   ')
    await input.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(patches).toHaveLength(0)
    expect(wrapper.find('.conv-error').text()).toContain('不能为空')
    expect(wrapper.find('.conv-rename-input').exists()).toBe(true)

    await input.setValue('长'.repeat(61))
    await input.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(patches).toHaveLength(0)
    expect(wrapper.find('.conv-error').text()).toContain('不能超过 60 个字符')
    expect(wrapper.find('.conv-rename-input').exists()).toBe(true)

    await input.setValue('合法标题')
    await input.trigger('keydown', { key: 'Enter' })
    await settle()
    expect(patches).toEqual([
      { url: '/api/v1/chat/conversations/conv-1', body: { title: '合法标题' } },
    ])
    const error = wrapper.find('.conv-error')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('INVALID_TITLE')
    expect(error.text()).toContain('标题需为 1-60 个字符')
    // 失败后保留行内草稿，方便修正重试；当前标题与列表不被脏改。
    expect((wrapper.find('.conv-rename-input').element as HTMLInputElement).value).toBe('合法标题')
    expect(wrapper.find('.chat-title').text()).toBe('华南 IOT 工单排查')
    expect(wrapper.findAll('.conv-row')).toHaveLength(1)
    // 取消编辑后列表仍显示原标题，确认失败没有脏改列表。
    await wrapper.find('button[aria-label="取消重命名"]').trigger('click')
    expect(wrapper.find('.conv-rename-input').exists()).toBe(false)
    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual(['华南 IOT 工单排查'])
    wrapper.unmount()
  })
})

/* ------------------------------------------------------------------ */
/* 7. 会话删除                                                           */
/* ------------------------------------------------------------------ */

describe('ChatView · 会话删除', () => {
  it('取消确认不调用 DELETE；确认后删除非当前会话并刷新列表，当前消息保持不变', async () => {
    let all = [
      conversation({ conversation_id: 'conv-1', title: '华南 IOT 工单排查' }),
      conversation({ conversation_id: 'conv-2', title: '合同条款解读' }),
    ]
    const deletes: string[] = []
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const { wrapper } = await mountChat(
      {
        messages: [
          userMessage('msg-u1', '华南 IOT 工单为什么激增？', 1),
          assistantMessage({ message_id: 'msg-a1', content: '这是结论。' }),
        ],
        onList: (url) => paginate(all, url),
        onDelete: (url) => {
          deletes.push(url)
          all = all.filter((conv) => conv.conversation_id !== 'conv-2')
          return { conversation_id: 'conv-2', deleted: true }
        },
      },
      'conv-1',
    )

    await wrapper.findAll('button[title="删除"]')[1]!.trigger('click')
    await flushPromises()
    expect(confirmSpy).toHaveBeenCalledTimes(1)
    expect(confirmSpy.mock.calls[0]![0]).toContain('合同条款解读')
    expect(deletes).toHaveLength(0)
    expect(wrapper.findAll('.conv-title')).toHaveLength(2)

    confirmSpy.mockReturnValue(true)
    await wrapper.findAll('button[title="删除"]')[1]!.trigger('click')
    await settle()
    expect(deletes).toEqual(['/api/v1/chat/conversations/conv-2'])
    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual(['华南 IOT 工单排查'])
    // 非当前会话删除：当前标题、消息与本地记忆保持不变。
    expect(wrapper.find('.chat-title').text()).toBe('华南 IOT 工单排查')
    expect(wrapper.text()).toContain('这是结论。')
    expect(localStorage.getItem(STORAGE_KEY)).toBe('conv-1')
    expect(wrapper.find('.conv-error').exists()).toBe(false)
    wrapper.unmount()
  })

  it('删除当前会话：清空消息/工件/scope 并 remember(null)，再刷新列表', async () => {
    let all = [
      conversation({ conversation_id: 'conv-1', title: '华南 IOT 工单排查' }),
      conversation({ conversation_id: 'conv-2', title: '合同条款解读' }),
    ]
    const requested: string[] = []
    const deletes: string[] = []
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const { wrapper } = await mountChat(
      {
        messages: [
          userMessage('msg-u1', '为什么华南 IOT 工单激增？', 1),
          assistantMessage({ message_id: 'msg-a1', content: '华南工单激增结论。' }),
        ],
        artifacts: [metricArtifact('art-metric-1', 'msg-a1', '指标卡')],
        contracts: [{ contract_no: 'CT-00001', customer_name: '华南客户' }],
        currentScope: { contract_no: 'CT-00001', business_date: '2026-09-30' },
        onList: (url) => {
          requested.push(url)
          return paginate(all, url)
        },
        onDelete: (url) => {
          deletes.push(url)
          all = all.filter((conv) => conv.conversation_id !== 'conv-1')
          return { conversation_id: 'conv-1', deleted: true }
        },
      },
      'conv-1',
    )
    expect(wrapper.text()).toContain('华南工单激增结论。')
    expect(wrapper.find('.card--metric').exists()).toBe(true)
    expect((wrapper.find('.context-pill select').element as HTMLSelectElement).value).toBe('CT-00001')
    expect((wrapper.find('.context-pill input[type="date"]').element as HTMLInputElement).value).toBe(
      '2026-09-30',
    )
    expect(localStorage.getItem(STORAGE_KEY)).toBe('conv-1')
    expect(wrapper.find('.chat-title').text()).toBe('华南 IOT 工单排查')

    await wrapper.findAll('button[title="删除"]')[0]!.trigger('click')
    await settle()

    expect(deletes).toEqual(['/api/v1/chat/conversations/conv-1'])
    expect(requested.length).toBeGreaterThanOrEqual(2)
    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual(['合同条款解读'])
    // 当前会话被删：消息、工件、scope 与本地记忆全部清空。
    expect(wrapper.find('.chat-title').text()).toBe('新会话')
    expect(wrapper.find('.user-bubble').exists()).toBe(false)
    expect(wrapper.find('.card').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('华南工单激增结论。')
    expect(wrapper.find('.empty').exists()).toBe(true)
    expect((wrapper.find('.context-pill select').element as HTMLSelectElement).value).toBe('')
    expect((wrapper.find('.context-pill input[type="date"]').element as HTMLInputElement).value).toBe('')
    expect(localStorage.getItem(STORAGE_KEY)).toBeNull()
    expect(wrapper.find('.conv-error').exists()).toBe(false)
    wrapper.unmount()
  })

  it('删除失败展示后端 reason 并保留会话；awaiting_approval 与 streaming 时删除按钮禁用且早退', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)

    // 409 兜底：展示后端 reason，会话与消息保持不变。
    const all = [conversation({ conversation_id: 'conv-1', title: '华南 IOT 工单排查' })]
    const deletes: string[] = []
    const { wrapper } = await mountChat(
      {
        messages: [
          userMessage('msg-u1', '问题', 1),
          assistantMessage({ message_id: 'msg-a1', content: '结论内容' }),
        ],
        onList: (url) => paginate(all, url),
        onDelete: (url) => {
          deletes.push(url)
          throw apiFailure(409, {
            reason: 'CONVERSATION_BUSY',
            message: '会话正在执行，暂时无法删除',
            retryable: true,
            trace_id: 'trace-busy',
          })
        },
      },
      'conv-1',
    )
    await wrapper.find('button[title="删除"]').trigger('click')
    await settle()
    expect(deletes).toEqual(['/api/v1/chat/conversations/conv-1'])
    expect(wrapper.find('.conv-error').text()).toContain('CONVERSATION_BUSY')
    expect(wrapper.find('.conv-error').text()).toContain('会话正在执行，暂时无法删除')
    expect(wrapper.findAll('.conv-title').map((node) => node.text())).toEqual(['华南 IOT 工单排查'])
    expect(wrapper.text()).toContain('结论内容')
    expect(localStorage.getItem(STORAGE_KEY)).toBe('conv-1')
    expect(wrapper.findAll('button[title="删除"]')[0]!.attributes('disabled')).toBeUndefined()
    wrapper.unmount()

    // awaiting_approval：删除按钮禁用，绕过点击也不会 confirm / DELETE。
    const awaitingDeletes: string[] = []
    const awaiting = await mountChat(
      {
        ...awaitingConversation(),
        onList: (url) => paginate([conversation({ conversation_id: 'conv-1' })], url),
        onDelete: (url) => {
          awaitingDeletes.push(url)
          return { conversation_id: 'conv-1', deleted: true }
        },
      },
      'conv-1',
    )
    const awaitingDelete = awaiting.wrapper.find('button[title="删除"]')
    expect(awaitingDelete.attributes('disabled')).toBeDefined()
    const confirmCallsBefore = confirmSpy.mock.calls.length
    await awaitingDelete.trigger('click')
    await flushPromises()
    expect(confirmSpy.mock.calls.length).toBe(confirmCallsBefore)
    expect(awaitingDeletes).toHaveLength(0)
    awaiting.wrapper.unmount()
  })

  it('streaming 中删除按钮禁用，绕过点击不调用 confirm / DELETE', async () => {
    const all = [conversation({ conversation_id: 'conv-1', title: '华南 IOT 工单排查' })]
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const deletes: string[] = []
    fetchMock.mockImplementation(
      (_url: string, init?: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () =>
            reject(new DOMException('Aborted', 'AbortError')),
          )
        }),
    )
    const { wrapper } = await mountChat(
      {
        onList: (url) => paginate(all, url),
        onDelete: (url) => {
          deletes.push(url)
          return { conversation_id: 'conv-1', deleted: true }
        },
      },
      null,
    )

    await typeAndSend(wrapper, '查一下华南工单数量')
    expect(wrapper.find('.send-btn--stop').exists()).toBe(true)
    const deleteBtn = wrapper.find('button[title="删除"]')
    expect(deleteBtn.attributes('disabled')).toBeDefined()

    await deleteBtn.trigger('click')
    await flushPromises()
    expect(confirmSpy).not.toHaveBeenCalled()
    expect(deletes).toHaveLength(0)
    wrapper.unmount()
  })
})

/* ------------------------------------------------------------------ */
/* 8. 执行步骤 detail 展开 / 收起 / 截断 / 隐藏推理                         */
/* ------------------------------------------------------------------ */

function detailConversationMessages(): ChatMessage[] {
  return [
    userMessage('msg-u1', '排查华南 IOT 工单激增', 1),
    assistantMessage({
      message_id: 'msg-a1',
      seq: 2,
      content: '## 结论\n\n固件发布叠加新客上线。',
      meta: {
        trace: [
          {
            seq: 1,
            node: 'agent',
            layer: '工具',
            summary: 'query_metric → ok',
            detail: {
              iteration: 2,
              name: 'query_metric',
              arguments: { metric: 'ticket_count', region: '华南' },
              ok: true,
              reason: '查询成功',
              result_preview: '{"total":1280}',
              usage: { prompt_tokens: 800, completion_tokens: 200, total_tokens: 1000 },
            },
          },
          {
            seq: 2,
            node: 'agent',
            layer: '模型',
            summary: '第 2 轮模型调用，工具请求 1 个',
            detail: {
              iteration: 2,
              tool_call_count: 1,
              prompt_tokens: 800,
              completion_tokens: 200,
              reasoning: '隐藏推理内容不应展示',
              reasoning_content: '隐藏推理二不应展示',
              thinking: '思考过程不应展示',
            },
          },
          { seq: 3, node: 'router', layer: '路由', summary: '分类 attribution/overview', detail: {} },
          {
            seq: 4,
            node: 'agent',
            layer: '恢复',
            summary: '仅含隐藏推理的步骤',
            detail: { reasoning: '只有隐藏推理', thoughts: ['隐藏思考'] },
          },
        ],
      },
    }),
  ]
}

describe('ChatView · 步骤 detail 展开', () => {
  it('默认收起；有 detail 的步骤可展开/收起并显示可读字段与格式化值；隐藏推理与空 detail 不展示', async () => {
    const { wrapper } = await mountChat({ messages: detailConversationMessages() }, 'conv-1')

    await wrapper.find('.steps-toggle').trigger('click')
    // 既有层标签与摘要保持不变。
    expect(wrapper.findAll('.step-layer').map((node) => node.text())).toEqual([
      '工具',
      '模型',
      '路由',
      '恢复',
    ])
    expect(wrapper.findAll('.step-summary').map((node) => node.text())).toEqual([
      'query_metric → ok',
      '第 2 轮模型调用，工具请求 1 个',
      '分类 attribution/overview',
      '仅含隐藏推理的步骤',
    ])

    // 默认全部收起；仅前两步有可展开详情（空 detail / 仅隐藏推理无控件）。
    const toggles = wrapper.findAll('.step-detail-toggle')
    expect(toggles).toHaveLength(2)
    expect(toggles.map((node) => node.attributes('aria-expanded'))).toEqual(['false', 'false'])
    expect(wrapper.findAll('.step-detail')).toHaveLength(0)

    // 展开第 1 步：字段标签可读 + 值格式化。
    await wrapper.findAll('.step-detail-toggle')[0]!.trigger('click')
    expect(wrapper.findAll('.step-detail-toggle')[0]!.attributes('aria-expanded')).toBe('true')
    expect(wrapper.findAll('.step-detail')).toHaveLength(1)
    const first = wrapper.findAll('.step-detail')[0]!
    expect(first.findAll('.step-detail-label').map((node) => node.text())).toEqual([
      '轮次',
      '工具',
      '入参',
      '结果',
      '原因',
      '结果预览',
      '用量',
    ])
    const firstText = first.text()
    expect(firstText).toContain('query_metric')
    expect(firstText).toContain('"metric":"ticket_count"')
    expect(firstText).toContain('"region":"华南"')
    expect(firstText).toContain('成功')
    expect(firstText).toContain('查询成功')
    expect(firstText).toContain('{"total":1280}')
    expect(firstText).toContain('输入 tokens 800 · 输出 tokens 200 · 总 tokens 1000')

    // 再点一次收起。
    await wrapper.findAll('.step-detail-toggle')[0]!.trigger('click')
    expect(wrapper.findAll('.step-detail-toggle')[0]!.attributes('aria-expanded')).toBe('false')
    expect(wrapper.findAll('.step-detail')).toHaveLength(0)

    // 展开第 2 步：隐藏推理字段与内容不展示。
    await wrapper.findAll('.step-detail-toggle')[1]!.trigger('click')
    expect(wrapper.findAll('.step-detail-toggle')[1]!.attributes('aria-expanded')).toBe('true')
    const second = wrapper.findAll('.step-detail')[0]!
    expect(second.findAll('.step-detail-label').map((node) => node.text())).toEqual([
      '轮次',
      '工具调用数',
      '输入 tokens',
      '输出 tokens',
    ])
    const secondText = second.text()
    expect(secondText).toContain('输入 tokens')
    expect(secondText).toContain('800')
    expect(secondText).not.toContain('隐藏推理')
    expect(secondText).not.toContain('思考过程')
    expect(wrapper.text()).not.toContain('隐藏推理内容不应展示')
    expect(wrapper.text()).not.toContain('隐藏推理二不应展示')
    expect(wrapper.text()).not.toContain('思考过程不应展示')
    expect(wrapper.text()).not.toContain('只有隐藏推理')
    expect(wrapper.text()).not.toContain('隐藏思考')

    // 空 detail 与仅隐藏推理步骤不出现详情控件。
    expect(wrapper.findAll('.step-item')[2]!.find('.step-detail-toggle').exists()).toBe(false)
    expect(wrapper.findAll('.step-item')[3]!.find('.step-detail-toggle').exists()).toBe(false)
    wrapper.unmount()
  })

  it('长字符串与长对象值截断到约 700 字并提示已截断，字段标签保持可读', async () => {
    const longText = `预览开始-${'甲'.repeat(1200)}-预览结束`
    const longArgs = { sql: `SELECT ${'c'.repeat(1000)}`, note: '保留字段' }
    const messages = [
      userMessage('msg-u1', '查指标', 1),
      assistantMessage({
        message_id: 'msg-a1',
        seq: 2,
        content: '结论',
        meta: {
          trace: [
            {
              seq: 1,
              node: 'agent',
              layer: '工具',
              summary: 'query_database → ok',
              detail: {
                result_preview: longText,
                arguments: longArgs,
                reason: '长内容截断验证',
              },
            },
          ],
        },
      }),
    ]
    const { wrapper } = await mountChat({ messages }, 'conv-1')
    await wrapper.find('.steps-toggle').trigger('click')
    await wrapper.find('.step-detail-toggle').trigger('click')

    const detail = wrapper.find('.step-detail')
    expect(detail.findAll('.step-detail-label').map((node) => node.text())).toEqual([
      '结果预览',
      '入参',
      '原因',
    ])
    const values = detail.findAll('.step-detail-value').map((node) => node.text())
    expect(values).toHaveLength(3)
    const [preview, args, reason] = values

    // 字符串值：保留开头、截断到 700 字并标注原始长度。
    expect(preview!.startsWith('预览开始-')).toBe(true)
    expect(preview!.length).toBeLessThan(760)
    expect(preview!).toContain('…（已截断，共 1210 字）')
    expect(preview!).not.toContain('预览结束')

    // 对象值：JSON 序列化后同样截断，不会把上千字原文塞进 DOM。
    expect(args!.startsWith('{"sql":"SELECT ')).toBe(true)
    expect(args!.length).toBeLessThan(760)
    expect(args!).toContain('…（已截断，共 ')
    expect(args!).not.toContain('保留字段')

    // 短值完整展示。
    expect(reason).toBe('长内容截断验证')
    wrapper.unmount()
  })

  it('旧消息回放 step 事件时 detail 同样可展开，失败结果格式化可读', async () => {
    const oldMessage = assistantMessage({ message_id: 'msg-a1', content: '旧消息结论', meta: {} })
    const recovery: StreamRecovery = {
      events: [
        {
          event: 'step',
          payload: {
            message_id: 'msg-a1',
            conversation_id: 'conv-1',
            seq: 1,
            node: 'agent',
            layer: '工具',
            summary: '回放工具步骤',
            detail: {
              name: 'query_metric',
              arguments: { metric: 'ticket_count' },
              ok: false,
              reason: '上游超时',
            },
          },
        },
        {
          event: 'done',
          payload: {
            message_id: 'msg-a1',
            conversation_id: 'conv-1',
            seq: 2,
            status: 'done',
            message: oldMessage,
          },
        },
      ],
      last_seq: 2,
      active: false,
      terminal: true,
      message: oldMessage,
    }
    const { wrapper } = await mountChat(
      {
        messages: [userMessage('msg-u1', '旧问题', 1), oldMessage],
        events: { 'msg-a1': recovery },
      },
      'conv-1',
    )

    await wrapper.find('.steps-toggle').trigger('click')
    expect(wrapper.find('.step-detail-toggle').attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('.step-detail').exists()).toBe(false)
    await wrapper.find('.step-detail-toggle').trigger('click')
    const detail = wrapper.find('.step-detail')
    const text = detail.text()
    expect(text).toContain('query_metric')
    expect(text).toContain('"metric":"ticket_count"')
    expect(text).toContain('失败')
    expect(text).toContain('上游超时')
    expect(detail.findAll('.step-detail-label').map((node) => node.text())).toEqual([
      '工具',
      '入参',
      '结果',
      '原因',
    ])
    wrapper.unmount()
  })
})
