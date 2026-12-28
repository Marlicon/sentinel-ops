<script setup lang="ts">
/**
 * 会话工件卡（批次 1）：把后端 artifact 渲染成消息内的结构化卡片。
 *
 * 只做展示与批准动作，不在卡片里做业务判断；批准/拒绝由 ChatView 统一走恢复接口。
 */
import { computed, onBeforeUnmount, ref } from 'vue'

import type {
  ChatArtifact,
  SqlResultAttempt,
  SqlResultColumn,
  SqlResultPayload,
} from '@/api/chat'
import {
  openDownload,
  reportsApi,
  type ReportCardChapter,
  type ReportCardPayload,
  type ReportFormat,
} from '@/api/reports'

const props = defineProps<{
  artifact: ChatArtifact
  actionable?: boolean
}>()

const emit = defineEmits<{
  (e: 'approve'): void
  (e: 'reject'): void
}>()

const TYPE_LABEL: Record<string, string> = {
  metric: '取数结果',
  attribution: '归因假设',
  plan: '整改草案',
  compose: '复合任务',
  evidence: '引用',
  report: '监控报告',
  sql_result: '数据查询',
}

const payload = computed<Record<string, unknown>>(() => props.artifact.payload ?? {})

function asArray(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value) ? (value as Record<string, unknown>[]) : []
}

const slices = computed(() => asArray(payload.value.slices).slice(0, 6))
const hypotheses = computed(() => asArray(payload.value.hypotheses))
const jumpPath = computed(() => asArray(payload.value.jump_path))
const steps = computed(() => asArray(payload.value.steps))
const records = computed(() => asArray(payload.value.records))
const actions = computed(() => (Array.isArray(payload.value.actions) ? (payload.value.actions as string[]) : []))
const planSteps = computed<Record<string, unknown>[]>(() =>
  Array.isArray(payload.value.action_steps) ? asArray(payload.value.action_steps) : [],
)
const planPrecautions = computed<string[]>(() =>
  Array.isArray(payload.value.precautions) ? (payload.value.precautions as unknown[]).map((x) => text(x)).filter(Boolean) : [],
)
const planRootName = computed(() => text(payload.value.root_cause_name) || text(payload.value.root_cause_label))
const planRootCode = computed(() => (text(payload.value.root_cause_name) ? text(payload.value.root_cause_label) : ''))

function planImpactText(): string {
  const impact = payload.value.impact && typeof payload.value.impact === 'object'
    ? (payload.value.impact as Record<string, unknown>)
    : {}
  const summary = text(impact.summary)
  if (summary) return summary
  const parts: string[] = []
  const scope = impact.scope && typeof impact.scope === 'object' ? (impact.scope as Record<string, unknown>) : {}
  const scopeText = Object.values(scope).map((x) => text(x)).filter(Boolean).join(' / ')
  if (scopeText) parts.push(`范围：${scopeText}`)
  if (impact.affected_enterprises) parts.push(`涉及 ${text(impact.affected_enterprises)} 家企业`)
  if (impact.affected_tickets) parts.push(`${text(impact.affected_tickets)} 条工单`)
  if (impact.deviation_ratio !== undefined && impact.deviation_ratio !== null) {
    const ratio = Number(impact.deviation_ratio)
    if (Number.isFinite(ratio)) parts.push(`偏离 ${ratio.toFixed(1)} 倍`)
  }
  return parts.join('；')
}

function text(value: unknown): string {
  if (value === null || value === undefined) return ''
  return String(value)
}

/**
 * 引用项可能是字符串，也可能是 `{title, ref, snippet}` 对象；
 * 统一压成可读文本，避免 evidence 旧卡渲染出 `[object Object]` 或空白卡。
 */
function citationText(value: unknown): string {
  if (typeof value === 'string') return value.trim()
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  if (!value || typeof value !== 'object' || Array.isArray(value)) return ''
  const record = value as Record<string, unknown>
  const title = text(record.title).trim()
  const ref = text(record.ref).trim()
  const snippet = text(record.snippet || record.text || record.quote).trim()
  const parts: string[] = []
  if (title) parts.push(title)
  else if (ref) parts.push(ref)
  if (snippet) parts.push(snippet)
  else if (title && ref) parts.push(ref)
  return parts.join(' · ')
}

