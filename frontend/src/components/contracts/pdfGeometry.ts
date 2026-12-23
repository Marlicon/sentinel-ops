/**
 * 页内坐标换算：解析器给的 bbox 是「PDF 点、原点左上、y 向下」，
 * pdf.js 的 viewport 变换按 PDF 用户空间（原点左下、y 向上）计算，
 * 所以先翻转 y 再交给 ``convertToViewportRectangle``。
 */
import { bboxToRect, type ClauseBBox } from '@/api/contracts'

export interface ViewportLike {
  width: number
  height: number
  convertToViewportRectangle(rect: number[]): number[]
}

export interface CanvasRect {
  left: number
  top: number
  width: number
  height: number
}

/**
 * @param viewport pdf.js 的 PageViewport
 * @param pageView ``page.view``，即 ``[xMin, yMin, xMax, yMax]``（未缩放的 PDF 点）
 */
export function toCanvasRect(
  viewport: ViewportLike,
  pageView: number[],
  bbox: ClauseBBox | null | undefined,
): CanvasRect | null {
  const rect = bboxToRect(bbox)
  if (!rect) return null
  const yMax = pageView.length >= 4 ? Number(pageView[3]) : 0
  const [x0, top, x1, bottom] = rect
  if (!Number.isFinite(yMax)) return null
  const [vx1, vy1, vx2, vy2] = viewport.convertToViewportRectangle([
    x0,
    yMax - bottom,
    x1,
    yMax - top,
  ])
  const left = Math.min(vx1, vx2)
  const right = Math.max(vx1, vx2)
  const boxTop = Math.min(vy1, vy2)
  const boxBottom = Math.max(vy1, vy2)
  if (![left, right, boxTop, boxBottom].every((value) => Number.isFinite(value))) return null
  return { left, top: boxTop, width: right - left, height: boxBottom - boxTop }
}
