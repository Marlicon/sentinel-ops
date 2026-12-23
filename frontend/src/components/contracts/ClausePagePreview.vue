<script setup lang="ts">
/**
 * 原文页预览：用 pdf.js 把指定页渲染到 canvas，再按页内坐标画高亮框。
 *
 * 三条底线：
 * 1. DOCX 没有 PDF 原文页，只给提示，不渲染、不报错；
 * 2. bbox 缺失的条款不高亮，不影响其余条款；
 * 3. 任何一步失败都落到可见的错误文案上，不留白屏。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

// worker 用 `?url` 静态导入：dev 与 build 都由 Vite 解析成真实可取的地址。
// （原来写 `new URL('pdfjs-dist/build/pdf.worker.min.mjs', import.meta.url)`，
//   dev 下会被解析成带哈希的 /assets/... 地址，开发服务器没有这个文件，直接 404。）
import pdfWorkerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'

import { contractsApi, type ClauseBBox } from '@/api/contracts'

import { toCanvasRect, type ViewportLike } from './pdfGeometry'

type PdfjsModule = typeof import('pdfjs-dist')
type PdfDocument = Awaited<ReturnType<PdfjsModule['getDocument']>['promise']>

interface HighlightBox {
  key: string
  kind: 'clause' | 'table'
  clauseNo: string
  label: string
  left: number
  top: number
  width: number
  height: number
}

const props = withDefaults(
  defineProps<{
    contractNo: string
    version: string
    page: number
    pageCount?: number
    sourceName?: string
    selectedClauseNo?: string
  }>(),
  { pageCount: 0, sourceName: '', selectedClauseNo: '' },
)

const emit = defineEmits<{
  (e: 'update:page', page: number): void
  (e: 'select', clauseNo: string): void
}>()

const stageRef = ref<HTMLDivElement | null>(null)
const canvasRef = ref<HTMLCanvasElement | null>(null)
const loading = ref(false)
const error = ref<string | null>(null)
const annotationError = ref<string | null>(null)
const boxes = ref<HighlightBox[]>([])
const docPageCount = ref(0)

const isDocx = computed(() => /\.docx$/i.test(props.sourceName))
const pageTotal = computed(() => Math.max(docPageCount.value || props.pageCount || 1, 1))
const currentPage = computed(() => Math.min(Math.max(props.page || 1, 1), pageTotal.value))

let pdfjs: PdfjsModule | null = null
let doc: PdfDocument | null = null
let docKey = ''
let renderTask: { cancel: () => void; promise: Promise<unknown> } | null = null
/** 每次渲染自增；异步步骤回来后对不上号就说明已被更新的请求取代。 */
let token = 0

function currentKey(): string {
  return `${props.contractNo}::${props.version}`
}

async function releaseDocument(): Promise<void> {
  renderTask?.cancel()
  renderTask = null
  const current = doc
  doc = null
  docKey = ''
  boxes.value = []
  if (current) {
    try {
      await current.destroy()
    } catch {
      // 文档已销毁或加载中断，忽略
    }
  }
}

async function ensureDocument(): Promise<PdfDocument | null> {
  const key = currentKey()
  if (doc && docKey === key) return doc
  await releaseDocument()
  if (!pdfjs) {
    pdfjs = await import('pdfjs-dist')
    pdfjs.GlobalWorkerOptions.workerSrc = pdfWorkerUrl
  }
  const loaded = await pdfjs.getDocument({
    url: contractsApi.versionFileUrl(props.contractNo, props.version),
  }).promise
  if (key !== currentKey()) {
    // 加载期间用户切了合同或版本：这份文档没人要了
    try {
      await loaded.destroy()
    } catch {
      // 忽略
    }
    return null
  }
  doc = loaded
  docKey = key
  docPageCount.value = loaded.numPages
  return loaded
}

async function loadAnnotations(
  mine: number,
  pageNo: number,
  viewport: ViewportLike,
  pageView: number[],
): Promise<void> {
  try {
    const data = await contractsApi.getPageAnnotations(props.contractNo, props.version, pageNo)
    if (mine !== token) return
    const next: HighlightBox[] = []
    const push = (
      key: string,
      kind: HighlightBox['kind'],
      clauseNo: string,
      label: string,
      bbox: ClauseBBox | null | undefined,
    ): void => {
      const rect = toCanvasRect(viewport, pageView, bbox)
      if (!rect) return
      next.push({ key, kind, clauseNo, label, ...rect })
    }
    for (const item of data.clauses ?? []) {
      push(`clause-${item.clause_no}`, 'clause', item.clause_no, item.clause_no, item.bbox)
    }
    for (const [index, item] of (data.tables ?? []).entries()) {
      push(`table-${index}`, 'table', '', item.caption || '表格', item.bbox)
    }
    boxes.value = next
  } catch (err) {
    if (mine !== token) return
    annotationError.value = err instanceof Error ? err.message : '高亮信息加载失败'
  }
}