/**
 * 引用列表：优先结构化 payload.evidence_citations（title/ref/snippet 对象），
 * 再退回 payload.citations → payload.evidence_refs → artifact.evidence_refs → payload.items。
 */
const citationItems = computed<string[]>(() => {
  const groups: unknown[] = [
    payload.value.evidence_citations,
    payload.value.citations,
    payload.value.evidence_refs,
    props.artifact.evidence_refs,
    payload.value.items,
  ]
  for (const group of groups) {
    if (!Array.isArray(group)) continue
    const items = group.map(citationText).filter(Boolean)
    if (items.length) return items
  }
  return []
})

/** 旧 evidence 卡若 citations 与 evidence_refs 都为空，就整张隐藏，避免只剩标题的空白卡。 */
const visible = computed(
  () => props.artifact.type !== 'evidence' || citationItems.value.length > 0,
)

function sliceLabel(slice: Record<string, unknown>): string {
  const parts = Object.entries(slice)
    .filter(([key]) => key !== 'value' && key !== 'share')
    .map(([, value]) => text(value))
    .filter(Boolean)
  return parts.join(' / ') || '全部'
}

// ---------- 报告卡（批次三 T019） ----------
// 载荷来自后端 _report_card_payload：只带目录与摘要，正文仍在 /reports。
// 导出走 POST /reports/{id}/exports，由服务端做证据门禁与幂等，卡片不自己拼文件。

const exporting = ref<ReportFormat | null>(null)
const exportError = ref<string | null>(null)
const reportCard = computed(() => (props.artifact.payload ?? {}) as unknown as Partial<ReportCardPayload>)
const reportChapters = computed<ReportCardChapter[]>(() => reportCard.value.chapters ?? [])
const unresolvedCount = computed(() => reportCard.value.unresolved_refs?.length ?? 0)
const coveragePct = computed(() => Math.round((reportCard.value.citation_coverage ?? 0) * 100))

async function exportReport(format: ReportFormat): Promise<void> {
  const reportId = reportCard.value.report_id
  if (!reportId) return
  exporting.value = format
  exportError.value = null
  try {
    const record = await reportsApi.createExport(reportId, format)
    openDownload(record.download_url)
  } catch (err) {
    exportError.value = err instanceof Error ? err.message : '导出失败'
  } finally {
    exporting.value = null
  }
}

// ---------- Text2SQL 结果卡（sql_result） ----------
// 载荷来自后端 build_artifacts：status/sql/columns/rows/row_count/truncated/query_id/
// dataset_version/data_as_of/execution_ms/normalized_sql/attempts/usage/request_ids/message。
// 只有 answered 才渲染结果表；clarify/refused/失败态只展示消息块，绝不渲染空表。
// 主视图 SQL 只展示模型最终候选 sql 原文；normalized_sql 单独标注为服务端执行 SQL。

const SQL_STATUS_LABEL: Record<string, string> = {
  answered: '查询成功',
  clarify: '待澄清',
  refused: '已拒绝',
  failed: '查询失败',
  error: '查询失败',
}
const SQL_STAGE_LABEL: Record<string, string> = {
  llm: '模型生成',
  precheck: 'SQL 预检',
  upstream: '项目一执行',
}
const NUMERIC_TYPE_RE = /(INT|DECIMAL|NUMERIC|FLOAT|DOUBLE|REAL|NUMBER|BIT|BOOL)/i

