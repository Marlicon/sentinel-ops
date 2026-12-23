<script setup lang="ts">
/** 运营总览：待处理事项、异常列表、指标趋势与大区分布。 */
import { computed, onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'

import EChart from '@/components/EChart.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import PageHeader from '@/components/ui/PageHeader.vue'
import Panel from '@/components/ui/Panel.vue'
import { client } from '@/api/client'
import type { ActionTicket } from '@/api/types'
import { useAppStore } from '@/stores/app'
import { useDashboardStore } from '@/stores/dashboard'
import { scopeText } from '@/utils/labels'

const router = useRouter()
const appStore = useAppStore()
const dashboard = useDashboardStore()

const board = ref<{ items: ActionTicket[]; stats: { sla_breached: number } }>({
  items: [],
  stats: { sla_breached: 0 },
})

async function loadBoard(): Promise<void> {
  try {
    board.value = await client.get('/api/v1/governance/rectification/board')
  } catch {
    /* 总览不因整改台账失败而整体不可用 */
  }
}

onMounted(() => {
  void appStore.loadHealth()
  void dashboard.loadAll()
  void loadBoard()
})

const pendingApproval = computed(() => board.value.items.filter((item) => item.status === 'PENDING_APPROVAL').length)
const inProgress = computed(() => board.value.items.filter((item) => item.status === 'SUBMITTED').length)
const slaBreached = computed(() => board.value.stats.sla_breached)

const metricOptions = computed(() => dashboard.kpis.map((k) => ({ value: k.metric_id, label: k.label })))

function changeMetric(event: Event): void {
  void dashboard.loadTrend((event.target as HTMLSelectElement).value)
}

function kpiFoot(metricId: string): string {
  return metricId.includes('avg') || metricId.includes('rate') ? '近 7 日均值' : '近 7 日合计'
}

const trendOption = computed(() => ({
  animationDuration: 300,
  grid: { left: 48, right: 16, top: 16, bottom: 28 },
  tooltip: { trigger: 'axis' },
  xAxis: {
    type: 'category',
    boundaryGap: false,
    data: dashboard.trend.map((p) => p.date),
    axisLabel: { fontSize: 10, color: '#8a929c' },
  },
  yAxis: {
    type: 'value',
    axisLabel: { fontSize: 10, color: '#8a929c' },
    splitLine: { lineStyle: { color: '#eef0f3' } },
  },
  series: [{
    type: 'line',
    showSymbol: false,
    data: dashboard.trend.map((p) => p.value),
    lineStyle: { width: 2, color: '#1b4f9c' },
    areaStyle: { color: 'rgba(27,79,156,0.08)' },
  }],
}))

const heatOption = computed(() => ({
  animationDuration: 300,
  grid: { left: 56, right: 44, top: 8, bottom: 16 },
  tooltip: { trigger: 'axis' },
  xAxis: { type: 'value', axisLabel: { fontSize: 10, color: '#8a929c' }, splitLine: { lineStyle: { color: '#eef0f3' } } },
  yAxis: {
    type: 'category',
    data: dashboard.heatmap.map((h) => h.region),
    axisLabel: { fontSize: 11, color: '#5b636e' },
  },
  series: [{
    type: 'bar',
    data: dashboard.heatmap.map((h) => h.value),
    barWidth: '45%',
    itemStyle: { color: '#1b4f9c' },
    label: { show: true, position: 'right', fontSize: 10, color: '#5b636e' },
  }],
}))

function formatDate(ts: string): string {
  return ts.slice(0, 10)
}

function goChat(caseId: string): void {
  void router.push({ path: '/chat', query: { case: caseId } })
}

function subscriptionSummary(): string {
  if (!dashboard.subscriptions.length) return '还没有关注规则'
  return dashboard.subscriptions
    .map((sub) => `${sub.name}（${sub.frequency}）`)
    .join('、')
}

</script>

<template>
  <section class="so-page">
    <PageHeader title="运营总览" description="今天的异常、待确认整改与关键指标">
      <template #actions>
        <button class="so-btn" :disabled="dashboard.loading" @click="dashboard.loadAll()">
          {{ dashboard.loading ? '刷新中…' : '刷新数据' }}
        </button>
        <RouterLink class="so-btn so-btn--primary" to="/chat">问智能助手</RouterLink>
      </template>
    </PageHeader>

    <p v-if="dashboard.error" class="so-error-line">{{ dashboard.error }}</p>
    <p v-if="appStore.loaded && !appStore.llmConfigured" class="config-note">
      当前未配置模型，智能助手使用规则与数据快照作答。
    </p>

    <div class="todo-grid">
      <RouterLink class="todo-card" :to="{ path: '/remediation', query: { status: 'PENDING_APPROVAL' } }">
        <span class="todo-label">待确认整改</span>
        <strong class="todo-value">{{ pendingApproval }}</strong>
        <span class="todo-hint">需要你确认方案并派单</span>
      </RouterLink>
      <RouterLink class="todo-card" :to="{ path: '/remediation', query: { status: 'SUBMITTED' } }">
        <span class="todo-label">处理中整改</span>
        <strong class="todo-value">{{ inProgress }}</strong>
        <span class="todo-hint">已派单，等待结果</span>
      </RouterLink>
      <RouterLink class="todo-card" :to="{ path: '/remediation', query: { sla: 'breached' } }">
        <span class="todo-label">SLA 超期</span>
        <strong class="todo-value" :class="{ 'todo-value--danger': slaBreached > 0 }">{{ slaBreached }}</strong>
        <span class="todo-hint">已超过处理时限</span>
      </RouterLink>
      <div class="todo-card todo-card--static">
        <span class="todo-label">待排查异常</span>
        <strong class="todo-value">{{ dashboard.anomalies.length }}</strong>
        <span class="todo-hint">来自运行态异常巡检</span>
      </div>
    </div>

    <div class="kpi-grid">
      <div v-for="kpi in dashboard.kpis" :key="kpi.metric_id" class="kpi-card">
        <span class="kpi-label">{{ kpi.label }}</span>
        <div class="kpi-value">{{ kpi.value ?? '—' }}<span class="kpi-unit">{{ kpi.unit }}</span></div>
        <span class="kpi-foot">{{ kpiFoot(kpi.metric_id) }}</span>
      </div>
    </div>

    <Panel title="异常列表" flush>
      <template #actions>
        <span class="panel-meta">共 {{ dashboard.anomalies.length }} 条 · 关注：{{ subscriptionSummary() }}</span>
        <RouterLink class="panel-link" to="/remediation">管理关注</RouterLink>
      </template>
      <div class="table-wrap">
        <table class="so-table">
          <thead>
            <tr>
              <th style="width: 96px">时间</th>
              <th style="width: 110px">指标</th>
              <th style="width: 120px">范围</th>
              <th style="width: 64px; text-align: right">偏离</th>
              <th>现象</th>
              <th style="width: 132px">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="event in dashboard.anomalies" :key="event.case_id">
              <td class="tabular">{{ formatDate(event.detected_at) }}</td>
              <td>{{ event.metric_name }}</td>
              <td>{{ scopeText(event.scope) }}</td>
              <td class="tabular" style="text-align: right">{{ (event.deviation_ratio * 100).toFixed(0) }}%</td>
              <td>
                <span class="symptom">{{ event.symptom_text }}</span>
              </td>
              <td>
                <div class="row-actions">
                  <button class="link-btn" type="button" @click="goChat(event.case_id)">排查</button>
                  <RouterLink class="link-btn" :to="{ path: '/impact', query: { case: event.case_id } }">看影响面</RouterLink>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
        <EmptyState v-if="!dashboard.anomalies.length && !dashboard.loading" text="当前没有异常事件。" />
        <p v-if="dashboard.loading" class="loading-line">正在加载运营数据…</p>
      </div>
    </Panel>

    <div class="chart-grid">
      <Panel title="指标趋势">
        <template #actions>
          <select class="so-select metric-select" :value="dashboard.trendMetric" @change="changeMetric">
            <option v-for="opt in metricOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
          </select>
        </template>
        <EChart :option="trendOption" height="220px" />
      </Panel>

      <Panel title="大区分布">
        <EChart :option="heatOption" height="220px" />
      </Panel>
    </div>
  </section>
</template>

<style scoped>
.todo-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.todo-card {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 12px 14px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-surface);
  color: var(--so-text);
}

