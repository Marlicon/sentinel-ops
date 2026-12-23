// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/client', () => {
  class ApiError extends Error {
    detail = { message: '' }
  }
  return {
    ApiError,
    client: { get: vi.fn(), post: vi.fn() },
  }
})

import { client } from '@/api/client'

import EvalView from './EvalView.vue'

function metricBlock(overrides: Record<string, unknown> = {}) {
  return {
    'accuracy@1': 0.8,
    owner_hit: 0.8,
    sop_hit: 0.8,
    evidence_hit: 0.5,
    draft_created: 0.8,
    tool_call_count: 11.2,
    iterations: 6.1,
    prompt_tokens: 60000,
    completion_tokens: 1000,
    schema_fail_rate: 0.01,
    tool_fail_rate: 0.02,
    avg_total_tokens: 61000,
    stop_reasons: { final_answer: 19, tool_call_limit: 1 },
    limit_hit_rate: 0.05,
    empty_result_count: 1,
    recovery_event_count: 2,
    recovery_by_type: { budget_near: 2 },
    n: 20,
    by_family: {
      FIRMWARE_ONBOARDING: {
        n: 4,
        'accuracy@1': 0.75,
        draft_created: 0.75,
        avg_tool_calls: 11,
        avg_iterations: 6,
        avg_total_tokens: 60000,
        stop_reasons: { final_answer: 3, tool_call_limit: 1 },
      },
    },
    ...overrides,
  }
}

function comparisonSide(overrides: Record<string, unknown> = {}) {
  return {
    'accuracy@1': 0.8,
    owner_hit: 0.8,
    sop_hit: 0.8,
    evidence_hit: 0.5,
    draft_created: 0.8,
    iterations: 7.5,
    tool_call_count: 15,
    prompt_tokens: 77000,
    completion_tokens: 1000,
    avg_total_tokens: 78000,
    schema_fail_rate: 0.005,
    tool_fail_rate: 0.01,
    limit_hit_rate: 0.1,
    empty_result_count: 0,
    recovery_event_count: 0,
    n: 20,
    stop_reasons: { final_answer: 18, tool_call_limit: 2 },
    ...overrides,
  }
}

function agenticFixture() {
  return {
    available: true,
    status: 'ok',
    generated_at: '2026-12-18T11:00:00',
    model: 'deepseek-v4.1-flash',
    total_records: 40,
    sample: {
      name: 'agentic_stratified_v1',
      method: '每族按 variant_value 升序固定取第 1/3/5/8 条',
      pool_size: 45,
      n_cases: 20,
      splits: ['in_distribution', 'out_of_distribution'],
      total_records: 40,
    },
    protocol: {
      model: 'deepseek-v4.1-flash',
      temperature: 1,
      max_tokens: 3000,
      max_iterations: 8,
      max_tool_calls: 16,
      token_budget: 120000,
    },
    attribution: {
      in_distribution: metricBlock(),
      out_of_distribution: metricBlock({ 'accuracy@1': 0.7, iterations: 6.4 }),
    },
    recoveries: {
      total: 3,
      by_type: { budget_near: 2, schema_error: 1 },
      by_split: { in_distribution: { budget_near: 1 }, out_of_distribution: { budget_near: 1, schema_error: 1 } },
      records_with_recovery: 2,
    },
    comparison: {
      available: true,
      before_generated_at: '2026-12-18T10:10:00',
      after_generated_at: '2026-12-18T11:00:00',
      before_model: 'deepseek-v4.1-flash',
      after_model: 'deepseek-v4.1-flash',
      same_protocol: true,
      before_recovery_total: 0,
      after_recovery_total: 3,
      by_split: {
        in_distribution: {
          before: comparisonSide(),
          after: comparisonSide({ iterations: 6.1, tool_call_count: 11.2, avg_total_tokens: 61000 }),
          delta: { 'accuracy@1': 0, iterations: -1.4, tool_call_count: -3.8, avg_total_tokens: -17000, limit_hit_rate: -0.05 },
        },
        out_of_distribution: {
          before: comparisonSide({ 'accuracy@1': 0.7 }),
          after: comparisonSide({ 'accuracy@1': 0.7, iterations: 6.4, tool_call_count: 12, avg_total_tokens: 64000 }),
          delta: { 'accuracy@1': 0, iterations: -1.1, tool_call_count: -3, avg_total_tokens: -14000, limit_hit_rate: -0.05 },
        },
      },
    },
    before: {
      generated_at: '2026-12-18T10:10:00',
      model: 'deepseek-v4.1-flash',
      attribution: {
        in_distribution: metricBlock({ avg_tool_calls: 15, iterations: 7.5 }),
        out_of_distribution: metricBlock({ avg_tool_calls: 15, iterations: 7.5 }),
      },
    },
    baseline_reference: { available: true },
    recent: [],
  }
}

beforeEach(() => {
  vi.mocked(client.get).mockImplementation(async (url: string) => {
    if (url === '/api/v1/eval/summary') {
      return {
        available: true,
        total_records: 270,
        by_mode: {},
        three_numbers: {
          in_distribution_accuracy: 1,
          out_of_distribution_accuracy: 0.2,
          avg_jump_steps: 3.6,
        },
        baseline: { available: true, generated_at: '2026-12-16T10:00:00' },
      }
    }
    if (url === '/api/v1/eval/gates') {
      return {
        passed: true,
        checked_at: '2026-12-18T10:00:00',
        gates: [],
        failure_distribution: { counts: {}, total: 0, note: '' },
        summary: {},
      }
    }
    if (url === '/api/v1/eval/agentic') return agenticFixture()
    return { available: false, status: 'not_run', message: '未运行' }
  })
})

describe('质量评测页：Agent 失败恢复前后对照', () => {
  it('展示扩样后的样本量、固定口径、前后对照与失败分布', async () => {
    const wrapper = mount(EvalView, { global: { stubs: { EChart: true } } })
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('样本 20 条')
    expect(text).toContain('记录 40 条')
    expect(text).toContain('max_iterations 8')
    expect(text).toContain('token_budget 120000')
    expect(text).toContain('失败恢复前后对照')
    expect(text).toContain('评测口径一致：是')
    expect(text).toContain('失败分布：停止原因')
    expect(text).toContain('撞工具调用上限')
    expect(text).toContain('四类恢复触发分布')
    expect(text).toContain('预算将尽（提前收敛）：2 次')
    expect(text).toContain('参数校验失败（压缩错误回喂）：1 次')
    expect(text).toContain('根因族命中率')
    expect(text).toContain('-1.40')
    wrapper.unmount()
  })

  it('只有改造后结果、没有基线时不渲染前后对照块', async () => {
    const afterOnly = agenticFixture()
    // @ts-expect-error 模拟旧产物没有 comparison / before
    delete afterOnly.comparison
    // @ts-expect-error 模拟旧产物没有 before
    delete afterOnly.before
    vi.mocked(client.get).mockImplementation(async (url: string) => {
      if (url === '/api/v1/eval/agentic') return afterOnly
      if (url === '/api/v1/eval/summary') {
        return { available: true, total_records: 270, by_mode: {}, three_numbers: {}, baseline: { available: true } }
      }
      return { available: false, status: 'not_run' }
    })

    const wrapper = mount(EvalView, { global: { stubs: { EChart: true } } })
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('模型归因评测（工具调用）')
    expect(text).not.toContain('失败恢复前后对照')
    wrapper.unmount()
  })
})
