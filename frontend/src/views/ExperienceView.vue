<script setup lang="ts">
/**
 * 经验回流：审核、编辑、发布、停用、回滚机制级经验卡，并查看有/无经验对照验收。
 *
 * - 列表/详情/验收只展示后端真实返回；缺失字段一律 “—”，未运行不放假数字。
 * - 所有写操作在抽屉内用表单/textarea 完成，成功后刷新列表与详情。
 * - 数据来自 v2 合成受控基准：页面始终显示“合成数据 · 受控基准 + 数据版本/截至日期”。
 */
import { computed, onMounted, ref } from 'vue'

import Drawer from '@/components/ui/Drawer.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import FormField from '@/components/ui/FormField.vue'
import Icon from '@/components/ui/Icon.vue'
import PageHeader from '@/components/ui/PageHeader.vue'
import Panel from '@/components/ui/Panel.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import TechDetail from '@/components/ui/TechDetail.vue'
import { useToast } from '@/components/ui/toast'
import { ApiError } from '@/api/client'
import {
  experienceApi,
  type ExperienceAcceptanceArm,
  type ExperienceAcceptanceResponse,
  type ExperienceAcceptanceSummary,
  type ExperienceActionCatalogItem,
  type ExperienceActionStatRow,
  type ExperienceActionStatsBlock,
  type ExperienceActiveCard,
  type ExperienceCard,
  type ExperienceCardDetail,
  type ExperienceCardStatus,
  type ExperienceCardSummary,
  type ExperienceCooccurrenceItem,
  type ExperienceCounts,
  type ExperienceFailureSample,
  type ExperienceHistoryEvent,
  type ExperienceMechanismSummary,
  type ExperiencePatch,
  type ExperienceRecommendedActionInput,
  type ExperienceRebuildItem,
  type ExperienceSourceCase,
  type ExperienceSourceOutcome,
  type ExperienceUsageRecord,
} from '@/api/experience'
import { experienceActionLabel, scopeText, statusLabel } from '@/utils/labels'

/* ------------------------------------------------------------------ */
/* 常量与基础状态                                                       */
/* ------------------------------------------------------------------ */

type StatusFilter = '' | ExperienceCardStatus
type ActionMode = 'publish' | 'disable' | 'rollback'

interface EditAction {
  action_code: string
  is_primary: boolean
  reason: string
}

interface RebuildDetailEntry {
  bucket: string
  id: string
  reason: string
}

interface FailureBucket {
  key: string
  label: string
  total: number
  samples: ExperienceFailureSample[]
}

interface AcceptanceRow {
  key: string
  label: string
  hint?: string
  noExp: string
  withExp: string
}

const DEFAULT_PACK = { dataset_version: 'sentinelops_data_v2', as_of: '2026-09-30' }
const FILTERS: Array<{ value: StatusFilter; label: string; count: keyof ExperienceCounts }> = [
  { value: '', label: '全部', count: 'total' },
  { value: 'draft', label: '待审核', count: 'draft' },
  { value: 'active', label: '已发布', count: 'active' },
  { value: 'archived', label: '历史', count: 'archived' },
  { value: 'disabled', label: '已停用', count: 'disabled' },
]
const FAILURE_BUCKET_META: Array<{ key: string; label: string }> = [
  { key: 'no_experience_only', label: '无经验命中、有经验未命中' },
  { key: 'with_experience_only', label: '有经验命中、无经验未命中' },
  { key: 'both', label: '两臂都命中' },
  { key: 'neither', label: '两臂都未命中' },
]
const REBUILD_REASON_LABEL: Record<string, string> = {
  draft_exists: '已有待审核草稿',
  content_unchanged: '内容未变化',
  new: '首次生成',
  content_changed: '内容有变化',
  skipped: '跳过',
  unchanged: '未变化',
  created: '新增草稿',
}
const OUTCOME_PREVIEW_LIMIT = 30

const toast = useToast()

const cards = ref<ExperienceCardSummary[]>([])
const counts = ref<ExperienceCounts>({ draft: 0, active: 0, disabled: 0, archived: 0, total: 0 })
const mechanisms = ref<ExperienceMechanismSummary[]>([])
const actionCatalog = ref<ExperienceActionCatalogItem[]>([])
const pack = ref({ ...DEFAULT_PACK })
const statusFilter = ref<StatusFilter>('')
const cardsLoading = ref(false)
const rebuilding = ref(false)
const error = ref<string | null>(null)
const rebuildNotice = ref<{
  created: number
  skipped: number
  unchanged: number
  entries: RebuildDetailEntry[]
} | null>(null)

const acceptance = ref<ExperienceAcceptanceResponse | null>(null)
const acceptanceLoading = ref(false)
const acceptanceError = ref<string | null>(null)

const drawerOpen = ref(false)
const selectedId = ref<string | null>(null)
const selectedSummary = ref<ExperienceCardSummary | null>(null)
const detail = ref<ExperienceCardDetail | null>(null)
const detailLoading = ref(false)
const detailError = ref<string | null>(null)

const editing = ref(false)
const editScenario = ref('')
const editHints = ref('')
const editPrecautions = ref('')
const editActions = ref<EditAction[]>([])
const editReason = ref('')
const editError = ref<string | null>(null)
const saving = ref(false)

const actionMode = ref<ActionMode | null>(null)
const actionReason = ref('')
const actionError = ref<string | null>(null)
const actionBusy = ref(false)

let cardsRequestSeq = 0
let detailRequestSeq = 0

/* ------------------------------------------------------------------ */
/* 通用格式化 / 错误文案                                                */
/* ------------------------------------------------------------------ */

function messageOf(err: unknown, fallback: string): string {
  if (err instanceof ApiError) return err.detail?.message || err.message || fallback
  if (err instanceof Error) return err.message || fallback
  return fallback
}

function apiReason(err: unknown): string {
  return err instanceof ApiError ? String(err.detail?.reason ?? '') : ''
}

function isDraftExistsError(err: unknown): boolean {
  return apiReason(err) === 'EXPERIENCE_DRAFT_EXISTS'
}

function isStateError(err: unknown): boolean {
  const reason = apiReason(err)
  return reason === 'EXPERIENCE_INVALID_STATE' || reason === 'EXPERIENCE_VERSION_MISMATCH'
}

/** PATCH 失败文案：409 EXPERIENCE_DRAFT_EXISTS 给出可操作的中文提示。 */
function patchErrorMessage(err: unknown): string {
  if (isDraftExistsError(err)) {
    return '已有待审核草稿，请先处理该草稿后再保存本次编辑（原发布版本继续生效）。'
  }
  if (err instanceof ApiError) {
    switch (apiReason(err)) {
      case 'EXPERIENCE_VERSION_MISMATCH':
        return '版本已变化，已刷新最新内容；请确认后重试。'
      case 'EXPERIENCE_INVALID_STATE':
        return '当前状态不允许编辑，已刷新卡片状态；请确认后重试。'
      default:
        return err.detail?.message || err.message || '保存失败'
    }
  }
  return err instanceof Error ? err.message : '保存失败'
}

/** 发布/停用/回滚失败文案：保留后端安全说明，对常见状态错误给可操作提示。 */
function actionErrorMessage(err: unknown, fallback: string): string {
  if (err instanceof ApiError) {
    switch (apiReason(err)) {
      case 'EXPERIENCE_VERSION_MISMATCH':
        return '版本号已变化，已刷新最新卡片；请确认版本后重新操作。'
      case 'EXPERIENCE_INVALID_STATE':
        return '当前状态不允许该操作，已刷新卡片状态；请确认后重试。'
      case 'EXPERIENCE_REASON_REQUIRED':
        return '请填写操作理由。'
      case 'EXPERIENCE_PRIMARY_ACTION_REQUIRED':
        return '发布前请至少设置一个首选推荐动作。'
      case 'EXPERIENCE_RECOMMENDED_ACTIONS_REQUIRED':
        return '发布前至少需要保留一个推荐动作。'
      case 'EXPERIENCE_DRAFT_EXISTS':
        return '已有待审核草稿，请先处理该草稿。'
      default:
        return err.detail?.message || err.message || fallback
    }
  }
  return err instanceof Error ? err.message : fallback
}

function fmtRate(value: unknown): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—'
  return `${(value * 100).toFixed(1)}%`
}

function fmtDecimal(value: unknown, digits = 1): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—'
  return String(Number(value.toFixed(digits)))
}

function fmtInt(value: unknown): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—'
  return String(Math.round(value))
}

function fmtDays(value: unknown): string {
  return typeof value === 'number' && Number.isFinite(value) ? `${fmtDecimal(value, 1)} 天` : '—'
}

function fmtSigned(value: unknown, digits = 2): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—'
  const fixed = value.toFixed(digits)
  return value > 0 ? `+${fixed}` : fixed
}

function formatTime(value: unknown): string {
  const raw = typeof value === 'string' ? value : ''
  if (!raw) return '—'
  const normalized = raw.replace('T', ' ')
  return normalized.length >= 19 ? normalized.slice(0, 19) : normalized
}

function splitLines(value: string): string[] {
  return value
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)
}

function triState(value: unknown, yes: string, no: string): string {
  if (value === true) return yes
  if (value === false) return no
  return '—'
}

function countValue(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? Math.max(0, Math.round(value)) : 0
}

function normalizeCounts(raw?: Partial<ExperienceCounts> | null): ExperienceCounts {
  const draft = countValue(raw?.draft)
  const active = countValue(raw?.active)
  const disabled = countValue(raw?.disabled)
  const archived = countValue(raw?.archived)
  const total =
    typeof raw?.total === 'number' && Number.isFinite(raw.total)
      ? raw.total
      : draft + active + disabled + archived
  return { draft, active, disabled, archived, total }
}

/* ------------------------------------------------------------------ */
/* 列表                                                                 */
/* ------------------------------------------------------------------ */

const displayedPack = computed(() => pack.value ?? DEFAULT_PACK)

async function loadCards(): Promise<void> {
  const seq = ++cardsRequestSeq
  cardsLoading.value = true
  error.value = null
  try {
    const result = await experienceApi.listCards(statusFilter.value)
    if (seq !== cardsRequestSeq) return
    cards.value = Array.isArray(result?.items) ? result.items : []
    counts.value = normalizeCounts(result?.counts)
    mechanisms.value = Array.isArray(result?.mechanisms) ? result.mechanisms : []
    actionCatalog.value = Array.isArray(result?.action_catalog) ? result.action_catalog : []
    if (result?.pack && (result.pack.dataset_version || result.pack.as_of)) {
      pack.value = {
        dataset_version: result.pack.dataset_version || pack.value.dataset_version,
        as_of: result.pack.as_of || pack.value.as_of,
      }
    }
  } catch (err) {
    if (seq !== cardsRequestSeq) return
    error.value = messageOf(err, '经验卡列表加载失败')
  } finally {
    if (seq === cardsRequestSeq) cardsLoading.value = false
  }
}

function pickStatus(value: StatusFilter): void {
  if (statusFilter.value === value) return
  statusFilter.value = value
  void loadCards()
}

