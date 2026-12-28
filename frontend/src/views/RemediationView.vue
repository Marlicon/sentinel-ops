<script setup lang="ts">
/**
 * 整改跟踪：按状态分组展示整改方案，详情抽屉完成「确认并派单 → 查看工单 → 效果复核」闭环。
 */
import { computed, onMounted, ref } from 'vue'
import { RouterLink, useRoute } from 'vue-router'

import Drawer from '@/components/ui/Drawer.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import FormField from '@/components/ui/FormField.vue'
import PageHeader from '@/components/ui/PageHeader.vue'
import Panel from '@/components/ui/Panel.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import TechDetail from '@/components/ui/TechDetail.vue'
import { useToast } from '@/components/ui/toast'
import { ApiError, client } from '@/api/client'
import type {
  ActionTicket,
  AnomalyItem,
  BusinessTicket,
  Effectiveness,
  EffectivenessGate,
  KnowledgeDoc,
} from '@/api/types'
import { useAuthStore } from '@/stores/auth'
import { frequencyLabel, roleLabel, scopeText, statusLabel } from '@/utils/labels'

interface SubscriptionRule {
  rule_id: string
  scope: Record<string, string>
  channels: string[]
  frequency: string
  fatigue_limit: number
  active: boolean
}

interface Board {
  items: ActionTicket[]
  stats: { total: number; submitted: number; closed: number; sla_breached: number }
  subscriptions: SubscriptionRule[]
}

const route = useRoute()
const auth = useAuthStore()
const toast = useToast()

const board = ref<Board>({
  items: [],
  stats: { total: 0, submitted: 0, closed: 0, sla_breached: 0 },
  subscriptions: [],
})
const anomalies = ref<AnomalyItem[]>([])
const causeOptions = ref<string[]>([])
const loading = ref(false)
const error = ref<string | null>(null)

const selected = ref<ActionTicket | null>(null)
const drawerOpen = ref(false)
const effectiveness = ref<Effectiveness | null>(null)
const business = ref<BusinessTicket | null>(null)
const detailBusy = ref(false)
const approving = ref(false)
const reviewing = ref(false)
const rejectBusy = ref(false)
const approveNote = ref('')

const actualCause = ref('')
const satisfaction = ref(4.5)
const closed = ref(true)

const newOpen = ref(false)
const newCaseId = ref('')
const creating = ref(false)

const subRegion = ref('')
const subFrequency = ref('daily')
const subBusy = ref(false)

const actorName = computed(() => auth.user?.username || auth.user?.display_name || 'operator')

const pendingCount = computed(() => board.value.items.filter((item) => item.status === 'PENDING_APPROVAL').length)
const inProgressCount = computed(() => board.value.items.filter((item) => item.status === 'SUBMITTED').length)
const slaBreached = computed(() => board.value.stats.sla_breached)

const groups = computed(() => {
  const order = ['PENDING_APPROVAL', 'SUBMITTED', 'CLOSED', 'REJECTED']
  const labels: Record<string, string> = {
    PENDING_APPROVAL: '待确认',
    SUBMITTED: '处理中',
    CLOSED: '已关闭',
    REJECTED: '已驳回',
  }
  const known = new Set(order)
  const keys = [...order, ...new Set(board.value.items.map((item) => item.status).filter((s) => !known.has(s)))]
  return keys
    .map((status) => ({
      status,
      label: labels[status] ?? statusLabel('ticket', status),
      items: board.value.items.filter((item) => item.status === status),
    }))
    .filter((group) => group.items.length > 0)
})

const regions = computed(() => {
  const set = new Set<string>()
  for (const event of anomalies.value) {
    if (event.scope?.region) set.add(event.scope.region)
  }
  return [...set]
})

function messageOf(err: unknown, fallback: string): string {
  return err instanceof ApiError ? err.detail.message : err instanceof Error ? err.message : fallback
}

function countdown(ticket: ActionTicket): string {
  const seconds = ticket.sla?.remaining_seconds
  if (seconds === undefined) return '—'
  const abs = Math.abs(seconds)
  const hours = Math.floor(abs / 3600)
  const minutes = Math.floor((abs % 3600) / 60)
  const text = hours > 0 ? `${hours} 小时 ${minutes} 分` : `${minutes} 分`
  return seconds < 0 ? `已超期 ${text}` : `剩余 ${text}`
}

