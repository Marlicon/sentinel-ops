<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import Drawer from '@/components/ui/Drawer.vue'
import FormField from '@/components/ui/FormField.vue'
import PageHeader from '@/components/ui/PageHeader.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import { useToast } from '@/components/ui/toast'
import {
  contractsApi,
  type ContractClause,
  type ContractDetail,
  type ContractListItem,
  type ContractVersionDetail,
} from '@/api/contracts'
import ClauseCard from '@/components/contracts/ClauseCard.vue'
import ClausePagePreview from '@/components/contracts/ClausePagePreview.vue'
import { confidencePercent, parseWarningLabel } from '@/components/contracts/clauseDisplay'

const toast = useToast()
const contracts = ref<ContractListItem[]>([])
const query = ref('')
const selectedContractNo = ref('')
const selectedVersionName = ref('')
const selectedContract = ref<ContractDetail | null>(null)
const selectedVersion = ref<ContractVersionDetail | null>(null)
const selectedClauseNo = ref('')
const previewPage = ref(1)
const customerId = ref('')
const loading = ref(false)
const uploading = ref(false)
const error = ref<string | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)
const uploadOpen = ref(false)
const chosenFile = ref<File | null>(null)

const versions = computed(() => selectedContract.value?.versions ?? [])
const parseWarnings = computed(() => selectedVersion.value?.parse_warnings ?? [])

/** 上传时的客户 ID 下拉候选：库里已有合同用过的客户 ID。 */
const customerOptions = computed(() => {
  const seen = new Map<string, string>()
  for (const item of contracts.value) {
    if (item.customer_id && !seen.has(item.customer_id)) seen.set(item.customer_id, item.customer_name)
  }
  return [...seen].map(([id, name]) => ({ id, name }))
})

async function loadContracts(): Promise<void> {
  loading.value = true
  error.value = null
  try {
    const result = await contractsApi.list(query.value.trim())
    contracts.value = result.items
    if (
      selectedContractNo.value &&
      !contracts.value.some((item) => item.contract_no === selectedContractNo.value)
    ) {
      selectedContractNo.value = ''
      selectedContract.value = null
      selectedVersion.value = null
    }
    if (!selectedContractNo.value && contracts.value.length) {
      await selectContract(contracts.value[0].contract_no)
    }
  } catch (err) {
    error.value = err instanceof Error ? err.message : '合同列表加载失败'
  } finally {
    loading.value = false
  }
}

async function selectContract(contractNo: string): Promise<void> {
  selectedContractNo.value = contractNo
  selectedContract.value = null
  selectedVersion.value = null
  selectedClauseNo.value = ''
  previewPage.value = 1
  error.value = null
  if (!contractNo) return
  try {
    const result = await contractsApi.get(contractNo)
    selectedContract.value = result.document
    const latest = [...result.document.versions].reverse()[0]
    selectedVersionName.value = latest?.version ?? ''
    if (selectedVersionName.value) await loadVersion()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '合同详情加载失败'
  }
}

/** 重新载入版本后，选中的条款与预览页码以服务端为准；选中的条款没了就清空。 */
function syncSelection(): void {
  const version = selectedVersion.value
  if (!version) return
  if (!version.clauses.some((item) => item.clause_no === selectedClauseNo.value)) {
    selectedClauseNo.value = ''
  }
  const maxPage = Math.max(version.page_count || 1, 1)
  if (previewPage.value < 1 || previewPage.value > maxPage) previewPage.value = 1
}

async function loadVersion(): Promise<void> {
  if (!selectedContractNo.value || !selectedVersionName.value) return
  error.value = null
  try {
    const result = await contractsApi.getVersion(
      selectedContractNo.value,
      selectedVersionName.value,
    )
    selectedVersion.value = result.version
    syncSelection()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '合同版本加载失败'
  }
}

async function onVersionChange(): Promise<void> {
  selectedClauseNo.value = ''
  previewPage.value = 1
  await loadVersion()
}

function selectClause(clause: ContractClause): void {
  selectedClauseNo.value = clause.clause_no
  if (clause.page >= 1) previewPage.value = clause.page
}

