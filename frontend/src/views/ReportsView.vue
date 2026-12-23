<script setup lang="ts">
/** 报告中心：按模板与时间窗生成报告，查看章节、结论与证据，支持导出与对比。 */
import { computed, onMounted, ref } from 'vue'

import Drawer from '@/components/ui/Drawer.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import FormField from '@/components/ui/FormField.vue'
import PageHeader from '@/components/ui/PageHeader.vue'
import TechDetail from '@/components/ui/TechDetail.vue'
import { useToast } from '@/components/ui/toast'
import { client } from '@/api/client'
import { contractsApi, type ContractListItem } from '@/api/contracts'
import {
  ATTRIBUTION_TEMPLATE_ID,
  MONTHLY_TEMPLATE_ID,
  openDownload,
  reportsApi,
  type ReportBlock,
  type ReportDoc,
  type ReportExport,
  type ReportFormat,
  type ReportListItem,
} from '@/api/reports'
import type { AnomalyItem } from '@/api/types'
import { scopeText } from '@/utils/labels'

const TEMPLATE_LABEL: Record<string, string> = {
  [MONTHLY_TEMPLATE_ID]: '月度服务监控报告',
  [ATTRIBUTION_TEMPLATE_ID]: '单异常归因报告',
}

const KIND_LABEL: Record<string, string> = {
  fact: '事实',
  inference: '推断',
  pending: '待补',
}

const FORMAT_LABEL: Record<string, string> = {
  docx: 'Word',
  markdown: 'Markdown',
}

const toast = useToast()

const form = ref({
  template_id: MONTHLY_TEMPLATE_ID,
  period_start: '',
  period_end: '',
  case_id: '',
  contract_no: '',
  unavailable_minutes: '' as string,
})

const items = ref<ReportListItem[]>([])
const anomalies = ref<AnomalyItem[]>([])
const contracts = ref<ContractListItem[]>([])
const doc = ref<ReportDoc | null>(null)
const exports = ref<ReportExport[]>([])
const compareIds = ref<string[]>([])
const loadingList = ref(false)
const generating = ref(false)
const exporting = ref<ReportFormat | null>(null)
const newOpen = ref(false)
const error = ref<string | null>(null)

const isAttribution = computed(() => form.value.template_id === ATTRIBUTION_TEMPLATE_ID)
const bodyChapters = computed(() =>
  (doc.value?.chapters ?? []).filter((chapter) => chapter.key !== 'evidence_appendix'),
)
const coveragePct = computed(() => Math.round((doc.value?.citation_coverage ?? 0) * 100))
const unresolved = computed(() => doc.value?.unresolved_refs ?? [])
const pendingCount = computed(() =>
  (doc.value?.chapters ?? []).reduce(
    (sum, chapter) => sum + chapter.conclusions.filter((item) => item.kind === 'pending').length,
    0,
  ),
)

const compared = computed(() =>
  compareIds.value
    .map((id) => items.value.find((item) => item.report_id === id))
    .filter((item): item is ReportListItem => Boolean(item)),
)

const compareRows = computed(() => {
  if (compared.value.length !== 2) return []
  const [a, b] = compared.value
  return [
    { label: '时间窗', a: periodOf(a), b: periodOf(b) },
    { label: '模板', a: TEMPLATE_LABEL[a.template_id] ?? a.template_id, b: TEMPLATE_LABEL[b.template_id] ?? b.template_id },
    { label: '数据版本', a: a.snapshot_digest === b.snapshot_digest ? '数据一致' : '数据不同', b: a.snapshot_digest === b.snapshot_digest ? '数据一致' : '数据不同' },
    { label: '证据覆盖率', a: `${Math.round(a.citation_coverage * 100)}%`, b: `${Math.round(b.citation_coverage * 100)}%` },
    { label: '未解析引用', a: String(a.unresolved_count), b: String(b.unresolved_count) },
    { label: '生成时间', a: displayTime(a.generated_at), b: displayTime(b.generated_at) },
  ]
})

const sameDigest = computed(
  () => compared.value.length === 2 && compared.value[0].snapshot_digest === compared.value[1].snapshot_digest,
)

function periodOf(item: { period_start: string | null; period_end: string | null }): string {
  return `${item.period_start ?? '—'} ~ ${item.period_end ?? '—'}`
}

