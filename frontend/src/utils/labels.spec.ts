import { describe, expect, it } from 'vitest'

import { layerLabel } from './labels'

describe('layerLabel · 会话执行步骤层名', () => {
  it('后端中文层名（路由/模型/工具/恢复/结论/治理/规划）不再回落成「处理步骤」', () => {
    for (const layer of ['路由', '模型', '工具', '恢复', '结论', '治理', '规划']) {
      expect(layerLabel(layer)).toBe(layer)
    }
  })

  it('保留旧英文键映射，未知层仍降级为「处理步骤」', () => {
    expect(layerLabel('route')).toBe('理解问题')
    expect(layerLabel('router')).toBe('理解问题')
    expect(layerLabel('tool')).toBe('调用工具')
    expect(layerLabel('verify')).toBe('核对证据')
    expect(layerLabel('compose')).toBe('整理结论')
    expect(layerLabel('unknown-layer')).toBe('处理步骤')
    expect(layerLabel('')).toBe('处理步骤')
  })
})