const sqlPayload = computed<SqlResultPayload>(
  () => (props.artifact.payload ?? {}) as SqlResultPayload,
)
const sqlStatus = computed(() => text(sqlPayload.value.status).trim().toLowerCase() || 'answered')
const sqlAnswered = computed(() => sqlStatus.value === 'answered')
const sqlStatusLabel = computed(() => SQL_STATUS_LABEL[sqlStatus.value] ?? sqlStatus.value)
const sqlStatusTone = computed(() => {
  if (sqlStatus.value === 'answered') return 'ok'
  if (sqlStatus.value === 'failed' || sqlStatus.value === 'error') return 'bad'
  return 'warn'
})
const sqlText = computed(() => (typeof sqlPayload.value.sql === 'string' ? sqlPayload.value.sql : ''))
const sqlNormalized = computed(() =>
  typeof sqlPayload.value.normalized_sql === 'string' ? sqlPayload.value.normalized_sql : '',
)
const sqlRows = computed<unknown[][]>(() => {
  const raw = sqlPayload.value.rows
  if (!Array.isArray(raw)) return []
  return raw.map((row) => (Array.isArray(row) ? row : [row]))
})
const sqlColumns = computed<SqlResultColumn[]>(() => {
  const raw = sqlPayload.value.columns
  const parsed: SqlResultColumn[] = []
  if (Array.isArray(raw)) {
    for (const item of raw) {
      if (typeof item === 'string') {
        parsed.push({ name: item })
        continue
      }
      if (item && typeof item === 'object') {
        const record = item as unknown as Record<string, unknown>
        parsed.push({
          name: text(record.name) || '—',
          type: text(record.type) || null,
        })
      }
    }
  }
  // 列元数据缺失时按行宽兜底生成占位表头，仍不丢数据。
  if (!parsed.length && sqlRows.value.length) {
    const width = Math.max(...sqlRows.value.map((row) => row.length), 0)
    for (let index = 0; index < width; index += 1) parsed.push({ name: `列 ${index + 1}` })
  }
  return parsed
})
const sqlRowCount = computed(() => {
  const raw = sqlPayload.value.row_count
  return typeof raw === 'number' && Number.isFinite(raw) ? raw : sqlRows.value.length
})
const sqlTruncated = computed(() => sqlPayload.value.truncated === true)
const sqlAttempts = computed<SqlResultAttempt[]>(() =>
  Array.isArray(sqlPayload.value.attempts) ? (sqlPayload.value.attempts as SqlResultAttempt[]) : [],
)
const sqlAttemptCount = computed(() => {
  if (sqlAttempts.value.length) return sqlAttempts.value.length
  const raw = (sqlPayload.value as Record<string, unknown>).attempt_count
  return typeof raw === 'number' && Number.isFinite(raw) ? raw : 0
})
const sqlMissing = computed(() =>
  Array.isArray(sqlPayload.value.missing) ? sqlPayload.value.missing.map((item) => text(item)) : [],
)
const sqlTitle = computed(
  () => props.artifact.title || `SQL 查询结果 · ${sqlRowCount.value} 行`,
)
const sqlNumericColumns = computed<boolean[]>(() =>
  sqlColumns.value.map((column, index) => {
    if (column.type && NUMERIC_TYPE_RE.test(column.type)) return true
    const values = sqlRows.value
      .map((row) => row[index])
      .filter((value) => value !== null && value !== undefined)
    return values.length > 0 && values.every((value) => typeof value === 'number')
  }),
)

function isNumericCell(value: unknown, index: number): boolean {
  return typeof value === 'number' || sqlNumericColumns.value[index] === true
}

function isNullCell(value: unknown): boolean {
  return value === null || value === undefined
}

function sqlCell(value: unknown): string {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : '—'
  if (typeof value === 'boolean') return value ? 'true' : 'false'
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value)
    } catch {
      return String(value)
    }
  }
  return String(value)
}

function sqlMs(value: unknown): string {
  return typeof value === 'number' && Number.isFinite(value) ? `${Math.round(value)} ms` : '—'
}

function sqlStage(value: unknown): string {
  const raw = text(value)
  return SQL_STAGE_LABEL[raw] ?? (raw || '尝试')
}

function sqlAttemptState(attempt: SqlResultAttempt): string {
  if (attempt.ok === true) return '成功'
  if (attempt.ok === false) {
    const reason = text(attempt.error_reason) || text(attempt.upstream_reason)
    return reason ? `失败（${reason}）` : '失败'
  }
  return '—'
}

