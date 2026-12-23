// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import { contractsApi, type ContractClause } from '@/api/contracts'

import ClauseReviewForm from './ClauseReviewForm.vue'

const clause: ContractClause = {
  clause_no: '3.2',
  article_no: 3,
  article_title: '第三条 服务级别',
  text: '可用性不低于 99.9%。',
  page: 4,
  raw_label: '（二）',
  source: 'paren',
  confidence: 0.8,
  bbox: [72, 100, 520, 140],
  warnings: [],
}

function mountForm() {
  return mount(ClauseReviewForm, {
    props: { contractNo: 'C-001', version: 'v1', clause },
  })
}

function backendError(status: number, reason: string, message: string): ApiError {
  return new ApiError(status, { reason, message, retryable: false, trace_id: 'trace-1' })
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('人工校正表单', () => {
  it('没填校正理由时不提交', async () => {
    const patch = vi.spyOn(contractsApi, 'patchClause').mockResolvedValue({
      clause,
      reviews: [],
    })
    const wrapper = mountForm()

    await wrapper.find('input[name="actor"]').setValue('张三')
    await wrapper.find('input[name="clause_no"]').setValue('3.3')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    expect(patch).not.toHaveBeenCalled()
    expect(wrapper.find('[role="alert"]').text()).toContain('校正理由')
  })

  it('没填校正人时不提交', async () => {
    const patch = vi.spyOn(contractsApi, 'patchClause').mockResolvedValue({
      clause,
      reviews: [],
    })
    const wrapper = mountForm()

    await wrapper.find('textarea[name="note"]').setValue('原文编号是（三）')
    await wrapper.find('input[name="clause_no"]').setValue('3.3')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    expect(patch).not.toHaveBeenCalled()
    expect(wrapper.find('[role="alert"]').text()).toContain('校正人')
  })

  it('没改任何字段时不提交', async () => {
    const patch = vi.spyOn(contractsApi, 'patchClause').mockResolvedValue({
      clause,
      reviews: [],
    })
    const wrapper = mountForm()

    await wrapper.find('input[name="actor"]').setValue('张三')
    await wrapper.find('textarea[name="note"]').setValue('确认无误')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    expect(patch).not.toHaveBeenCalled()
    expect(wrapper.find('[role="alert"]').text()).toContain('没有修改任何字段')
  })

  it('只提交改过的字段，并带上校正人与理由', async () => {
    const updated: ContractClause = { ...clause, clause_no: '3.3', page: 5 }
    const patch = vi.spyOn(contractsApi, 'patchClause').mockResolvedValue({
      clause: updated,
      reviews: [],
    })
    const wrapper = mountForm()

    await wrapper.find('input[name="clause_no"]').setValue('3.3')
    await wrapper.find('input[name="page"]').setValue('5')
    await wrapper.find('input[name="actor"]').setValue(' 张三 ')
    await wrapper.find('textarea[name="note"]').setValue(' 原文编号是（三） ')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    expect(patch).toHaveBeenCalledWith('C-001', 'v1', '3.2', {
      actor: '张三',
      note: '原文编号是（三）',
      clause_no: '3.3',
      page: 5,
    })
    expect(wrapper.emitted('saved')).toEqual([[updated, []]])
  })

  it('条款号冲突时明确说明', async () => {
    vi.spyOn(contractsApi, 'patchClause').mockRejectedValue(
      backendError(409, 'CLAUSE_NO_CONFLICT', '版本内已存在条款 3.1，不能改成重复编号'),
    )
    const wrapper = mountForm()

    await wrapper.find('input[name="clause_no"]').setValue('3.1')
    await wrapper.find('input[name="actor"]').setValue('张三')
    await wrapper.find('textarea[name="note"]').setValue('编号录错')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    const alert = wrapper.find('[role="alert"]').text()
    expect(alert).toContain('版本内已存在该条款号')
    expect(alert).toContain('版本内已存在条款 3.1')
    expect(wrapper.emitted('saved')).toBeUndefined()
  })

  it('其他后端错误原样显示 error.message', async () => {
    vi.spyOn(contractsApi, 'patchClause').mockRejectedValue(
      backendError(400, 'INVALID_PAGE', '页码需为正整数'),
    )
    const wrapper = mountForm()

    await wrapper.find('input[name="page"]').setValue('2')
    await wrapper.find('input[name="actor"]').setValue('张三')
    await wrapper.find('textarea[name="note"]').setValue('页码修正')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    expect(wrapper.find('[role="alert"]').text()).toBe('页码需为正整数')
  })
})