function mechanismTitle(item: ExperienceCardSummary): string {
  if (item.title) return item.title
  const fromOverview = mechanisms.value.find((entry) => entry.mechanism_id === item.mechanism_id)
  return fromOverview?.title || item.mechanism_id || '—'
}

/** 列表首选动作名：优先用后端 single_cause 派生的 preferred 字段。 */
function preferredActionName(item: ExperienceCardSummary): string {
  if (item.preferred_action_name) return item.preferred_action_name
  const actions = Array.isArray(item.recommended_actions) ? item.recommended_actions : []
  const primary = actions.find((action) => action.is_primary) ?? actions[0]
  if (item.preferred_action_code) {
    const matched = actions.find((action) => action.action_code === item.preferred_action_code)
    if (matched) return matched.action_name || matched.action_code
  }
  return primary?.action_name || primary?.action_code || ''
}

function isDataInsufficient(item: ExperienceCardSummary): boolean {
  return item.data_insufficient === true || (!preferredActionName(item) && item.preferred_success_rate == null)
}

function sourceText(item: ExperienceCardSummary): string {
  const cases = typeof item.source_case_count === 'number' ? item.source_case_count : null
  const outcomes = typeof item.outcome_count === 'number' ? item.outcome_count : null
  if (cases === null && outcomes === null) return '—'
  return `${cases ?? '—'} 例 · ${outcomes ?? '—'} 条 outcome`
}

/* ------------------------------------------------------------------ */
/* 重建草稿                                                             */
/* ------------------------------------------------------------------ */

function rebuildEntries(value: ExperienceRebuildItem[] | number | undefined): ExperienceRebuildItem[] {
  if (Array.isArray(value)) return value.filter((item) => item && typeof item === 'object')
  if (typeof value === 'number' && Number.isFinite(value)) {
    return Array.from({ length: Math.max(0, Math.round(value)) }, () => ({}))
  }
  return []
}

function rebuildReasonLabel(reason: string | undefined): string {
  if (!reason) return '—'
  return REBUILD_REASON_LABEL[reason] ?? reason
}

function rebuildBucketLabel(bucket: string): string {
  return REBUILD_REASON_LABEL[bucket] ?? bucket
}

async function rebuildDrafts(): Promise<void> {
  if (rebuilding.value) return
  rebuilding.value = true
  error.value = null
  try {
    const result = await experienceApi.rebuildDrafts()
    const created = rebuildEntries(result?.created)
    const skipped = rebuildEntries(result?.skipped)
    const unchanged = rebuildEntries(result?.unchanged)
    const entries: RebuildDetailEntry[] = []
    for (const item of created) {
      entries.push({
        bucket: 'created',
        id: item.id || item.mechanism_id || '—',
        reason: item.reason || '',
      })
    }
    for (const item of skipped) {
      entries.push({
        bucket: 'skipped',
        id: item.id || item.mechanism_id || '—',
        reason: item.reason || 'draft_exists',
      })
    }
    for (const item of unchanged) {
      entries.push({
        bucket: 'unchanged',
        id: item.id || item.mechanism_id || '—',
        reason: item.reason || 'content_unchanged',
      })
    }
    rebuildNotice.value = {
      created: created.length,
      skipped: skipped.length,
      unchanged: unchanged.length,
      entries,
    }
    toast.success(`已重新生成草稿：新增 ${created.length} · 跳过 ${skipped.length} · 未变化 ${unchanged.length}`)
    if (drawerOpen.value && selectedId.value) {
      editing.value = false
      actionMode.value = null
      await refreshExperience(selectedId.value)
    } else {
      await loadCards()
    }
  } catch (err) {
    const msg = messageOf(err, '重新生成草稿失败')
    error.value = msg
    toast.error(msg)
  } finally {
    rebuilding.value = false
  }
}

/* ------------------------------------------------------------------ */
/* 抽屉：详情                                                           */
/* ------------------------------------------------------------------ */

const card = computed<ExperienceCard | null>(() => detail.value?.card ?? null)
const drawerStatus = computed(() => String(card.value?.status ?? selectedSummary.value?.status ?? ''))
const drawerTitle = computed(() => card.value?.title || selectedSummary.value?.title || '经验卡详情')
const drawerSubtitle = computed(() => {
  const current = card.value
  const summary = selectedSummary.value
  const mechanism = current?.mechanism_id || summary?.mechanism_id
  const version = current?.version ?? summary?.version
  const status = current?.status ?? summary?.status
  const parts: string[] = []
  if (mechanism) parts.push(mechanism)
  if (version !== undefined && version !== null) parts.push(`v${version}`)
  if (status) parts.push(statusLabel('experience', status))
  return parts.join(' · ')
})

const canEdit = computed(() => drawerStatus.value === 'draft' || drawerStatus.value === 'active')
const canPublish = computed(() => drawerStatus.value === 'draft')
const canDisable = computed(() => drawerStatus.value === 'active')
const canRollback = computed(() => drawerStatus.value === 'archived' || drawerStatus.value === 'disabled')
const canActiveEditHint = computed(() => canEdit.value && drawerStatus.value === 'active')

const stateNote = computed(() => {
  switch (drawerStatus.value) {
    case 'draft':
      return '待审核草稿：可编辑后发布；发布后 Agent 才能在诊断中检索到本版本。'
    case 'active':
      return '已发布版本：Agent 可检索；编辑保存会生成新草稿，原发布版本继续生效，审核发布后才替换。'
    case 'archived':
      return '历史版本：只读，不可编辑、发布或停用；可回滚为当前发布版本。'
    case 'disabled':
      return '已停用：Agent 不再检索；只读，可回滚重新启用。'
    default:
      return ''
  }
})

const actionCatalogForEdit = computed<ExperienceActionCatalogItem[]>(() => {
  const fromDetail = detail.value?.action_catalog
  const source = Array.isArray(fromDetail) && fromDetail.length ? fromDetail : actionCatalog.value
  const options = Array.isArray(source) ? [...source] : []
  const codes = new Set(options.map((item) => item.code))
  for (const action of editActions.value) {
    if (action.action_code && !codes.has(action.action_code)) {
      options.push({ code: action.action_code, name: action.action_code })
      codes.add(action.action_code)
    }
  }
  return options
})

function resetDrawerTransient(): void {
  editing.value = false
  editError.value = null
  editReason.value = ''
  actionMode.value = null
  actionReason.value = ''
  actionError.value = null
  actionBusy.value = false
  saving.value = false
}

function openCard(item: ExperienceCardSummary): void {
  selectedId.value = item.id
  selectedSummary.value = item
  drawerOpen.value = true
  detail.value = null
  detailError.value = null
  resetDrawerTransient()
  void loadDetail(item.id)
}

function closeDrawer(): void {
  drawerOpen.value = false
  selectedId.value = null
  selectedSummary.value = null
  detail.value = null
  detailError.value = null
  detailLoading.value = false
  resetDrawerTransient()
}

async function loadDetail(id: string): Promise<void> {
  const seq = ++detailRequestSeq
  detailLoading.value = true
  detailError.value = null
  try {
    const result = await experienceApi.getCard(id)
    if (seq !== detailRequestSeq || selectedId.value !== id) return
    detail.value = result
  } catch (err) {
    if (seq !== detailRequestSeq || selectedId.value !== id) return
    detailError.value = messageOf(err, '经验卡详情加载失败')
  } finally {
    if (seq === detailRequestSeq && selectedId.value === id) detailLoading.value = false
  }
}

function retryDetail(): void {
  if (selectedId.value) void loadDetail(selectedId.value)
}

/** 写操作后刷新列表 + 当前详情；active 编辑生成新草稿时切到新版本 id。 */
async function refreshExperience(nextId?: string | null): Promise<void> {
  const id = nextId || selectedId.value
  if (id) {
    if (id !== selectedId.value) {
      selectedId.value = id
      detail.value = null
    }
    await Promise.all([loadCards(), loadDetail(id)])
  } else {
    await loadCards()
  }
}

/* ------------------------------------------------------------------ */
/* 抽屉：编辑                                                           */
/* ------------------------------------------------------------------ */

function startEdit(): void {
  const current = card.value
  if (!current || !canEdit.value) return
  editing.value = true
  actionMode.value = null
  actionError.value = null
  editError.value = null
  editReason.value = ''
  editScenario.value = current.applicable_scenario ?? ''
  editHints.value = (current.diagnosis_hints ?? []).join('\n')
  editPrecautions.value = (current.precautions ?? []).join('\n')
  editActions.value = (current.recommended_actions ?? []).map((action) => ({
    action_code: action.action_code,
    is_primary: action.is_primary === true,
    reason: action.reason ?? '',
  }))
}

function cancelEdit(): void {
  editing.value = false
  editError.value = null
}

function addEditAction(): void {
  editActions.value.push({
    action_code: '',
    is_primary: editActions.value.length === 0,
    reason: '',
  })
}

function removeEditAction(index: number): void {
  const removed = editActions.value[index]
  editActions.value.splice(index, 1)
  if (removed?.is_primary && editActions.value.length && !editActions.value.some((action) => action.is_primary)) {
    editActions.value[0]!.is_primary = true
  }
}

function setPrimaryAction(index: number): void {
  editActions.value.forEach((action, current) => {
    action.is_primary = current === index
  })
}

const editActionCount = computed(() => editActions.value.length)

async function saveEdit(): Promise<void> {
  const current = card.value
  if (!current || saving.value) return
  if (!canEdit.value) {
    editError.value = '当前状态不可编辑；历史/停用版本只读，请先回滚。'
    return
  }
  const scenario = editScenario.value.trim()
  if (!scenario) {
    editError.value = '请填写适用场景。'
    return
  }
  const actions: ExperienceRecommendedActionInput[] = []
  const seen = new Set<string>()
  for (let index = 0; index < editActions.value.length; index += 1) {
    const row = editActions.value[index]!
    const code = row.action_code.trim()
    if (!code) {
      editError.value = `第 ${index + 1} 个推荐动作未选择动作 code。`
      return
    }
    if (seen.has(code)) {
      editError.value = `推荐动作重复：${code}，请删除重复项。`
      return
    }
    seen.add(code)
    actions.push({
      action_code: code,
      is_primary: row.is_primary === true,
      reason: row.reason.trim(),
    })
  }
  if (!actions.length) {
    editError.value = '发布前至少需要保留一个推荐动作，请先添加。'
    return
  }
  if (actions.filter((action) => action.is_primary).length !== 1) {
    editError.value = '推荐动作必须且只能设置一个首选动作。'
    return
  }
  const patch: ExperiencePatch = {
    applicable_scenario: scenario,
    diagnosis_hints: splitLines(editHints.value),
    recommended_actions: actions,
    precautions: splitLines(editPrecautions.value),
  }
  saving.value = true
  editError.value = null
  try {
    const result = await experienceApi.patchCard(current.id, {
      patch,
      reason: editReason.value.trim(),
    })
    const nextId = result?.card?.id || current.id
    const nextVersion = result?.card?.version
    const wasActive = current.status === 'active'
    editing.value = false
    toast.success(
      wasActive
        ? nextVersion
          ? `已生成新草稿 v${nextVersion}，原发布版本继续生效；发布后才会替换`
          : '已生成新草稿，原发布版本继续生效；发布后才会替换'
        : '草稿修改已保存',
    )
    await refreshExperience(nextId)
  } catch (err) {
    editError.value = patchErrorMessage(err)
    if (isDraftExistsError(err)) {
      // 已有待审核草稿：刷新列表计数，方便切到“待审核”处理该草稿。
      void loadCards()
    } else if (isStateError(err)) {
      editing.value = false
      void refreshExperience()
    }
  } finally {
    saving.value = false
  }
}