function onClauseSaved(updated: ContractClause, originalClauseNo: string): void {
  const version = selectedVersion.value
  if (version) {
    const index = version.clauses.findIndex((item) => item.clause_no === originalClauseNo)
    if (index >= 0) version.clauses.splice(index, 1, updated)
  }
  selectedClauseNo.value = updated.clause_no
  if (updated.page >= 1) previewPage.value = updated.page
  toast.success(`条款 ${updated.clause_no} 已校正并留痕。`)
  // 条款号变了顺序会跟着变，页内坐标也可能变：以服务端返回为准再拉一次
  void loadVersion()
}

function parseStatusLabel(status: string | undefined): string {
  const map: Record<string, string> = { PARSED: '已解析', PARTIAL: '部分解析', FAILED: '解析失败', PENDING: '待解析' }
  return map[status ?? ''] ?? '待解析'
}

function openUpload(): void {
  chosenFile.value = null
  customerId.value = ''
  error.value = null
  uploadOpen.value = true
}

function onFileChange(event: Event): void {
  const input = event.target as HTMLInputElement
  chosenFile.value = input.files?.[0] ?? null
}

async function uploadSelectedFile(): Promise<void> {
  const file = chosenFile.value
  if (!file) {
    toast.error('请先选择要上传的合同文件')
    return
  }
  uploading.value = true
  error.value = null
  try {
    const result = await contractsApi.upload(file, customerId.value.trim() || undefined)
    toast.success(
      result.duplicate
        ? `${result.document.contract_no} ${result.version.version} 已存在，识别为重复文件`
        : `${result.document.contract_no} ${result.version.version} 已上传并解析`,
    )
    uploadOpen.value = false
    chosenFile.value = null
    customerId.value = ''
    await loadContracts()
    await selectContract(result.document.contract_no)
    selectedVersionName.value = result.version.version
    await loadVersion()
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '合同上传失败')
  } finally {
    uploading.value = false
  }
}

onMounted(() => {
  void loadContracts()
})
</script>