a.todo-card:hover {
  border-color: var(--so-brand);
  text-decoration: none;
}

.todo-card--static {
  cursor: default;
}

.todo-label {
  color: var(--so-text-muted);
  font-size: 12px;
}

.todo-value {
  font-size: 24px;
  line-height: 1.25;
  font-variant-numeric: tabular-nums;
}

.todo-value--danger {
  color: var(--so-danger);
}

.todo-hint {
  color: var(--so-text-weak);
  font-size: 11px;
}

.kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.kpi-card {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 12px 14px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-surface);
}

.kpi-label {
  color: var(--so-text-muted);
  font-size: 12px;
}

.kpi-value {
  font-size: 22px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.kpi-unit {
  margin-left: 4px;
  color: var(--so-text-muted);
  font-size: 12px;
  font-weight: 400;
}

.kpi-foot {
  color: var(--so-text-weak);
  font-size: 11px;
}

.panel-meta {
  color: var(--so-text-weak);
  font-size: 12px;
}

.panel-link {
  font-size: 12px;
}

.table-wrap {
  overflow-x: auto;
}

.symptom {
  color: var(--so-text-muted);
}

.row-actions {
  display: flex;
  gap: 10px;
}

.link-btn {
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--so-brand);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}

.link-btn:hover {
  text-decoration: underline;
}

.loading-line {
  padding: 16px;
  color: var(--so-text-muted);
  font-size: 12px;
  text-align: center;
}

.chart-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr);
  gap: 12px;
}

.metric-select {
  width: 150px;
  padding: 4px 8px;
  font-size: 12px;
}

.config-note {
  padding: 8px 12px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-surface);
  color: var(--so-text-muted);
  font-size: 12px;
}

@media (max-width: 1080px) {
  .todo-grid,
  .kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .chart-grid {
    grid-template-columns: 1fr;
  }
}
</style>