async function renderPage(): Promise<void> {
  if (isDocx.value) {
    await releaseDocument()
    error.value = null
    annotationError.value = null
    loading.value = false
    return
  }

  const mine = ++token
  loading.value = true
  error.value = null
  annotationError.value = null
  boxes.value = []
  try {
    const loaded = await ensureDocument()
    if (!loaded || mine !== token) return
    const pageNo = Math.min(Math.max(props.page || 1, 1), Math.max(loaded.numPages, 1))
    const page = await loaded.getPage(pageNo)
    if (mine !== token) return

    const view = Array.isArray(page.view) ? page.view : []
    const pageWidth = view.length >= 4 ? view[2] - view[0] : 0
    const containerWidth = stageRef.value?.clientWidth ?? 0
    const scale =
      containerWidth > 0 && pageWidth > 0
        ? Math.min(Math.max(containerWidth / pageWidth, 0.6), 1.8)
        : 1.2
    const viewport = page.getViewport({ scale })

    const canvas = canvasRef.value
    const context = canvas?.getContext('2d') ?? null
    if (!canvas || !context) throw new Error('当前浏览器不支持 Canvas 渲染')
    canvas.width = Math.floor(viewport.width)
    canvas.height = Math.floor(viewport.height)

    renderTask?.cancel()
    const task = page.render({ canvasContext: context, viewport })
    renderTask = task
    await task.promise
    if (mine !== token) return

    if (view.length >= 4) await loadAnnotations(mine, pageNo, viewport, view)
  } catch (err) {
    if (mine !== token) return
    error.value = err instanceof Error ? err.message : '原文页渲染失败'
  } finally {
    if (mine === token) loading.value = false
  }
}

async function reload(): Promise<void> {
  await releaseDocument()
  await renderPage()
}

function go(delta: number): void {
  const next = currentPage.value + delta
  if (next < 1 || next > pageTotal.value) return
  emit('update:page', next)
}

function onBoxClick(box: HighlightBox): void {
  if (box.kind === 'clause' && box.clauseNo) emit('select', box.clauseNo)
}

watch(
  () => [props.contractNo, props.version],
  () => {
    void reload()
  },
)

watch(
  () => props.page,
  () => {
    void renderPage()
  },
)

onMounted(() => {
  void renderPage()
})

onBeforeUnmount(() => {
  token += 1
  void releaseDocument()
})
</script>

<template>
  <section class="page-preview">
    <header class="preview-head">
      <strong>原文页预览</strong>
      <div v-if="!isDocx" class="pager">
        <button type="button" :disabled="currentPage <= 1 || loading" @click="go(-1)">上一页</button>
        <span>第 {{ currentPage }} / {{ pageTotal }} 页</span>
        <button
          type="button"
          :disabled="currentPage >= pageTotal || loading"
          @click="go(1)"
        >
          下一页
        </button>
      </div>
    </header>

    <p v-if="isDocx" class="docx-hint">DOCX 暂不支持原文页预览，请查看条款文本。</p>

    <template v-else>
      <p v-if="error" class="preview-error" role="alert">原文页加载失败：{{ error }}</p>
      <p v-if="annotationError" class="preview-warn">高亮信息加载失败：{{ annotationError }}</p>

      <div ref="stageRef" class="stage">
        <canvas ref="canvasRef" class="page-canvas"></canvas>
        <button
          v-for="box in boxes"
          :key="box.key"
          type="button"
          class="hl"
          :class="[
            `hl--${box.kind}`,
            { 'hl--selected': box.kind === 'clause' && box.clauseNo === selectedClauseNo },
          ]"
          :style="{
            left: `${box.left}px`,
            top: `${box.top}px`,
            width: `${box.width}px`,
            height: `${box.height}px`,
          }"
          :title="box.kind === 'clause' ? `条款 ${box.label}` : box.label"
          @click="onBoxClick(box)"
        ></button>
        <p v-if="loading" class="loading">正在渲染原文页…</p>
      </div>

      <p v-if="!loading && !error && !boxes.length" class="muted">本页没有可高亮的条款坐标。</p>
    </template>
  </section>
</template>

<style scoped>
.page-preview {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}

.preview-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 13px;
}

.pager {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--so-text-muted);
  font-size: 12px;
}

.pager button {
  padding: 3px 8px;
  border: 1px solid var(--so-border);
  border-radius: 6px;
  background: var(--so-surface);
  font: inherit;
  cursor: pointer;
}

.pager button:disabled {
  cursor: not-allowed;
  opacity: 0.5;
}

.docx-hint,
.muted {
  margin: 0;
  color: var(--so-text-muted);
  font-size: 12px;
}

.preview-error {
  margin: 0;
  color: var(--so-danger);
  font-size: 12px;
}

.preview-warn {
  margin: 0;
  color: #b45309;
  font-size: 12px;
}

.stage {
  position: relative;
  max-height: 70vh;
  overflow: auto;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-bg);
}

.page-canvas {
  display: block;
}

.hl {
  position: absolute;
  padding: 0;
  border: 1px solid var(--so-brand);
  border-radius: 2px;
  background: rgba(47, 111, 237, 0.14);
  cursor: pointer;
}

.hl:hover {
  background: rgba(47, 111, 237, 0.24);
}

.hl--selected {
  border-width: 2px;
  background: rgba(47, 111, 237, 0.32);
}

.hl--table {
  border-style: dashed;
  border-color: var(--so-warning);
  background: rgba(232, 163, 61, 0.12);
  cursor: default;
}

.loading {
  position: sticky;
  bottom: 0;
  margin: 0;
  padding: 6px 8px;
  background: var(--so-surface);
  color: var(--so-text-muted);
  font-size: 12px;
}
</style>