const copiedSql = ref(false)
let copyTimer: number | undefined

/** 复制模型最终候选 SQL；clipboard 不可用时退到 execCommand，仍失败则静默。 */
async function copySql(): Promise<void> {
  const content = sqlText.value
  if (!content) return
  let copied = false
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(content)
      copied = true
    }
  } catch {
    copied = false
  }
  if (!copied && typeof document !== 'undefined') {
    try {
      const area = document.createElement('textarea')
      area.value = content
      area.setAttribute('readonly', 'true')
      area.style.position = 'fixed'
      area.style.left = '-9999px'
      document.body.appendChild(area)
      area.select()
      copied = typeof document.execCommand === 'function' && document.execCommand('copy')
      document.body.removeChild(area)
    } catch {
      copied = false
    }
  }
  if (!copied) return
  copiedSql.value = true
  if (copyTimer !== undefined && typeof window !== 'undefined') window.clearTimeout(copyTimer)
  if (typeof window !== 'undefined') {
    copyTimer = window.setTimeout(() => {
      copiedSql.value = false
    }, 1800)
  }
}

onBeforeUnmount(() => {
  if (copyTimer !== undefined && typeof window !== 'undefined') window.clearTimeout(copyTimer)
})
</script>

<template>
  <div v-if="visible" class="card" :class="`card--${artifact.type}`">
    <div class="card-head">
      <span class="badge">{{ TYPE_LABEL[artifact.type] ?? artifact.type }}</span>
      <span class="title">{{ artifact.type === 'sql_result' ? sqlTitle : artifact.title }}</span>
    </div>

    <div v-if="artifact.type === 'metric'" class="card-body">
      <p class="metric-total">
        合计 <strong>{{ text(payload.total) }}</strong>
        <span class="muted">（{{ text(payload.agg) }}）</span>
      </p>
      <table v-if="slices.length" class="mini-table">
        <tbody>
          <tr v-for="(slice, index) in slices" :key="index">
            <td>{{ sliceLabel(slice) }}</td>
            <td class="num">{{ text(slice.value) }}</td>
          </tr>
        </tbody>
      </table>
      <p v-if="payload.raw_ref" class="ref">原始引用：{{ text(payload.raw_ref) }}</p>
    </div>

    <div v-else-if="artifact.type === 'attribution'" class="card-body">
      <ul class="list">
        <li v-for="(item, index) in hypotheses" :key="index">
          <strong>{{ text(item.label) }}</strong>
          <span class="muted"> · {{ text(item.family) }} · {{ text(item.score) }}</span>
        </li>
      </ul>
      <ol v-if="jumpPath.length" class="path">
        <li v-for="(step, index) in jumpPath" :key="index">
          {{ text(step.dim) }}（{{ text(step.subtree) }}）：{{ text(step.observation) }}
          <span v-if="step.cross_subtree" class="tag">跨子树</span>
        </li>
      </ol>
    </div>

    <div v-else-if="artifact.type === 'plan'" class="card-body">
      <p>
        根因：<strong>{{ planRootName }}</strong>
        <span v-if="planRootCode" class="plan-code mono">{{ planRootCode }}</span>
      </p>
      <p v-if="text(payload.summary)" class="plan-summary">{{ text(payload.summary) }}</p>
      <p class="muted">责任角色 {{ text(payload.owner_role) }} · SOP {{ text(payload.sop_ref) }}</p>
      <p v-if="planImpactText()" class="plan-impact"><span class="plan-label">影响范围</span>{{ planImpactText() }}</p>
      <div v-if="planSteps.length" class="plan-steps">
        <span class="plan-label">处置步骤</span>
        <ol>
          <li v-for="(step, index) in planSteps" :key="index">
            <strong>{{ text(step.action_name) || text(step.action_code) }}</strong>
            <span v-if="text(step.action_code) && text(step.action_name)" class="plan-code mono">{{ text(step.action_code) }}</span>
            <div v-if="text(step.detail)" class="plan-step-detail">{{ text(step.detail) }}</div>
            <div v-if="text(step.owner_role)" class="plan-step-owner">负责：{{ text(step.owner_role) }}</div>
          </li>
        </ol>
      </div>
      <ul v-else-if="actions.length" class="list">
        <li v-for="(action, index) in actions" :key="index">{{ action }}</li>
      </ul>
      <p v-if="text(payload.expected_outcome)" class="plan-outcome">
        <span class="plan-label">预期效果</span>{{ text(payload.expected_outcome) }}
      </p>
      <p v-if="text(payload.verification)" class="plan-outcome">
        <span class="plan-label">验收方式</span>{{ text(payload.verification) }}
      </p>
      <div v-if="planPrecautions.length" class="plan-precaution">
        <span class="plan-label">注意事项</span>
        <ul>
          <li v-for="(item, index) in planPrecautions" :key="index">{{ item }}</li>
        </ul>
      </div>
      <p class="ref">digest {{ text(payload.digest) }}</p>
      <div v-if="actionable" class="actions">
        <button class="btn btn--primary" @click="emit('approve')">批准并提交</button>
        <button class="btn" @click="emit('reject')">拒绝</button>
      </div>
    </div>

    <div v-else-if="artifact.type === 'compose'" class="card-body">
      <ol class="path">
        <li v-for="(step, index) in steps" :key="index">
          {{ text(step.id) }} · {{ text(step.tool) }}
        </li>
      </ol>
      <p v-if="records.length" class="muted">
        成功 {{ records.filter((r) => r.ok === true).length }} / {{ records.length }} 步
      </p>
    </div>

    <div v-else-if="artifact.type === 'report'" class="card-body">
      <p class="muted">
        {{ text(reportCard.period_start) }} ~ {{ text(reportCard.period_end) }} · 快照
        {{ text(reportCard.snapshot_digest) }}
      </p>
      <p>
        引用覆盖率 <strong>{{ coveragePct }}%</strong> · 结论
        {{ text(reportCard.conclusion_count) }} 条
      </p>
      <ol class="path">
        <li v-for="(chapter, index) in reportChapters" :key="index">
          {{ text(chapter.title) }}
          <span class="muted"> · {{ text(chapter.conclusion_count) }} 条结论</span>
          <div v-if="chapter.summary" class="muted">{{ text(chapter.summary) }}</div>
        </li>
      </ol>
      <p v-if="unresolvedCount" class="warn">
        有 {{ unresolvedCount }} 条引用无法解析，导出门禁会拦截，请先补齐数据。
      </p>
      <div class="actions">
        <button
          class="btn btn--primary"
          :disabled="unresolvedCount > 0 || exporting !== null"
          @click="exportReport('docx')"
        >
          {{ exporting === 'docx' ? '导出中…' : '导出 Word' }}
        </button>
        <button
          class="btn"
          :disabled="unresolvedCount > 0 || exporting !== null"
          @click="exportReport('markdown')"
        >
          {{ exporting === 'markdown' ? '导出中…' : '导出 Markdown' }}
        </button>
      </div>
      <p v-if="exportError" class="error">{{ exportError }}</p>
      <p class="ref">报告号 {{ text(reportCard.report_id) }}</p>
    </div>

    <div v-else-if="artifact.type === 'sql_result'" class="card-body sql-card">
      <div class="sql-head">
        <span class="sql-status" :class="`sql-status--${sqlStatusTone}`">{{ sqlStatusLabel }}</span>
        <span v-if="sqlAnswered" class="sql-rowcount">共 {{ sqlRowCount }} 行</span>
        <span v-if="sqlAnswered && sqlTruncated" class="sql-truncated-tag">结果已截断</span>
      </div>

      <template v-if="!sqlAnswered">
        <div class="sql-message-block" role="status">
          <p>{{ text(sqlPayload.message) || '本次查询未返回结果数据。' }}</p>
          <p v-if="sqlMissing.length" class="muted">需补充信息：{{ sqlMissing.join('、') }}</p>
          <p v-if="sqlPayload.refusal_code" class="ref">拒绝原因码：{{ text(sqlPayload.refusal_code) }}</p>
        </div>
      </template>

      <template v-else>
        <p v-if="sqlPayload.message" class="sql-message">{{ text(sqlPayload.message) }}</p>

        <dl class="sql-meta">
          <div class="sql-meta__item">
            <dt>查询号</dt>
            <dd class="mono">{{ text(sqlPayload.query_id) || '—' }}</dd>
          </div>
          <div class="sql-meta__item">
            <dt>数据截至</dt>
            <dd>{{ text(sqlPayload.data_as_of) || '—' }}</dd>
          </div>
          <div class="sql-meta__item">
            <dt>数据版本</dt>
            <dd class="mono">{{ text(sqlPayload.dataset_version) || '—' }}</dd>
          </div>
          <div class="sql-meta__item">
            <dt>耗时</dt>
            <dd>{{ sqlMs(sqlPayload.execution_ms) }}</dd>
          </div>
          <div class="sql-meta__item">
            <dt>尝试次数</dt>
            <dd>{{ sqlAttemptCount }} 次</dd>
          </div>
        </dl>

        <p v-if="sqlTruncated" class="sql-truncated" role="note">
          结果已截断：按当前查询上限或 SQL LIMIT 仅返回前 {{ sqlRowCount }} 行（上限触顶属正常结果，并非错误）。
        </p>

        <div class="sql-table-wrap">
          <table v-if="sqlColumns.length" class="sql-table">
            <thead>
              <tr>
                <th
                  v-for="(column, index) in sqlColumns"
                  :key="`col-${index}`"
                  scope="col"
                  :class="{ 'sql-cell--num': sqlNumericColumns[index] }"
                >
                  <span class="sql-col-name">{{ column.name }}</span>
                  <span v-if="column.type" class="sql-col-type">{{ column.type }}</span>
                </th>
              </tr>
            </thead>
            <tbody v-if="sqlRows.length">
              <tr v-for="(row, rowIndex) in sqlRows" :key="`row-${rowIndex}`">
                <td
                  v-for="(column, cellIndex) in sqlColumns"
                  :key="`cell-${rowIndex}-${cellIndex}-${column.name}`"
                  :class="{
                    'sql-cell--num': isNumericCell(row[cellIndex], cellIndex),
                    'sql-cell--null': isNullCell(row[cellIndex]),
                  }"
                >
                  {{ sqlCell(row[cellIndex]) }}
                </td>
              </tr>
            </tbody>
          </table>
          <p v-if="!sqlRows.length" class="sql-empty">0 行：没有符合条件的记录。</p>
          <p v-else-if="!sqlColumns.length" class="sql-empty">结果列信息缺失，无法渲染表格。</p>
        </div>

        <details v-if="sqlText || sqlNormalized" class="sql-details">
          <summary>查看 SQL（模型最终候选）</summary>
          <div v-if="sqlText" class="sql-block">
            <div class="sql-block-head">
              <span class="sql-block-label">模型最终候选 SQL</span>
              <button type="button" class="sql-copy" @click="copySql">{{ copiedSql ? '已复制' : '复制 SQL' }}</button>
            </div>
            <pre class="sql-code">{{ sqlText }}</pre>
          </div>
          <p v-else class="muted">未提供模型候选 SQL。</p>
          <div v-if="sqlNormalized" class="sql-block sql-block--secondary">
            <span class="sql-block-label">服务端执行 SQL（含截断探针）</span>
            <pre class="sql-code sql-code--muted">{{ sqlNormalized }}</pre>
          </div>
        </details>

        <p v-if="sqlPayload.explanation" class="sql-explanation">口径说明：{{ text(sqlPayload.explanation) }}</p>

        <details v-if="sqlAttempts.length" class="sql-details sql-attempts">
          <summary>执行详情（{{ sqlAttempts.length }} 次尝试）</summary>
          <ol class="sql-attempt-list">
            <li v-for="(attempt, index) in sqlAttempts" :key="`attempt-${index}`" class="sql-attempt">
              <div class="sql-attempt-line">
                <span class="mono">#{{ attempt.attempt ?? index + 1 }}</span>
                <span>{{ sqlStage(attempt.stage) }}</span>
                <span
                  class="sql-attempt-state"
                  :class="attempt.ok ? 'sql-attempt-state--ok' : 'sql-attempt-state--bad'"
                >
                  {{ sqlAttemptState(attempt) }}
                </span>
                <span class="weak">{{ sqlMs(attempt.execution_ms) }}</span>
              </div>
              <div v-if="attempt.request_id || attempt.query_id" class="sql-attempt-meta mono weak">
                <span v-if="attempt.request_id">request {{ attempt.request_id }}</span>
                <span v-if="attempt.query_id">query {{ attempt.query_id }}</span>
              </div>
            </li>
          </ol>
        </details>
      </template>
    </div>

    <div v-else class="card-body">
      <ul class="list">
        <li v-for="(ref, index) in citationItems" :key="index" class="ref">{{ ref }}</li>
      </ul>
    </div>
  </div>
