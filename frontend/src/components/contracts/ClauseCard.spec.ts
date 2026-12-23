// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { contractsApi, type ClauseReview, type ContractClause } from '@/api/contracts'

import ClauseCard from './ClauseCard.vue'

function makeClause(overrides: Partial<ContractClause> = {}): ContractClause {
  return {
    clause_no: '1.1',
    article_no: 1,
    article_title: '第一条 定义',
    text: '本协议所称服务包括……',
    page: 1,
    ...overrides,
  }
}

function mountCard(clause: ContractClause) {
  return mount(ClauseCard, {
    props: { clause, contractNo: 'C-001', version: 'v1' },
  })
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('条款置信度渲染', () => {
  it('≥0.9 按正常显示，来源与原文编号一并展示', () => {
    const wrapper = mountCard(
      makeClause({ confidence: 0.95, source: 'explicit', raw_label: '1.1' }),
    )

    expect(wrapper.find('.badge--ok').exists()).toBe(true)
    expect(wrapper.find('.badge--low').exists()).toBe(false)
    expect(wrapper.text()).toContain('置信度 95%')
    expect(wrapper.text()).toContain('来源：显式编号')
    expect(wrapper.text()).toContain('原文编号：1.1')
    expect(wrapper.text()).not.toContain('需要人工核对')
  })

  it('0.7~0.9 给出提示', () => {
    const wrapper = mountCard(makeClause({ confidence: 0.8, source: 'paren', raw_label: '（二）' }))

    expect(wrapper.find('.badge--warn').exists()).toBe(true)
    expect(wrapper.text()).toContain('置信度 80%')
    expect(wrapper.text()).toContain('来源：括号编号')
    expect(wrapper.text()).toContain('建议抽查')
    expect(wrapper.text()).not.toContain('需要人工核对')
  })

  it('<0.7 标红并提示需要人工核对', () => {
    const wrapper = mountCard(makeClause({ confidence: 0.55, source: 'implicit', raw_label: '' }))

    expect(wrapper.find('.badge--low').exists()).toBe(true)
    expect(wrapper.text()).toContain('置信度 55%')
    expect(wrapper.text()).toContain('来源：无编号段落')
    expect(wrapper.text()).toContain('需要人工核对')
  })

  it('边界值 0.9 正常、0.7 提示', () => {
    expect(mountCard(makeClause({ confidence: 0.9 })).find('.badge--ok').exists()).toBe(true)
    expect(mountCard(makeClause({ confidence: 0.7 })).find('.badge--warn').exists()).toBe(true)
  })

  it('没有置信度时不标红', () => {
    const wrapper = mountCard(makeClause())

    expect(wrapper.find('.badge--unknown').exists()).toBe(true)
    expect(wrapper.text()).toContain('未评分')
    expect(wrapper.text()).not.toContain('需要人工核对')
  })

  it('展示条款级告警', () => {
    const wrapper = mountCard(makeClause({ warnings: ['SHORT_TEXT', 'CUSTOM'] }))

    const items = wrapper.findAll('.warnings li').map((item) => item.text())
    expect(items).toEqual(['正文过短', 'CUSTOM'])
  })
})

describe('人工校正标记与记录', () => {
  it('校正过的条款显示校正人、时间和理由', () => {
    const wrapper = mountCard(
      makeClause({
        confidence: 0.55,
        reviewed_by: '张三',
        reviewed_at: '2026-02-01T10:00:00',
        review_note: '原文编号是（三）',
      }),
    )

    expect(wrapper.find('.badge--reviewed').exists()).toBe(true)
    expect(wrapper.text()).toContain('已人工校正')
    expect(wrapper.text()).toContain('校正人 张三')
    expect(wrapper.text()).toContain('2026-02-01T10:00:00')
    expect(wrapper.text()).toContain('理由：原文编号是（三）')
  })

  it('未校正的条款不带标记', () => {
    const wrapper = mountCard(makeClause({ confidence: 0.95 }))

    expect(wrapper.find('.badge--reviewed').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('已人工校正')
  })

  it('展开校正记录时按条款号拉取，并显示变更前后', async () => {
    const review: ClauseReview = {
      review_id: 'rev-1',
      clause_id: 'ver-1:1.1',
      version_id: 'ver-1',
      actor: '张三',
      note: '页码修正',
      before: { clause_no: '1.1', page: 1, text: '旧正文' },
      after: { clause_no: '1.1', page: 2, text: '新正文' },
      created_at: '2026-02-01T10:00:00',
    }
    const list = vi
      .spyOn(contractsApi, 'listClauseReviews')
      .mockResolvedValue({ items: [review], total: 1 })
    const wrapper = mountCard(makeClause())

    await wrapper.findAll('button.btn')[1].trigger('click')
    await flushPromises()

    expect(list).toHaveBeenCalledWith('C-001', 'v1', '1.1')
    expect(wrapper.text()).toContain('页码修正')
    expect(wrapper.find('.before').text()).toBe('1')
    expect(wrapper.find('.after').text()).toBe('2')
  })

  it('校正记录加载失败时显示错误', async () => {
    vi.spyOn(contractsApi, 'listClauseReviews').mockRejectedValue(new Error('校正记录加载失败'))
    const wrapper = mountCard(makeClause())

    await wrapper.findAll('button.btn')[1].trigger('click')
    await flushPromises()

    expect(wrapper.find('[role="alert"]').text()).toContain('校正记录加载失败')
  })
})
