// @vitest-environment jsdom
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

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
    client: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
  }
})

import { ApiError, client } from '@/api/client'
import type {
  ExperienceAcceptanceResponse,
  ExperienceCard,
  ExperienceCardSummary,
  ExperienceCounts,
  ExperienceHistoryEvent,
  ExperienceRebuildResult,
  ExperienceUsageRecord,
} from '@/api/experience'

import ExperienceView from './ExperienceView.vue'

/* ------------------------------------------------------------------ */
/* 测试夹具                                                             */
/* ------------------------------------------------------------------ */

const PACK = { dataset_version: 'sentinelops_data_v2', as_of: '2026-09-30' }
const CATALOG = [
  { code: 'ACT_REMIND', name: '发送续约提醒' },
  { code: 'ACT_REVIEW', name: '复核合同条款' },
  { code: 'ACT_ESCALATE', name: '升级客户经理' },
  { code: 'ACT_REFUND', name: '发起赔付评估' },
]
const MECHANISMS = [
  { mechanism_id: 'MECH_A', title: '活动到期回落', current_status: 'draft', active_version: 1, draft_version: 2, latest_version: 2, data_insufficient: false },
  { mechanism_id: 'MECH_B', title: '固件发布叠加新客上线', current_status: 'active', active_version: 1, draft_version: null, latest_version: 1, data_insufficient: false },
  { mechanism_id: 'MECH_C', title: 'SLA 超期', current_status: 'disabled', active_version: null, draft_version: null, latest_version: 1, data_insufficient: true },
]
const BASE_COUNTS: ExperienceCounts = { draft: 1, active: 1, disabled: 1, archived: 1, total: 4 }

function catalogName(code: string): string {
  return CATALOG.find((item) => item.code === code)?.name || code
}

function draftSummary(): ExperienceCardSummary {
  return {
    id: 'MECH_A:v2',
    card_id: 'MECH_A',
    mechanism_id: 'MECH_A',
    title: '活动到期回落',
    applicable_scenario: '当活动结束后转化率异常回落时，先核对活动结束时间与线索来源。',
    version: 2,
    status: 'draft',
    recommended_actions: [
      { action_code: 'ACT_REMIND', action_name: '发送续约提醒', is_primary: true, reason: '单因样本成功率最高' },
    ],
    updated_at: '2026-12-21T10:00:00Z',
    published_at: null,
    source_case_count: 8,
    outcome_count: 40,
    data_insufficient: false,
    preferred_action_code: 'ACT_REMIND',
    preferred_action_name: '发送续约提醒',
    preferred_success_rate: 0.913,
    preferred_n_approved: 12,
  }
}

function activeSummary(): ExperienceCardSummary {
  return {
    id: 'MECH_B:v1',
    card_id: 'MECH_B',
    mechanism_id: 'MECH_B',
    title: '固件发布叠加新客上线',
    applicable_scenario: '当新客激活率在固件发布后异常下降时，先核对固件版本与激活路径。',
    version: 1,
    status: 'active',
    recommended_actions: [
      { action_code: 'ACT_REVIEW', action_name: '复核合同条款', is_primary: true, reason: '单因样本成功率最高' },
    ],
    updated_at: '2026-12-20T09:00:00Z',
    published_at: '2026-12-20T09:00:00Z',
    source_case_count: 8,
    outcome_count: 40,
    data_insufficient: false,
    preferred_action_code: 'ACT_REVIEW',
    preferred_action_name: '复核合同条款',
    preferred_success_rate: 0.8,
    preferred_n_approved: 10,
  }
}

function archivedSummary(): ExperienceCardSummary {
  return {
    id: 'MECH_A:v1',
    card_id: 'MECH_A',
    mechanism_id: 'MECH_A',
    title: '活动到期回落',
    applicable_scenario: '旧版适用场景：活动结束后转化回落。',
    version: 1,
    status: 'archived',
    recommended_actions: [
      { action_code: 'ACT_REMIND', action_name: '发送续约提醒', is_primary: true, reason: '旧版理由' },
    ],
    updated_at: '2026-12-19T09:00:00Z',
    published_at: '2026-12-19T09:00:00Z',
    source_case_count: 8,
    outcome_count: 40,
    data_insufficient: false,
    preferred_action_code: 'ACT_REMIND',
    preferred_action_name: '发送续约提醒',
    preferred_success_rate: 0.7,
    preferred_n_approved: 9,
  }
}

function disabledSummary(): ExperienceCardSummary {
  return {
    id: 'MECH_C:v1',
    card_id: 'MECH_C',
    mechanism_id: 'MECH_C',
    title: 'SLA 超期',
    applicable_scenario: '当 SLA 超期率异常上升时，先核对优先级与派单时间。',
    version: 1,
    status: 'disabled',
    recommended_actions: [],
    updated_at: '2026-12-18T09:00:00Z',
    published_at: '2026-12-18T09:00:00Z',
    source_case_count: 6,
    outcome_count: 30,
    data_insufficient: true,
    preferred_action_code: null,
    preferred_action_name: null,
    preferred_success_rate: null,
    preferred_n_approved: null,
  }
}

function historyFixture(): ExperienceHistoryEvent[] {
  return [
    { event_id: 3, action: 'edit', actor: 'operator', reason: '补充复核依据', from_status: 'draft', to_status: 'draft', from_version: 2, to_version: 2, created_at: '2026-12-21T10:00:00Z' },
    { event_id: 2, action: 'rebuild', actor: 'operator', reason: '', from_status: null, to_status: 'draft', from_version: null, to_version: 2, created_at: '2026-12-20T09:00:00Z' },
    { event_id: 1, action: 'publish', actor: 'operator', reason: '首次发布', from_status: 'draft', to_status: 'active', from_version: 1, to_version: 1, created_at: '2026-12-19T09:00:00Z' },
  ]
}

function usageFixture(): ExperienceUsageRecord[] {
  return [
    {
      usage_id: 2,
      card_id: 'MECH_A',
      version: 2,
      session_id: 'sess-001',
      turn_id: 3,
      trace_id: 'trace-abc',
      query: '活动结束后转化率下滑怎么排查',
      returned: true,
      disabled: false,
      source: 'online',
      created_at: '2026-12-21T11:00:00Z',
    },
  ]
}