</template>

<style scoped>
.card {
  border: 1px solid var(--so-border);
  border-radius: 8px;
  background: var(--so-surface);
  padding: 10px 12px;
  margin-top: 8px;
}

.card-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}

.badge {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--so-bg);
  color: var(--so-text-muted);
}

.title {
  font-size: 13px;
  font-weight: 600;
}

.card-body {
  font-size: 13px;
  line-height: 1.6;
}

.metric-total {
  margin: 0 0 6px;
}

.muted {
  color: var(--so-text-muted);
}

.list,
.path {
  margin: 4px 0;
  padding-left: 18px;
}

.ref {
  font-size: 12px;
  color: var(--so-text-muted);
  word-break: break-all;
}

.mini-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}

.mini-table td {
  padding: 2px 4px;
  border-bottom: 1px solid var(--so-border);
}

.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.tag {
  margin-left: 6px;
  font-size: 11px;
  padding: 0 4px;
  border-radius: 4px;
  background: rgba(217, 119, 6, 0.12);
  color: #b45309;
}

.plan-summary {
  margin: 4px 0 6px;
}

.plan-code {
  margin-left: 6px;
  font-size: 11px;
  font-weight: 400;
  color: var(--so-text-muted);
}

.plan-label {
  display: inline-block;
  margin-right: 6px;
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--so-bg);
  color: var(--so-text-muted);
  font-size: 11px;
}