/* ------------------------------------------------------------------ */
/* 抽屉：发布 / 停用 / 回滚                                             */
/* ------------------------------------------------------------------ */

function openAction(mode: ActionMode): void {
  actionMode.value = mode
  actionReason.value = ''
  actionError.value = null
  editing.value = false
}

function cancelAction(): void {
  actionMode.value = null
  actionReason.value = ''
  actionError.value = null
}

const actionSubmitDisabled = computed(() => {
  if (actionBusy.value || !card.value || !actionMode.value) return true
  if (actionMode.value === 'rollback') return false
  return !actionReason.value.trim()
})

async function confirmAction(): Promise<void> {
  const current = card.value
  const mode = actionMode.value
  if (!current || !mode || actionBusy.value) return
  const reason = actionReason.value.trim()
  if (mode !== 'rollback' && !reason) {
    actionError.value = '请填写操作理由。'
    return
  }
  actionBusy.value = true
  actionError.value = null
  try {
    let nextId = current.id
    if (mode === 'publish') {
      const result = await experienceApi.publishCard(current.id, current.version, reason)
      nextId = result?.card?.id || current.id
      toast.success(`已发布 v${current.version}，旧的有效版本已自动归档`)
    } else if (mode === 'disable') {
      await experienceApi.disableCard(current.id, reason)
      toast.success(`已停用 v${current.version}，Agent 不再检索该卡`)
    } else {
      const result = await experienceApi.rollbackCard(current.id, reason)
      nextId = result?.card?.id || current.id
      toast.success(`已回滚：v${current.version} 重新设为已发布`)
    }
    actionMode.value = null
    actionReason.value = ''
    await refreshExperience(nextId)
  } catch (err) {
    actionError.value = actionErrorMessage(err, '操作失败')
    if (isStateError(err)) void refreshExperience()
  } finally {
    actionBusy.value = false
  }
}

/* ------------------------------------------------------------------ */
/* 抽屉：动作统计 / 来源 / 历史 / 使用                                   */
/* ------------------------------------------------------------------ */

const actionStats = computed(() => card.value?.action_stats ?? null)
const singleStats = computed<ExperienceActionStatsBlock | null>(() => actionStats.value?.single_cause ?? null)
const dualStats = computed<ExperienceActionStatsBlock | null>(() => actionStats.value?.dual_cause ?? null)
const minApproved = computed<number | null>(() => {
  const raw = actionStats.value?.min_approved
  return typeof raw === 'number' && Number.isFinite(raw) ? raw : null
})

function statActions(block: ExperienceActionStatsBlock | null): ExperienceActionStatRow[] {
  return block && Array.isArray(block.actions) ? block.actions : []
}

function cooccurrenceList(block: ExperienceActionStatsBlock | null): ExperienceCooccurrenceItem[] {
  return block && Array.isArray(block.cooccurrence) ? block.cooccurrence : []
}

const singleActions = computed(() => statActions(singleStats.value))
const dualActions = computed(() => statActions(dualStats.value))
const dualCooccurrence = computed(() => cooccurrenceList(dualStats.value))

function isRowInsufficient(row: ExperienceActionStatRow): boolean {
  if (typeof row.insufficient_sample === 'boolean') return row.insufficient_sample
  return typeof row.n_approved === 'number' && minApproved.value !== null && row.n_approved < minApproved.value
}

function isPreferredRow(row: ExperienceActionStatRow, block: ExperienceActionStatsBlock | null): boolean {
  if (!block) return false
  if (row.is_preferred === true || row.preferred === true) return true
  return Boolean(block.preferred_action_code) && row.action_code === block.preferred_action_code
}

function statSampleNote(row: ExperienceActionStatRow): string {
  const parts: string[] = []
  if (typeof row.n_approved_success === 'number') parts.push(`成功 ${row.n_approved_success}`)
  if (typeof row.n_trials === 'number') parts.push(`trials ${row.n_trials}`)
  if (typeof row.n_not_approved === 'number') parts.push(`未通过 ${row.n_not_approved}`)
  return parts.join(' · ')
}

const methodologyEntries = computed<Array<{ key: string; text: string }>>(() => {
  const raw = actionStats.value?.methodology
  if (!raw || typeof raw !== 'object') return []
  return Object.entries(raw)
    .filter((entry): entry is [string, string] => typeof entry[1] === 'string' && entry[1].trim().length > 0)
    .map(([key, value]) => ({ key, text: value }))
})

const sources = computed(() => card.value?.sources ?? {})
const sourceCases = computed<ExperienceSourceCase[]>(() =>
  Array.isArray(sources.value.cases) ? sources.value.cases : [],
)
const sourceOutcomes = computed<ExperienceSourceOutcome[]>(() =>
  Array.isArray(sources.value.outcomes) ? sources.value.outcomes : [],
)
const sourceCaseCount = computed(() => {
  const raw = card.value?.source_case_count ?? sources.value.case_count
  return typeof raw === 'number' && Number.isFinite(raw) ? raw : sourceCases.value.length
})
const sourceOutcomeCount = computed(() => {
  const raw = card.value?.outcome_count ?? sources.value.outcome_count
  return typeof raw === 'number' && Number.isFinite(raw) ? raw : sourceOutcomes.value.length
})
const singleCaseCount = computed<number | null>(() => {
  const raw = sources.value.single_cause_case_count ?? singleStats.value?.n_cases
  return typeof raw === 'number' && Number.isFinite(raw) ? raw : null
})
const dualCaseCount = computed<number | null>(() => {
  const raw = sources.value.dual_cause_case_count ?? dualStats.value?.n_cases
  return typeof raw === 'number' && Number.isFinite(raw) ? raw : null
})
const outcomeSummary = computed(() => {
  const outcomes = sourceOutcomes.value
  if (!outcomes.length) return null
  return {
    total: outcomes.length,
    approved: outcomes.filter((item) => item.approved === true).length,
    notApproved: outcomes.filter((item) => item.approved === false).length,
    success: outcomes.filter((item) => item.approved === true && item.success === true).length,
  }
})
const visibleOutcomes = computed(() => sourceOutcomes.value.slice(0, OUTCOME_PREVIEW_LIMIT))
const hiddenOutcomeCount = computed(() => Math.max(0, sourceOutcomes.value.length - visibleOutcomes.value.length))

function caseMechanisms(item: ExperienceSourceCase): string {
  const causes = Array.isArray(item.causes) ? item.causes : []
  const labels = causes
    .map((cause) => cause.label || cause.mechanism_id || '')
    .filter((label) => label.length > 0)
  if (labels.length) return labels.join(' + ')
  return item.primary_mechanism_id || '—'
}

function caseScope(item: ExperienceSourceCase): string {
  return scopeText(item.scope) || '—'
}

function causeCountText(item: ExperienceSourceCase): string {
  const raw = item.cause_count ?? (Array.isArray(item.causes) ? item.causes.length : null)
  if (raw === 1) return '单因'
  if (raw === 2) return '双因'
  return typeof raw === 'number' ? `${raw} 因` : '—'
}

const history = computed<ExperienceHistoryEvent[]>(() =>
  Array.isArray(detail.value?.history) ? detail.value!.history! : [],
)
const usage = computed<ExperienceUsageRecord[]>(() =>
  Array.isArray(detail.value?.usage) ? detail.value!.usage! : [],
)

function historyFlow(event: ExperienceHistoryEvent): string {
  const fromStatus = event.from_status ? statusLabel('experience', event.from_status) : '—'
  const toStatus = event.to_status ? statusLabel('experience', event.to_status) : '—'
  const fromVersion = event.from_version !== null && event.from_version !== undefined ? `v${event.from_version}` : '—'
  const toVersion = event.to_version !== null && event.to_version !== undefined ? `v${event.to_version}` : '—'
  const fromText = fromStatus === '—' && fromVersion === '—' ? '—' : `${fromStatus} ${fromVersion}`
  return `${fromText} → ${toStatus} ${toVersion}`
}

/* ------------------------------------------------------------------ */
/* 验收                                                                 */
/* ------------------------------------------------------------------ */

const acceptanceSummary = computed<ExperienceAcceptanceSummary | null>(
  () => acceptance.value?.summary ?? null,
)
const acceptanceTagStatus = computed(() => {
  const raw = String(acceptance.value?.status ?? 'missing').toLowerCase()
  return ['ok', 'skipped', 'missing', 'failed'].includes(raw) ? raw : 'missing'
})
const acceptanceStatusText = computed(() => {
  if (acceptanceLoading.value && !acceptance.value) return '加载中'
  if (acceptanceError.value) return '读取失败'
  switch (acceptanceTagStatus.value) {
    case 'ok':
      return '已完成'
    case 'skipped':
      return '已跳过'
    case 'failed':
      return '验收失败'
    default:
      return '暂无验收'
  }
})
const acceptanceHint = computed(() => {
  if (acceptanceLoading.value) return '读取中…'
  if (acceptanceError.value) return '验收读取失败'
  switch (acceptanceTagStatus.value) {
    case 'ok': {
      const generatedAt = acceptanceSummary.value?.generated_at
      return generatedAt ? `运行于 ${formatTime(generatedAt)}` : '有/无经验对照已完成'
    }
    case 'skipped':
      return '未运行真实模型调用'
    case 'failed':
      return '请查看验收说明'
    default:
      return '尚未运行有/无经验对照'
  }
})
const acceptanceEmptyTitle = computed(() => {
  switch (acceptanceTagStatus.value) {
    case 'skipped':
      return '本次验收已跳过（未运行）'
    case 'failed':
      return '验收运行失败'
    default:
      return '暂无验收结果（未运行）'
  }
})
const acceptanceReasonText = computed(() => {
  if (acceptanceError.value) return acceptanceError.value
  const message = acceptance.value?.message
  if (typeof message === 'string' && message.trim()) return message.trim()
  const reason = acceptance.value?.reason || acceptanceSummary.value?.reason
  if (typeof reason === 'string' && reason.trim()) return reason.trim()
  switch (acceptanceTagStatus.value) {
    case 'missing':
      return '尚未运行有/无经验对照验收：未找到 eval/experience_summary.json 与 eval/experience_report.md。'
    case 'skipped':
      return '本次验收已跳过（未运行），未产生可报告的效果数字。'
    default:
      return '验收未成功完成，请查看验收产物或服务端日志。'
  }
})