function dueText(ticket: ActionTicket): string {
  const due = ticket.sla?.due_at
  return due ? due.replace('T', ' ').slice(0, 16) : '—'
}

function planRootName(ticket: ActionTicket): string {
  return ticket.plan?.root_cause_name || ticket.root_cause_label
}

function planImpactText(ticket: ActionTicket): string {
  const impact = (ticket.plan?.impact ?? ticket.impact ?? {}) as Record<string, unknown>
  const summary = typeof impact.summary === 'string' ? impact.summary : ''
  if (summary) return summary
  const parts: string[] = []
  const scope = impact.scope && typeof impact.scope === 'object' ? (impact.scope as Record<string, unknown>) : {}
  const scopeText = Object.values(scope).filter(Boolean).map(String).join(' / ')
  if (scopeText) parts.push(`范围：${scopeText}`)
  if (impact.affected_enterprises) parts.push(`涉及 ${String(impact.affected_enterprises)} 家企业`)
  if (impact.affected_tickets) parts.push(`${String(impact.affected_tickets)} 条工单`)
  return parts.join('；')
}

function businessText(): string {
  if (!business.value) return '读取中…'
  if (business.value.available && business.value.business) {
    const data = business.value.business
    return [
      data.ticket_no ? `工单 ${data.ticket_no}` : '',
      data.status ? `状态 ${data.status}` : '',
      data.satisfaction_score !== null && data.satisfaction_score !== undefined
        ? `满意度 ${data.satisfaction_score}`
        : '满意度 未评价',
    ]
      .filter(Boolean)
      .join(' · ')
  }
  if (business.value.reason === 'not_submitted') return '待项目一派单'
  if (business.value.reason === 'snapshot_mode') return '当前为演示数据，暂无项目一工单'
  return '暂时无法读取项目一工单'
}

function gateResult(gate: EffectivenessGate): string {
  const detail = gate.detail ?? {}
  if (gate.gate === 'result_verification') {
    if (gate.passed) return '指标已回到基线范围，观察窗内未复发'
    const reason = typeof detail.reason === 'string' ? detail.reason : ''
    return reason ? `指标尚未恢复：${reason}` : '指标尚未恢复或仍有复发'
  }
  if (gate.gate === 'business_confirmation') {
    const sat = detail.satisfaction
    const closedFlag = detail.closed
    return `满意度 ${sat ?? '未评价'}${closedFlag ? ' · 工单已关闭' : ' · 工单未关闭'}`
  }
  if (gate.gate === 'consistency') {
    return gate.passed ? '实际处置根因与方案一致' : '实际处置根因与方案不一致'
  }
  if (gate.gate === 'annotation_completeness') {
    return gate.passed ? '方案要素完整' : '方案缺少必要要素'
  }
  return gate.passed ? '通过' : '未通过'
}

async function loadBoard(): Promise<void> {
  loading.value = true
  error.value = null
  try {
    board.value = await client.get<Board>('/api/v1/governance/rectification/board')
  } catch (err) {
    error.value = messageOf(err, '整改列表加载失败')
  } finally {
    loading.value = false
  }
}

async function loadReferenceData(): Promise<void> {
  const [anomalyRes, docsRes] = await Promise.allSettled([
    client.get<AnomalyItem[]>('/api/v1/dashboard/anomalies?limit=100'),
    client.get<{ items: KnowledgeDoc[] }>('/api/v1/knowledge/docs?kind=anomaly_case&limit=100'),
  ])
  if (anomalyRes.status === 'fulfilled') {
    anomalies.value = anomalyRes.value
    if (!subRegion.value && regions.value.length) subRegion.value = regions.value[0]
  }
  if (docsRes.status === 'fulfilled') {
    const labels = new Set<string>()
    for (const doc of docsRes.value.items) {
      const label = doc.payload?.root_cause_label
      if (typeof label === 'string' && label) labels.add(label)
    }
    causeOptions.value = [...labels].sort()
  }
}

