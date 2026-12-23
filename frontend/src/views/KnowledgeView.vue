<script setup lang="ts">
/** 知识维护：维护归因用的口径、案例与处置规则，支持修订、灰度、影响面预览、停用与回滚。 */
import { computed, onMounted, ref } from 'vue'

import EmptyState from '@/components/ui/EmptyState.vue'
import FormField from '@/components/ui/FormField.vue'
import PageHeader from '@/components/ui/PageHeader.vue'
import Panel from '@/components/ui/Panel.vue'
import TechDetail from '@/components/ui/TechDetail.vue'
import { useToast } from '@/components/ui/toast'
import { ApiError, client } from '@/api/client'
import type { AnomalyItem, ImpactPreview, KnowledgeDoc, KnowledgeStatus } from '@/api/types'
import { useAuthStore } from '@/stores/auth'
import { KIND_LABEL, kindLabel, scopeText } from '@/utils/labels'
import { renderMarkdown } from '@/utils/markdown'

interface Version {
  version_id: string
  version: number
  actor: string
  reason: string
  at: string
}

const auth = useAuthStore()
const toast = useToast()

const status = ref<KnowledgeStatus | null>(null)
const docs = ref<KnowledgeDoc[]>([])
const total = ref(0)
const anomalies = ref<AnomalyItem[]>([])
const selected = ref<KnowledgeDoc | null>(null)
const draftBody = ref('')
const kind = ref('')
const query = ref('')
const reason = ref('')
const grayRegion = ref('')
const preview = ref<ImpactPreview | null>(null)
const versions = ref<Version[]>([])
const loading = ref(false)
const saving = ref(false)
const previewing = ref(false)
const previewMode = ref<'edit' | 'preview'>('edit')
const error = ref<string | null>(null)

const REGIONS = ['华南', '华东', '华北', '西南', '华中']
const KIND_ORDER = Object.keys(KIND_LABEL)

const actorName = computed(() => auth.user?.username || auth.user?.display_name || 'operator')

const kinds = computed(() => {
  const byKind = status.value?.by_kind ?? {}
  const keys = KIND_ORDER.filter((key) => (byKind[key] ?? 0) > 0)
  for (const key of Object.keys(byKind)) {
    if (!keys.includes(key)) keys.push(key)
  }
  return [
    { value: '', label: '全部类型', count: Object.values(byKind).reduce((sum, value) => sum + value, 0) },
    ...keys.map((key) => ({ value: key, label: kindLabel(key), count: byKind[key] ?? 0 })),
  ]
})

const anomalyById = computed(() => {
  const map = new Map<string, AnomalyItem>()
  for (const item of anomalies.value) map.set(item.case_id, item)
  return map
})

const predictedCases = computed(() => preview.value?.predicted.eval_cases ?? [])
const changedCases = computed(() => preview.value?.actual_rerun.changed_cases ?? [])
const previewHitCount = computed(() => {
  const accuracy = preview.value?.prediction_accuracy ?? 0
  return Math.round(accuracy * changedCases.value.length)
})

function caseText(caseId: string): string {
  const event = anomalyById.value.get(caseId)
  if (!event) return caseId
  return `${caseId} · ${event.metric_name} · ${scopeText(event.scope)}`
}

function messageOf(err: unknown, fallback: string): string {
  return err instanceof ApiError ? err.detail.message : err instanceof Error ? err.message : fallback
}

async function loadStatus(): Promise<void> {
  status.value = await client.get<KnowledgeStatus>('/api/v1/knowledge/status')
  versions.value = (await client.get<{ items: Version[] }>('/api/v1/knowledge/versions')).items
}

async function loadDocs(): Promise<void> {
  loading.value = true
  error.value = null
  try {
    const params = new URLSearchParams()
    if (kind.value) params.set('kind', kind.value)
    if (query.value.trim()) params.set('q', query.value.trim())
    const result = await client.get<{ items: KnowledgeDoc[]; total: number }>(`/api/v1/knowledge/docs?${params}`)
    docs.value = result.items
    total.value = result.total
    const keepId = selected.value?.id
    const next = keepId ? result.items.find((item) => item.id === keepId) : undefined
    if (next) selectDoc(next)
    else if (result.items.length && !result.items.some((item) => item.id === selected.value?.id)) {
      selectDoc(result.items[0]!)
    } else if (!result.items.length) {
      selected.value = null
    }
  } catch (err) {
    error.value = messageOf(err, '知识条目加载失败')
  } finally {
    loading.value = false
  }
}