function fullDetail(summary: ExperienceCardSummary): ExperienceCard {
  return {
    ...summary,
    recommended_actions: summary.recommended_actions ?? [],
    diagnosis_hints: ['先核对活动结束时间与线索来源', '检查是否存在区域集中'],
    precautions: ['数据来自 source 的 8 个案例，不能把来源 case_id 写进 evidence_refs。'],
    metric_ids: ['campaign_conversion'],
    action_stats: {
      min_approved: 5,
      single_cause: {
        n_cases: 5,
        n_outcomes: 25,
        n_actions: 2,
        preferred_action_code: 'ACT_REMIND',
        preferred_action_name: '发送续约提醒',
        data_insufficient: false,
        selection_rule: '仅从单因样本 n_approved ≥ 5 的候选中选择；双因样本不参与。',
        actions: [
          {
            action_code: 'ACT_REMIND',
            action_name: '发送续约提醒',
            n_trials: 15,
            n_not_approved: 3,
            n_approved: 12,
            n_approved_success: 11,
            success_rate: 0.9167,
            metric_recovery_rate: 0.9167,
            avg_recovery_days: 2.4,
            reopen_rate: 0.0833,
            avg_satisfaction_delta: 0.42,
            avg_cost: 12.5,
            insufficient_sample: false,
            eligible_for_preferred: true,
            rank: 1,
            is_preferred: true,
          },
          {
            action_code: 'ACT_ESCALATE',
            action_name: '升级客户经理',
            n_trials: 5,
            n_not_approved: 1,
            n_approved: 4,
            n_approved_success: 1,
            success_rate: 0.25,
            metric_recovery_rate: 0.25,
            avg_recovery_days: 5.5,
            reopen_rate: 0.25,
            avg_satisfaction_delta: -0.1,
            avg_cost: 60,
            insufficient_sample: true,
            eligible_for_preferred: false,
            rank: null,
            is_preferred: false,
          },
        ],
      },
      dual_cause: {
        n_cases: 3,
        n_outcomes: 15,
        n_actions: 1,
        cooccurrence: [{ mechanism_id: 'MECH_B', title: '固件发布叠加新客上线', count: 3 }],
        note: '双因样本按主因机制汇总，仅说明共现机制与联合覆盖，不标 preferred。',
        actions: [
          {
            action_code: 'ACT_REFUND',
            action_name: '发起赔付评估',
            n_trials: 5,
            n_not_approved: 0,
            n_approved: 5,
            n_approved_success: 3,
            success_rate: 0.6,
            metric_recovery_rate: 0.6,
            avg_recovery_days: 3.5,
            reopen_rate: 0.2,
            avg_satisfaction_delta: 0.2,
            avg_cost: 100,
            insufficient_sample: false,
          },
        ],
      },
      methodology: {
        denominator: '以 approved=true 的 trials 为分母',
        approved_false: 'approved=false 不计作动作失败，单列为未通过',
      },
    },
    sources: {
      dataset_version: 'sentinelops_data_v2',
      as_of: '2026-09-30',
      split: 'experience_source',
      case_count: 8,
      outcome_count: 40,
      single_cause_case_count: 5,
      dual_cause_case_count: 3,
      cases: [
        {
          case_id: 'CASE-101',
          metric_id: 'campaign_conversion',
          metric_name: '活动转化率',
          cause_count: 1,
          causes: [{ mechanism_id: 'MECH_A', label: '活动到期回落' }],
          scope: { region: '华东' },
          window_start: '2026-07-01',
          window_end: '2026-07-07',
          expected_actions: ['ACT_REMIND'],
        },
        {
          case_id: 'CASE-102',
          metric_id: 'campaign_conversion',
          metric_name: '活动转化率',
          cause_count: 2,
          causes: [
            { mechanism_id: 'MECH_A', label: '活动到期回落' },
            { mechanism_id: 'MECH_B', label: '固件发布叠加新客上线' },
          ],
          scope: { region: '华南' },
        },
      ],
      outcomes: [
        {
          outcome_id: 'OUT-001',
          case_id: 'CASE-101',
          action_code: 'ACT_REMIND',
          approved: true,
          success: true,
          metric_recovered: true,
          recovery_days: 2,
          reopened: false,
          satisfaction_delta: 0.5,
          cost: 10,
        },
        { outcome_id: 'OUT-002', case_id: 'CASE-101', action_code: 'ACT_REMIND', approved: false, success: false, recovery_days: null },
        { outcome_id: 'OUT-003', case_id: 'CASE-101', action_code: 'ACT_ESCALATE', approved: true, success: false, recovery_days: null },
      ],
    },
    content_hash: 'sha256:abc123',
    revision: 3,
    data_version: 'sentinelops_data_v2',
    as_of: '2026-09-30',
    source_case_count: 8,
    outcome_count: 40,
    created_by: 'operator',
    created_at: '2026-12-20T10:00:00Z',
    updated_at: '2026-12-21T10:00:00Z',
    published_by: null,
    published_at: null,
  }
}

function missingAcceptance(): ExperienceAcceptanceResponse {
  return {
    status: 'missing',
    summary: null,
    report_md: null,
    message: '尚未运行经验验收：未找到 eval/experience_summary.json 与 eval/experience_report.md。',
    artifacts: [],
  }
}

function skippedAcceptance(): ExperienceAcceptanceResponse {
  return {
    status: 'skipped',
    summary: {
      status: 'skipped',
      reason: '未配置模型 API Key',
      generated_at: '2026-12-21T12:00:00',
      dataset_version: 'sentinelops_data_v2',
      locked_cases: { n: 60 },
      arms: {},
      failure_samples: {},
    },
    report_md: '# 经验验收\n\n状态：skipped（未配置模型 API Key）',
    message: '本次经验验收已跳过（未配置模型 Key），未产生可报告的效果数字。',
    artifacts: ['eval/experience_summary.json', 'eval/experience_report.md'],
  }
}