async function openTicket(ticket: ActionTicket): Promise<void> {
  selected.value = ticket
  drawerOpen.value = true
  effectiveness.value = null
  business.value = null
  actualCause.value = ''
  approveNote.value = ''
  detailBusy.value = true
  const encoded = encodeURIComponent(ticket.ticket_id)
  const [effRes, bizRes] = await Promise.allSettled([
    client.get<Effectiveness>(`/api/v1/governance/rectification/${encoded}/effectiveness`),
    client.get<BusinessTicket>(`/api/v1/governance/rectification/${encoded}/business-ticket`),
  ])
  if (effRes.status === 'fulfilled') effectiveness.value = effRes.value
  if (bizRes.status === 'fulfilled') business.value = bizRes.value
  else business.value = { ticket_id: ticket.ticket_id, found: false, available: false, reason: 'unavailable' }
  detailBusy.value = false
}

function selectFromBoard(ticketId: string): ActionTicket | undefined {
  return board.value.items.find((item) => item.ticket_id === ticketId)
}

async function approve(): Promise<void> {
  if (!selected.value || approving.value) return
  approving.value = true
  error.value = null
  try {
    const result = await client.post<ActionTicket>(
      `/api/v1/actions/${encodeURIComponent(selected.value.ticket_id)}/approve`,
      { plan_digest: selected.value.plan_digest, actor: actorName.value, note: approveNote.value.trim() || '确认按方案执行' },
      `approve-${selected.value.ticket_id}-${selected.value.plan_digest}`,
    )
    toast.success(
      result.duplicate
        ? '该方案已确认过，无需重复派单'
        : result.external_ticket_id
          ? `已确认并派单：${result.external_ticket_id}`
          : '已确认并派单',
    )
    await loadBoard()
    await openTicket(selectFromBoard(result.ticket_id) ?? result)
  } catch (err) {
    toast.error(messageOf(err, '确认失败'))
  } finally {
    approving.value = false
  }
}

async function reject(): Promise<void> {
  if (!selected.value || rejectBusy.value) return
  rejectBusy.value = true
  try {
    await client.post(`/api/v1/actions/${encodeURIComponent(selected.value.ticket_id)}/reject`, {
      actor: actorName.value,
      note: approveNote.value.trim() || '方案不适用，需重新排查',
    })
    toast.success('已驳回该方案')
    await loadBoard()
    await openTicket(selectFromBoard(selected.value.ticket_id) ?? selected.value)
  } catch (err) {
    toast.error(messageOf(err, '驳回失败'))
  } finally {
    rejectBusy.value = false
  }
}

async function review(): Promise<void> {
  if (!selected.value || reviewing.value) return
  if (!actualCause.value) {
    toast.error('请选择实际处置根因后再开始复盘')
    return
  }
  reviewing.value = true
  try {
    const result = await client.post<{ ticket: ActionTicket; effectiveness: Effectiveness }>(
      `/api/v1/governance/rectification/${encodeURIComponent(selected.value.ticket_id)}/review`,
      { actual_root_cause: actualCause.value, satisfaction: Number(satisfaction.value), closed: closed.value },
    )
    effectiveness.value = result.effectiveness
    selected.value = result.ticket
    toast.success(
      result.effectiveness.verdict === 'effective'
        ? '四项检查全部通过，可沉淀为经验案例'
        : '已记录复核结果，仍有关键检查未通过',
    )
    await loadBoard()
  } catch (err) {
    toast.error(messageOf(err, '复盘提交失败'))
  } finally {
    reviewing.value = false
  }
}

function openNewPlan(): void {
  newCaseId.value = typeof route.query.case === 'string' ? route.query.case : ''
  newOpen.value = true
}

async function createDraft(): Promise<void> {
  if (!newCaseId.value || creating.value) return
  creating.value = true
  try {
    const draft = await client.post<ActionTicket>('/api/v1/actions/drafts', {
      case_id: newCaseId.value,
      idempotency_key: `draft-${newCaseId.value}-${Date.now()}`,
    })
    newOpen.value = false
    toast.success(`已为异常 ${newCaseId.value} 生成整改方案`)
    await loadBoard()
    await openTicket(selectFromBoard(draft.ticket_id) ?? draft)
  } catch (err) {
    toast.error(messageOf(err, '生成整改方案失败'))
  } finally {
    creating.value = false
  }
}