function selectDoc(doc: KnowledgeDoc): void {
  selected.value = doc
  draftBody.value = doc.body
  preview.value = null
  previewMode.value = 'edit'
}

function pickKind(value: string): void {
  kind.value = value
  void loadDocs()
}

async function refreshAll(): Promise<void> {
  await Promise.all([loadStatus(), loadDocs()])
}

async function runImpactPreview(): Promise<void> {
  if (!selected.value) return
  previewing.value = true
  error.value = null
  try {
    preview.value = await client.post<ImpactPreview>('/api/v1/knowledge/impact-preview', {
      doc_id: selected.value.id,
      patch: { body: draftBody.value },
    })
  } catch (err) {
    error.value = messageOf(err, '影响面预览失败')
  } finally {
    previewing.value = false
  }
}

async function submitPatch(): Promise<void> {
  if (!selected.value || saving.value) return
  if (!reason.value.trim()) {
    toast.error('请填写变更理由')
    return
  }
  saving.value = true
  try {
    const id = selected.value.id
    await client.post(`/api/v1/knowledge/docs/${encodeURIComponent(id)}/patch`, {
      patch: { body: draftBody.value },
      actor: actorName.value,
      reason: reason.value.trim(),
      gray_scope: grayRegion.value ? { region: grayRegion.value } : null,
    })
    reason.value = ''
    toast.success(grayRegion.value ? `修订已提交，仅对${grayRegion.value}生效` : '修订已生效并生成新版本')
    await refreshAll()
    const updated = docs.value.find((item) => item.id === id)
    if (updated) selectDoc(updated)
  } catch (err) {
    toast.error(messageOf(err, '提交修订失败'))
  } finally {
    saving.value = false
  }
}

async function disableDoc(): Promise<void> {
  if (!selected.value) return
  if (!window.confirm(`停用后「${selected.value.title}」将不再参与检索，确认停用？`)) return
  try {
    await client.post(`/api/v1/knowledge/docs/${encodeURIComponent(selected.value.id)}/disable`, {
      actor: actorName.value,
      reason: reason.value.trim() || '停用',
    })
    toast.success('已停用该知识条目')
    selected.value = null
    await refreshAll()
  } catch (err) {
    toast.error(messageOf(err, '停用失败'))
  }
}

async function rollback(version: Version): Promise<void> {
  if (!window.confirm(`确认回滚到 v${version.version}？回滚会生成一条新的版本记录。`)) return
  try {
    await client.post(`/api/v1/knowledge/versions/${encodeURIComponent(version.version_id)}/rollback`, {
      actor: actorName.value,
    })
    toast.success(`已回滚到 v${version.version}`)
    await refreshAll()
  } catch (err) {
    toast.error(messageOf(err, '回滚失败'))
  }
}

onMounted(async () => {
  try {
    await Promise.all([loadStatus(), loadDocs()])
  } catch (err) {
    error.value = messageOf(err, '加载知识维护数据失败')
  }
  try {
    anomalies.value = await client.get<AnomalyItem[]>('/api/v1/dashboard/anomalies?limit=100')
  } catch {
    anomalies.value = []
  }
})
</script>