function okAcceptance(): ExperienceAcceptanceResponse {
  const sample1 = {
    case_id: 'CASE-900',
    expected_mechanism_id: 'MECH_A',
    no_experience: {
      disposition: 'ATTRIBUTE',
      predicted_mechanism_id: 'MECH_A',
      primary_hit: true,
      evidence_sufficient: true,
      action_coverage: 0.5,
      stop_reason: 'final_answer',
    },
    with_experience: {
      disposition: 'CLARIFY',
      predicted_mechanism_id: null,
      primary_hit: false,
      evidence_sufficient: false,
      action_coverage: 0,
      stop_reason: 'clarify',
    },
  }
  const sample2 = {
    case_id: 'CASE-901',
    expected_mechanism_id: 'MECH_A',
    no_experience: { disposition: 'ABSTAIN', predicted_mechanism_id: null, primary_hit: false },
    with_experience: {
      disposition: 'ATTRIBUTE',
      predicted_mechanism_id: 'MECH_A',
      primary_hit: true,
      evidence_sufficient: true,
      action_coverage: 1,
    },
  }
  const sample3 = {
    case_id: 'CASE-902',
    expected_mechanism_id: 'MECH_B',
    no_experience: { disposition: 'ATTRIBUTE', predicted_mechanism_id: 'MECH_A', primary_hit: false },
    with_experience: { disposition: 'ATTRIBUTE', predicted_mechanism_id: 'MECH_A', primary_hit: false },
  }
  return {
    status: 'ok',
    summary: {
      status: 'ok',
      generated_at: '2026-12-21T12:00:00',
      dataset_version: 'sentinelops_data_v2',
      split: 'locked_test',
      locked_cases: { n: 60 },
      protocol: {
        model: 'deepseek-v4.1-flash',
        temperature: 1,
        max_iterations: 8,
        max_tool_calls: 16,
        token_budget: 120000,
        prompt_version: 'diagnose_v2',
      },
      active_cards: [
        { card_id: 'MECH_A', version: 2 },
        { card_id: 'MECH_B', version: 1 },
      ],
      arms: {
        no_experience: {
          n: 60,
          primary_hit_rate: 0.8,
          evidence_sufficient_rate: 0.5,
          action_coverage_rate: 0.4,
          avg_tokens: 12000,
          avg_tool_calls: 8.25,
        },
        with_experience: {
          n: 60,
          primary_hit_rate: 0.9,
          evidence_sufficient_rate: 0.65,
          action_coverage_rate: 0.55,
          avg_tokens: 15000,
          avg_tool_calls: 9,
        },
      },
      failure_samples: {
        counts: { no_experience_only: 3, with_experience_only: 2, both: 45, neither: 10 },
        samples: {
          no_experience_only: [sample1],
          with_experience_only: [sample2],
          both: [],
          neither: [sample3],
        },
      },
      denominator: 'all locked_test cases (60)',
      duration_seconds: 123.4,
    },
    report_md: '# 有/无经验对照\n\n- 结果仅供演示与回归参考',
    message: '经验验收已完成：60 条 locked_test，两臂各一次固定运行。',
    artifacts: ['eval/experience_summary.json', 'eval/experience_report.md'],
  }
}

interface MockState {
  summaries: ExperienceCardSummary[]
  details: Record<string, ExperienceCard>
  counts: ExperienceCounts
  acceptance: ExperienceAcceptanceResponse
  listCalls: string[]
  detailCalls: string[]
  postCalls: Array<{ url: string; body: unknown }>
  patchCalls: Array<{ url: string; body: unknown }>
}

let state: MockState

function buildState(): MockState {
  const summaries = [draftSummary(), activeSummary(), archivedSummary(), disabledSummary()]
  const details: Record<string, ExperienceCard> = {}
  for (const summary of summaries) details[summary.id] = fullDetail(summary)
  return {
    summaries,
    details,
    counts: { ...BASE_COUNTS },
    acceptance: missingAcceptance(),
    listCalls: [],
    detailCalls: [],
    postCalls: [],
    patchCalls: [],
  }
}

beforeEach(() => {
  state = buildState()
  vi.mocked(client.get).mockReset()
  vi.mocked(client.post).mockReset()
  vi.mocked(client.patch).mockReset()

  vi.mocked(client.get).mockImplementation(async (url: string) => {
    if (url === '/api/v1/experience/acceptance') return state.acceptance
    if (url === '/api/v1/experience/cards' || url.startsWith('/api/v1/experience/cards?')) {
      state.listCalls.push(url)
      const query = url.includes('?') ? new URLSearchParams(url.split('?')[1]).get('status') : null
      const items = query ? state.summaries.filter((item) => item.status === query) : state.summaries
      return {
        items,
        counts: { ...state.counts },
        mechanisms: MECHANISMS,
        action_catalog: CATALOG,
        pack: PACK,
      }
    }
    const match = url.match(/^\/api\/v1\/experience\/cards\/(.+)$/)
    if (match) {
      const id = decodeURIComponent(match[1]!)
      state.detailCalls.push(id)
      const card = state.details[id]
      if (!card) {
        throw new ApiError(404, {
          reason: 'EXPERIENCE_CARD_NOT_FOUND',
          message: `经验卡版本不存在：${id}`,
          retryable: false,
          trace_id: 'trace-test',
        })
      }
      return { card, history: historyFixture(), usage: usageFixture(), action_catalog: CATALOG }
    }
    throw new Error(`unexpected GET ${url}`)
  })

  vi.mocked(client.post).mockImplementation(async (url: string, body?: unknown) => {
    state.postCalls.push({ url, body })
    const match = url.match(/^\/api\/v1\/experience\/cards\/(.+)\/(publish|disable|rollback)$/)
    if (match) {
      const id = decodeURIComponent(match[1]!)
      const action = match[2]
      const current = state.details[id]
      if (!current) throw new Error(`missing card ${id}`)
      const nextStatus = action === 'publish' ? 'active' : action === 'disable' ? 'disabled' : 'active'
      const updated: ExperienceCard = { ...current, status: nextStatus }
      state.details[id] = updated
      state.summaries = state.summaries.map((item) =>
        item.id === id ? { ...item, status: nextStatus } : item,
      )
      return { card: updated }
    }
    throw new Error(`unexpected POST ${url}`)
  })

  vi.mocked(client.patch).mockImplementation(async (url: string, body?: unknown) => {
    state.patchCalls.push({ url, body })
    const id = decodeURIComponent(url.split('/').pop() || '')
    const current = state.details[id]
    if (!current) throw new Error(`missing card ${id}`)
    const payload = body as {
      patch?: {
        applicable_scenario?: string
        diagnosis_hints?: string[]
        recommended_actions?: Array<{ action_code: string; is_primary?: boolean; reason?: string }>
        precautions?: string[]
      }
      reason?: string
    }
    const patch = payload.patch ?? {}
    const updated: ExperienceCard = {
      ...current,
      applicable_scenario:
        typeof patch.applicable_scenario === 'string' ? patch.applicable_scenario : current.applicable_scenario,
      diagnosis_hints: Array.isArray(patch.diagnosis_hints) ? patch.diagnosis_hints : current.diagnosis_hints,
      precautions: Array.isArray(patch.precautions) ? patch.precautions : current.precautions,
      recommended_actions: Array.isArray(patch.recommended_actions)
        ? patch.recommended_actions.map((action) => ({
            action_code: action.action_code,
            action_name: catalogName(action.action_code),
            is_primary: action.is_primary === true,
            reason: action.reason ?? '',
          }))
        : current.recommended_actions,
      revision: (current.revision ?? 1) + 1,
      updated_at: '2026-12-21T12:00:00Z',
    }
    state.details[id] = updated
    state.summaries = state.summaries.map((item) =>
      item.id === id
        ? {
            ...item,
            applicable_scenario: updated.applicable_scenario,
            recommended_actions: updated.recommended_actions,
            updated_at: updated.updated_at,
          }
        : item,
    )
    return { card: updated, action: 'edit' }
  })
})