async function addSubscription(): Promise<void> {
  if (!subRegion.value || subBusy.value) return
  subBusy.value = true
  try {
    await client.post('/api/v1/governance/rectification/subscriptions', {
      scope: { region: subRegion.value },
      channels: ['dashboard'],
      frequency: subFrequency.value,
      fatigue_limit: 3,
    })
    toast.success(`已关注 ${subRegion.value} 的异常`)
    await loadBoard()
  } catch (err) {
    toast.error(messageOf(err, '添加关注失败'))
  } finally {
    subBusy.value = false
  }
}

async function toggleSubscription(rule: SubscriptionRule): Promise<void> {
  try {
    const next = !rule.active
    await client.post(
      `/api/v1/governance/rectification/subscriptions/${encodeURIComponent(rule.rule_id)}/toggle?active=${next}`,
    )
    toast.success(next ? '已启用该关注' : '已停用该关注')
    await loadBoard()
  } catch (err) {
    toast.error(messageOf(err, '更新关注失败'))
  }
}

onMounted(async () => {
  await Promise.all([loadBoard(), loadReferenceData()])
  const queryCase = typeof route.query.case === 'string' ? route.query.case : ''
  if (queryCase) {
    const existing = board.value.items.find((item) => item.case_id === queryCase)
    if (existing) await openTicket(existing)
  }
})
</script>