<template>
  <section class="so-page">
    <PageHeader title="知识维护" description="维护归因用的口径、案例与处置规则">
      <template #actions>
        <span v-if="status" class="header-stats">
          知识条目 {{ status.base_docs }} · 当前版本 v{{ status.overlay_version }} · 灰度中 {{ status.patched_docs.length }} 条
        </span>
      </template>
    </PageHeader>

    <p v-if="error" class="so-error-line">{{ error }}</p>

    <div class="knowledge-grid">
      <Panel title="知识目录">
        <div class="kind-list">
          <button
            v-for="item in kinds"
            :key="item.value"
            type="button"
            class="kind-item"
            :class="{ 'kind-item--active': kind === item.value }"
            @click="pickKind(item.value)"
          >
            <span>{{ item.label }}</span>
            <span class="kind-count">{{ item.count }}</span>
          </button>
        </div>
        <div class="search-row">
          <input
            v-model="query"
            class="so-input"
            placeholder="搜索标题或正文"
            @keyup.enter="loadDocs"
          />
          <button class="so-btn" @click="loadDocs">搜索</button>
        </div>
        <p class="list-meta">当前筛选 {{ total }} 条</p>
        <ul v-if="docs.length" class="doc-list">
          <li
            v-for="doc in docs"
            :key="doc.id"
            class="doc-item"
            :class="{ 'doc-item--active': selected?.id === doc.id }"
            @click="selectDoc(doc)"
          >
            <span class="doc-kind">{{ kindLabel(doc.kind) }}</span>
            <span class="doc-title">{{ doc.title }}</span>
          </li>
        </ul>
        <EmptyState v-else :text="loading ? '正在加载…' : '没有符合条件的知识条目。'" />
      </Panel>

      <Panel :title="selected ? `修订：${selected.title}` : '修订'">
        <template v-if="selected">
          <div class="editor-toolbar">
            <span class="doc-meta">{{ kindLabel(selected.kind) }} · 条目 {{ selected.id.slice(0, 12) }}</span>
            <div class="mode-switch">
              <button
                type="button"
                class="so-btn so-btn--sm"
                :class="{ 'so-btn--primary': previewMode === 'edit' }"
                @click="previewMode = 'edit'"
              >
                编辑
              </button>
              <button
                type="button"
                class="so-btn so-btn--sm"
                :class="{ 'so-btn--primary': previewMode === 'preview' }"
                @click="previewMode = 'preview'"
              >
                预览
              </button>
            </div>
          </div>

          <textarea
            v-if="previewMode === 'edit'"
            v-model="draftBody"
            class="so-textarea body-editor"
            rows="12"
            placeholder="请输入知识条目正文"
          />
          <div v-else class="body-preview md" v-html="renderMarkdown(draftBody)"></div>

          <div class="form-grid">
            <FormField label="变更人">
              <input class="so-input" :value="actorName" disabled />
            </FormField>
            <FormField label="灰度范围">
              <select v-model="grayRegion" class="so-select">
                <option value="">全量生效</option>
                <option v-for="region in REGIONS" :key="region" :value="region">仅{{ region }}</option>
              </select>
            </FormField>
            <FormField label="变更理由" required class="form-grid__full">
              <input v-model="reason" class="so-input" placeholder="例如：补充华南区处置口径" />
            </FormField>
          </div>

          <div class="editor-actions">
            <button class="so-btn" :disabled="previewing" @click="runImpactPreview">
              {{ previewing ? '预览中…' : '预览影响面' }}
            </button>
            <button class="so-btn so-btn--primary" :disabled="saving || !reason.trim()" @click="submitPatch">
              {{ saving ? '提交中…' : '提交修订' }}
            </button>
            <button class="so-btn so-btn--danger" @click="disableDoc">停用</button>
          </div>

          <TechDetail>
            <p>条目编号：<span class="mono">{{ selected.id }}</span></p>
            <p>关键词：<span class="mono">{{ selected.keywords.join('、') }}</span></p>
            <pre>{{ JSON.stringify(selected.payload, null, 2) }}</pre>
          </TechDetail>
        </template>
        <EmptyState v-else text="从左侧选择一条知识条目进行修订。" />
      </Panel>
    </div>

    <Panel title="影响面预览（预测对比实际重跑）">
      <template v-if="preview">
        <div class="preview-grid">
          <div class="preview-block">
            <h3>预计受影响的问题</h3>
            <ul v-if="predictedCases.length" class="preview-list">
              <li v-for="caseId in predictedCases" :key="caseId">{{ caseText(caseId) }}</li>
            </ul>
            <p v-else class="muted">预计不会影响现有问题。</p>
          </div>
          <div class="preview-block">
            <h3>重跑结果</h3>
            <p class="preview-number">
              抽样 {{ preview.actual_rerun.sampled_cases }} 条，实际变化
              <strong>{{ changedCases.length }}</strong> 条
            </p>
            <ul v-if="changedCases.length" class="preview-list">
              <li v-for="caseId in changedCases" :key="caseId">{{ caseText(caseId) }}</li>
            </ul>
          </div>
          <div class="preview-block">
            <h3>预测准确度</h3>
            <p class="preview-number">
              <strong>{{ Math.round(preview.prediction_accuracy * 100) }}%</strong>
            </p>
            <p class="muted">
              {{ changedCases.length ? `预测命中 ${previewHitCount} / 实际变化 ${changedCases.length} 条` : '本次改动未改变抽样问题的检索结果' }}
            </p>
          </div>
        </div>
        <TechDetail>
          <p>预测名单：<span class="mono">{{ predictedCases.join('、') || '无' }}</span></p>
          <p>实际变化：<span class="mono">{{ changedCases.join('、') || '无' }}</span></p>
          <p>抽样规模：<span class="mono">{{ preview.actual_rerun.sampled_cases }}</span></p>
          <pre>{{ JSON.stringify(preview, null, 2) }}</pre>
        </TechDetail>
      </template>
      <EmptyState
        v-else
        icon="chart"
        text="提交变更前点击「预览影响面」，可以提前看到哪些问题会受影响。"
      />
    </Panel>

    <Panel title="版本历史" flush>
      <div class="table-wrap">
        <table class="so-table">
          <thead>
            <tr>
              <th style="width: 90px">版本</th>
              <th style="width: 140px">变更人</th>
              <th>变更理由</th>
              <th style="width: 160px">时间</th>
              <th style="width: 90px">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="version in versions" :key="version.version_id">
              <td class="mono">v{{ version.version }}</td>
              <td>{{ version.actor }}</td>
              <td>{{ version.reason || '—' }}</td>
              <td class="tabular">{{ version.at.replace('T', ' ').slice(0, 19) }}</td>
              <td>
                <button class="so-btn so-btn--sm" @click="rollback(version)">回滚</button>
              </td>
            </tr>
            <tr v-if="!versions.length">
              <td colspan="5" class="empty-cell">还没有变更记录</td>
            </tr>
          </tbody>
        </table>
      </div>
    </Panel>
  </section>
