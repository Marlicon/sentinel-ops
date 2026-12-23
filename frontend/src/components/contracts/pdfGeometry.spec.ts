import { describe, expect, it } from 'vitest'

import { bboxToRect } from '@/api/contracts'

import { toCanvasRect, type ViewportLike } from './pdfGeometry'

const PAGE_VIEW = [0, 0, 595, 842]

/** 与 pdf.js 的 PageViewport（rotation=0）等价的换算：先翻转 y，再按缩放平移。 */
function makeViewport(scale: number, pageHeight = 842): ViewportLike {
  return {
    width: 595 * scale,
    height: pageHeight * scale,
    convertToViewportRectangle: (rect: number[]) => [
      rect[0] * scale,
      (pageHeight - rect[1]) * scale,
      rect[2] * scale,
      (pageHeight - rect[3]) * scale,
    ],
  }
}

describe('bbox 归一化', () => {
  it('数组与对象两种写法都收', () => {
    expect(bboxToRect([72, 100, 520, 140])).toEqual([72, 100, 520, 140])
    expect(bboxToRect({ x0: 72, top: 100, x1: 520, bottom: 140 })).toEqual([72, 100, 520, 140])
  })

  it('坐标颠倒时纠正成左上角在前', () => {
    expect(bboxToRect([520, 140, 72, 100])).toEqual([72, 100, 520, 140])
  })

  it('缺失或非法返回 null', () => {
    expect(bboxToRect(null)).toBeNull()
    expect(bboxToRect(undefined)).toBeNull()
    expect(bboxToRect([1, 2, 3])).toBeNull()
    expect(bboxToRect([1, 2, 3, Number.NaN])).toBeNull()
  })
})

describe('页内坐标换算成画布像素', () => {
  it('原点左上的 PDF 点坐标翻到 pdf.js 的视口坐标', () => {
    // top=100/bottom=140 → 距页底 742/702 → 视口 y = 842-742=100、842-702=140
    expect(toCanvasRect(makeViewport(1), PAGE_VIEW, [72, 100, 520, 140])).toEqual({
      left: 72,
      top: 100,
      width: 448,
      height: 40,
    })
  })

  it('按缩放比例放大', () => {
    const rect = toCanvasRect(makeViewport(1.5), PAGE_VIEW, [72, 100, 520, 140])
    expect(rect?.left).toBeCloseTo(108, 6)
    expect(rect?.top).toBeCloseTo(150, 6)
    expect(rect?.width).toBeCloseTo(672, 6)
    expect(rect?.height).toBeCloseTo(60, 6)
  })

  it('页框有偏移时以 page.view 的上边界为基准', () => {
    const rect = toCanvasRect(makeViewport(1, 852), [0, 10, 595, 852], [72, 100, 520, 140])
    expect(rect).toEqual({ left: 72, top: 100, width: 448, height: 40 })
  })

  it('bbox 缺失或非法时不高亮', () => {
    expect(toCanvasRect(makeViewport(1), PAGE_VIEW, null)).toBeNull()
    expect(toCanvasRect(makeViewport(1), PAGE_VIEW, undefined)).toBeNull()
    expect(toCanvasRect(makeViewport(1), PAGE_VIEW, [1, 2])).toBeNull()
  })

  it('视口换算给出非法数值时不高亮', () => {
    const broken: ViewportLike = {
      width: 0,
      height: 0,
      convertToViewportRectangle: () => [Number.NaN, 0, 0, 0],
    }
    expect(toCanvasRect(broken, PAGE_VIEW, [72, 100, 520, 140])).toBeNull()
  })
})