<template>
  <section class="so-page">
    <PageHeader title="整改跟踪" description="确认整改方案，回填结果验证成效">
      <template #actions>
        <button class="so-btn" :disabled="loading" @click="loadBoard">{{ loading ? '刷新中…' : '刷新' }}</button>
        <button class="so-btn so-btn--primary" @click="openNewPlan">新建方案</button>
      </template>
    </PageHeader>

    <p v-if="error" class="so-error-line">{{ error }}</p>

    <div class="stat-row">
      <div class="stat-item">
        <span class="stat-label">待确认</span>
        <strong class="stat-value">{{ pendingCount }}</strong>
      </div>
      <div class="stat-item">
        <span class="stat-label">处理中</span>
        <strong class="stat-value">{{ inProgressCount }}</strong>
      </div>
      <div class="stat-item">
        <span class="stat-label">SLA 超期</span>
        <strong class="stat-value" :class="{ 'stat-value--danger': slaBreached > 0 }">{{ slaBreached }}</strong>
      </div>
    </div>

    <Panel v-if="groups.length" flush>
      <template v-for="group in groups" :key="group.status">
        <div class="group-head">
          <span class="group-title">{{ group.label }}</span>
          <span class="group-count">{{ group.items.length }} 条</span>
        </div>
        <div class="table-wrap">
          <table class="so-table">
            <thead>
              <tr>
                <th style="width: 150px">方案编号</th>
                <th style="width: 120px">关联异常</th>
                <th>根因</th>
                <th style="width: 84px">状态</th>
                <th style="width: 96px">责任人</th>
                <th style="width: 140px">处理时限</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="item in group.items"
                :key="item.ticket_id"
                class="so-table__row--clickable"
                :class="{ 'is-active': selected?.ticket_id === item.ticket_id && drawerOpen }"
                @click="openTicket(item)"
              >
                <td class="mono">{{ item.ticket_id }}</td>
                <td class="mono">{{ item.case_id }}</td>
                <td>{{ item.root_cause_label }}</td>
                <td><StatusTag domain="ticket" :status="item.status" /></td>
                <td>{{ roleLabel(item.owner_role) }}</td>
                <td class="tabular" :class="{ 'sla-over': item.sla?.breached }">{{ countdown(item) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </Panel>
    <Panel v-else>
      <EmptyState text="还没有整改方案，从一条异常生成第一份方案。">
        <button class="so-btn so-btn--primary" @click="openNewPlan">新建方案</button>
      </EmptyState>
    </Panel>

    <Panel title="关注范围" flush>
      <div class="sub-add">
        <FormField label="大区">
          <select v-model="subRegion" class="so-select sub-field">
            <option v-if="!regions.length" value="">暂无大区</option>
            <option v-for="region in regions" :key="region" :value="region">{{ region }}</option>
          </select>
        </FormField>
        <FormField label="提醒频率">
          <select v-model="subFrequency" class="so-select sub-field">
            <option value="daily">每日</option>
            <option value="weekly">每周</option>
            <option value="realtime">实时</option>
          </select>
        </FormField>
        <button class="so-btn so-btn--primary" :disabled="!subRegion || subBusy" @click="addSubscription">
          {{ subBusy ? '添加中…' : '添加关注' }}
        </button>
      </div>
      <ul class="sub-list">
        <li v-for="rule in board.subscriptions" :key="rule.rule_id" class="sub-item" :title="rule.rule_id">
          <span class="sub-name">{{ scopeText(rule.scope) || '全域' }}</span>
          <span class="sub-meta">{{ frequencyLabel(rule.frequency) }}提醒</span>
          <StatusTag
            v-if="rule.active"
            domain="active"
            status="enabled"
            label="启用中"
          />
          <StatusTag v-else domain="active" status="disabled" label="已停用" />
          <button class="so-btn so-btn--sm" @click="toggleSubscription(rule)">
            {{ rule.active ? '停用' : '启用' }}
          </button>
        </li>
        <li v-if="!board.subscriptions.length" class="sub-empty">还没有关注规则，选择大区后可添加。</li>
      </ul>
    </Panel>

    <!-- 整改详情抽屉 -->
    <Drawer
      :open="drawerOpen"
      :title="selected ? `整改方案 ${selected.ticket_id}` : '整改方案'"
      :subtitle="selected ? `关联异常 ${selected.case_id}` : ''"
      width="680px"
      @close="drawerOpen = false"
    >
      <template v-if="selected">
        <section class="detail-section">
          <div class="section-head">
            <h3>方案内容</h3>
            <StatusTag domain="ticket" :status="selected.status" />
          </div>
          <p class="detail-line"><span>根因</span><strong>{{ planRootName(selected) }}</strong></p>
          <p v-if="selected.plan?.summary" class="detail-line"><span>方案说明</span>{{ selected.plan.summary }}</p>
          <p class="detail-line">
            <span>责任人</span>{{ roleLabel(selected.owner_role) }}
            <span class="inline-gap">期望完成</span>{{ dueText(selected) }}
            <span class="inline-gap">（{{ countdown(selected) }}）</span>
          </p>
          <p v-if="planImpactText(selected)" class="detail-line"><span>影响范围</span>{{ planImpactText(selected) }}</p>
          <div v-if="selected.plan?.action_steps?.length" class="plan-steps">
            <span class="detail-key">处置步骤</span>
            <ol>
              <li v-for="(step, index) in selected.plan.action_steps" :key="index">
                <strong>{{ step.action_name || step.action_code }}</strong>
                <p v-if="step.detail">{{ step.detail }}</p>
                <span v-if="step.owner_role" class="plan-step-owner">负责：{{ step.owner_role }}</span>
              </li>
            </ol>
          </div>
          <ol v-else class="action-list">
            <li v-for="(action, index) in selected.actions" :key="index">{{ action }}</li>
          </ol>
          <p v-if="selected.plan?.expected_outcome" class="detail-line"><span>预期效果</span>{{ selected.plan.expected_outcome }}</p>
          <p v-if="selected.plan?.verification" class="detail-line"><span>验收方式</span>{{ selected.plan.verification }}</p>
          <div v-if="selected.plan?.precautions?.length" class="plan-precautions">
            <span class="detail-key">注意事项</span>
            <ul>
              <li v-for="(item, index) in selected.plan.precautions" :key="index">{{ item }}</li>
            </ul>
          </div>
          <div v-if="selected.status === 'PENDING_APPROVAL' || selected.status === 'APPROVED'" class="confirm-box">
            <FormField label="确认备注（可选）">
              <input v-model="approveNote" class="so-input" placeholder="例如：按方案执行" />
            </FormField>
            <p class="confirm-hint">
              确认人：{{ actorName }} · 方案确认后将派单到项目一
            </p>
            <div class="row-actions">
              <button class="so-btn so-btn--primary" :disabled="approving" @click="approve">
                {{ approving ? '处理中…' : '确认并派单' }}
              </button>
              <button class="so-btn" :disabled="rejectBusy" @click="reject">
                {{ rejectBusy ? '处理中…' : '驳回方案' }}
              </button>
            </div>
          </div>
          <p v-else-if="selected.status === 'SUBMITTED'" class="state-note">方案已确认并派单，等待处理结果。</p>
          <p v-else-if="selected.status === 'REJECTED'" class="state-note">方案已驳回，可重新排查后生成新方案。</p>
          <TechDetail>
            <p>方案校验码：<span class="mono">{{ selected.plan_digest }}</span></p>
            <p>处置流程：<span class="mono">{{ selected.sop_ref }}</span></p>
            <p>关联异常：<RouterLink :to="{ path: '/impact', query: { case: selected.case_id } }">查看异常影响面</RouterLink></p>
            <pre>{{ JSON.stringify(selected, null, 2) }}</pre>
          </TechDetail>
        </section>

        <section class="detail-section">
          <h3>工单状态</h3>
          <p class="detail-line">
            <span>项目一工单</span>
            <template v-if="business?.available && business.business">
              {{ businessText() }}
            </template>
            <template v-else>
              {{ businessText() }}
            </template>
          </p>
          <p v-if="business?.available && business.business?.sla_deadline" class="detail-muted">
            业务侧截止时间：{{ business.business.sla_deadline }}
          </p>
          <TechDetail title="技术详情">
            <pre>{{ JSON.stringify(business, null, 2) }}</pre>
          </TechDetail>
        </section>

        <section class="detail-section">
          <div class="section-head">
            <h3>效果复核</h3>
            <StatusTag
              v-if="effectiveness?.verdict"
              domain="verdict"
              :status="effectiveness.verdict"
            />
          </div>
          <div v-if="detailBusy" class="detail-muted">正在读取复核数据…</div>
          <template v-else>
            <div class="review-form">
              <FormField label="实际处置根因" required>
                <select v-model="actualCause" class="so-select">
                  <option value="">请选择实际处置根因</option>
                  <option v-for="cause in causeOptions" :key="cause" :value="cause">{{ cause }}</option>
                </select>
              </FormField>
              <FormField label="满意度（0–5）">
                <input v-model.number="satisfaction" class="so-input" type="number" min="0" max="5" step="0.1" />
              </FormField>
              <label class="check-line">
                <input v-model="closed" type="checkbox" /> 工单已关闭
              </label>
              <button class="so-btn so-btn--primary" :disabled="reviewing" @click="review">
                {{ reviewing ? '复盘中…' : '开始复盘' }}
              </button>
            </div>

            <div v-if="effectiveness?.gates?.length" class="gate-list">
              <div v-for="gate in effectiveness.gates" :key="gate.gate" class="gate-item">
                <StatusTag domain="gate" :status="gate.gate" />
                <span class="gate-label">{{ statusLabel('gate', gate.gate) }}</span>
                <span class="gate-result" :class="gate.passed ? 'gate-result--ok' : 'gate-result--bad'">
                  {{ gate.passed ? '通过' : '未通过' }}
                </span>
                <span class="gate-detail">{{ gateResult(gate) }}</span>
              </div>
              <p v-if="effectiveness.eligible_for_experience" class="state-note state-note--ok">
                四项检查全部通过，可沉淀为经验案例。
              </p>
              <p v-else-if="effectiveness.verdict === 'ineffective'" class="state-note">
                仍有检查未通过，本次整改会留档为失败案例。
              </p>
            </div>
            <TechDetail v-if="effectiveness">
              <pre>{{ JSON.stringify(effectiveness, null, 2) }}</pre>
            </TechDetail>
          </template>
        </section>
      </template>
    </Drawer>

    <!-- 新建方案抽屉 -->
    <Drawer :open="newOpen" title="新建整改方案" subtitle="选择一条异常，系统会生成处置方案草案" @close="newOpen = false">
      <FormField label="关联异常" required>
        <select v-model="newCaseId" class="so-select">
          <option value="">请选择异常</option>
          <option v-for="event in anomalies" :key="event.case_id" :value="event.case_id">
            {{ event.case_id }} · {{ event.metric_name }} · {{ scopeText(event.scope) }} · {{ event.symptom_text }}
          </option>
        </select>
      </FormField>
      <template #footer>
        <button class="so-btn" @click="newOpen = false">取消</button>
        <button class="so-btn so-btn--primary" :disabled="!newCaseId || creating" @click="createDraft">
          {{ creating ? '生成中…' : '生成整改方案' }}
        </button>
      </template>
    </Drawer>
  </section>
</template>

<style scoped>
.stat-row {
  display: flex;
  gap: 12px;
}

.stat-item {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 8px 14px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-surface);
}

.stat-label {
  color: var(--so-text-muted);
  font-size: 12px;
}

.stat-value {
  font-size: 18px;
  font-variant-numeric: tabular-nums;
}

.stat-value--danger {
  color: var(--so-danger);
}

.group-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 16px 6px;
  background: var(--so-bg);
  border-bottom: 1px solid var(--so-border);
}