</template>

<style scoped>
.header-stats {
  color: var(--so-text-muted);
  font-size: 12px;
}

.knowledge-grid {
  display: grid;
  grid-template-columns: minmax(260px, 0.85fr) minmax(0, 1.4fr);
  gap: 12px;
  align-items: start;
}

.kind-list {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin-bottom: 10px;
}

.kind-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 6px 8px;
  border: 0;
  border-radius: var(--so-radius-sm);
  background: transparent;
  color: var(--so-text-muted);
  font-size: 12px;
  text-align: left;
  cursor: pointer;
}

.kind-item:hover {
  background: var(--so-bg);
  color: var(--so-text);
}

.kind-item--active {
  background: var(--so-brand-weak);
  color: var(--so-brand);
  font-weight: 600;
}

.kind-count {
  font-variant-numeric: tabular-nums;
  font-size: 11px;
}

.search-row {
  display: flex;
  gap: 6px;
}

.list-meta {
  margin: 8px 0 4px;
  color: var(--so-text-weak);
  font-size: 11px;
}

.doc-list {
  list-style: none;
  margin: 0;
  padding: 0;
  max-height: 320px;
  overflow: auto;
  border-top: 1px solid var(--so-border);
}

.doc-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 6px;
  border-bottom: 1px solid var(--so-border);
  font-size: 12px;
  cursor: pointer;
}

.doc-item:hover {
  background: var(--so-bg);
}

.doc-item--active {
  background: var(--so-brand-weak);
}

.doc-kind {
  flex-shrink: 0;
  min-width: 62px;
  color: var(--so-text-weak);
  font-size: 11px;
}

.doc-title {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.editor-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}

.doc-meta {
  color: var(--so-text-weak);
  font-size: 12px;
}

.mode-switch {
  display: flex;
  gap: 4px;
}

.body-editor {
  width: 100%;
  font-family: var(--so-mono);
  font-size: 12px;
  line-height: 1.65;
}

.body-preview {
  min-height: 180px;
  max-height: 320px;
  overflow: auto;
  padding: 10px 12px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
  background: var(--so-bg);
  font-size: 13px;
  line-height: 1.7;
}

.form-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
  margin-top: 12px;
}

.form-grid__full {
  grid-column: 1 / -1;
}

.editor-actions {
  display: flex;
  gap: 8px;
  margin: 12px 0;
}

.preview-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

.preview-block {
  padding: 10px 12px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
}

.preview-block h3 {
  margin: 0 0 6px;
  font-size: 12px;
  color: var(--so-text-muted);
  font-weight: 500;
}

.preview-number {
  margin: 0 0 4px;
  font-size: 13px;
}

.preview-list {
  margin: 0;
  padding-left: 16px;
  color: var(--so-text-muted);
  font-size: 12px;
  line-height: 1.7;
}

.table-wrap {
  overflow-x: auto;
}

.empty-cell {
  padding: 16px;
  text-align: center;
  color: var(--so-text-weak);
}

@media (max-width: 980px) {
  .knowledge-grid,
  .preview-grid {
    grid-template-columns: 1fr;
  }
}
</style>
