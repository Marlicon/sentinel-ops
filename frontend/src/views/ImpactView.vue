<script setup lang="ts">
/**
 * 异常影响面：从运营总览、智能助手或整改详情带 ?case= 进入的二级视图。
 * 展示异常影响范围、维度传导、全部候选根因与处置方案，区分有证据边与假设边。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { Graph, type IElementEvent } from '@antv/g6'

import EmptyState from '@/components/ui/EmptyState.vue'
import PageHeader from '@/components/ui/PageHeader.vue'
import TechDetail from '@/components/ui/TechDetail.vue'
import { client, ApiError } from '@/api/client'
import type { AnomalyItem, GraphData, GraphEdge, GraphNode } from '@/api/types'
import { familyLabel, scopeText } from '@/utils/labels'

const route = useRoute()
const router = useRouter()

const anomalies = ref<AnomalyItem[]>([])
const caseId = ref('')
const graph = ref<GraphData | null>(null)
const loading = ref(false)
const error = ref<string | null>(null)
const selected = ref<GraphNode | null>(null)
const selectedEdge = ref<GraphEdge | null>(null)
const container = ref<HTMLDivElement | null>(null)
let instance: Graph | null = null

const TYPE_LABEL: Record<string, string> = {
  anomaly: '异常',
  affected: '影响范围',
  dimension: '维度',
  root_cause: '根因',
  action: '处置',
}

const TYPE_COLOR: Record<string, string> = {
  anomaly: '#b3261e',
  affected: '#5b636e',
  dimension: '#1b4f9c',
  root_cause: '#6b4c9a',
  action: '#1c7c54',
}

const DIM_LABEL: Record<string, string> = {
  region: '大区',
  category: '品类',
  industry: '行业',
  enterprise: '企业',
  product: '产品',
  campaign: '活动',
  priority: '优先级',
  description: '工单描述',
}

function dimLabel(dim: string): string {
  const tail = dim.split('.').pop() ?? dim
  return DIM_LABEL[tail] ?? dim
}

function nodeTitle(node: GraphNode): string {
  if (node.type === 'root_cause') return familyLabel(node.family ?? '')
  if (node.type === 'dimension') return dimLabel(node.label)
  if (node.type === 'action') return '处置方案'
  return node.label
}

const summary = computed(() => graph.value?.summary ?? null)

const subtitle = computed(() => {
  if (!summary.value) return '查看异常如何沿业务链路传导，以及每个判断的依据'
  return `${summary.value.metric_name} · ${scopeText(summary.value.scope)} · ${summary.value.detected_at} · ${summary.value.symptom_text}`
})

function typeLabel(type: string): string {
  return TYPE_LABEL[type] ?? '节点'
}

function shortLabel(label: string, max = 14): string {
  return label.length > max ? `${label.slice(0, max - 1)}…` : label
}

function renderG6(data: GraphData): void {
  if (!container.value) return
  instance?.destroy()
  instance = new Graph({
    container: container.value,
    width: container.value.clientWidth || 900,
    height: 460,
    autoFit: 'view',
    data: {
      nodes: data.nodes.map((node) => {
        const color = TYPE_COLOR[node.type] ?? '#5b636e'
        return {
          id: node.id,
          style: {
            fill: '#ffffff',
            stroke: color,
            lineWidth: 1.4,
            radius: 4,
            size: node.type === 'affected' ? [78, 32] : [150, 40],
            labelText: shortLabel(nodeTitle(node), node.type === 'affected' ? 8 : 14),
            labelPlacement: 'center',
            labelFill: '#16191d',
            labelFontSize: 11,
          },
          data: { node },
        }
      }),
      edges: data.edges.map((edge, index) => ({
        id: `e-${index}`,
        source: edge.source,
        target: edge.target,
        labelText: edge.kind === 'scope' ? undefined : edge.cross_subtree ? '跨维度' : undefined,
        style: {
          stroke: edge.marked === 'evidence' ? '#1c7c54' : '#a86a14',
          lineDash: edge.marked === 'evidence' ? undefined : [5, 4],
          lineWidth: 1.5,
          endArrow: true,
          labelFontSize: 10,
          labelFill: '#a86a14',
          labelBackground: true,
          labelBackgroundFill: '#ffffff',
          labelPadding: [1, 3],
        },
        data: { edge, index },
      })),
    },
    node: { type: 'rect' },
    edge: { type: 'cubic-horizontal' },
    layout: { type: 'dagre', direction: 'LR', nodesep: 20, ranksep: 70 },
    behaviors: ['drag-canvas', 'zoom-canvas'],
  })
  instance.render()
  instance.on('node:click', (evt: IElementEvent) => {
    const id = String(evt.target?.id ?? '')
    selectedEdge.value = null
    selected.value = data.nodes.find((node) => node.id === id) ?? null
  })
  instance.on('edge:click', (evt: IElementEvent) => {
    const id = String(evt.target?.id ?? '')
    selected.value = null
    const index = Number(id.replace('e-', ''))
    selectedEdge.value = data.edges[index] ?? null
  })
}

watch(graph, async (data) => {
  if (!data) return
  // 图容器在 v-if 内，等 DOM 挂载后再初始化 G6，否则容器 ref 仍为空。
  await nextTick()
  renderG6(data)
})

onBeforeUnmount(() => {
  instance?.destroy()
  instance = null
})

async function loadAnomalies(): Promise<void> {
  try {
    anomalies.value = await client.get<AnomalyItem[]>('/api/v1/dashboard/anomalies?limit=100')
  } catch {
    anomalies.value = []
  }
}

async function load(): Promise<void> {
  if (!caseId.value) return
  loading.value = true
  error.value = null
  selected.value = null
  selectedEdge.value = null
  try {
    graph.value = await client.buildGraph(caseId.value)
  } catch (err) {
    graph.value = null
    error.value = err instanceof ApiError ? err.detail.message : '影响面加载失败'
  } finally {
    loading.value = false
  }
}

function onCaseChange(event: Event): void {
  const value = (event.target as HTMLSelectElement).value
  void router.replace({ path: '/impact', query: { case: value } })
}

watch(
  () => route.query.case,
  (value) => {
    const next = typeof value === 'string' ? value : ''
    const target = next || anomalies.value[0]?.case_id || ''
    if (!target) return
    caseId.value = target
    void load()
  },
)

onMounted(async () => {
  await loadAnomalies()
  const fromQuery = typeof route.query.case === 'string' ? route.query.case : ''
  const target = fromQuery || anomalies.value[0]?.case_id || ''
  if (!target) {
    error.value = '当前没有可查看的异常事件。'
    return
  }
  caseId.value = target
  await load()
})
</script>

<template>
  <section class="so-page impact">
    <PageHeader title="异常影响面" :description="subtitle">
      <template #actions>
        <RouterLink class="so-btn so-btn--ghost" to="/dashboard">返回运营总览</RouterLink>
        <select class="so-select case-select" :value="caseId" aria-label="选择异常" @change="onCaseChange">
          <option v-if="!anomalies.length && caseId" :value="caseId">{{ caseId }}</option>
          <option v-for="item in anomalies" :key="item.case_id" :value="item.case_id">
            {{ item.case_id }} · {{ item.metric_name }} · {{ scopeText(item.scope) }}
          </option>
        </select>
        <button class="so-btn" :disabled="loading" @click="load">{{ loading ? '加载中…' : '重新加载' }}</button>
      </template>
    </PageHeader>

    <p v-if="error" class="so-error-line">{{ error }}</p>

    <template v-if="graph && summary">
      <div class="summary-strip">
        <span>异常：<strong>{{ summary.symptom_text }}</strong></span>
        <span>偏离基线 {{ (summary.deviation_ratio * 100).toFixed(0) }}%</span>
        <span>Z 值 {{ summary.zscore }}</span>
        <span>候选根因 {{ graph.stats.hypothesis_count ?? 0 }} 个</span>
        <span>证据边 {{ graph.stats.evidence_edges }} · 假设边 {{ graph.stats.hypothesis_edges }}</span>
      </div>

      <div class="graph-panel">
        <div class="legend">
          <span v-for="(label, type) in TYPE_LABEL" :key="type" class="legend-item">
            <i class="legend-dot" :style="{ background: TYPE_COLOR[type] }" />{{ label }}
          </span>
          <span class="legend-sep" />
          <span class="legend-item"><i class="legend-line legend-line--solid" />有证据</span>
          <span class="legend-item"><i class="legend-line legend-line--dash" />推测，未验证</span>
          <span class="legend-tip">滚轮缩放 · 拖拽平移 · 点击节点或连线查看详情</span>
        </div>
        <div ref="container" class="graph-canvas" />
      </div>

      <div class="inspector">
        <template v-if="selected">
          <div class="inspector-head">
            <span class="inspector-type">{{ typeLabel(selected.type) }}</span>
            <h2>{{ nodeTitle(selected) }}</h2>
          </div>
          <p v-if="selected.observation" class="field"><span>说明</span>{{ selected.observation }}</p>
          <p v-if="selected.subtree" class="field"><span>所属子树</span>{{ selected.subtree }}</p>
          <p v-if="selected.score !== undefined" class="field">
            <span>置信得分</span>{{ selected.score.toFixed(3) }}
          </p>
          <p v-if="selected.owner" class="field"><span>责任人</span>{{ selected.owner }}</p>
          <p v-if="selected.type === 'root_cause'" class="field">
            <span>证验结果</span>{{ selected.verified ? '有证据文档支撑' : '暂未找到证据文档，属于推测' }}
          </p>
          <TechDetail>
            <p>节点 ID：<span class="mono">{{ selected.id }}</span></p>
            <p v-if="selected.family">根因族：<span class="mono">{{ selected.family }}</span></p>
            <p v-if="selected.type === 'root_cause'">原始标签：<span class="mono">{{ selected.label }}</span></p>
            <p v-if="selected.type === 'dimension'">维度字段：<span class="mono">{{ selected.label }}</span></p>
            <p v-if="selected.digest">方案校验码：<span class="mono">{{ selected.digest }}</span></p>
            <pre>{{ JSON.stringify(selected, null, 2) }}</pre>
          </TechDetail>
        </template>

        <template v-else-if="selectedEdge">
          <div class="inspector-head">
            <span class="inspector-type">传导边</span>
            <h2>{{ selectedEdge.label || '关联关系' }}</h2>
          </div>
          <p class="field">
            <span>判定</span>
            {{ selectedEdge.marked === 'evidence' ? '有证据（实线）' : '推测，未验证（虚线）' }}
          </p>
          <p v-if="selectedEdge.cross_subtree" class="field"><span>跨维度跳转</span>跨业务环节传导</p>
          <p v-if="selectedEdge.evidence_ref" class="field">
            <span>依据来源</span><span class="mono">{{ selectedEdge.evidence_ref }}</span>
          </p>
          <p v-else class="field"><span>依据来源</span>暂无直接引用来源</p>
          <TechDetail>
            <p>起点 <span class="mono">{{ selectedEdge.source }}</span> → 终点 <span class="mono">{{ selectedEdge.target }}</span></p>
            <pre>{{ JSON.stringify(selectedEdge, null, 2) }}</pre>
          </TechDetail>
        </template>

        <p v-else class="inspector-empty">点击任意节点或连线，在这里查看它的业务含义与依据。</p>
      </div>
    </template>

    <EmptyState v-else-if="!loading && !error" text="选择一个异常查看影响面。" />
  </section>
</template>

<style scoped>
.impact {
  max-width: 1320px;
}

.case-select {
  width: 260px;
  padding: 5px 8px;
  font-size: 12px;
}

.summary-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  padding: 8px 12px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-surface);
  color: var(--so-text-muted);
  font-size: 12px;
}

.summary-strip strong {
  color: var(--so-text);
  font-weight: 500;
}

.graph-panel {
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-surface);
  padding: 12px;
}

.legend {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 14px;
  margin-bottom: 8px;
  color: var(--so-text-muted);
  font-size: 12px;
}

.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}

.legend-dot {
  width: 8px;
  height: 8px;
  border-radius: 2px;
}

.legend-line {
  display: inline-block;
  width: 20px;
  border-top: 2px solid;
}

.legend-line--solid {
  border-color: var(--so-success);
}

.legend-line--dash {
  border-color: var(--so-warning);
  border-top-style: dashed;
}

.legend-sep {
  width: 1px;
  height: 12px;
  background: var(--so-border);
}

.legend-tip {
  margin-left: auto;
  color: var(--so-text-weak);
  font-size: 11px;
}

.graph-canvas {
  width: 100%;
  min-height: 460px;
}

.inspector {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px 16px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-surface);
  min-height: 136px;
}

.inspector-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.inspector-head h2 {
  margin: 0;
  font-size: 14px;
}

.inspector-type {
  padding: 1px 6px;
  border-radius: var(--so-radius-sm);
  background: var(--so-bg);
  color: var(--so-text-muted);
  font-size: 11px;
}

.field {
  margin: 0;
  color: var(--so-text);
  font-size: 12px;
  line-height: 1.6;
}

.field span:first-child {
  display: inline-block;
  min-width: 84px;
  color: var(--so-text-weak);
}

.inspector-empty {
  color: var(--so-text-weak);
  font-size: 12px;
  margin: auto 0;
  text-align: center;
}
</style>