.group-head:not(:first-child) {
  border-top: 1px solid var(--so-border);
}

.group-title {
  font-size: 12px;
  font-weight: 600;
}

.group-count {
  color: var(--so-text-weak);
  font-size: 11px;
}

.table-wrap {
  overflow-x: auto;
}

.sla-over {
  color: var(--so-danger);
}

.sub-add {
  display: flex;
  align-items: flex-end;
  gap: 10px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--so-border);
}

.sub-field {
  width: 140px;
}

.sub-list {
  list-style: none;
  margin: 0;
  padding: 0;
}

.sub-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 16px;
  border-bottom: 1px solid var(--so-border);
  font-size: 12px;
}

.sub-item:last-child {
  border-bottom: none;
}

.sub-name {
  font-weight: 500;
}

.sub-meta {
  color: var(--so-text-muted);
  flex: 1;
}

.sub-empty {
  padding: 16px;
  color: var(--so-text-weak);
  font-size: 12px;
}

.detail-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-bottom: 14px;
  border-bottom: 1px solid var(--so-border);
}

.detail-section:last-child {
  border-bottom: 0;
  padding-bottom: 0;
}

.section-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.detail-section h3 {
  margin: 0;
  font-size: 13px;
}

.detail-line {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
}

.detail-line > span:first-child {
  display: inline-block;
  min-width: 82px;
  color: var(--so-text-weak);
  font-size: 12px;
}