function displayTime(value: string): string {
  return value.replace('T', ' ').slice(0, 16)
}

function text(value: unknown): string {
  if (value === null || value === undefined) return ''
  return String(value)
}

async function loadList(): Promise<void> {
  loadingList.value = true
  try {
    const result = await reportsApi.list()
    items.value = result.items
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载报告列表失败'
  } finally {
    loadingList.value = false
  }
}

function openNew(): void {
  form.value = {
    template_id: MONTHLY_TEMPLATE_ID,
    period_start: '',
    period_end: '',
    case_id: '',
    contract_no: '',
    unavailable_minutes: '',
  }
  newOpen.value = true
}

async function generate(): Promise<void> {
  generating.value = true
  error.value = null
  try {
    const minutes = Number.parseInt(form.value.unavailable_minutes, 10)
    const contractNo = form.value.contract_no.trim()
    const created = await reportsApi.create({
      template_id: form.value.template_id,
      period_start: form.value.period_start || null,
      period_end: form.value.period_end || null,
      case_id: isAttribution.value ? form.value.case_id.trim() || null : null,
      contract_no: contractNo || null,
      unavailable_minutes:
        contractNo && Number.isFinite(minutes) && minutes > 0 ? { [contractNo]: minutes } : null,
      generated_by: 'web',
    })
    newOpen.value = false
    await loadList()
    await open(created.report_id)
    toast.success('报告已生成')
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '生成报告失败')
  } finally {
    generating.value = false
  }
}

async function open(reportId: string): Promise<void> {
  error.value = null
  try {
    doc.value = await reportsApi.get(reportId)
    const records = await reportsApi.listExports(reportId)
    exports.value = records.items
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载报告失败'
  }
}

async function exportReport(format: ReportFormat): Promise<void> {
  if (!doc.value) return
  exporting.value = format
  error.value = null
  try {
    const record = await reportsApi.createExport(doc.value.report_id, format, 'web')
    openDownload(record.download_url)
    toast.success(record.reused ? '已复用同一数据版本的导出文件' : `已导出 ${record.file_name}`)
    const records = await reportsApi.listExports(doc.value.report_id)
    exports.value = records.items
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '导出失败')
  } finally {
    exporting.value = null
  }
}

function toggleCompare(reportId: string): void {
  const picked = compareIds.value
  if (picked.includes(reportId)) {
    compareIds.value = picked.filter((id) => id !== reportId)
    return
  }
  compareIds.value = [...picked.slice(-1), reportId]
}

function blockRows(block: ReportBlock): string[][] {
  return Array.isArray(block.rows) ? block.rows : []
}

function blockCards(block: ReportBlock): Record<string, unknown>[] {
  return Array.isArray(block.cards) ? block.cards : []
}

onMounted(async () => {
  await loadList()
  const [anomalyRes, contractRes] = await Promise.allSettled([
    client.get<AnomalyItem[]>('/api/v1/dashboard/anomalies?limit=100'),
    contractsApi.list(),
  ])
  if (anomalyRes.status === 'fulfilled') anomalies.value = anomalyRes.value
  if (contractRes.status === 'fulfilled') contracts.value = contractRes.value.items
})
</script>

