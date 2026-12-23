import { describe, expect, it } from 'vitest'

import { renderMarkdown } from './markdown'

describe('renderMarkdown', () => {
  it('renders headings, tables, lists and emphasis', () => {
    const html = renderMarkdown(
      [
        '## 月度可用性',
        '',
        '| 指标 | 目标值 |',
        '| --- | --- |',
        '| 月度可用性 | 99.50% |',
        '',
        '- **4.2 条**：可用性公式',
        '- 减免上限 25%',
      ].join('\n'),
    )

    expect(html).toContain('<h2>月度可用性</h2>')
    expect(html).toContain('<table>')
    expect(html).toContain('<td>99.50%</td>')
    expect(html).toContain('<strong>4.2 条</strong>')
    expect(html).toContain('<li>减免上限 25%</li>')
  })

  it('escapes raw HTML instead of injecting it', () => {
    const html = renderMarkdown('<img src=x onerror=alert(1)> 以及 <script>alert(2)</script>')

    expect(html).not.toContain('<img')
    expect(html).not.toContain('<script>')
    expect(html).toContain('&lt;img')
  })

  it('opens external links in a new tab with noopener', () => {
    const html = renderMarkdown('[合同库](/contracts) 和 https://example.com')

    expect(html).toContain('target="_blank"')
    expect(html).toContain('rel="noopener noreferrer"')
  })

  it('returns empty string for empty input', () => {
    expect(renderMarkdown('')).toBe('')
  })
})