.inline-gap {
  margin-left: 14px;
}

.detail-muted {
  margin: 0;
  color: var(--so-text-muted);
  font-size: 12px;
}

.action-list {
  margin: 0;
  padding-left: 18px;
  font-size: 13px;
  line-height: 1.7;
}

.detail-key {
  display: block;
  margin-bottom: 4px;
  color: var(--so-text-weak);
  font-size: 12px;
}

.plan-steps ol {
  margin: 0;
  padding-left: 18px;
  font-size: 13px;
  line-height: 1.6;
}

.plan-steps li {
  margin: 4px 0;
}

.plan-steps p {
  margin: 2px 0;
  color: var(--so-text-muted);
  font-size: 12px;
}

.plan-step-owner {
  color: var(--so-text-weak);
  font-size: 11px;
}

.plan-precautions ul {
  margin: 0;
  padding-left: 18px;
  color: var(--so-text-muted);
  font-size: 12px;
  line-height: 1.6;
}

.confirm-box {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 12px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-bg);
}

.confirm-hint {
  margin: 0;
  color: var(--so-text-muted);
  font-size: 12px;
}

.row-actions {
  display: flex;
  gap: 8px;
}

.state-note {
  margin: 0;
  color: var(--so-text-muted);
  font-size: 12px;
}

.state-note--ok {
  color: var(--so-success);
}

.review-form {
  display: grid;
  grid-template-columns: 1.5fr 1fr;
  gap: 10px;
  align-items: end;
}

.check-line {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--so-text-muted);
  padding-bottom: 7px;
}

.gate-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 4px;
}

.gate-item {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
}

.gate-label {
  display: none;
}

.gate-result {
  flex-shrink: 0;
  font-weight: 600;
}

.gate-result--ok {
  color: var(--so-success);
}

.gate-result--bad {
  color: var(--so-danger);
}

.gate-detail {
  color: var(--so-text-muted);
}
</style>