function mountView(): VueWrapper {
  return mount(ExperienceView, { global: { stubs: { teleport: true } } })
}

async function openRow(wrapper: VueWrapper, text: string, statusLabelText?: string): Promise<void> {
  const row = wrapper
    .findAll('tbody tr.so-table__row--clickable')
    .find((item) => item.text().includes(text) && (!statusLabelText || item.text().includes(statusLabelText)))
  expect(row, `未找到列表行：${text}`).toBeTruthy()
  await row!.trigger('click')
  await flushPromises()
}

function clickButton(scope: { findAll: (selector: string) => any[] }, label: string): any {
  const button = scope.findAll('button').find((item: any) => item.text().includes(label))
  expect(button, `未找到按钮：${label}`).toBeTruthy()
  return button
}

/* ------------------------------------------------------------------ */
/* 测试                                                                 */
/* ------------------------------------------------------------------ */

describe('经验回流页', () => {
  it('展示合成数据标识、状态计数与首选动作，未运行验收不放假数字', async () => {
    const wrapper = mountView()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('经验回流')
    expect(text).toContain('重新生成草稿')
    expect(text).toContain('合成数据 · 受控基准')
    expect(text).toContain('sentinelops_data_v2')
    expect(text).toContain('截至 2026-09-30')

    // 业务状态卡：草稿 / 已发布 / 已停用 / 最近验收
    const stats = wrapper.findAll('.stat-card')
    expect(stats).toHaveLength(4)
    expect(stats[0]!.text()).toContain('待审核草稿')
    expect(stats[0]!.find('.stat-value').text()).toBe('1')
    expect(stats[1]!.text()).toContain('已发布')
    expect(stats[1]!.find('.stat-value').text()).toBe('1')
    expect(stats[2]!.text()).toContain('已停用')
    expect(stats[2]!.find('.stat-value').text()).toBe('1')
    expect(stats[3]!.text()).toContain('最近验收')
    expect(stats[3]!.text()).toContain('暂无验收')

    // 状态筛选按钮：全部/待审核/已发布/历史/已停用
    expect(wrapper.findAll('.filter-btn').map((button) => button.text().replace(/\s+/g, ''))).toEqual([
      '全部4',
      '待审核1',
      '已发布1',
      '历史1',
      '已停用1',
    ])

    // 列表：机制、场景、首选动作 + 成功率、来源、状态；无样本显示数据不足
    const rows = wrapper.findAll('tbody tr.so-table__row--clickable')
    expect(rows).toHaveLength(4)
    const draftRow = rows.find((row) => row.text().includes('待审核'))!
    expect(draftRow.text()).toContain('活动到期回落')
    expect(draftRow.text()).toContain('MECH_A · v2')
    expect(draftRow.text()).toContain('当活动结束后转化率异常回落时')
    expect(draftRow.text()).toContain('发送续约提醒')
    expect(draftRow.text()).toContain('成功率 91.3%')
    expect(draftRow.text()).toContain('8 例 · 40 条 outcome')
    const disabledRow = rows.find((row) => row.text().includes('SLA 超期'))!
    expect(disabledRow.text()).toContain('数据不足')
    expect(disabledRow.text()).toContain('已停用')

    // 验收 missing：显示暂无验收 / 未运行与原因，不渲染指标表与假数字
    expect(text).toContain('暂无验收')
    expect(text).toContain('未运行')
    expect(text).toContain('尚未运行经验验收：未找到 eval/experience_summary.json')
    expect(wrapper.find('.acceptance-table').exists()).toBe(false)
    const acceptancePanel = wrapper.findAll('.panel')[1]!.text()
    expect(acceptancePanel).toContain('暂无验收结果（未运行）')
    expect(acceptancePanel).not.toContain('80.0%')
    expect(acceptancePanel).not.toContain('主机制命中率')
    expect(acceptancePanel).not.toContain('平均 token / 工具调用')

    expect(state.listCalls).toEqual(['/api/v1/experience/cards'])
    expect(state.detailCalls).toEqual([])
    wrapper.unmount()
  })

  it('验收 ok：两列四指标、运行信息、卡版本与失败样例可展开', async () => {
    state.acceptance = okAcceptance()
    const wrapper = mountView()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('已完成')
    expect(text).toContain('运行时间 2026-12-21 12:00:00')
    expect(text).toContain('locked n 60')
    expect(text).toContain('数据版本 sentinelops_data_v2')
    expect(text).toContain('2 张已发布卡（v1 × 1、v2 × 1）')
    expect(text).toContain('固定口径：模型 deepseek-v4.1-flash')
    expect(text).toContain('max_iterations 8')
    expect(text).toContain('经验验收已完成：60 条 locked_test')

    // 两列四指标
    const headers = wrapper.findAll('.acceptance-table thead th').map((th) => th.text())
    expect(headers).toEqual(['指标', '无经验（n=60）', '有经验（n=60）'])
    const rows = wrapper.findAll('.acceptance-table tbody tr')
    expect(rows).toHaveLength(4)
    expect(rows[0]!.findAll('td').map((td) => td.text())).toEqual([
      '主机制命中率 · top-1',
      '80.0%',
      '90.0%',
    ])
    expect(rows[1]!.findAll('td').map((td) => td.text())).toEqual([
      '证据充分集覆盖率',
      '50.0%',
      '65.0%',
    ])
    expect(rows[2]!.findAll('td').map((td) => td.text())).toEqual([
      '动作命中率 · coverage 宏平均',
      '40.0%',
      '55.0%',
    ])
    expect(rows[3]!.findAll('td').map((td) => td.text())).toEqual([
      '平均 token / 工具调用 · 越低越好',
      '12000 token / 8.25 次',
      '15000 token / 9 次',
    ])

    // 失败样例：四桶均可展开；样例含两臂详情，不编造
    const buckets = wrapper.findAll('details.failure-bucket')
    expect(buckets).toHaveLength(4)
    expect(buckets[0]!.attributes('open')).toBeUndefined()
    expect(buckets[0]!.find('summary').text()).toContain('无经验命中、有经验未命中')
    expect(buckets[0]!.find('summary').text()).toContain('3 条')
    expect(buckets[0]!.find('summary').text()).toContain('展示 1 条')
    expect(buckets[1]!.find('summary').text()).toContain('有经验命中、无经验未命中')
    expect(buckets[2]!.find('summary').text()).toContain('两臂都命中')
    expect(buckets[2]!.text()).toContain('本桶仅记录计数，没有样例明细')
    expect(buckets[3]!.find('summary').text()).toContain('两臂都未命中')

    const sampleText = buckets[0]!.find('.sample-card').text()
    expect(sampleText).toContain('CASE-900')
    expect(sampleText).toContain('期望机制 MECH_A')
    expect(sampleText).toContain('处置 ATTRIBUTE')
    expect(sampleText).toContain('预测 MECH_A')
    expect(sampleText).toContain('证据充分 是')
    expect(sampleText).toContain('动作覆盖 50.0%')
    expect(sampleText).toContain('CLARIFY')
    expect(sampleText).toContain('未命中')
    const arms = buckets[0]!.findAll('.sample-arm')
    expect(arms).toHaveLength(2)
    expect(arms[0]!.text()).toContain('无经验')
    expect(arms[0]!.text()).toContain('命中')
    expect(arms[1]!.text()).toContain('有经验')
    expect(arms[1]!.text()).toContain('未命中')

    // 原始摘要仅折叠在技术详情
    expect(text).toContain('验收口径与原始摘要')
    expect(wrapper.find('.acceptance-table').exists()).toBe(true)
    wrapper.unmount()
  })

  it('验收 skipped：显示已跳过 / 未运行原因与产物元数据，不出现指标表', async () => {
    state.acceptance = skippedAcceptance()
    const wrapper = mountView()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('已跳过')
    expect(text).toContain('本次验收已跳过（未运行）')
    expect(text).toContain('本次经验验收已跳过（未配置模型 Key），未产生可报告的效果数字。')
    expect(text).toContain('未运行真实模型调用，不展示任何效果数字')
    expect(text).toContain('locked n')
    expect(text).toContain('数据版本')
    expect(text).toContain('eval/experience_summary.json')
    expect(text).toContain('查看验收报告（report_md）')
    expect(wrapper.find('.acceptance-table').exists()).toBe(false)
    const acceptancePanel = wrapper.findAll('.panel')[1]!.text()
    expect(acceptancePanel).not.toContain('80.0%')
    expect(acceptancePanel).not.toContain('主机制命中率')
    wrapper.unmount()
  })

  it('验收 failed：显示失败状态与原因，不显示指标表', async () => {
    state.acceptance = {
      status: 'failed',
      summary: { status: 'failed', reason: 'runner 异常退出', generated_at: '2026-12-21T12:00:00' },
      report_md: null,
      message: '验收运行失败：runner 异常退出，请查看服务端日志。',
      artifacts: [],
    }
    const wrapper = mountView()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('验收失败')
    const empty = wrapper.find('.acceptance-empty')
    expect(empty.exists()).toBe(true)
    expect(empty.text()).toContain('验收运行失败')
    expect(empty.text()).toContain('验收运行失败：runner 异常退出，请查看服务端日志。')
    expect(wrapper.find('.acceptance-table').exists()).toBe(false)
    expect(wrapper.findAll('.panel')[1]!.text()).not.toContain('80.0%')
    wrapper.unmount()
  })

  it('点击列表行打开抽屉：展示完整卡、单双因统计、来源、历史与使用 trace', async () => {
    const wrapper = mountView()
    await flushPromises()

    await openRow(wrapper, '活动到期回落', '待审核')
    expect(state.detailCalls).toEqual(['MECH_A:v2'])

    const drawer = wrapper.find('.drawer')
    expect(drawer.exists()).toBe(true)
    const text = drawer.text()
    expect(text).toContain('活动到期回落')
    expect(text).toContain('MECH_A · v2 · 待审核')
    expect(text).toContain('待审核草稿：可编辑后发布')
    expect(text).toContain('当活动结束后转化率异常回落时')
    expect(text).toContain('先核对活动结束时间与线索来源')
    expect(text).toContain('发送续约提醒')
    expect(text).toContain('单因样本成功率最高')
    expect(text).toContain('不能把来源 case_id 写进 evidence_refs')

    // 动作统计：单因/双因、样本不足、成功率、共现
    expect(text).toContain('动作统计（单因 / 双因分层）')
    expect(text).toContain('单因首选：发送续约提醒')
    expect(text).toContain('ACT_ESCALATE')
    expect(text).toContain('样本不足')
    expect(text).toContain('91.7%')
    expect(text).toContain('25.0%')
    expect(text).toContain('2.4 天')
    expect(text).toContain('+0.42')
    expect(text).toContain('双因样本按主因机制汇总')
    expect(text).toContain('固件发布叠加新客上线（MECH_B）× 3')

    // 来源案例与 outcomes 摘要
    expect(text).toContain('来源案例与 outcomes')
    expect(text).toContain('共 8 个来源案例 · 40 条 outcomes')
    expect(text).toContain('（单因 5 · 双因 3）')
    expect(text).toContain('CASE-101')
    expect(text).toContain('CASE-102')
    expect(text).toContain('活动转化率')
    expect(text).toContain('原因：活动到期回落')
    expect(text).toContain('范围：大区 华东')
    expect(text).toContain('共 3 条 · 审批通过 2 · 审批未通过 1 · 成功 1')
    const outcomeDetails = drawer.find('details.outcomes-details')
    expect(outcomeDetails.exists()).toBe(true)
    expect(outcomeDetails.text()).toContain('OUT-001')
    expect(outcomeDetails.text()).toContain('2 天')

    // 操作历史与最近使用 trace / usage
    expect(text).toContain('操作历史')
    expect(text).toContain('补充复核依据')
    expect(text).toContain('首次发布')
    expect(text).toContain('重新生成')
    expect(text).toContain('待审核 v2 → 待审核 v2')
    expect(text).toContain('最近使用')
    expect(text).toContain('本版本最近 1 条 trace / usage')
    expect(text).toContain('sess-001')
    expect(text).toContain('trace-abc')
    expect(text).toContain('活动结束后转化率下滑怎么排查')
    expect(text).toContain('已返回')
    expect(text).toContain('sha256:abc123')

    // draft 状态操作：编辑 + 发布，不出现停用/回滚
    const actionBar = drawer.find('.action-bar')
    expect(actionBar.findAll('button').map((button) => button.text())).toEqual(['编辑', '发布 v2'])
    wrapper.unmount()
  })

  it('按状态显示操作按钮：active 可编辑/停用，archived/disabled 只读且仅可回滚', async () => {
    const wrapper = mountView()
    await flushPromises()

    // active：编辑 + 停用；编辑会提示生成新草稿
    await openRow(wrapper, '固件发布叠加新客上线', '已发布')
    let drawer = wrapper.find('.drawer')
    expect(drawer.find('.action-bar').findAll('button').map((button) => button.text())).toEqual(['编辑', '停用'])
    expect(drawer.text()).toContain('编辑保存会生成新草稿')
    await clickButton(drawer.find('.action-bar'), '编辑').trigger('click')
    await flushPromises()
    drawer = wrapper.find('.drawer')
    expect(drawer.find('.edit-form').text()).toContain('当前为已发布版本：保存将生成新草稿')
    expect(drawer.find('.edit-form button[type="submit"]').text()).toBe('保存并生成新草稿')
    await clickButton(drawer.find('.edit-form'), '取消').trigger('click')
    await flushPromises()

    // 关闭抽屉后打开 archived：只读，仅可回滚
    await wrapper.find('.drawer__close').trigger('click')
    await flushPromises()
    expect(wrapper.find('.drawer').exists()).toBe(false)
    await openRow(wrapper, '旧版适用场景', '历史')
    drawer = wrapper.find('.drawer')
    expect(drawer.find('.action-bar').findAll('button').map((button) => button.text())).toEqual(['回滚到 v1'])
    expect(drawer.text()).toContain('历史版本：只读，不可编辑、发布或停用')
    expect(drawer.find('.edit-form').exists()).toBe(false)

    // 关闭后打开 disabled：只读，仅可回滚
    await wrapper.find('.drawer__close').trigger('click')
    await flushPromises()
    await openRow(wrapper, 'SLA 超期', '已停用')
    drawer = wrapper.find('.drawer')
    expect(drawer.find('.action-bar').findAll('button').map((button) => button.text())).toEqual(['回滚到 v1'])
    expect(drawer.text()).toContain('已停用：Agent 不再检索；只读，可回滚重新启用')
    expect(drawer.find('.edit-form').exists()).toBe(false)
    wrapper.unmount()
  })

  it('编辑草稿：修改场景/提示/注意事项、新增推荐动作并设唯一首选，PATCH 后刷新', async () => {
    const wrapper = mountView()
    await flushPromises()
    await openRow(wrapper, '活动到期回落', '待审核')

    await clickButton(wrapper.find('.drawer .action-bar'), '编辑').trigger('click')
    await flushPromises()
    expect(wrapper.find('form.edit-form').exists()).toBe(true)

    // 每次 setValue 后视图片段可能重渲染，统一重新查询当前表单，避免持到旧节点。
    let form = wrapper.find('form.edit-form')
    expect(form.findAll('textarea')).toHaveLength(4)
    await form.findAll('textarea')[0]!.setValue('新的适用场景：活动结束后转化率下滑。')
    form = wrapper.find('form.edit-form')
    await form.findAll('textarea')[1]!.setValue('提示一\n提示二\n\n提示三')
    form = wrapper.find('form.edit-form')
    await form.findAll('textarea')[2]!.setValue('注意一\n注意二')
    form = wrapper.find('form.edit-form')
    await form.findAll('textarea')[3]!.setValue('人工补充理由')

    await clickButton(wrapper.find('form.edit-form'), '添加推荐动作').trigger('click')
    await flushPromises()
    form = wrapper.find('form.edit-form')
    const selects = form.findAll('select')
    expect(selects).toHaveLength(2)
    await selects[1]!.setValue('ACT_ESCALATE')
    form = wrapper.find('form.edit-form')
    const radios = form.findAll('input[type="radio"]')
    expect(radios).toHaveLength(2)
    await radios[1]!.setValue(true)
    form = wrapper.find('form.edit-form')
    await form.find('input.so-input').setValue('运营复核后调整')
    form = wrapper.find('form.edit-form')

    await form.trigger('submit')
    await flushPromises()

    expect(state.patchCalls).toHaveLength(1)
    expect(state.patchCalls[0]!.url).toBe('/api/v1/experience/cards/MECH_A%3Av2')
    expect(state.patchCalls[0]!.body).toEqual({
      patch: {
        applicable_scenario: '新的适用场景：活动结束后转化率下滑。',
        diagnosis_hints: ['提示一', '提示二', '提示三'],
        recommended_actions: [
          { action_code: 'ACT_REMIND', is_primary: false, reason: '人工补充理由' },
          { action_code: 'ACT_ESCALATE', is_primary: true, reason: '' },
        ],
        precautions: ['注意一', '注意二'],
      },
      reason: '运营复核后调整',
    })

    // 保存后刷新列表与详情
    expect(state.listCalls).toHaveLength(2)
    expect(state.detailCalls.filter((id) => id === 'MECH_A:v2')).toHaveLength(2)
    expect(wrapper.find('form.edit-form').exists()).toBe(false)
    const drawerText = wrapper.find('.drawer').text()
    expect(drawerText).toContain('新的适用场景：活动结束后转化率下滑。')
    expect(drawerText).toContain('升级客户经理')
    expect(drawerText).toContain('提示三')
    // 列表也已刷新
    expect(wrapper.find('tbody tr.so-table__row--clickable').text()).toContain('新的适用场景')
    wrapper.unmount()
  })

  it('编辑 active 遇到 409 EXPERIENCE_DRAFT_EXISTS：保留表单并提示“已有待审核草稿，请先处理”', async () => {
    const wrapper = mountView()
    await flushPromises()
    await openRow(wrapper, '固件发布叠加新客上线', '已发布')
    await clickButton(wrapper.find('.drawer .action-bar'), '编辑').trigger('click')
    await flushPromises()

    vi.mocked(client.patch).mockImplementationOnce(async (url: string, body?: unknown) => {
      state.patchCalls.push({ url, body })
      throw new ApiError(409, {
        reason: 'EXPERIENCE_DRAFT_EXISTS',
        message: '该机制已有待审核草稿，请先处理现有草稿',
        retryable: false,
        trace_id: 'trace-409',
      })
    })
    let form = wrapper.find('form.edit-form')
    await form.findAll('textarea')[0]!.setValue('修改后的适用场景')
    form = wrapper.find('form.edit-form')
    await form.trigger('submit')
    await flushPromises()

    expect(state.patchCalls).toHaveLength(1)
    expect(state.patchCalls[0]!.url).toBe('/api/v1/experience/cards/MECH_B%3Av1')
    const errorLine = wrapper.find('form.edit-form .so-error-line')
    expect(errorLine.exists()).toBe(true)
    expect(errorLine.text()).toContain('已有待审核草稿，请先处理')
    expect(wrapper.find('form.edit-form').exists()).toBe(true)
    expect(wrapper.find('form.edit-form button[type="submit"]').text()).toBe('保存并生成新草稿')
    // 409 后刷新列表计数，方便处理待审核草稿
    expect(state.listCalls).toHaveLength(2)
    expect(wrapper.find('.drawer').text()).not.toContain('该机制已有待审核草稿，请先处理现有草稿')
    wrapper.unmount()
  })

  it('编辑 active 保存成功：切到后端生成的新草稿版本并刷新', async () => {
    const wrapper = mountView()
    await flushPromises()
    await openRow(wrapper, '固件发布叠加新客上线', '已发布')
    await clickButton(wrapper.find('.drawer .action-bar'), '编辑').trigger('click')
    await flushPromises()

    vi.mocked(client.patch).mockImplementation(async (url: string, body?: unknown) => {
      state.patchCalls.push({ url, body })
      const current = state.details['MECH_B:v1']!
      const next: ExperienceCard = {
        ...current,
        id: 'MECH_B:v2',
        version: 2,
        status: 'draft',
        revision: 1,
        applicable_scenario: '新版适用场景：先核对固件版本。',
        updated_at: '2026-12-21T12:30:00Z',
        published_at: null,
        published_by: null,
      }
      state.details['MECH_B:v2'] = next
      state.summaries = [
        ...state.summaries,
        { ...activeSummary(), id: 'MECH_B:v2', version: 2, status: 'draft', applicable_scenario: next.applicable_scenario },
      ]
      return { card: next, action: 'edit' }
    })

    let form = wrapper.find('form.edit-form')
    await form.findAll('textarea')[0]!.setValue('新版适用场景：先核对固件版本。')
    form = wrapper.find('form.edit-form')
    await form.trigger('submit')
    await flushPromises()

    expect(state.patchCalls[0]!.url).toBe('/api/v1/experience/cards/MECH_B%3Av1')
    expect(state.detailCalls).toContain('MECH_B:v2')
    expect(wrapper.find('form.edit-form').exists()).toBe(false)
    const drawer = wrapper.find('.drawer')
    expect(drawer.text()).toContain('MECH_B · v2 · 待审核')
    expect(drawer.text()).toContain('新版适用场景：先核对固件版本。')
    expect(drawer.find('.action-bar').findAll('button').map((button) => button.text())).toEqual([
      '编辑',
      '发布 v2',
    ])
    wrapper.unmount()
  })

  it('发布 draft：理由必填，提交带 version/reason 的 publish 请求后刷新', async () => {
    const wrapper = mountView()
    await flushPromises()
    await openRow(wrapper, '活动到期回落', '待审核')

    await clickButton(wrapper.find('.drawer .action-bar'), '发布 v2').trigger('click')
    await flushPromises()
    let form = wrapper.find('form.action-form')
    expect(form.exists()).toBe(true)
    expect(form.text()).toContain('发布 v2')
    expect(form.text()).toContain('旧的有效版本会自动归档')
    expect(form.find('button[type="submit"]').attributes('disabled')).toBeDefined()
    await form.find('textarea').setValue('核对来源与动作统计后发布')
    form = wrapper.find('form.action-form')
    expect(form.find('button[type="submit"]').attributes('disabled')).toBeUndefined()

    await form.trigger('submit')
    await flushPromises()

    expect(state.postCalls).toHaveLength(1)
    expect(state.postCalls[0]!.url).toBe('/api/v1/experience/cards/MECH_A%3Av2/publish')
    expect(state.postCalls[0]!.body).toEqual({ version: 2, reason: '核对来源与动作统计后发布' })
    // 发布后刷新列表与详情，卡片变为已发布
    expect(state.listCalls).toHaveLength(2)
    expect(wrapper.find('form.action-form').exists()).toBe(false)
    const drawer = wrapper.find('.drawer')
    expect(drawer.text()).toContain('已发布版本：Agent 可检索')
    expect(drawer.find('.action-bar').findAll('button').map((button) => button.text())).toEqual(['编辑', '停用'])
    wrapper.unmount()
  })

  it('停用 active、回滚 archived：理由要求与对应 POST 请求', async () => {
    const wrapper = mountView()
    await flushPromises()

    // 停用 active：理由必填
    await openRow(wrapper, '固件发布叠加新客上线', '已发布')
    await clickButton(wrapper.find('.drawer .action-bar'), '停用').trigger('click')
    await flushPromises()
    let form = wrapper.find('form.action-form')
    expect(form.text()).toContain('停用 v1')
    expect(form.text()).toContain('Agent 不再检索此版本')
    expect(form.find('button[type="submit"]').attributes('disabled')).toBeDefined()
    await form.find('textarea').setValue('动作口径需重新核对')
    form = wrapper.find('form.action-form')
    expect(form.find('button[type="submit"]').attributes('disabled')).toBeUndefined()
    await form.trigger('submit')
    await flushPromises()
    expect(state.postCalls[0]!.url).toBe('/api/v1/experience/cards/MECH_B%3Av1/disable')
    expect(state.postCalls[0]!.body).toEqual({ reason: '动作口径需重新核对' })
    expect(wrapper.find('.drawer').text()).toContain('已停用：Agent 不再检索')
    expect(wrapper.find('.drawer .action-bar').findAll('button').map((button) => button.text())).toEqual([
      '回滚到 v1',
    ])

    // 回滚 archived：理由可选，可留空提交
    await wrapper.find('.drawer__close').trigger('click')
    await flushPromises()
    await openRow(wrapper, '旧版适用场景', '历史')
    await clickButton(wrapper.find('.drawer .action-bar'), '回滚到 v1').trigger('click')
    await flushPromises()
    form = wrapper.find('form.action-form')
    expect(form.text()).toContain('回滚到 v1')
    expect(form.text()).toContain('回滚不修改历史内容')
    expect(form.find('button[type="submit"]').attributes('disabled')).toBeUndefined()
    await form.trigger('submit')
    await flushPromises()
    expect(state.postCalls[1]!.url).toBe('/api/v1/experience/cards/MECH_A%3Av1/rollback')
    expect(state.postCalls[1]!.body).toEqual({ reason: '' })
    const drawerText = wrapper.find('.drawer').text()
    expect(drawerText).toContain('已发布版本：Agent 可检索')
    expect(wrapper.find('.drawer .action-bar').findAll('button').map((button) => button.text())).toEqual([
      '编辑',
      '停用',
    ])
    wrapper.unmount()
  })

  it('重新生成草稿：调用 POST rebuild，显示 created/skipped/unchanged 并刷新列表', async () => {
    const rebuildResult: ExperienceRebuildResult = {
      created: [
        { id: 'MECH_D:v1', mechanism_id: 'MECH_D', version: 1, status: 'draft', reason: 'new' },
        { id: 'MECH_E:v1', mechanism_id: 'MECH_E', version: 1, status: 'draft', reason: 'content_changed' },
      ],
      skipped: [{ id: 'MECH_A:v2', mechanism_id: 'MECH_A', version: 2, status: 'draft', reason: 'draft_exists' }],
      unchanged: [{ id: 'MECH_B:v1', mechanism_id: 'MECH_B', version: 1, status: 'active', reason: 'content_unchanged' }],
    }
    vi.mocked(client.post).mockImplementation(async (url: string, body?: unknown) => {
      state.postCalls.push({ url, body })
      if (url !== '/api/v1/experience/rebuild') throw new Error(`unexpected POST ${url}`)
      state.counts = { draft: 3, active: 1, disabled: 1, archived: 1, total: 6 }
      state.summaries = [
        ...state.summaries,
        {
          ...draftSummary(),
          id: 'MECH_D:v1',
          card_id: 'MECH_D',
          mechanism_id: 'MECH_D',
          title: '新增机制D',
          version: 1,
        },
        {
          ...draftSummary(),
          id: 'MECH_E:v1',
          card_id: 'MECH_E',
          mechanism_id: 'MECH_E',
          title: '新增机制E',
          version: 1,
        },
      ]
      return rebuildResult
    })

    const wrapper = mountView()
    await flushPromises()
    expect(state.listCalls).toHaveLength(1)

    await clickButton(wrapper.find('.page-header__actions'), '重新生成草稿').trigger('click')
    await flushPromises()

    expect(state.postCalls).toEqual([{ url: '/api/v1/experience/rebuild', body: {} }])
    const text = wrapper.text()
    expect(text).toContain('重新生成完成')
    expect(text).toContain('created 2')
    expect(text).toContain('skipped 1')
    expect(text).toContain('unchanged 1')
    // 明细可展开：reason 中文映射
    const notice = wrapper.find('.notice')
    expect(notice.text()).toContain('查看 created / skipped / unchanged 明细（4 条）')
    expect(notice.text()).toContain('新增草稿')
    expect(notice.text()).toContain('已有待审核草稿')
    expect(notice.text()).toContain('内容未变化')
    expect(notice.text()).toContain('MECH_D:v1')
    // 列表刷新并带上新计数
    expect(state.listCalls).toHaveLength(2)
    expect(state.listCalls[1]).toBe('/api/v1/experience/cards')
    expect(wrapper.findAll('tbody tr.so-table__row--clickable')).toHaveLength(6)
    expect(wrapper.findAll('.stat-card')[0]!.find('.stat-value').text()).toBe('3')
    expect(
      wrapper
        .findAll('tbody tr.so-table__row--clickable')
        .map((row) => row.text())
        .join('|'),
    ).toContain('新增机制D')
    wrapper.unmount()
  })

  it('状态筛选：点击“已发布”按 status=active 请求并更新列表，计数保持全局', async () => {
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.findAll('tbody tr.so-table__row--clickable')).toHaveLength(4)

    await clickButton(wrapper.find('.filter-group'), '已发布').trigger('click')
    await flushPromises()

    expect(state.listCalls).toEqual([
      '/api/v1/experience/cards',
      '/api/v1/experience/cards?status=active',
    ])
    const rows = wrapper.findAll('tbody tr.so-table__row--clickable')
    expect(rows).toHaveLength(1)
    expect(rows[0]!.text()).toContain('固件发布叠加新客上线')
    expect(rows[0]!.text()).toContain('已发布')
    const activeButton = wrapper.findAll('.filter-btn').find((button) => button.text().includes('已发布'))!
    expect(activeButton.classes()).toContain('filter-btn--active')
    expect(activeButton.attributes('aria-pressed')).toBe('true')
    // counts 仍是全局计数
    expect(wrapper.findAll('.stat-card')[0]!.find('.stat-value').text()).toBe('1')
    wrapper.unmount()
  })
})
