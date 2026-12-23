// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as pdfjsLib from 'pdfjs-dist'

import { contractsApi, type PageAnnotations } from '@/api/contracts'

import ClausePagePreview from './ClausePagePreview.vue'

// pdf.js 不在测试里真的加载：只验证组件怎么用它、失败时怎么降级。
vi.mock('pdfjs-dist', () => ({
  GlobalWorkerOptions: { workerSrc: '' },
  getDocument: vi.fn(),
}))

const PAGE_VIEW = [0, 0, 595, 842]

type LoadingTask = ReturnType<typeof pdfjsLib.getDocument>

function fakeDocument() {
  return {
    numPages: 3,
    getPage: vi.fn().mockResolvedValue({
      view: PAGE_VIEW,
      getViewport: ({ scale }: { scale: number }) => ({
        width: 595 * scale,
        height: 842 * scale,
        convertToViewportRectangle: (rect: number[]) => [
          rect[0] * scale,
          (842 - rect[1]) * scale,
          rect[2] * scale,
          (842 - rect[3]) * scale,
        ],
      }),
      render: () => ({ promise: Promise.resolve(), cancel: vi.fn() }),
    }),
    destroy: vi.fn().mockResolvedValue(undefined),
  }
}

function loadingTask(doc: unknown): LoadingTask {
  return { promise: Promise.resolve(doc) } as unknown as LoadingTask
}

const annotations: PageAnnotations = {
  contract_no: 'C-001',
  version: 'v1',
  page: 1,
  page_count: 3,
  clauses: [
    { clause_no: '1.1', text: '第一条', bbox: [72, 100, 520, 140], confidence: 0.95, source: 'explicit' },
    { clause_no: '1.2', text: '无编号段落', bbox: null, confidence: 0.55, source: 'implicit' },
  ],
  tables: [{ caption: 'SLA 指标表', bbox: [72, 200, 520, 300], rows: [] }],
}

function mountPreview(
  overrides: Partial<{ pageCount: number; sourceName: string; selectedClauseNo: string }> = {},
) {
  return mount(ClausePagePreview, {
    props: { contractNo: 'C-001', version: 'v1', page: 1, ...overrides },
  })
}

beforeEach(() => {
  vi.mocked(pdfjsLib.getDocument).mockReset()
  // jsdom 没有 canvas 实现：只要拿到一个 2d 上下文对象即可，渲染本身被 mock 掉了
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({} as never)
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('原文页预览', () => {
  it('pdf.js 加载失败时显示错误而不是白屏', async () => {
    vi.mocked(pdfjsLib.getDocument).mockReturnValue({
      promise: Promise.reject(new Error('worker 加载失败')),
    } as unknown as LoadingTask)

    const wrapper = mountPreview()
    await flushPromises()

    const alert = wrapper.find('[role="alert"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('原文页加载失败')
    expect(alert.text()).toContain('worker 加载失败')
    expect(wrapper.find('canvas').exists()).toBe(true)
    expect(wrapper.text()).toContain('第 1 / 1 页')
    expect(wrapper.text()).not.toContain('正在渲染原文页')
  })

  it('渲染失败时显示错误', async () => {
    const doc = fakeDocument()
    doc.getPage.mockRejectedValue(new Error('页面不存在'))
    vi.mocked(pdfjsLib.getDocument).mockReturnValue(loadingTask(doc))

    const wrapper = mountPreview()
    await flushPromises()

    expect(wrapper.find('[role="alert"]').text()).toContain('页面不存在')
  })

  it('DOCX 不渲染 canvas，只给提示', async () => {
    const wrapper = mountPreview({ sourceName: '服务协议.docx' })
    await flushPromises()

    expect(wrapper.text()).toContain('DOCX 暂不支持原文页预览，请查看条款文本。')
    expect(wrapper.find('canvas').exists()).toBe(false)
    expect(pdfjsLib.getDocument).not.toHaveBeenCalled()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it('按 bbox 画高亮框，选中的条款更明显，点击可选中', async () => {
    vi.mocked(pdfjsLib.getDocument).mockReturnValue(loadingTask(fakeDocument()))
    const page = vi.spyOn(contractsApi, 'getPageAnnotations').mockResolvedValue(annotations)

    const wrapper = mountPreview({ selectedClauseNo: '1.1' })
    await flushPromises()

    expect(page).toHaveBeenCalledWith('C-001', 'v1', 1)
    const boxes = wrapper.findAll('button.hl')
    // 1.2 没有 bbox，不画框；表格单独画一个虚线框
    expect(boxes).toHaveLength(2)
    expect(boxes[0].classes()).toContain('hl--clause')
    expect(boxes[0].classes()).toContain('hl--selected')
    expect(boxes[0].attributes('style')).toMatch(/left: [\d.]+px/)
    expect(boxes[0].attributes('style')).toMatch(/height: [\d.]+px/)
    expect(boxes[1].classes()).toContain('hl--table')
    expect(boxes[1].classes()).not.toContain('hl--selected')

    await boxes[0].trigger('click')
    expect(wrapper.emitted('select')).toEqual([['1.1']])
  })

  it('页面上没有任何坐标时不画框', async () => {
    vi.mocked(pdfjsLib.getDocument).mockReturnValue(loadingTask(fakeDocument()))
    vi.spyOn(contractsApi, 'getPageAnnotations').mockResolvedValue({
      ...annotations,
      clauses: [{ clause_no: '1.2', text: '无编号段落', bbox: null, confidence: 0.55, source: 'implicit' }],
      tables: [],
    })

    const wrapper = mountPreview()
    await flushPromises()

    expect(wrapper.findAll('button.hl')).toHaveLength(0)
    expect(wrapper.text()).toContain('本页没有可高亮的条款坐标')
  })

  it('高亮信息加载失败时原文页照常显示', async () => {
    vi.mocked(pdfjsLib.getDocument).mockReturnValue(loadingTask(fakeDocument()))
    vi.spyOn(contractsApi, 'getPageAnnotations').mockRejectedValue(new Error('标注接口 500'))

    const wrapper = mountPreview()
    await flushPromises()

    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.find('.preview-warn').text()).toContain('标注接口 500')
    expect(wrapper.find('canvas').exists()).toBe(true)
  })

  it('支持翻页', async () => {
    vi.mocked(pdfjsLib.getDocument).mockReturnValue(loadingTask(fakeDocument()))
    vi.spyOn(contractsApi, 'getPageAnnotations').mockResolvedValue(annotations)

    const wrapper = mountPreview()
    await flushPromises()
    expect(wrapper.text()).toContain('第 1 / 3 页')

    const pager = wrapper.findAll('.pager button')
    expect(pager[0].attributes('disabled')).toBeDefined()
    await pager[1].trigger('click')
    expect(wrapper.emitted('update:page')).toEqual([[2]])
  })
})
