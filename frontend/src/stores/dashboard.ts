/**
 * 驾驶舱数据 store：指标卡、趋势、异常事件流、区域热力与订阅渠道。
 * 数据源来自后端 /api/v1/dashboard/*，后端统一从 lite 快照读取。
 * 单项接口失败时保留其余区块，不让整页空白。
 */

import { defineStore } from 'pinia'
import { ref } from 'vue'

import { client } from '@/api/client'
import type {
  AnomalyItem,
  HeatmapItem,
  KpiCard,
  SubscriptionChannel,
  TrendPoint,
} from '@/api/types'

export const useDashboardStore = defineStore('dashboard', () => {
  const kpis = ref<KpiCard[]>([])
  const trend = ref<TrendPoint[]>([])
  const anomalies = ref<AnomalyItem[]>([])
  const heatmap = ref<HeatmapItem[]>([])
  const subscriptions = ref<SubscriptionChannel[]>([])
  const trendMetric = ref('ticket_count')
  const loading = ref(false)
  const error = ref<string | null>(null)

  function messageOf(reason: unknown): string {
    return reason instanceof Error ? reason.message : String(reason)
  }

  async function loadAll(): Promise<void> {
    loading.value = true
    const errors: string[] = []
    const [kpiRes, anomalyRes, heatRes, subRes] = await Promise.allSettled([
      client.get<KpiCard[]>('/api/v1/dashboard/kpis'),
      client.get<AnomalyItem[]>('/api/v1/dashboard/anomalies'),
      client.get<HeatmapItem[]>('/api/v1/dashboard/heatmap'),
      client.get<SubscriptionChannel[]>('/api/v1/dashboard/subscriptions'),
    ])
    if (kpiRes.status === 'fulfilled') kpis.value = kpiRes.value
    else errors.push(`指标卡：${messageOf(kpiRes.reason)}`)
    if (anomalyRes.status === 'fulfilled') anomalies.value = anomalyRes.value
    else errors.push(`异常列表：${messageOf(anomalyRes.reason)}`)
    if (heatRes.status === 'fulfilled') heatmap.value = heatRes.value
    else errors.push(`大区分布：${messageOf(heatRes.reason)}`)
    if (subRes.status === 'fulfilled') subscriptions.value = subRes.value
    else errors.push(`订阅：${messageOf(subRes.reason)}`)
    error.value = errors.length ? errors.join('；') : null
    if (kpis.value.length) {
      await loadTrend(trendMetric.value)
    }
    loading.value = false
  }

  async function loadTrend(metricId: string): Promise<void> {
    trendMetric.value = metricId
    try {
      trend.value = await client.get<TrendPoint[]>(
        `/api/v1/dashboard/trend?metric_id=${metricId}&days=30`,
      )
    } catch (err) {
      error.value = messageOf(err)
    }
  }

  return {
    kpis, trend, anomalies, heatmap, subscriptions, trendMetric,
    loading, error, loadAll, loadTrend,
  }
})