const lockedN = computed<number | null>(() => {
  const summary = acceptanceSummary.value
  if (!summary) return null
  const fromLocked = summary.locked_cases?.n
  if (typeof fromLocked === 'number' && Number.isFinite(fromLocked)) return fromLocked
  for (const key of ['locked_n', 'n']) {
    const raw = summary[key]
    if (typeof raw === 'number' && Number.isFinite(raw)) return raw
  }
  return null
})

const activeCards = computed<ExperienceActiveCard[]>(() =>
  Array.isArray(acceptanceSummary.value?.active_cards) ? acceptanceSummary.value!.active_cards! : [],
)
const activeCardText = computed(() => {
  const items = activeCards.value
  if (!items.length) return ''
  const byVersion = new Map<string, number>()
  let unknown = 0
  for (const item of items) {
    if (typeof item?.version === 'number') {
      const key = `v${item.version}`
      byVersion.set(key, (byVersion.get(key) ?? 0) + 1)
    } else {
      unknown += 1
    }
  }
  const parts = Array.from(byVersion.entries())
    .sort((a, b) => a[0].localeCompare(b[0]))
    .map(([version, amount]) => `${version} × ${amount}`)
  if (unknown) parts.push(`未知版本 × ${unknown}`)
  return `${items.length} 张已发布卡（${parts.join('、')}）`
})

const protocolText = computed(() => {
  const protocol = acceptanceSummary.value?.protocol
  if (!protocol || typeof protocol !== 'object') return ''
  const fields: Array<[string, string]> = [
    ['model', '模型'],
    ['temperature', 'temperature'],
    ['max_iterations', 'max_iterations'],
    ['max_tool_calls', 'max_tool_calls'],
    ['token_budget', 'token_budget'],
    ['prompt_version', 'prompt_version'],
  ]
  const parts: string[] = []
  for (const [key, label] of fields) {
    const value = protocol[key]
    if (value !== null && value !== undefined && value !== '') parts.push(`${label} ${String(value)}`)
  }
  return parts.join(' · ')
})

const subsetNote = computed(() => {
  const summary = acceptanceSummary.value
  if (!summary) return ''
  if (typeof summary.subset_note === 'string' && summary.subset_note.trim()) return summary.subset_note.trim()
  if (summary.formal_full_run === false) return '调试/子集运行，不是正式 60 条验收。'
  return ''
})

function armN(key: 'no_experience' | 'with_experience'): string {
  const arm = acceptanceSummary.value?.arms?.[key]
  return arm && typeof arm.n === 'number' && Number.isFinite(arm.n) ? String(arm.n) : '—'
}

function fmtCostPair(arm: ExperienceAcceptanceArm | undefined): string {
  const tokens =
    typeof arm?.avg_tokens === 'number' && Number.isFinite(arm.avg_tokens)
      ? `${fmtInt(arm.avg_tokens)} token`
      : null
  const tools =
    typeof arm?.avg_tool_calls === 'number' && Number.isFinite(arm.avg_tool_calls)
      ? `${fmtDecimal(arm.avg_tool_calls, 2)} 次`
      : null
  if (!tokens && !tools) return '—'
  return [tokens, tools].filter(Boolean).join(' / ')
}

const acceptanceRows = computed<AcceptanceRow[]>(() => {
  const arms = acceptanceSummary.value?.arms ?? {}
  const noExp = arms.no_experience
  const withExp = arms.with_experience
  return [
    {
      key: 'primary_hit_rate',
      label: '主机制命中率',
      hint: 'top-1',
      noExp: fmtRate(noExp?.primary_hit_rate),
      withExp: fmtRate(withExp?.primary_hit_rate),
    },
    {
      key: 'evidence_sufficient_rate',
      label: '证据充分集覆盖率',
      noExp: fmtRate(noExp?.evidence_sufficient_rate),
      withExp: fmtRate(withExp?.evidence_sufficient_rate),
    },
    {
      key: 'action_coverage_rate',
      label: '动作命中率',
      hint: 'coverage 宏平均',
      noExp: fmtRate(noExp?.action_coverage_rate),
      withExp: fmtRate(withExp?.action_coverage_rate),
    },
    {
      key: 'cost',
      label: '平均 token / 工具调用',
      hint: '越低越好',
      noExp: fmtCostPair(noExp),
      withExp: fmtCostPair(withExp),
    },
  ]
})

const acceptanceArtifactsText = computed(() => {
  const artifacts = acceptance.value?.artifacts
  if (!Array.isArray(artifacts) || !artifacts.length) return ''
  return formatArtifacts(artifacts)
})

const acceptanceMetaItems = computed<Array<{ label: string; value: string }>>(() => {
  const summary = acceptanceSummary.value
  if (!summary) return []
  const items: Array<{ label: string; value: string }> = []
  if (summary.generated_at) items.push({ label: '运行时间', value: formatTime(summary.generated_at) })
  if (lockedN.value !== null) items.push({ label: 'locked n', value: String(lockedN.value) })
  if (summary.dataset_version) items.push({ label: '数据版本', value: summary.dataset_version })
  if (summary.split) items.push({ label: '数据切分', value: summary.split })
  if (acceptanceArtifactsText.value) items.push({ label: '产物', value: acceptanceArtifactsText.value })
  return items
})

/** 兼容 runner 实际产出 `{counts, samples}` 与平铺四数组两种 failure_samples 形状。 */
const failureBuckets = computed<FailureBucket[]>(() => {
  const raw = acceptanceSummary.value?.failure_samples
  if (!raw || typeof raw !== 'object') return []
  const record = raw as Record<string, unknown>
  const samplesContainer =
    record.samples && typeof record.samples === 'object'
      ? (record.samples as Record<string, unknown>)
      : record
  const counts =
    record.counts && typeof record.counts === 'object' ? (record.counts as Record<string, unknown>) : {}
  const keys = Array.from(
    new Set([
      ...FAILURE_BUCKET_META.map((item) => item.key),
      ...Object.keys(samplesContainer).filter((key) => key !== 'counts' && key !== 'samples'),
    ]),
  )
  const buckets: FailureBucket[] = []
  for (const key of keys) {
    const rawSamples = Array.isArray(samplesContainer[key])
      ? (samplesContainer[key] as ExperienceFailureSample[])
      : []
    const rawCount = counts[key]
    const total =
      typeof rawCount === 'number' && Number.isFinite(rawCount)
        ? Math.max(rawCount, rawSamples.length)
        : rawSamples.length
    if (!rawSamples.length && total === 0) continue
    const meta = FAILURE_BUCKET_META.find((item) => item.key === key)
    buckets.push({ key, label: meta?.label ?? key, total, samples: rawSamples })
  }
  return buckets
})

interface SampleArmView {
  key: string
  label: string
  disposition: string
  predicted: string
  hit: boolean | null
  evidence: boolean | null
  coverage: string | null
  stopReason: string
}

function sampleHasArms(sample: ExperienceFailureSample): boolean {
  return Boolean(
    sample &&
      ((sample.no_experience && typeof sample.no_experience === 'object') ||
        (sample.with_experience && typeof sample.with_experience === 'object')),
  )
}

function sampleArms(sample: ExperienceFailureSample): SampleArmView[] {
  const definitions: Array<{ key: string; label: string; value?: Record<string, unknown> }> = [
    { key: 'no_experience', label: '无经验', value: sample.no_experience },
    { key: 'with_experience', label: '有经验', value: sample.with_experience },
  ]
  return definitions
    .filter((item) => item.value && typeof item.value === 'object')
    .map(({ key, label, value }) => {
      const arm = value as Record<string, unknown>
      const hitRaw = arm.primary_hit
      const hit =
        typeof hitRaw === 'boolean' ? hitRaw : hitRaw === 1 || hitRaw === 0 ? hitRaw === 1 : null
      const evidenceRaw = arm.evidence_sufficient
      const evidence =
        typeof evidenceRaw === 'boolean'
          ? evidenceRaw
          : typeof evidenceRaw === 'number'
            ? evidenceRaw > 0
            : null
      return {
        key,
        label,
        disposition: arm.disposition !== null && arm.disposition !== undefined && arm.disposition !== '' ? String(arm.disposition) : '—',
        predicted:
          arm.predicted_mechanism_id !== null && arm.predicted_mechanism_id !== undefined && arm.predicted_mechanism_id !== ''
            ? String(arm.predicted_mechanism_id)
            : '—',
        hit,
        evidence,
        coverage:
          typeof arm.action_coverage === 'number' && Number.isFinite(arm.action_coverage)
            ? fmtRate(arm.action_coverage)
            : null,
        stopReason:
          arm.stop_reason !== null && arm.stop_reason !== undefined && arm.stop_reason !== ''
            ? String(arm.stop_reason)
            : '',
      }
    })
}

function sampleFallback(sample: ExperienceFailureSample): string {
  const parts: string[] = []
  for (const [key, value] of Object.entries(sample)) {
    if (key === 'case_id' || key === 'expected_mechanism_id') continue
    if (value === null || value === undefined || typeof value === 'object') continue
    parts.push(`${key}: ${String(value)}`)
  }
  return parts.join(' · ') || '（无更多字段）'
}

function formatArtifacts(value: unknown): string {
  if (Array.isArray(value)) {
    return (
      value
        .map((item) => (typeof item === 'string' ? item : JSON.stringify(item)))
        .filter(Boolean)
        .join('、') || '—'
    )
  }
  if (typeof value === 'string') return value || '—'
  if (value && typeof value === 'object') {
    const keys = Object.keys(value as Record<string, unknown>)
    return keys.length ? keys.join('、') : '—'
  }
  return '—'
}

const prettySummary = computed(() => {
  try {
    return JSON.stringify(acceptance.value?.summary ?? {}, null, 2)
  } catch {
    return '{}'
  }
})

/* ------------------------------------------------------------------ */
/* 生命周期                                                             */
/* ------------------------------------------------------------------ */

async function loadAcceptance(): Promise<void> {
  acceptanceLoading.value = true
  acceptanceError.value = null
  try {
    acceptance.value = await experienceApi.getAcceptance()
  } catch (err) {
    acceptanceError.value = messageOf(err, '验收结果加载失败')
  } finally {
    acceptanceLoading.value = false
  }
}

onMounted(() => {
  void loadCards()
  void loadAcceptance()
})
</script>