<template>
  <section class="so-page reports">
    <PageHeader title="报告中心" description="生成、查看与导出运营报告">
      <template #actions>
        <button class="so-btn" :disabled="loadingList" @click="loadList">
          {{ loadingList ? '刷新中…' : '刷新' }}
        </button>
        <button class="so-btn so-btn--primary" @click="openNew">新建报告</button>
      </template>
    </PageHeader>

    <p v-if="error" class="so-error-line">{{ error }}</p>

    <div class="layout">
      <aside class="list-panel">
        <div v-if="!items.length" class="list-empty">
          <EmptyState text="还没有报告。点右上角「新建报告」生成第一份。">
            <button class="so-btn so-btn--primary" @click="openNew">新建报告</button>
          </EmptyState>
        </div>
        <ul v-else class="report-list">
          <li
            v-for="item in items"
            :key="item.report_id"
            class="report-item"
            :class="{ 'report-item--active': doc?.report_id === item.report_id }"
          >
            <button class="report-main" type="button" @click="open(item.report_id)">
              <span class="report-title">{{ item.title }}</span>
              <span class="report-meta">{{ TEMPLATE_LABEL[item.template_id] ?? item.template_id }} · {{ periodOf(item) }}</span>
              <span class="report-meta">证据覆盖率 {{ Math.round(item.citation_coverage * 100) }}%</span>
              <span v-if="item.unresolved_count" class="report-warn">{{ item.unresolved_count }} 条引用未解析</span>
            </button>
            <label class="compare-toggle">
              <input
                type="checkbox"
                :checked="compareIds.includes(item.report_id)"
                @change="toggleCompare(item.report_id)"
              />
              对比
            </label>
          </li>
        </ul>

        <div v-if="compared.length === 2" class="compare-box">
          <h3>报告对比</h3>
          <p class="muted">{{ sameDigest ? '两份报告的数据版本一致。' : '两份报告的数据版本不同。' }}</p>
          <table class="so-table">
            <thead>
              <tr>
                <th></th>
                <th>{{ compared[0].report_id }}</th>
                <th>{{ compared[1].report_id }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in compareRows" :key="row.label">
                <td class="muted">{{ row.label }}</td>
                <td>{{ row.a }}</td>
                <td>{{ row.b }}</td>
              </tr>
            </tbody>
          </table>
          <TechDetail>
            <p>数据版本：<span class="mono">{{ compared[0].snapshot_digest }}</span></p>
            <p>数据版本：<span class="mono">{{ compared[1].snapshot_digest }}</span></p>
          </TechDetail>
        </div>
      </aside>

      <div class="detail-panel">
        <template v-if="doc">
          <header class="detail-head">
            <div>
              <h2>{{ doc.title }}</h2>
              <p class="detail-meta">
                {{ TEMPLATE_LABEL[doc.template_id] ?? doc.template_id }} ·
                {{ periodOf(doc) }} · 生成于 {{ displayTime(doc.generated_at) }}
              </p>
            </div>
            <div class="export-bar">
              <button
                class="so-btn so-btn--primary"
                :disabled="unresolved.length > 0 || exporting !== null"
                @click="exportReport('docx')"
              >
                {{ exporting === 'docx' ? '导出中…' : '导出 Word' }}
              </button>
              <button
                class="so-btn"
                :disabled="unresolved.length > 0 || exporting !== null"
                @click="exportReport('markdown')"
              >
                {{ exporting === 'markdown' ? '导出中…' : '导出 Markdown' }}
              </button>
            </div>
          </header>

          <p v-if="unresolved.length" class="so-error-line">
            有 {{ unresolved.length }} 条引用无法解析，暂不能导出，请先补齐数据。
          </p>
          <p v-if="pendingCount" class="pending-note">
            有 {{ pendingCount }} 条结论待补充依据，可先查看「待补」标记的结论。
          </p>

          <div class="coverage">
            <span class="coverage-label">证据覆盖率</span>
            <div class="coverage-bar"><div class="coverage-fill" :style="{ width: `${coveragePct}%` }" /></div>
            <strong>{{ coveragePct }}%</strong>
          </div>

          <article v-for="chapter in bodyChapters" :key="chapter.key" class="chapter">
            <h3>{{ chapter.title }}</h3>
            <div v-for="(block, index) in chapter.blocks" :key="index" class="block">
              <p v-if="block.title" class="block-title">{{ block.title }}</p>
              <p v-if="block.kind === 'paragraph'" class="block-text">{{ block.text }}</p>
              <ul v-else-if="block.kind === 'bullets'">
                <li v-for="(item, i) in block.items" :key="i">{{ item }}</li>
              </ul>
              <div v-else-if="block.kind === 'kpi_cards'" class="cards">
                <div v-for="(card, i) in blockCards(block)" :key="i" class="kpi">
                  <span class="muted">{{ text(card.label) }}</span>
                  <strong>{{ text(card.value) }}</strong>
                  <span class="muted">{{ text(card.delta) }}</span>
                </div>
              </div>
              <table v-else-if="block.kind === 'table'" class="so-table">
                <thead>
                  <tr>
                    <th v-for="(column, i) in block.columns" :key="i">{{ column }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(row, i) in blockRows(block)" :key="i">
                    <td v-for="(cell, j) in row" :key="j">{{ cell }}</td>
                  </tr>
                </tbody>
              </table>
              <p v-if="block.source_ref" class="block-source" :title="block.source_ref">依据 {{ block.source_ref }}</p>
            </div>

            <ul class="conclusions">
              <li v-for="(conclusion, index) in chapter.conclusions" :key="index">
                <span class="kind" :class="`kind--${conclusion.kind}`">
                  {{ KIND_LABEL[conclusion.kind] ?? conclusion.kind }}
                </span>
                {{ conclusion.text }}
                <span v-if="conclusion.confidence !== null" class="muted"> · 置信度 {{ conclusion.confidence }}</span>
                <div class="refs">{{ conclusion.evidence_refs.join(' · ') }}</div>
              </li>
            </ul>
          </article>

          <section class="appendix">
            <h3>证据附录</h3>
            <p v-if="!doc.evidence_appendix.length" class="muted">没有引用。</p>
            <table v-else class="so-table">
              <thead>
                <tr>
                  <th>引用</th>
                  <th>说明</th>
                  <th>是否解析</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="entry in doc.evidence_appendix" :key="entry.ref">
                  <td class="mono" :title="entry.ref">{{ entry.ref }}</td>
                  <td>{{ entry.label }}</td>
                  <td>{{ entry.resolved ? '已解析' : '未解析' }}</td>
                </tr>
              </tbody>
            </table>
            <TechDetail>
              <pre>{{ JSON.stringify(doc.evidence_appendix, null, 2) }}</pre>
            </TechDetail>
          </section>

          <details v-if="exports.length" class="exports">
            <summary>导出记录（{{ exports.length }}）</summary>
            <table class="so-table">
              <thead>
                <tr>
                  <th>格式</th>
                  <th>文件</th>
                  <th style="text-align: right">大小</th>
                  <th>时间</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="record in exports" :key="record.export_id">
                  <td>{{ FORMAT_LABEL[record.format] ?? record.format }}</td>
                  <td>
                    <a :href="record.download_url" target="_blank" rel="noopener noreferrer">{{ record.file_name }}</a>
                  </td>
                  <td style="text-align: right" class="tabular">{{ record.bytes }} 字节</td>
                  <td class="tabular">{{ displayTime(record.created_at) }}</td>
                </tr>
              </tbody>
            </table>
          </details>

          <TechDetail>
            <p>报告编号：<span class="mono">{{ doc.report_id }}</span></p>
            <p>模板版本：<span class="mono">{{ doc.template_id }} {{ doc.template_version }}</span></p>
            <p>数据版本：<span class="mono">{{ doc.snapshot_digest }}</span></p>
            <pre>{{ JSON.stringify(doc.versions, null, 2) }}</pre>
          </TechDetail>
        </template>
        <EmptyState v-else text="从左侧选择一份报告，查看章节、结论与证据。" />
      </div>
    </div>

    <Drawer :open="newOpen" title="新建报告" subtitle="选择模板和时间窗，生成后可导出" @close="newOpen = false">
      <FormField label="报告模板" required>
        <select v-model="form.template_id" class="so-select">
          <option v-for="(label, id) in TEMPLATE_LABEL" :key="id" :value="id">{{ label }}</option>
        </select>
      </FormField>
      <div class="form-row">
        <FormField label="起始日期">
          <input v-model="form.period_start" class="so-input" type="date" />
        </FormField>
        <FormField label="结束日期">
          <input v-model="form.period_end" class="so-input" type="date" />
        </FormField>
      </div>
      <FormField v-if="isAttribution" label="关联异常">
        <select v-model="form.case_id" class="so-select">
          <option value="">不关联</option>
          <option v-for="event in anomalies" :key="event.case_id" :value="event.case_id">
            {{ event.case_id }} · {{ event.metric_name }} · {{ scopeText(event.scope) }}
          </option>
        </select>
      </FormField>
      <FormField label="关联合同（可选）">
        <select v-model="form.contract_no" class="so-select">
          <option value="">不关联</option>
          <option v-for="contract in contracts" :key="contract.contract_no" :value="contract.contract_no">
            {{ contract.contract_no }} · {{ contract.customer_name || '客户未注明' }}
          </option>
        </select>
      </FormField>
      <FormField v-if="form.contract_no" label="不可用分钟数">
        <input v-model="form.unavailable_minutes" class="so-input" inputmode="numeric" placeholder="经确认后填写" />
      </FormField>
      <template #footer>
        <button class="so-btn" @click="newOpen = false">取消</button>
        <button class="so-btn so-btn--primary" :disabled="generating" @click="generate">
          {{ generating ? '生成中…' : '生成报告' }}
        </button>
      </template>
    </Drawer>
  </section>
</template>

<style scoped>
.reports {
  max-width: 1360px;
}

.layout {
  display: grid;
  grid-template-columns: 310px minmax(0, 1fr);
  gap: 12px;
  align-items: start;
}

.list-panel,
.detail-panel {
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-surface);
  padding: 12px;
  min-width: 0;
}

.list-panel {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.report-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.report-item {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  padding: 8px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
}

.report-item--active {
  border-color: var(--so-brand);
  background: var(--so-brand-weak);
}

.report-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
  border: 0;
  background: transparent;
  color: inherit;
  text-align: left;
  cursor: pointer;
  padding: 0;
  font: inherit;
}

.report-title {
  font-size: 13px;
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.report-meta {
  color: var(--so-text-muted);
  font-size: 11px;
}

.report-warn {
  color: var(--so-warning);
  font-size: 11px;
}

.compare-toggle {
  display: flex;
  align-items: center;
  gap: 3px;
  color: var(--so-text-muted);
  font-size: 11px;
  white-space: nowrap;
}

.compare-box {
  padding-top: 10px;
  border-top: 1px solid var(--so-border);
}

.compare-box h3 {
  margin: 0 0 6px;
  font-size: 12px;
}

.detail-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px;
}

.detail-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
}