.plan-impact,
.plan-outcome {
  margin: 8px 0 0;
}

.plan-steps {
  margin-top: 8px;
}

.plan-steps ol {
  margin: 4px 0 0;
  padding-left: 18px;
}

.plan-steps li {
  margin: 4px 0;
}

.plan-step-detail {
  margin-top: 2px;
  color: var(--so-text-muted);
  font-size: 12px;
}

.plan-step-owner {
  margin-top: 1px;
  color: var(--so-text-muted);
  font-size: 11px;
}

.plan-precaution {
  margin-top: 8px;
}

.plan-precaution ul {
  margin: 4px 0 0;
  padding-left: 18px;
  color: var(--so-text-muted);
  font-size: 12px;
}

.actions {
  display: flex;
  gap: 8px;
  margin-top: 8px;
}

.warn {
  margin: 6px 0 0;
  font-size: 12px;
  color: var(--so-warning, #b45309);
}

.error {
  margin: 6px 0 0;
  font-size: 12px;
  color: var(--so-danger);
}

.btn {
  padding: 4px 10px;
  border: 1px solid var(--so-border);
  border-radius: 6px;
  background: var(--so-surface);
  font-size: 12px;
  cursor: pointer;
}

.btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.btn--primary {
  background: var(--so-brand);
  border-color: var(--so-brand);
  color: #fff;
}

/* ---------- Text2SQL 结果卡（sql_result） ---------- */
.sql-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}