<template>
  <section class="so-page contracts">
    <PageHeader title="合同库" description="查看合同版本、条款与原文位置">
      <template #actions>
        <button class="so-btn so-btn--primary" @click="openUpload">上传合同</button>
      </template>
    </PageHeader>

    <p v-if="error" class="so-error-line" role="alert">{{ error }}</p>

    <div class="library">
      <aside class="list-panel">
        <form class="search" @submit.prevent="loadContracts">
          <input v-model="query" class="so-input" aria-label="搜索合同" placeholder="按合同号或客户搜索" />
          <button class="so-btn" :disabled="loading">{{ loading ? '查询中…' : '搜索' }}</button>
        </form>
        <p v-if="!contracts.length && !loading" class="empty">还没有合同，点右上角「上传合同」添加。</p>
        <button
          v-for="contract in contracts"
          :key="contract.contract_no"
          type="button"
          class="contract-item"
          :class="{ active: selectedContractNo === contract.contract_no }"
          @click="selectContract(contract.contract_no)"
        >
          <span class="contract-no">{{ contract.contract_no }}</span>
          <span class="contract-customer">{{ contract.customer_name || '未记录客户' }}</span>
          <span class="contract-meta">
            {{ contract.version_count }} 个版本 ·
            <StatusTag domain="contract" :status="contract.latest_parse_status" />
          </span>
        </button>
      </aside>

      <main class="detail-panel">
        <template v-if="selectedContract">
          <header class="contract-head">
            <div>
              <h2>{{ selectedContract.contract_no }}</h2>
              <p>{{ selectedContract.customer_name || '未记录客户' }} · 密级 {{ selectedContract.confidentiality }}</p>
            </div>
            <label class="version-picker">
              合同版本
              <select v-model="selectedVersionName" class="so-select" @change="onVersionChange">
                <option v-for="version in versions" :key="version.version" :value="version.version">
                  {{ version.version }} · {{ version.doc_type === 'SUPPLEMENT' ? '补充协议' : '主合同' }}
                </option>
              </select>
            </label>
          </header>

          <section v-if="selectedVersion" class="version-summary">
            <span>状态：{{ parseStatusLabel(selectedVersion.parse_status) }}</span>
            <span>有效期：{{ selectedVersion.effective_from || '未注明' }} 至 {{ selectedVersion.effective_to || '未注明' }}</span>
            <span>{{ selectedVersion.page_count }} 页 · {{ selectedVersion.clauses.length }} 条款</span>
            <span v-if="typeof selectedVersion.quality === 'number'">
              平均置信度：{{ confidencePercent(selectedVersion.quality) }}
            </span>
          </section>

          <section v-if="selectedVersion?.parse_errors.length" class="parse-errors">
            <h4>解析问题</h4>
            <ul><li v-for="item in selectedVersion.parse_errors" :key="item">{{ item }}</li></ul>
          </section>

          <details v-if="parseWarnings.length" class="parse-warnings">
            <summary>解析提醒（{{ parseWarnings.length }}）</summary>
            <ul>
              <li v-for="(item, index) in parseWarnings" :key="index">{{ parseWarningLabel(item) }}</li>
            </ul>
          </details>

          <section v-if="selectedVersion" class="clause-workspace">
            <div class="clause-list">
              <h4>条款预览</h4>
              <p v-if="!selectedVersion.clauses.length" class="empty">该版本没有解析出条款。</p>
              <ClauseCard
                v-for="clause in selectedVersion.clauses"
                :key="clause.clause_no"
                :clause="clause"
                :contract-no="selectedContractNo"
                :version="selectedVersionName"
                :selected="selectedClauseNo === clause.clause_no"
                @select="selectClause(clause)"
                @saved="onClauseSaved"
              />
              <details
                v-for="table in selectedVersion.tables"
                :key="`${table.caption}-${table.page}`"
                class="table-preview"
              >
                <summary>{{ table.caption }} · 第 {{ table.page }} 页</summary>
                <p v-if="table.clause_no" class="parent-context">
                  {{ table.article_title }} · 条款 {{ table.clause_no }}
                </p>
                <table>
                  <tbody>
                    <tr v-for="(row, index) in table.rows" :key="index">
                      <td v-for="(cell, column) in row" :key="column">{{ cell }}</td>
                    </tr>
                  </tbody>
                </table>
              </details>
            </div>

            <aside class="preview-panel">
              <ClausePagePreview
                v-model:page="previewPage"
                :contract-no="selectedContractNo"
                :version="selectedVersionName"
                :page-count="selectedVersion.page_count"
                :source-name="selectedVersion.source_name"
                :selected-clause-no="selectedClauseNo"
                @select="selectedClauseNo = $event"
              />
            </aside>
          </section>
          <p v-else class="empty">选择合同版本查看条款和表格。</p>
        </template>
        <p v-else class="empty">选择左侧合同，或上传 PDF / DOCX。</p>
      </main>
    </div>

    <Drawer :open="uploadOpen" title="上传合同" subtitle="支持 PDF 与 DOCX，上传后自动解析版本和条款" @close="uploadOpen = false">
      <FormField label="合同文件" required hint="请选择 PDF 或 DOCX 格式的合同文件">
        <input
          ref="fileInput"
          class="so-input"
          type="file"
          accept=".pdf,.docx"
          @change="onFileChange"
        />
      </FormField>
      <FormField label="所属客户（可选）">
        <select v-model="customerId" class="so-select">
          <option value="">暂不关联客户</option>
          <option v-for="item in customerOptions" :key="item.id" :value="item.id">
            {{ item.name || '未命名客户' }}（{{ item.id }}）
          </option>
        </select>
      </FormField>
      <template #footer>
        <button class="so-btn" @click="uploadOpen = false">取消</button>
        <button class="so-btn so-btn--primary" :disabled="uploading || !chosenFile" @click="uploadSelectedFile">
          {{ uploading ? '上传解析中…' : '开始上传' }}
        </button>
      </template>
    </Drawer>
  </section>
</template>