.detail-head h2 {
  margin: 0;
  font-size: 16px;
}

.detail-meta {
  margin: 3px 0 0;
  color: var(--so-text-muted);
  font-size: 12px;
}

.export-bar {
  display: flex;
  gap: 8px;
  flex-shrink: 0;
}

.coverage {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 12px;
}

.coverage-label {
  color: var(--so-text-muted);
  white-space: nowrap;
}

.coverage-bar {
  flex: 1;
  height: 6px;
  background: var(--so-bg);
  border-radius: 3px;
  overflow: hidden;
}

.coverage-fill {
  height: 100%;
  background: var(--so-brand);
}

.pending-note {
  margin: 0;
  color: var(--so-warning);
  font-size: 12px;
}

.chapter {
  border-top: 1px solid var(--so-border);
  padding-top: 12px;
}

.chapter h3 {
  margin: 0 0 8px;
  font-size: 13px;
}

.block {
  margin: 8px 0;
  font-size: 13px;
}

.block-title {
  margin: 0 0 4px;
  font-size: 12px;
  font-weight: 600;
}

.block-text {
  margin: 0;
  line-height: 1.7;
}

.block-source {
  margin: 4px 0 0;
  color: var(--so-text-weak);
  font-size: 11px;
  word-break: break-all;
}