.sql-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.sql-status {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 4px;
  font-size: 11px;
  font-weight: 500;
}

.sql-status--ok {
  background: var(--so-success-weak);
  color: var(--so-success);
}

.sql-status--warn {
  background: var(--so-warning-weak);
  color: var(--so-warning);
}

.sql-status--bad {
  background: var(--so-danger-weak);
  color: var(--so-danger);
}

.sql-rowcount {
  color: var(--so-text-muted);
  font-size: 12px;
}

.sql-truncated-tag {
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--so-warning-weak);
  color: var(--so-warning);
  font-size: 11px;
}

.sql-message {
  margin: 0;
}

.sql-message-block {
  padding: 8px 10px;
  border: 1px solid var(--so-border);
  border-left: 3px solid var(--so-warning);
  border-radius: var(--so-radius-sm);
  background: var(--so-bg);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.sql-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 16px;
  margin: 0;
  padding: 6px 8px;
  border-radius: var(--so-radius-sm);
  background: var(--so-bg);
  font-size: 12px;
}

.sql-meta__item {
  display: flex;
  align-items: baseline;
  gap: 5px;
  min-width: 0;
}

.sql-meta dt {
  color: var(--so-text-weak);
  flex-shrink: 0;
}

.sql-meta dd {
  margin: 0;
  color: var(--so-text);
  word-break: break-all;
}