<style scoped>
.contracts { display: flex; flex-direction: column; gap: 14px; min-height: 100%; }
.page-head, .contract-head { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
.page-head h2, .contract-head h3 { margin: 0; }
.page-head p, .contract-head p { margin: 4px 0 0; color: var(--so-text-muted); font-size: 13px; }
button, input, select { font: inherit; }
button { padding: 7px 10px; border: 1px solid var(--so-border); border-radius: 6px; background: var(--so-surface); cursor: pointer; }
button:disabled { cursor: wait; opacity: .65; }
.visually-hidden { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0, 0, 0, 0); }
.upload-actions { display: flex; flex-direction: column; align-items: flex-end; gap: 6px; }
.upload-row { display: flex; align-items: flex-end; gap: 8px; }
.customer-id { display: flex; flex-direction: column; gap: 4px; color: var(--so-text-muted); font-size: 12px; }
.customer-id input { padding: 7px; border: 1px solid var(--so-border); border-radius: 6px; background: var(--so-surface); color: var(--so-text); font-size: 13px; }
.upload-hint { max-width: 420px; margin: 0; text-align: right; color: var(--so-text-muted); font-size: 12px; }
.library { display: grid; grid-template-columns: minmax(230px, 300px) 1fr; min-height: 520px; border: 1px solid var(--so-border); border-radius: 10px; background: var(--so-surface); }
.list-panel { padding: 12px; border-right: 1px solid var(--so-border); overflow: auto; }
.search { display: flex; gap: 6px; margin-bottom: 10px; }
.search input { min-width: 0; flex: 1; padding: 7px; border: 1px solid var(--so-border); border-radius: 6px; }
.contract-item { display: flex; flex-direction: column; align-items: flex-start; width: 100%; margin-top: 6px; text-align: left; }
.contract-item span, .contract-item small { color: var(--so-text-muted); }
.contract-item small { margin-top: 4px; }
.contract-item.active { border-color: var(--so-brand); background: rgba(47, 111, 237, .08); }
.detail-panel { min-width: 0; padding: 18px; overflow: auto; }
.contract-head label { display: flex; align-items: center; gap: 8px; color: var(--so-text-muted); font-size: 13px; }
.contract-head select { padding: 7px; border: 1px solid var(--so-border); border-radius: 6px; }
.version-summary { display: flex; flex-wrap: wrap; gap: 8px 16px; margin: 16px 0; color: var(--so-text-muted); font-size: 12px; }
.parse-warnings { margin-bottom: 10px; padding: 8px 10px; border: 1px solid var(--so-warning); border-radius: var(--so-radius); font-size: 12px; }
.parse-warnings summary { cursor: pointer; font-weight: 600; }
.parse-warnings ul { margin: 6px 0 0; padding-left: 18px; }
.clause-workspace { display: grid; grid-template-columns: minmax(0, 1fr) minmax(300px, 460px); gap: 16px; align-items: start; }
.clause-list { min-width: 0; }
.clause-list h4 { margin: 18px 0 8px; }
.table-preview { margin-top: 8px; padding: 10px; border: 1px solid var(--so-border); border-radius: 8px; }
.table-preview summary { cursor: pointer; font-weight: 600; font-size: 13px; }
.parent-context { color: var(--so-text-muted); font-size: 12px; }
table { border-collapse: collapse; width: 100%; font-size: 12px; }
td { border: 1px solid var(--so-border); padding: 6px; }
.preview-panel { position: sticky; top: 12px; min-width: 0; }
.empty { color: var(--so-text-muted); font-size: 13px; }
.error { color: var(--so-danger); }
.notice { color: var(--so-success); }
.parse-errors { padding: 10px; border: 1px solid var(--so-danger); border-radius: var(--so-radius); color: var(--so-danger); }
.parse-errors h4 { margin: 0 0 6px; }
.parse-errors ul { margin: 0; padding-left: 18px; }
@media (max-width: 1100px) { .clause-workspace { grid-template-columns: 1fr; } .preview-panel { position: static; } }
@media (max-width: 800px) { .library { grid-template-columns: 1fr; } .list-panel { border-right: 0; border-bottom: 1px solid var(--so-border); max-height: 260px; } .contract-head, .page-head { align-items: flex-start; flex-direction: column; } .upload-actions { align-items: flex-start; } .upload-hint { text-align: left; } }

.contracts { max-width: 1400px; }
.library { border-radius: var(--so-radius); }
.contract-no { font-family: var(--so-mono); font-size: 13px; font-weight: 600; color: var(--so-text); }
.contract-customer { color: var(--so-text-muted); font-size: 12px; }
.contract-meta { display: inline-flex; align-items: center; gap: 4px; color: var(--so-text-muted); font-size: 11px; }
.contract-item { border-radius: var(--so-radius-sm); margin-top: 4px; padding: 8px; }
.contract-item:hover { background: var(--so-bg); }
.contract-item.active { border-color: var(--so-brand); background: var(--so-brand-weak); }
.contract-head h2 { margin: 0; font-size: 16px; }
.version-picker { display: flex; align-items: center; gap: 8px; color: var(--so-text-muted); font-size: 12px; white-space: nowrap; }
.version-picker select { width: 190px; }
.empty { color: var(--so-text-muted); font-size: 12px; }
.search .so-input { flex: 1; min-width: 0; }
</style>
