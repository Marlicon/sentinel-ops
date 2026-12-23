import MarkdownIt from 'markdown-it'

/**
 * 助手回复的 Markdown 渲染。
 *
 * 约束：模型输出按不可信内容处理，禁用内联 HTML（html: false），链接统一新窗口打开
 * 并加 rel=noopener；表格、列表、代码块、引用由 markdown-it 默认规则渲染。
 */
const md = new MarkdownIt({
  html: false,
  linkify: true,
  breaks: true,
})

const defaultLinkOpen =
  md.renderer.rules.link_open ??
  ((tokens, idx, options, _env, self) => self.renderToken(tokens, idx, options))

md.renderer.rules.link_open = (tokens, idx, options, env, self) => {
  tokens[idx].attrSet('target', '_blank')
  tokens[idx].attrSet('rel', 'noopener noreferrer')
  return defaultLinkOpen(tokens, idx, options, env, self)
}

export function renderMarkdown(source: string): string {
  if (!source) return ''
  return md.render(source)
}