.sql-truncated {
  margin: 0;
  padding: 5px 8px;
  border-radius: var(--so-radius-sm);
  background: var(--so-warning-weak);
  color: var(--so-warning);
  font-size: 12px;
}

.sql-table-wrap {
  max-width: 100%;
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
}

.sql-table {
  width: max-content;
  min-width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}

.sql-table th {
  padding: 6px 9px;
  border-bottom: 1px solid var(--so-border);
  background: var(--so-bg);
  color: var(--so-text);
  font-weight: 500;
  text-align: left;
  white-space: nowrap;
}

.sql-table td {
  padding: 5px 9px;
  border-bottom: 1px solid var(--so-border);
  vertical-align: top;
  max-width: 360px;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.sql-table tbody tr:last-child td {
  border-bottom: none;
}

.sql-table th.sql-cell--num,
.sql-table td.sql-cell--num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.sql-table td.sql-cell--null {
  color: var(--so-text-weak);
}

.sql-col-name {
  color: var(--so-text);
}

.sql-col-type {
  margin-left: 5px;
  color: var(--so-text-weak);
  font-size: 10px;
  font-weight: 400;
}

.sql-empty {
  margin: 0;
  padding: 12px;
  background: var(--so-surface);
  color: var(--so-text-muted);
  font-size: 12px;
  text-align: center;
}

.sql-details {
  font-size: 12px;
}

.sql-details > summary {
  cursor: pointer;
  user-select: none;
  color: var(--so-text-muted);
}

.sql-block {
  margin-top: 8px;
}

.sql-block-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 4px;
}

.sql-block-label {
  color: var(--so-text-muted);
  font-size: 12px;
}

.sql-copy {
  padding: 2px 8px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
  background: var(--so-surface);
  font-size: 11px;
  cursor: pointer;
}

.sql-copy:hover {
  background: var(--so-bg);
}

.sql-code {
  margin: 0;
  padding: 8px 10px;
  border-radius: var(--so-radius-sm);
  background: var(--so-bg);
  font-family: var(--so-mono);
  font-size: 11.5px;
  line-height: 1.55;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  overflow: auto;
  max-height: 220px;
}

.sql-code--muted {
  color: var(--so-text-muted);
}

.sql-block--secondary {
  margin-top: 10px;
}

.sql-explanation {
  margin: 0;
  color: var(--so-text-muted);
  font-size: 12px;
}

.sql-attempt-list {
  margin: 6px 0 0;
  padding: 0 0 0 18px;
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.sql-attempt-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.sql-attempt-state {
  padding: 0 5px;
  border-radius: var(--so-radius-sm);
  font-size: 11px;
}

.sql-attempt-state--ok {
  background: var(--so-success-weak);
  color: var(--so-success);
}

.sql-attempt-state--bad {
  background: var(--so-danger-weak);
  color: var(--so-danger);
}

.sql-attempt-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  word-break: break-all;
}

@media (max-width: 640px) {
  .sql-table td {
    max-width: 220px;
  }

  .sql-meta {
    gap: 4px 10px;
  }
}
</style>