<template>
  <section class="so-page experience-page">
    <PageHeader
      title="经验回流"
      description="从已验证的处置结果回流经验卡：审核、编辑、发布与回滚，让诊断 Agent 参考已被验证的机制经验"
    >
      <template #actions>
        <button
          type="button"
          class="so-btn so-btn--primary"
          :disabled="rebuilding"
          @click="rebuildDrafts"
        >
          {{ rebuilding ? '生成中…' : '重新生成草稿' }}
        </button>
      </template>
    </PageHeader>

    <div class="synthetic-banner" role="note">
      <Icon name="warning" :size="14" />
      <span class="synthetic-main">
        合成数据 · 受控基准 · <span class="mono">{{ displayedPack.dataset_version }}</span> · 截至 {{ displayedPack.as_of }}
      </span>
      <span class="synthetic-sub">来源为 v2 source outcomes 的确定性统计，仅用于受控基准演示与回归，不代表真实业务分布。</span>
    </div>

    <p v-if="error" class="so-error-line" role="alert">{{ error }}</p>

    <div v-if="rebuildNotice" class="notice notice--success" role="status">
      <p class="notice-main">
        重新生成完成：created {{ rebuildNotice.created }} · skipped {{ rebuildNotice.skipped }} · unchanged {{ rebuildNotice.unchanged }}
        <span class="muted">（新增草稿 {{ rebuildNotice.created }} · 跳过 {{ rebuildNotice.skipped }} · 未变化 {{ rebuildNotice.unchanged }}）</span>
      </p>
      <details v-if="rebuildNotice.entries.length" class="notice-details">
        <summary>查看 created / skipped / unchanged 明细（{{ rebuildNotice.entries.length }} 条）</summary>
        <ul class="notice-list">
          <li v-for="(entry, index) in rebuildNotice.entries" :key="`${entry.bucket}-${entry.id}-${index}`">
            <span class="tag" :class="`tag--${entry.bucket}`">{{ rebuildBucketLabel(entry.bucket) }}</span>
            <span class="mono">{{ entry.id }}</span>
            <span class="muted">{{ rebuildReasonLabel(entry.reason) }}</span>
          </li>
        </ul>
      </details>
    </div>

    <div class="stat-grid">
      <div class="stat-card">
        <span class="stat-label">待审核草稿</span>
        <strong class="stat-value">{{ counts.draft }}</strong>
        <span class="stat-hint">发布前仅管理端可见</span>
      </div>
      <div class="stat-card">
        <span class="stat-label">已发布</span>
        <strong class="stat-value">{{ counts.active }}</strong>
        <span class="stat-hint">Agent 当前可检索</span>
      </div>
      <div class="stat-card">
        <span class="stat-label">已停用</span>
        <strong class="stat-value">{{ counts.disabled }}</strong>
        <span class="stat-hint">Agent 不再检索</span>
      </div>
      <div class="stat-card">
        <span class="stat-label">最近验收</span>
        <div class="stat-tag-line">
          <StatusTag
            domain="experience_acceptance"
            :status="acceptanceTagStatus"
            :label="acceptanceStatusText"
          />
        </div>
        <span class="stat-hint">{{ acceptanceHint }}</span>
      </div>
    </div>

    <div class="filter-bar">
      <div class="filter-group" role="group" aria-label="按状态筛选经验卡">
        <button
          v-for="filter in FILTERS"
          :key="filter.value"
          type="button"
          class="filter-btn"
          :class="{ 'filter-btn--active': statusFilter === filter.value }"
          :aria-pressed="statusFilter === filter.value"
          @click="pickStatus(filter.value)"
        >
          {{ filter.label }}
          <span class="filter-count">{{ counts[filter.count] }}</span>
        </button>
      </div>
      <span class="list-summary">
        当前 {{ cards.length }} 张 · 全部 {{ counts.total }} 张 · {{ mechanisms.length }} 个机制
        <span v-if="cardsLoading" class="weak"> · 加载中…</span>
      </span>
    </div>

    <Panel title="经验卡列表" flush>
      <div v-if="cards.length" class="table-wrap">
        <table class="so-table experience-table">
          <thead>
            <tr>
              <th style="width: 22%">机制</th>
              <th>适用场景</th>
              <th style="width: 19%">首选动作 / 成功率</th>
              <th style="width: 132px">来源数量</th>
              <th style="width: 82px">状态</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="item in cards"
              :key="item.id"
              class="so-table__row--clickable"
              tabindex="0"
              role="button"
              :aria-label="`查看经验卡：${mechanismTitle(item)}`"
              @click="openCard(item)"
              @keydown.enter="openCard(item)"
              @keydown.space.prevent="openCard(item)"
            >
              <td>
                <div class="mechanism-name">{{ mechanismTitle(item) }}</div>
                <div class="weak small mono">{{ item.mechanism_id }} · v{{ item.version }}</div>
              </td>
              <td>
                <p class="scenario">{{ item.applicable_scenario || '—' }}</p>
              </td>
              <td>
                <template v-if="isDataInsufficient(item)">
                  <span class="insufficient-tag">数据不足</span>
                  <div v-if="preferredActionName(item)" class="weak small">人工推荐：{{ preferredActionName(item) }}</div>
                </template>
                <template v-else>
                  <div class="preferred-name">{{ preferredActionName(item) || '暂无推荐动作' }}</div>
                  <div class="preferred-rate">
                    <template v-if="typeof item.preferred_success_rate === 'number'">
                      成功率 {{ fmtRate(item.preferred_success_rate) }}
                      <span v-if="item.preferred_n_approved != null" class="weak">
                        · n={{ item.preferred_n_approved }}
                      </span>
                    </template>
                    <template v-else>
                      <span class="weak">成功率 —</span>
                    </template>
                  </div>
                </template>
              </td>
              <td class="tabular source-cell">{{ sourceText(item) }}</td>
              <td>
                <StatusTag domain="experience" :status="item.status" />
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <EmptyState
        v-else
        icon="inbox"
        :text="
          cardsLoading
            ? '正在加载经验卡…'
            : statusFilter
              ? '当前筛选下暂无经验卡。'
              : '暂无经验卡。点击右上角「重新生成草稿」，从 v2 source outcomes 生成草稿。'
        "
      />
    </Panel>

    <Panel title="有/无经验对照验收">
      <template #actions>
        <StatusTag
          domain="experience_acceptance"
          :status="acceptanceTagStatus"
          :label="acceptanceStatusText"
        />
      </template>

      <div v-if="acceptanceError" class="acceptance-error" role="alert">
        <p class="so-error-line">{{ acceptanceError }}</p>
        <button type="button" class="so-btn so-btn--sm" @click="loadAcceptance">重试</button>
      </div>

      <EmptyState v-else-if="acceptanceLoading && !acceptance" text="正在读取最近一次验收结果…" />

      <template v-else-if="acceptance && acceptanceTagStatus === 'ok'">
        <p class="acceptance-meta">
          运行时间 {{ formatTime(acceptanceSummary?.generated_at) }} · locked n {{ lockedN ?? '—' }} ·
          数据版本 <span class="mono">{{ acceptanceSummary?.dataset_version || '—' }}</span>
          <template v-if="activeCardText"> · 卡版本 {{ activeCardText }}</template>
        </p>
        <p v-if="protocolText" class="acceptance-meta">固定口径：{{ protocolText }}</p>
        <p v-if="acceptance.message" class="acceptance-message">{{ acceptance.message }}</p>
        <p v-if="subsetNote" class="acceptance-subset">{{ subsetNote }}</p>

        <div class="table-wrap acceptance-table-wrap">
          <table class="so-table acceptance-table">
            <thead>
              <tr>
                <th>指标</th>
                <th class="num">无经验（n={{ armN('no_experience') }}）</th>
                <th class="num">有经验（n={{ armN('with_experience') }}）</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in acceptanceRows" :key="row.key">
                <td>
                  {{ row.label }}
                  <span v-if="row.hint" class="weak small">· {{ row.hint }}</span>
                </td>
                <td class="num">{{ row.noExp }}</td>
                <td class="num">{{ row.withExp }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="acceptance-foot">
          仅展示该次固定运行的结果：locked_test 60 条、每机制 4 条；结论只到整体方向，不包装成通用自进化证明。
        </p>

        <div v-if="failureBuckets.length" class="failure-samples">
          <h3>失败样例（按主机制命中拆分，可展开）</h3>
          <details v-for="bucket in failureBuckets" :key="bucket.key" class="failure-bucket">
            <summary>
              {{ bucket.label }}（{{ bucket.total }} 条<template v-if="bucket.samples.length">，展示 {{ bucket.samples.length }} 条</template>）
            </summary>
            <div v-if="bucket.samples.length" class="sample-list">
              <div
                v-for="(sample, index) in bucket.samples"
                :key="sample.case_id || `${bucket.key}-${index}`"
                class="sample-card"
              >
                <div class="sample-head">
                  <span class="mono">{{ sample.case_id || `样例 ${index + 1}` }}</span>
                  <span v-if="sample.expected_mechanism_id" class="weak">
                    期望机制 {{ sample.expected_mechanism_id }}
                  </span>
                </div>
                <div v-if="sampleHasArms(sample)" class="sample-arms">
                  <div v-for="arm in sampleArms(sample)" :key="arm.key" class="sample-arm">
                    <span class="sample-arm-label">{{ arm.label }}</span>
                    <span>处置 {{ arm.disposition }}</span>
                    <span>预测 {{ arm.predicted }}</span>
                    <span v-if="arm.hit !== null" :class="arm.hit ? 'sample-hit' : 'sample-miss'">
                      {{ arm.hit ? '命中' : '未命中' }}
                    </span>
                    <span v-if="arm.evidence !== null">证据充分 {{ arm.evidence ? '是' : '否' }}</span>
                    <span v-if="arm.coverage !== null">动作覆盖 {{ arm.coverage }}</span>
                    <span v-if="arm.stopReason" class="weak">停止原因 {{ arm.stopReason }}</span>
                  </div>
                </div>
                <p v-else class="muted">{{ sampleFallback(sample) }}</p>
              </div>
            </div>
            <p v-else class="muted">本桶仅记录计数，没有样例明细。</p>
          </details>
        </div>
        <p v-else class="muted">本次验收产物未包含失败样例（failure_samples）。</p>

        <TechDetail title="验收口径与原始摘要">
          <p v-if="protocolText">协议：{{ protocolText }}</p>
          <p v-if="activeCardText">已发布卡版本：{{ activeCardText }}</p>
          <p v-if="acceptanceSummary?.denominator">分母：{{ acceptanceSummary.denominator }}</p>
          <p v-if="acceptanceArtifactsText">产物：{{ acceptanceArtifactsText }}</p>
          <pre>{{ prettySummary }}</pre>
        </TechDetail>
      </template>

      <template v-else-if="acceptance">
        <div class="acceptance-empty" role="status">
          <div class="acceptance-empty-head">
            <StatusTag
              domain="experience_acceptance"
              :status="acceptanceTagStatus"
              :label="acceptanceStatusText"
            />
            <strong>{{ acceptanceEmptyTitle }}</strong>
          </div>
          <p>{{ acceptanceReasonText }}</p>
          <p v-if="acceptanceTagStatus === 'skipped'" class="muted">
            未运行真实模型调用，不展示任何效果数字；下方仅列出来自验收产物的元数据。
          </p>
          <dl v-if="acceptanceMetaItems.length" class="acceptance-meta-list">
            <template v-for="item in acceptanceMetaItems" :key="item.label">
              <dt>{{ item.label }}</dt>
              <dd>{{ item.value }}</dd>
            </template>
          </dl>
          <details v-if="acceptance.report_md" class="report-md">
            <summary>查看验收报告（report_md）</summary>
            <pre class="report-md-body">{{ acceptance.report_md }}</pre>
          </details>
        </div>
      </template>

      <EmptyState
        v-else
        icon="chart"
        text="暂无验收结果。请先运行 eval/experience_eval.py（需要模型 Key；无 Key 会记为 skipped，不产生效果数字）。"
      />
    </Panel>

    <Drawer
      :open="drawerOpen"
      :title="drawerTitle"
      :subtitle="drawerSubtitle"
      width="700px"
      @close="closeDrawer"
    >
      <div v-if="!card && detailLoading" class="drawer-loading">
        <EmptyState text="正在加载经验卡详情…" />
      </div>

      <div v-else-if="!card && detailError" class="drawer-error" role="alert">
        <p class="so-error-line">{{ detailError }}</p>
        <button type="button" class="so-btn so-btn--sm" @click="retryDetail">重试</button>
      </div>

      <template v-else-if="card">
        <div class="drawer-top">
          <div class="drawer-status-line">
            <StatusTag domain="experience" :status="drawerStatus" />
            <span class="mono">v{{ card.version }}</span>
            <span v-if="card.updated_at" class="weak">更新于 {{ formatTime(card.updated_at) }}</span>
            <span v-if="card.published_at" class="weak">发布于 {{ formatTime(card.published_at) }}</span>
            <span v-if="detailLoading" class="weak"> · 刷新中…</span>
          </div>
          <p v-if="stateNote" class="state-note">{{ stateNote }}</p>
          <p v-if="detailError" class="so-error-line" role="alert">{{ detailError }}</p>
        </div>

        <div v-if="!editing" class="action-bar">
          <button
            v-if="canEdit"
            type="button"
            class="so-btn"
            :disabled="actionBusy || saving"
            @click="startEdit"
          >
            编辑
          </button>
          <button
            v-if="canPublish"
            type="button"
            class="so-btn so-btn--primary"
            :disabled="actionBusy || saving"
            @click="openAction('publish')"
          >
            发布 v{{ card.version }}
          </button>
          <button
            v-if="canDisable"
            type="button"
            class="so-btn so-btn--danger"
            :disabled="actionBusy || saving"
            @click="openAction('disable')"
          >
            停用
          </button>
          <button
            v-if="canRollback"
            type="button"
            class="so-btn so-btn--primary"
            :disabled="actionBusy || saving"
            @click="openAction('rollback')"
          >
            回滚到 v{{ card.version }}
          </button>
          <span v-if="!canEdit && !canPublish && !canDisable && !canRollback" class="muted">
            当前状态暂无可执行操作。
          </span>
          <span v-if="canActiveEditHint" class="action-hint">编辑已发布版本会生成新草稿，原版本继续生效。</span>
        </div>

        <form v-if="editing" class="edit-form" @submit.prevent="saveEdit">
          <div class="form-head">
            <h3>编辑经验卡</h3>
            <p v-if="drawerStatus === 'active'" class="draft-hint">
              当前为已发布版本：保存将生成新草稿，原发布版本继续生效；新草稿审核发布后才替换。
            </p>
            <p v-else class="muted">保存后原地更新草稿（版本号不变，revision +1）。</p>
          </div>

          <FormField label="适用场景" required>
            <textarea
              v-model="editScenario"
              class="so-textarea"
              rows="3"
              placeholder="说明什么情况下适用，例如：新签客户集中上线，开通、初始化类工单变多时"
            />
          </FormField>

          <FormField label="诊断提示" hint="每行一条；提示 Agent 先核验什么，不要把来源 case_id / 原文写进来。">
            <textarea
              v-model="editHints"
              class="so-textarea"
              rows="5"
              placeholder="每行一条诊断提示"
            />
          </FormField>

          <FormField label="注意事项" hint="每行一条；数据不足、证据边界等提醒。">
            <textarea
              v-model="editPrecautions"
              class="so-textarea"
              rows="3"
              placeholder="每行一条注意事项"
            />
          </FormField>

          <div class="actions-editor">
            <div class="actions-editor-head">
              <span class="form-label">推荐动作（单选设置唯一首选）</span>
              <button type="button" class="so-btn so-btn--sm" @click="addEditAction">＋ 添加推荐动作</button>
            </div>
            <p v-if="!editActionCount" class="muted">
              暂无推荐动作；发布前必须至少添加一个并设为“首选”。
            </p>
            <div v-for="(action, index) in editActions" :key="index" class="action-edit-row">
              <div class="action-edit-main">
                <select v-model="action.action_code" class="so-select" :aria-label="`推荐动作 ${index + 1} 的 code`">
                  <option value="">选择动作</option>
                  <option v-for="option in actionCatalogForEdit" :key="option.code" :value="option.code">
                    {{ option.name }}（{{ option.code }}）
                  </option>
                </select>
                <label class="primary-pick">
                  <input
                    type="radio"
                    name="experience-primary-action"
                    :checked="action.is_primary"
                    @change="setPrimaryAction(index)"
                  />
                  首选
                </label>
                <button
                  type="button"
                  class="so-btn so-btn--sm so-btn--ghost"
                  @click="removeEditAction(index)"
                >
                  删除
                </button>
              </div>
              <textarea
                v-model="action.reason"
                class="so-textarea"
                rows="2"
                :aria-label="`推荐理由 ${index + 1}`"
                placeholder="推荐理由（可选；留空时由服务端基于统计自动补齐）"
              />
            </div>
          </div>

          <FormField label="变更理由" hint="可选；建议说明修改依据。">
            <input v-model="editReason" class="so-input" placeholder="例如：运营复核后调整首选动作" />
          </FormField>

          <p v-if="editError" class="so-error-line" role="alert">{{ editError }}</p>
          <div class="form-actions">
            <button type="button" class="so-btn" :disabled="saving" @click="cancelEdit">取消</button>
            <button type="submit" class="so-btn so-btn--primary" :disabled="saving">
              {{ saving ? '保存中…' : drawerStatus === 'active' ? '保存并生成新草稿' : '保存草稿' }}
            </button>
          </div>
        </form>

        <form v-if="card && actionMode" class="action-form" @submit.prevent="confirmAction">
          <template v-if="actionMode === 'publish'">
            <h3>发布 v{{ card.version }}</h3>
            <p class="muted">
              发布后旧的有效版本会自动归档，Agent 立刻可检索本版本；提交的版本号必须与当前卡片一致。
            </p>
            <FormField label="发布理由" required>
              <textarea
                v-model="actionReason"
                class="so-textarea"
                rows="2"
                placeholder="例如：核对来源与动作统计后确认发布"
              />
            </FormField>
          </template>
          <template v-else-if="actionMode === 'disable'">
            <h3>停用 v{{ card.version }}</h3>
            <p class="muted">停用后 Agent 不再检索此版本；历史保留，可稍后回滚重新启用。</p>
            <FormField label="停用理由" required>
              <textarea
                v-model="actionReason"
                class="so-textarea"
                rows="2"
                placeholder="例如：动作口径需重新核对"
              />
            </FormField>
          </template>
          <template v-else>
            <h3>回滚到 v{{ card.version }}</h3>
            <p class="muted">回滚不修改历史内容：本版重新设为已发布，当前 active 自动归档。</p>
            <FormField label="回滚理由" hint="可选">
              <textarea
                v-model="actionReason"
                class="so-textarea"
                rows="2"
                placeholder="例如：恢复上一版已验证的处置口径"
              />
            </FormField>
          </template>
          <p v-if="actionError" class="so-error-line" role="alert">{{ actionError }}</p>
          <div class="form-actions">
            <button type="button" class="so-btn" :disabled="actionBusy" @click="cancelAction">取消</button>
            <button type="submit" class="so-btn so-btn--primary" :disabled="actionSubmitDisabled">
              {{
                actionBusy
                  ? '处理中…'
                  : actionMode === 'publish'
                    ? '确认发布'
                    : actionMode === 'disable'
                      ? '确认停用'
                      : '确认回滚'
              }}
            </button>
          </div>
        </form>

        <section class="detail-section">
          <h3>适用场景</h3>
          <p class="detail-text">{{ card.applicable_scenario || '—' }}</p>
        </section>

        <section class="detail-section">
          <h3>诊断提示</h3>
          <ol v-if="(card.diagnosis_hints ?? []).length" class="detail-list detail-list--ordered">
            <li v-for="(hint, index) in card.diagnosis_hints" :key="index">{{ hint }}</li>
          </ol>
          <p v-else class="muted">暂无诊断提示。</p>
        </section>

        <section class="detail-section">
          <h3>推荐动作</h3>
          <ul v-if="(card.recommended_actions ?? []).length" class="rec-list">
            <li v-for="action in card.recommended_actions" :key="action.action_code" class="rec-item">
              <div class="rec-head">
                <span class="rec-name">{{ action.action_name || action.action_code }}</span>
                <span class="mono weak">{{ action.action_code }}</span>
                <span v-if="action.is_primary" class="tag tag--primary">首选</span>
              </div>
              <p v-if="action.reason" class="rec-reason">{{ action.reason }}</p>
            </li>
          </ul>
          <p v-else class="muted">
            {{
              card.data_insufficient
                ? '数据不足，未生成首选动作；可在编辑中人工补充。'
                : '暂无推荐动作。'
            }}
          </p>
        </section>

        <section class="detail-section">
          <h3>注意事项</h3>
          <ul v-if="(card.precautions ?? []).length" class="detail-list">
            <li v-for="(item, index) in card.precautions" :key="index">{{ item }}</li>
          </ul>
          <p v-else class="muted">暂无注意事项。</p>
        </section>

        <section class="detail-section">
          <div class="section-head">
            <h3>动作统计（单因 / 双因分层）</h3>
            <span v-if="card.data_insufficient" class="insufficient-tag">数据不足</span>
          </div>

          <p v-if="!actionStats" class="muted">暂无动作统计。</p>
          <template v-else>
            <p class="stats-note">
              口径：仅在单因且 n_approved ≥ {{ minApproved ?? '—' }} 的候选中按成功率、样本量、平均成本与动作 code
              排序选首选；双因样本不参与首选排序。
            </p>
            <p v-if="singleStats?.selection_rule" class="stats-note muted">{{ singleStats.selection_rule }}</p>

            <h4 class="stats-subtitle">
              单因
              <span class="weak">
                case {{ singleStats?.n_cases ?? '—' }} · outcome {{ singleStats?.n_outcomes ?? '—' }}
              </span>
            </h4>
            <p v-if="singleStats?.data_insufficient" class="insufficient-note">
              数据不足：单因样本中没有动作达到最小 approved 样本数，未给出首选动作。
            </p>
            <p v-else-if="singleStats?.preferred_action_code" class="stats-note muted">
              单因首选：<strong>{{ singleStats.preferred_action_name || singleStats.preferred_action_code }}</strong>
              （<span class="mono">{{ singleStats.preferred_action_code }}</span>）
            </p>

            <div class="table-wrap">
              <table class="so-table stat-table">
                <thead>
                  <tr>
                    <th>动作</th>
                    <th class="num">approved 样本</th>
                    <th class="num">成功率</th>
                    <th class="num">指标恢复率</th>
                    <th class="num">平均恢复天数</th>
                    <th class="num">复发率</th>
                    <th class="num">满意度变化</th>
                    <th class="num">平均成本</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in singleActions" :key="row.action_code">
                    <td>
                      <div class="stat-action-name">{{ row.action_name || row.action_code }}</div>
                      <div class="weak mono">{{ row.action_code }}</div>
                      <div class="stat-tags">
                        <span v-if="isPreferredRow(row, singleStats)" class="tag tag--primary">首选</span>
                        <span v-if="isRowInsufficient(row)" class="tag tag--warn">样本不足</span>
                      </div>
                    </td>
                    <td class="num">
                      <div>{{ row.n_approved ?? '—' }}</div>
                      <div v-if="statSampleNote(row)" class="weak small">{{ statSampleNote(row) }}</div>
                    </td>
                    <td class="num">{{ fmtRate(row.success_rate) }}</td>
                    <td class="num">{{ fmtRate(row.metric_recovery_rate) }}</td>
                    <td class="num">{{ fmtDays(row.avg_recovery_days) }}</td>
                    <td class="num">{{ fmtRate(row.reopen_rate) }}</td>
                    <td class="num">{{ fmtSigned(row.avg_satisfaction_delta, 2) }}</td>
                    <td class="num">{{ fmtDecimal(row.avg_cost, 2) }}</td>
                  </tr>
                  <tr v-if="!singleActions.length">
                    <td colspan="8" class="empty-cell">暂无单因动作统计。</td>
                  </tr>
                </tbody>
              </table>
            </div>

            <h4 class="stats-subtitle">
              双因
              <span class="weak">
                case {{ dualStats?.n_cases ?? '—' }} · outcome {{ dualStats?.n_outcomes ?? '—' }}
              </span>
            </h4>
            <p class="stats-note muted">
              {{ dualStats?.note || '双因样本仅说明共现机制与联合覆盖，不标首选、不参与单因首选排序。' }}
            </p>
            <div v-if="dualCooccurrence.length" class="cooccurrence">
              <span class="muted">共现机制：</span>
              <span v-for="item in dualCooccurrence" :key="item.mechanism_id" class="tag">
                {{ item.title || item.mechanism_id }}（{{ item.mechanism_id }}）× {{ item.count ?? '—' }}
              </span>
            </div>
            <p v-else class="muted">无双因共现样本。</p>

            <div class="table-wrap">
              <table class="so-table stat-table">
                <thead>
                  <tr>
                    <th>动作</th>
                    <th class="num">approved 样本</th>
                    <th class="num">成功率</th>
                    <th class="num">指标恢复率</th>
                    <th class="num">平均恢复天数</th>
                    <th class="num">复发率</th>
                    <th class="num">满意度变化</th>
                    <th class="num">平均成本</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in dualActions" :key="row.action_code">
                    <td>
                      <div class="stat-action-name">{{ row.action_name || row.action_code }}</div>
                      <div class="weak mono">{{ row.action_code }}</div>
                      <div class="stat-tags">
                        <span v-if="isRowInsufficient(row)" class="tag tag--warn">样本不足</span>
                      </div>
                    </td>
                    <td class="num">
                      <div>{{ row.n_approved ?? '—' }}</div>
                      <div v-if="statSampleNote(row)" class="weak small">{{ statSampleNote(row) }}</div>
                    </td>
                    <td class="num">{{ fmtRate(row.success_rate) }}</td>
                    <td class="num">{{ fmtRate(row.metric_recovery_rate) }}</td>
                    <td class="num">{{ fmtDays(row.avg_recovery_days) }}</td>
                    <td class="num">{{ fmtRate(row.reopen_rate) }}</td>
                    <td class="num">{{ fmtSigned(row.avg_satisfaction_delta, 2) }}</td>
                    <td class="num">{{ fmtDecimal(row.avg_cost, 2) }}</td>
                  </tr>
                  <tr v-if="!dualActions.length">
                    <td colspan="8" class="empty-cell">暂无（或未达最小样本的）双因动作统计。</td>
                  </tr>
                </tbody>
              </table>
            </div>

            <details v-if="methodologyEntries.length" class="methodology">
              <summary>统计口径明细（{{ methodologyEntries.length }} 项）</summary>
              <dl class="methodology-list">
                <template v-for="entry in methodologyEntries" :key="entry.key">
                  <dt class="mono">{{ entry.key }}</dt>
                  <dd>{{ entry.text }}</dd>
                </template>
              </dl>
            </details>
          </template>
        </section>

        <section class="detail-section">
          <h3>来源案例与 outcomes</h3>
          <p class="stats-note">
            共 {{ sourceCaseCount }} 个来源案例 · {{ sourceOutcomeCount }} 条 outcomes
            <template v-if="singleCaseCount !== null || dualCaseCount !== null">
              （单因 {{ singleCaseCount ?? '—' }} · 双因 {{ dualCaseCount ?? '—' }}）
            </template>
            · 来源仅用于人工核对，不直接进入模型上下文。
          </p>

          <h4 class="stats-subtitle">来源案例</h4>
          <ul v-if="sourceCases.length" class="source-cases">
            <li v-for="(item, index) in sourceCases" :key="item.case_id || index" class="source-case">
              <div class="source-case-head">
                <span class="mono">{{ item.case_id || '—' }}</span>
                <span class="tag">{{ causeCountText(item) }}</span>
                <span class="weak">{{ item.metric_name || item.metric_id || '—' }}</span>
                <span v-if="item.window_start || item.window_end" class="weak">
                  {{ item.window_start || '—' }} ~ {{ item.window_end || '—' }}
                </span>
              </div>
              <div class="source-case-body">
                <span>原因：{{ caseMechanisms(item) }}</span>
                <span v-if="caseScope(item) !== '—'">范围：{{ caseScope(item) }}</span>
                <span v-if="item.expected_actions?.length">期望动作：{{ item.expected_actions.join('、') }}</span>
              </div>
            </li>
          </ul>
          <p v-else class="muted">暂无来源案例明细（可能为旧版本或人工维护卡片）。</p>

          <h4 class="stats-subtitle">outcomes 摘要</h4>
          <p v-if="outcomeSummary" class="stats-note">
            共 {{ outcomeSummary.total }} 条 · 审批通过 {{ outcomeSummary.approved }} · 审批未通过
            {{ outcomeSummary.notApproved }} · 成功 {{ outcomeSummary.success }}（成功仅计审批通过 trials）
          </p>
          <p v-else class="muted">暂无 outcomes 明细；仅保留来源计数。</p>
          <details v-if="visibleOutcomes.length" class="outcomes-details">
            <summary>
              查看 outcomes 明细（{{ visibleOutcomes.length }} / {{ sourceOutcomeCount }} 条）
            </summary>
            <div class="table-wrap">
              <table class="so-table">
                <thead>
                  <tr>
                    <th>outcome</th>
                    <th>case</th>
                    <th>动作</th>
                    <th>审批</th>
                    <th>成功</th>
                    <th class="num">恢复天数</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(outcome, index) in visibleOutcomes" :key="outcome.outcome_id || index">
                    <td class="mono">{{ outcome.outcome_id || '—' }}</td>
                    <td class="mono">{{ outcome.case_id || '—' }}</td>
                    <td class="mono">{{ outcome.action_code || '—' }}</td>
                    <td>{{ triState(outcome.approved, '通过', '未通过') }}</td>
                    <td>{{ triState(outcome.success, '成功', '未成功') }}</td>
                    <td class="num">{{ fmtDays(outcome.recovery_days) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-if="hiddenOutcomeCount" class="muted">
              仅展示前 {{ OUTCOME_PREVIEW_LIMIT }} 条，另有 {{ hiddenOutcomeCount }} 条未展示。
            </p>
          </details>
        </section>

        <section class="detail-section">
          <h3>操作历史 <span class="weak small">（机制级，最新在前）</span></h3>
          <div v-if="history.length" class="table-wrap">
            <table class="so-table history-table">
              <thead>
                <tr>
                  <th>时间</th>
                  <th>操作</th>
                  <th>操作者</th>
                  <th>状态 / 版本</th>
                  <th>理由</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(event, index) in history" :key="event.event_id ?? index">
                  <td class="tabular">{{ formatTime(event.created_at) }}</td>
                  <td><span class="tag">{{ experienceActionLabel(event.action) }}</span></td>
                  <td>{{ event.actor || '—' }}</td>
                  <td>{{ historyFlow(event) }}</td>
                  <td>{{ event.reason || '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="muted">暂无操作历史。</p>
        </section>

        <section class="detail-section">
          <h3>最近使用 <span class="weak small">（本版本最近 {{ usage.length }} 条 trace / usage）</span></h3>
          <div v-if="usage.length" class="table-wrap">
            <table class="so-table usage-table">
              <thead>
                <tr>
                  <th>时间</th>
                  <th>版本</th>
                  <th>查询</th>
                  <th>会话 / trace</th>
                  <th>结果</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(record, index) in usage" :key="record.usage_id ?? index">
                  <td class="tabular">{{ formatTime(record.created_at) }}</td>
                  <td class="mono">v{{ record.version ?? '—' }}</td>
                  <td class="usage-query">{{ record.query || '—' }}</td>
                  <td>
                    <span class="mono">{{ record.session_id || '—' }}</span>
                    <br />
                    <span class="weak mono">trace {{ record.trace_id || '—' }}</span>
                  </td>
                  <td>
                    {{ record.returned === true ? '已返回' : record.returned === false ? '未返回' : '—' }}
                    <span v-if="record.disabled" class="weak"> · 禁用臂</span>
                    <span v-if="record.source && record.source !== 'online'" class="weak"> · {{ record.source }}</span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="muted">暂无 Agent 使用记录；诊断检索到本版本后会在此显示 trace / usage。</p>
        </section>

        <TechDetail title="技术详情">
          <p>卡片版本 ID：<span class="mono">{{ card.id }}</span></p>
          <p>内容哈希：<span class="mono">{{ card.content_hash || '—' }}</span></p>
          <p>
            revision {{ card.revision ?? '—' }} · 创建者 {{ card.created_by || '—' }} · 创建于
            {{ formatTime(card.created_at) }}
          </p>
          <p v-if="card.published_at">
            发布者 {{ card.published_by || '—' }} · 发布于 {{ formatTime(card.published_at) }}
          </p>
          <p>
            数据版本 <span class="mono">{{ card.data_version || '—' }}</span> · 截至 {{ card.as_of || '—' }}
          </p>
          <p>指标：<span class="mono">{{ (card.metric_ids ?? []).join('、') || '—' }}</span></p>
        </TechDetail>
      </template>
    </Drawer>
  </section>
</template>

<style scoped>
.experience-page {
  min-width: 0;
}

/* 合成数据 / 受控基准标识：始终显示 */
.synthetic-banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 8px;
  padding: 8px 12px;
  border: 1px solid var(--so-border);
  border-left: 3px solid var(--so-brand);
  border-radius: var(--so-radius);
  background: var(--so-surface);
  font-size: 12px;
  color: var(--so-text-muted);
}

.synthetic-banner :deep(.so-icon) {
  color: var(--so-brand);
}

.synthetic-main {
  color: var(--so-text);
  font-weight: 600;
}

.synthetic-sub {
  color: var(--so-text-weak);
}

/* 通知条 */
.notice {
  padding: 8px 12px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  font-size: 12px;
}

.notice--success {
  border-left: 3px solid var(--so-success);
  background: var(--so-success-weak);
}

.notice-main {
  margin: 0;
  color: var(--so-text);
}

.notice-details {
  margin-top: 6px;
}

.notice-details summary {
  cursor: pointer;
  color: var(--so-text-muted);
}

.notice-list {
  margin: 6px 0 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.notice-list li {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

/* 业务状态卡 */
.stat-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.stat-card {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 12px 14px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-surface);
  min-width: 0;
}

.stat-label {
  color: var(--so-text-muted);
  font-size: 12px;
}

.stat-value {
  font-size: 22px;
  font-weight: 600;
  line-height: 1.35;
  font-variant-numeric: tabular-nums;
}

.stat-tag-line {
  display: flex;
  align-items: center;
  min-height: 31px;
}

.stat-hint {
  color: var(--so-text-weak);
  font-size: 11px;
}

/* 筛选按钮组 */
.filter-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.filter-group {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.filter-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px 11px;
  border: 1px solid var(--so-border);
  border-radius: 999px;
  background: var(--so-surface);
  color: var(--so-text-muted);
  font-size: 12px;
  line-height: 1.5;
  cursor: pointer;
  transition: background 0.12s, border-color 0.12s, color 0.12s;
}

.filter-btn:hover {
  border-color: var(--so-border-strong);
  color: var(--so-text);
}

.filter-btn--active {
  border-color: var(--so-brand);
  background: var(--so-brand-weak);
  color: var(--so-brand);
  font-weight: 600;
}

.filter-count {
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  opacity: 0.8;
}

.list-summary {
  color: var(--so-text-weak);
  font-size: 12px;
}

/* 列表 */
.table-wrap {
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
}

.experience-table {
  min-width: 780px;
}

.experience-table td {
  vertical-align: middle;
}

.mechanism-name {
  font-size: 13px;
  font-weight: 600;
  line-height: 1.5;
}

.scenario {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
  margin: 0;
  color: var(--so-text-muted);
  font-size: 12px;
  line-height: 1.65;
}

.preferred-name {
  font-size: 12px;
  font-weight: 500;
  line-height: 1.5;
}

.preferred-rate {
  color: var(--so-text-muted);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.insufficient-tag {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: var(--so-radius-sm);
  background: var(--so-warning-weak);
  color: var(--so-warning);
  font-size: 11px;
  line-height: 1.6;
  white-space: nowrap;
}

.small {
  font-size: 11px;
}

.source-cell {
  color: var(--so-text-muted);
  font-size: 12px;
}

/* 验收 */
.acceptance-error {
  display: flex;
  flex-direction: column;
  gap: 8px;
  align-items: flex-start;
}

.acceptance-meta {
  margin: 0 0 6px;
  color: var(--so-text-muted);
  font-size: 12px;
}

.acceptance-message {
  margin: 0 0 8px;
  color: var(--so-text);
  font-size: 12px;
}

.acceptance-subset {
  margin: 0 0 8px;
  padding: 4px 8px;
  border-radius: var(--so-radius-sm);
  background: var(--so-warning-weak);
  color: var(--so-warning);
  font-size: 12px;
}

.acceptance-table-wrap {
  margin-top: 10px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
}

.acceptance-table {
  min-width: 460px;
}

.acceptance-table th.num,
.acceptance-table td.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.acceptance-table td:first-child {
  font-weight: 500;
}

.acceptance-table td.num {
  font-size: 13px;
}

.acceptance-foot {
  margin: 8px 0 0;
  color: var(--so-text-weak);
  font-size: 11px;
}

.acceptance-empty {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px;
  border: 1px dashed var(--so-border-strong);
  border-radius: var(--so-radius);
  background: var(--so-bg);
  font-size: 12px;
  color: var(--so-text-muted);
}

.acceptance-empty-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  color: var(--so-text);
  font-size: 13px;
}

.acceptance-meta-list {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 4px 12px;
  margin: 0;
}

.acceptance-meta-list dt {
  color: var(--so-text-weak);
}

.acceptance-meta-list dd {
  margin: 0;
  color: var(--so-text);
  word-break: break-all;
}

.report-md {
  font-size: 12px;
}

.report-md summary {
  cursor: pointer;
  color: var(--so-text-muted);
}

.report-md-body {
  margin: 8px 0 0;
  padding: 10px;
  max-height: 280px;
  overflow: auto;
  border-radius: var(--so-radius-sm);
  background: var(--so-surface);
  font-family: var(--so-mono);
  font-size: 11px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}

.failure-samples {
  margin-top: 14px;
  padding-top: 10px;
  border-top: 1px solid var(--so-border);
}

.failure-samples h3 {
  margin: 0 0 6px;
  color: var(--so-text-muted);
  font-size: 12px;
  font-weight: 500;
}

.failure-bucket {
  margin-top: 6px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
  padding: 6px 10px;
  font-size: 12px;
}

.failure-bucket > summary {
  cursor: pointer;
  color: var(--so-text);
}

.sample-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 8px;
}

.sample-card {
  padding: 8px 10px;
  border-radius: var(--so-radius-sm);
  background: var(--so-bg);
}

.sample-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}

.sample-arms {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px;
}

.sample-arm {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 8px;
  padding: 5px 8px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
  background: var(--so-surface);
  color: var(--so-text-muted);
  font-size: 11px;
}

.sample-arm-label {
  color: var(--so-text);
  font-weight: 600;
}

.sample-hit {
  color: var(--so-success);
  font-weight: 600;
}

.sample-miss {
  color: var(--so-danger);
  font-weight: 600;
}

/* 抽屉 */
.drawer-loading {
  padding: 12px 0;
}

.drawer-error {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
}

.drawer-top {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.drawer-status-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-size: 12px;
}

.state-note {
  margin: 0;
  padding: 6px 9px;
  border-radius: var(--so-radius-sm);
  background: var(--so-bg);
  color: var(--so-text-muted);
  font-size: 12px;
  line-height: 1.6;
}

.action-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.action-hint {
  color: var(--so-text-weak);
  font-size: 11px;
}

.edit-form,
.action-form {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-bg);
}

.action-form {
  border-left: 3px solid var(--so-brand);
}

.edit-form h3,
.action-form h3 {
  margin: 0;
  font-size: 13px;
}

.form-head {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.draft-hint {
  margin: 0;
  padding: 5px 8px;
  border-radius: var(--so-radius-sm);
  background: var(--so-warning-weak);
  color: var(--so-warning);
  font-size: 12px;
}

.form-label {
  color: var(--so-text-muted);
  font-size: 12px;
}

.actions-editor {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.actions-editor-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.action-edit-row {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 8px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
  background: var(--so-surface);
}

.action-edit-main {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.action-edit-main .so-select {
  flex: 1 1 220px;
  min-width: 0;
}

.primary-pick {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--so-text-muted);
  font-size: 12px;
  white-space: nowrap;
  cursor: pointer;
}

.form-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

.detail-section {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding-top: 12px;
  border-top: 1px solid var(--so-border);
  min-width: 0;
}

.detail-section h3 {
  margin: 0;
  font-size: 13px;
}

.section-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.detail-text {
  margin: 0;
  font-size: 13px;
  line-height: 1.7;
}

.detail-list {
  margin: 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 13px;
  line-height: 1.65;
}

.rec-list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.rec-item {
  padding: 8px 10px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
  background: var(--so-bg);
}

.rec-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.rec-name {
  font-size: 13px;
  font-weight: 600;
}

.rec-reason {
  margin: 4px 0 0;
  color: var(--so-text-muted);
  font-size: 12px;
  line-height: 1.65;
}

.stats-note {
  margin: 0;
  color: var(--so-text-muted);
  font-size: 12px;
  line-height: 1.65;
}

.stats-subtitle {
  margin: 8px 0 0;
  font-size: 12px;
  font-weight: 600;
}

.stats-subtitle .weak {
  font-weight: 400;
  font-size: 11px;
}

.insufficient-note {
  margin: 0;
  padding: 5px 8px;
  border-radius: var(--so-radius-sm);
  background: var(--so-warning-weak);
  color: var(--so-warning);
  font-size: 12px;
}

.stat-table {
  min-width: 760px;
}

.stat-table th.num,
.stat-table td.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.stat-action-name {
  font-size: 12px;
  font-weight: 500;
  line-height: 1.5;
}

.stat-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 3px;
}

.cooccurrence {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 6px;
  font-size: 12px;
}

.methodology {
  margin-top: 4px;
  font-size: 12px;
}

.methodology summary {
  cursor: pointer;
  color: var(--so-text-muted);
}

.methodology-list {
  margin: 6px 0 0;
  display: grid;
  grid-template-columns: minmax(0, 190px) minmax(0, 1fr);
  gap: 4px 10px;
  font-size: 11px;
  line-height: 1.6;
}

.methodology-list dt {
  color: var(--so-text-weak);
  word-break: break-all;
}

.methodology-list dd {
  margin: 0;
  color: var(--so-text-muted);
}

.source-cases {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 260px;
  overflow: auto;
  border-top: 1px solid var(--so-border);
}

.source-case {
  padding: 6px 2px;
  border-bottom: 1px solid var(--so-border);
  font-size: 12px;
}

.source-case:last-child {
  border-bottom: 0;
}

.source-case-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 8px;
}

.source-case-body {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 14px;
  margin-top: 3px;
  color: var(--so-text-muted);
  font-size: 11px;
  line-height: 1.6;
}

.outcomes-details {
  font-size: 12px;
}

.outcomes-details summary {
  cursor: pointer;
  color: var(--so-text-muted);
}

.outcomes-details .table-wrap {
  margin-top: 6px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-sm);
}

.history-table,
.usage-table {
  min-width: 640px;
}

.usage-query {
  max-width: 220px;
  overflow-wrap: anywhere;
  white-space: normal;
}

.empty-cell {
  padding: 14px;
  text-align: center;
  color: var(--so-text-weak);
}

.tag {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: var(--so-radius-sm);
  background: var(--so-bg);
  color: var(--so-text-muted);
  font-size: 11px;
  line-height: 1.6;
  white-space: nowrap;
}

.tag--primary {
  background: var(--so-brand-weak);
  color: var(--so-brand);
}

.tag--warn {
  background: var(--so-warning-weak);
  color: var(--so-warning);
}

.tag--created {
  background: var(--so-success-weak);
  color: var(--so-success);
}

.tag--skipped {
  background: var(--so-warning-weak);
  color: var(--so-warning);
}

.tag--unchanged {
  background: var(--so-bg);
  color: var(--so-text-muted);
}

@media (max-width: 980px) {
  .stat-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 720px) {
  .stat-grid {
    grid-template-columns: 1fr;
  }

  .sample-arms {
    grid-template-columns: 1fr;
  }

  .methodology-list {
    grid-template-columns: 1fr;
  }

  .methodology-list dd {
    margin-bottom: 4px;
  }
}
</style>