.cards {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
  gap: 8px;
}

.kpi {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 8px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
  font-size: 12px;
}

.conclusions {
  margin: 8px 0 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 13px;
  line-height: 1.6;
}

.kind {
  display: inline-block;
  margin-right: 6px;
  padding: 0 6px;
  border-radius: var(--so-radius-sm);
  background: var(--so-bg);
  color: var(--so-text-muted);
  font-size: 11px;
}

.kind--fact {
  color: var(--so-success);
}

.kind--inference {
  color: var(--so-brand);
}

.kind--pending {
  color: var(--so-warning);
}

.refs {
  color: var(--so-text-weak);
  font-family: var(--so-mono);
  font-size: 11px;
  word-break: break-all;
}

.appendix {
  display: flex;
  flex-direction: column;
  gap: 8px;
  border-top: 1px solid var(--so-border);
  padding-top: 12px;
}

.appendix h3 {
  margin: 0;
  font-size: 13px;
}

.exports summary {
  cursor: pointer;
  color: var(--so-text-muted);
  font-size: 12px;
}

.exports table {
  margin-top: 8px;
}

.form-row {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
}

.muted {
  color: var(--so-text-muted);
  font-size: 12px;
}

@media (max-width: 980px) {
  .layout {
    grid-template-columns: 1fr;
  }
}
</style>
