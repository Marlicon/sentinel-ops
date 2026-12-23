import { defineStore } from 'pinia'
import { ref } from 'vue'

import { client } from '@/api/client'
import type { DataSource, HealthStatus, RunMode } from '@/api/types'

/**
 * 应用级状态：运行形态、数据源、模型就绪情况。
 *
 * 骨架期通过 /api/v1/health 读取，视图据此显示当前模式与数据源。
 */
export const useAppStore = defineStore('app', () => {
  const mode = ref<RunMode>('lite')
  const dataSource = ref<DataSource>('snapshot')
  const llmConfigured = ref(false)
  const version = ref('')
  const loading = ref(false)
  const error = ref<string | null>(null)
  const loaded = ref(false)

  async function loadHealth(): Promise<void> {
    loading.value = true
    error.value = null
    try {
      const status = await client.get<HealthStatus>('/api/v1/health')
      mode.value = status.mode
      dataSource.value = status.data_source
      llmConfigured.value = status.llm_configured
      version.value = status.version
    } catch (err) {
      error.value = err instanceof Error ? err.message : '健康检查失败'
    } finally {
      loading.value = false
      loaded.value = true
    }
  }

  return { mode, dataSource, llmConfigured, version, loading, loaded, error, loadHealth }
})
