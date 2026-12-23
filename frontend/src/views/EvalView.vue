<script setup lang="ts">
/** 质量评测：查看归因效果、消融对照与准入检查结果。 */
import { computed, onMounted, ref } from 'vue'

import EChart from '@/components/EChart.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import PageHeader from '@/components/ui/PageHeader.vue'
import Panel from '@/components/ui/Panel.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import TechDetail from '@/components/ui/TechDetail.vue'
import { useToast } from '@/components/ui/toast'
import { ApiError, client } from '@/api/client'
import type {
  AgenticSummary,
  EvalSummary,
  ExternalBaselineSummary,
  GateCheck,
  GateResult,
  RagSummary,
  RefusalSummary,
} from '@/api/types'

const toast = useToast()

const summary = ref<EvalSummary | null>(null)
const gates = ref<GateCheck | null>(null)
const agentic = ref<AgenticSummary | null>(null)
const external = ref<ExternalBaselineSummary | null>(null)
const refusal = ref<RefusalSummary | null>(null)
const rag = ref<RagSummary | null>(null)
const ragTab = ref<'legacy' | 'hard'>('legacy')
const loading = ref(false)
const runningGates = ref(false)
const adopting = ref(false)
const error = ref<string | null>(null)

const MODE_LABEL: Record<string, string> = {
  no_rag: '不查知识库',
  tech_rag: '只查技术文档',
  biz_rag: '只查业务知识',
}

const SPLIT_LABEL: Record<string, string> = {
  in_distribution: '有同类先例',
  out_of_distribution: '无同类先例',
}

const GATE_LABEL: Record<string, string> = {
  leakage: '防泄漏检查',
  regression_zero: '效果无退步',
  new_pass_at_least_one: '有新问题通过',
  cost_and_steps: '成本与步数约束',
  result_verification: '指标恢复',
  business_confirmation: '业务确认',
  consistency: '根因一致',
  annotation_completeness: '方案完整',
}

const FAILURE_LABEL: Record<string, string> = {
  leakage: '防泄漏',
  regression_zero: '效果退步',
  new_pass_at_least_one: '无新增通过',
  cost_and_steps: '成本与步数',
  route: '路由',
  plan: '计划',
  retrieve: '检索',
  tool: '工具',
  verify: '校验',
  answer: '生成',
}

const splits = ['in_distribution', 'out_of_distribution'] as const
const modes = ['no_rag', 'tech_rag', 'biz_rag'] as const

const three = computed(() => summary.value?.three_numbers)

const latestText = computed(() => {
  const at = agentic.value?.generated_at || summary.value?.baseline?.generated_at
  const model = agentic.value?.model
  const parts = ['历史评测 pre_v1（仅存档，不代表当前 v2 能力）']
  if (at) parts.push(at.replace('T', ' ').slice(0, 19))
  if (model) parts.push(`模型 ${model}`)
  return parts.join(' · ')
})

const ablationOption = computed(() => {
  const byMode = summary.value?.by_mode
  const categories: string[] = []
  const acc: number[] = []
  const owner: number[] = []
  const cross: number[] = []
  for (const split of splits) {
    for (const mode of modes) {
      const cell = byMode?.[mode]?.[split]
      categories.push(`${MODE_LABEL[mode]}\n${SPLIT_LABEL[split]}`)
      acc.push(cell?.['accuracy@1'] ?? 0)
      owner.push(cell?.owner_hit ?? 0)
      cross.push(cell?.cross_subtree_hit ?? 0)
    }
  }
  return {
    animationDuration: 300,
    grid: { left: 48, right: 16, top: 34, bottom: 52 },
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' }, valueFormatter: (value: number) => `${Math.round(value * 100)}%` },
    legend: { top: 0, textStyle: { fontSize: 11, color: '#5b636e' }, itemWidth: 12, itemHeight: 8 },
    xAxis: {
      type: 'category',
      data: categories,
      axisLabel: { fontSize: 10, color: '#5b636e', interval: 0, lineHeight: 14 },
    },
    yAxis: {
      type: 'value',
      max: 1,
      axisLabel: { fontSize: 10, color: '#8a929c', formatter: (value: number) => `${Math.round(value * 100)}%` },
      splitLine: { lineStyle: { color: '#eef0f3' } },
    },
    series: [
      { name: '根因命中率', type: 'bar', data: acc, itemStyle: { color: '#1b4f9c' }, barMaxWidth: 18 },
      { name: '派单命中率', type: 'bar', data: owner, itemStyle: { color: '#1c7c54' }, barMaxWidth: 18 },
      { name: '跨维度命中率', type: 'bar', data: cross, itemStyle: { color: '#a86a14' }, barMaxWidth: 18 },
    ],
  }
})

const dualTrack = computed(() => {
  if (!agentic.value?.available) return []
  const blocks = (agentic.value.attribution ?? {}) as unknown as Record<string, Record<string, number>>
  const baseline = agentic.value.baseline_reference ?? { available: false }
  return splits.map((split) => {
    const block = blocks[split]
    const base = split === 'in_distribution' ? baseline.in_distribution : baseline.out_of_distribution
    return {
      key: split,
      label: SPLIT_LABEL[split],
      agenticAcc: block?.['accuracy@1'] ?? null,
      baselineAcc: base?.['accuracy@1'] ?? null,
      draft: block?.draft_created ?? null,
      tools: block?.tool_call_count ?? null,
      iterations: block?.iterations ?? null,
      tokens: block?.avg_total_tokens ?? null,
      schemaFail: block?.schema_fail_rate ?? null,
      n: block?.n ?? 0,
    }
  })
})

const RECOVERY_LABEL: Record<string, string> = {
  empty_result: '空结果（改写/换策略重试一次）',
  schema_error: '参数校验失败（压缩错误回喂）',
  budget_near: '预算将尽（提前收敛）',
  repeated_failure: '连续相同失败（降级/澄清）',
}

const STOP_REASON_LABEL: Record<string, string> = {
  final_answer: '模型给出最终回答',
  tool_call_limit: '撞工具调用上限',
  max_iterations: '撞轮次上限',
  budget: 'token 预算截断',
  circuit_breaker: '空响应熔断',
  llm_unavailable: '模型不可用',
  cancelled: '已取消',
}

function stopReasonName(key: string): string {
  return STOP_REASON_LABEL[key] ?? key
}

function recoveryName(key: string): string {
  return RECOVERY_LABEL[key] ?? key
}

function signed(value: number | null | undefined, digits = 1): string {
  if (value === null || value === undefined) return '—'
  const fixed = value.toFixed(digits)
  return value > 0 ? `+${fixed}` : fixed
}

function signedPt(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—'
  const points = Math.round(value * 100)
  return points > 0 ? `+${points}pt` : `${points}pt`
}

const agenticComparison = computed(() =>
  agentic.value?.comparison?.available ? agentic.value.comparison : null,
)

const recoveryComparisonRows = computed(() => {
  const cmp = agenticComparison.value
  if (!cmp?.by_split) return []
  return Object.entries(cmp.by_split).map(([split, row]) => ({
    key: split,
    label: SPLIT_LABEL[split] ?? split,
    n: row.before?.n ?? row.after?.n ?? 0,
    beforeAcc: row.before?.['accuracy@1'],
    afterAcc: row.after?.['accuracy@1'],
    deltaAcc: row.delta?.['accuracy@1'],
    beforeEvidence: row.before?.evidence_hit,
    afterEvidence: row.after?.evidence_hit,
    beforeIter: row.before?.iterations,
    afterIter: row.after?.iterations,
    deltaIter: row.delta?.iterations,
    beforeTools: row.before?.tool_call_count,
    afterTools: row.after?.tool_call_count,
    deltaTools: row.delta?.tool_call_count,
    beforeTokens: row.before?.avg_total_tokens,
    afterTokens: row.after?.avg_total_tokens,
    deltaTokens: row.delta?.avg_total_tokens,
    beforeLimit: row.before?.limit_hit_rate,
    afterLimit: row.after?.limit_hit_rate,
  }))
})

const recoveriesByType = computed(() =>
  Object.entries(agentic.value?.recoveries?.by_type ?? {}).map(([type, count]) => ({
    type,
    label: recoveryName(type),
    count,
  })),
)

const stopReasonRows = computed(() => {
  const cmp = agenticComparison.value
  if (!cmp?.by_split) return []
  const rows: Array<{
    key: string
    split: string
    reason: string
    label: string
    before: number
    after: number
  }> = []
  for (const [split, row] of Object.entries(cmp.by_split)) {
    const before = row.before?.stop_reasons ?? {}
    const after = row.after?.stop_reasons ?? {}
    const reasons = Array.from(new Set([...Object.keys(before), ...Object.keys(after)]))
    for (const reason of reasons) {
      rows.push({
        key: `${split}-${reason}`,
        split: SPLIT_LABEL[split] ?? split,
        reason,
        label: stopReasonName(reason),
        before: before[reason] ?? 0,
        after: after[reason] ?? 0,
      })
    }
  }
  return rows
})

const failureFaceRows = computed(() => {
  const cmp = agenticComparison.value
  if (!cmp?.by_split) return []
  const rows = Object.values(cmp.by_split)
  const average = (pick: (row: (typeof rows)[number]) => number | undefined): number | null => {
    const values = rows.map(pick).filter((value): value is number => value !== undefined)
    return values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : null
  }
  return [
    {
      label: '参数校验失败率',
      before: pct(average((row) => row.before?.schema_fail_rate)),
      after: pct(average((row) => row.after?.schema_fail_rate)),
    },
    {
      label: '工具失败率',
      before: pct(average((row) => row.before?.tool_fail_rate)),
      after: pct(average((row) => row.after?.tool_fail_rate)),
    },
    {
      label: '空结果次数（两场景合计）',
      before: String(rows.reduce((sum, row) => sum + (row.before?.empty_result_count ?? 0), 0)),
      after: String(rows.reduce((sum, row) => sum + (row.after?.empty_result_count ?? 0), 0)),
    },
  ]
})

const familyComparisonRows = computed(() => {
  const before = agentic.value?.before?.attribution
  const after = agentic.value?.attribution
  if (!before || !after) return []
  return splits.flatMap((split) => {
    const b = before[split]?.by_family ?? {}
    const a = after[split]?.by_family ?? {}
    const families = Array.from(new Set([...Object.keys(b), ...Object.keys(a)]))
    return families.map((family) => ({
      key: `${split}-${family}`,
      split: SPLIT_LABEL[split] ?? split,
      family: FAMILY_LABEL[family] ?? family,
      beforeAcc: b[family]?.['accuracy@1'],
      afterAcc: a[family]?.['accuracy@1'],
      beforeDraft: b[family]?.draft_created,
      afterDraft: a[family]?.draft_created,
    }))
  })
})

const METHOD_LABEL: Record<string, string> = {
  llm_direct: '裸模型（不查资料）',
  generic_rag: '通用 RAG（单路检索）',
  biz_rag: '本平台（结构化归因）',
}

const FAMILY_LABEL: Record<string, string> = {
  FIRMWARE_ONBOARDING: '固件/接入引导',
  SLA_BREACH: 'SLA 超期',
  SATISFACTION_DROP: '满意度下滑',
  CAMPAIGN_EXPIRY: '活动到期',
  CONTRACT_RISK: '合同风险',
  UNKNOWN: '无法判断',
}

const REFUSAL_KIND_LABEL: Record<string, string> = {
  insufficient_info: '信息不足',
  no_corresponding_cause: '无对应根因',
  false_premise: '错误前提',
}

const externalRows = computed(() => {
  const data = external.value
  if (!data?.available || !data.methods) return []
  const biz = data.comparison?.biz_rag
  const rows: Array<{
    key: string
    label: string
    accuracy: number
    owner: number
    abstain: number | null
    tokens: number | null
    n: number
  }> = Object.entries(data.methods).map(([key, block]) => ({
    key,
    label: METHOD_LABEL[key] ?? key,
    accuracy: block['accuracy@1'],
    owner: block.owner_hit,
    abstain: block.abstain_rate,
    tokens: (block.avg_prompt_tokens ?? 0) + (block.avg_completion_tokens ?? 0),
    n: block.n,
  }))
  if (biz?.available) {
    rows.push({
      key: 'biz_rag',
      label: METHOD_LABEL.biz_rag,
      accuracy: biz.in_distribution?.['accuracy@1'] ?? 0,
      owner: biz.in_distribution?.owner_hit ?? 0,
      abstain: null,
      tokens: null,
      n: biz.in_distribution?.n ?? 0,
    })
  }
  return rows
})

const externalFamilies = computed(() => {
  const data = external.value
  if (!data?.available || !data.methods) return []
  const families = Object.keys(data.methods.llm_direct?.by_family ?? {})
  return families.map((family) => ({
    family,
    label: FAMILY_LABEL[family] ?? family,
    direct: data.methods?.llm_direct?.by_family?.[family]?.['accuracy@1'] ?? null,
    rag: data.methods?.generic_rag?.by_family?.[family]?.['accuracy@1'] ?? null,
  }))
})

const refusalRows = computed(() => {
  const totals = refusal.value?.totals
  if (!totals) return []
  return Object.entries(totals.by_kind).map(([kind, block]) => ({
    kind,
    label: block.label || REFUSAL_KIND_LABEL[kind] || kind,
    n: block.n,
    pass: block.pass_rate,
    falseAnswer: block.false_answer_count,
  }))
})

const refusalLlm = computed(() => {
  const ref = refusal.value?.llm_reference
  if (!ref || ref.status !== 'ok' || !ref.totals) return null
  return {
    model: ref.model,
    refusalRate: ref.totals.refusal_rate,
    falseAnswer: ref.totals.false_answer_count ?? 0,
    byKind: Object.entries(ref.totals.by_kind).map(([kind, block]) => ({
      kind,
      label: block.label || REFUSAL_KIND_LABEL[kind] || kind,
      pass: block.pass_rate,
    })),
  }
})

const ragAnswers = computed(() => {
  const answers = rag.value?.answers
  if (!answers) return []
  return ['怎么切块', '什么向量库', '效果怎么评'].map((question) => ({
    question,
    answer: answers[question] ?? '—',
  }))
})

const RAG_KIND_LABEL: Record<string, string> = {
  unseen_paraphrase: '未见口语改写',
  cross_contract_search: '跨合同定位',
  numeric_hard_negative: '数值难负例',
  multi_hop: '多跳覆盖',
  no_answer: '无答案/低置信',
  table_plus_text: '表格+条款混问',
  policy_domain_disambiguation: '制度领域消歧',
}

const hard = computed(() => rag.value?.hard)
const hardConfigs = computed(() => (hard.value?.configs ?? []).filter((item) => item.status !== 'skipped' && item.metrics))
const hardBaseline = computed(() => hardConfigs.value.find((item) => item.name === hard.value?.baseline_config) ?? hardConfigs.value[0])
const hardKinds = computed(() => Object.entries(hardBaseline.value?.by_kind ?? {}))
const hardFailureKinds = computed(() => Object.entries(hard.value?.failure_by_kind ?? {}))
const hardFailureExamples = computed(() => (hard.value?.failure_examples ?? []).slice(0, 6))

function ragKindName(kind: string): string {
  return RAG_KIND_LABEL[kind] ?? kind
}

function pct(value: number | null | undefined): string {
  return value === null || value === undefined ? '—' : `${Math.round(value * 100)}%`
}

function num(value: number | null | undefined, digits = 1): string {
  return value === null || value === undefined ? '—' : value.toFixed(digits)
}

function gateName(gate: string): string {
  return GATE_LABEL[gate] ?? '其他检查'
}

function failureName(key: string): string {
  return FAILURE_LABEL[key] ?? '其他'
}

function gateMessage(gate: GateResult): string {
  if (gate.passed) {
    if (gate.no_change) return '与基线一致，无需新增通过项'
    return '检查通过'
  }
  if (gate.regressions?.length) return `${gate.regressions.length} 项指标较基线下降`
  if ((gate.build_errors?.length ?? 0) + (gate.runtime_leaks?.length ?? 0) > 0) return '发现泄漏风险'
  if (gate.violations?.length) return gate.violations[0] ?? '超出成本或步数约束'
  return '未通过，请展开技术详情查看'
}

async function load(): Promise<void> {
  loading.value = true
  error.value = null
  const [summaryRes, gatesRes, agenticRes, externalRes, refusalRes, ragRes] = await Promise.allSettled([
    client.get<EvalSummary>('/api/v1/eval/summary'),
    client.get<GateCheck>('/api/v1/eval/gates'),
    client.get<AgenticSummary>('/api/v1/eval/agentic'),
    client.get<ExternalBaselineSummary>('/api/v1/eval/external'),
    client.get<RefusalSummary>('/api/v1/eval/refusal'),
    client.get<RagSummary>('/api/v1/eval/rag'),
  ])
  if (summaryRes.status === 'fulfilled') summary.value = summaryRes.value
  if (gatesRes.status === 'fulfilled') gates.value = gatesRes.value
  if (agenticRes.status === 'fulfilled') agentic.value = agenticRes.value
  if (externalRes.status === 'fulfilled') external.value = externalRes.value
  if (refusalRes.status === 'fulfilled') refusal.value = refusalRes.value
  if (ragRes.status === 'fulfilled') rag.value = ragRes.value
  const failures = [summaryRes, gatesRes, agenticRes, externalRes, refusalRes, ragRes].filter((res) => res.status === 'rejected')
  if (failures.length) {
    const reason = failures[0]
    error.value = reason.status === 'rejected'
      ? (reason.reason instanceof ApiError ? reason.reason.detail.message : '部分评测数据加载失败')
      : null
  }
  loading.value = false
}

async function runGates(): Promise<void> {
  if (runningGates.value) return
  runningGates.value = true
  try {
    gates.value = await client.post<GateCheck>('/api/v1/eval/gates/check')
    toast.success(gates.value.passed ? '准入检查全部通过' : '准入检查未全部通过，请查看未通过项')
  } catch (err) {
    toast.error(err instanceof ApiError ? err.detail.message : '准入检查运行失败')
  } finally {
    runningGates.value = false
  }
}

async function adoptBaseline(): Promise<void> {
  if (adopting.value) return
  if (!window.confirm('确认将最近一次评测结果采纳为新基线？后续改动会与它对比。')) return
  adopting.value = true
  try {
    const result = await client.post<{ adopted: boolean; digest: string }>('/api/v1/eval/baseline/adopt', {
      actor: 'operator',
      reason: '质量评测页手动采纳',
    })
    toast.success(result.adopted ? '已采纳为新的评测基线' : '采纳失败，请稍后重试')
    await load()
  } catch (err) {
    toast.error(err instanceof ApiError ? err.detail.message : '采纳基线失败')
  } finally {
    adopting.value = false
  }
}

onMounted(load)
</script>

<template>
  <section class="so-page eval">
    <PageHeader title="质量评测（历史存档）" :description="latestText">
      <template #actions>
        <button class="so-btn" :disabled="loading" @click="load">{{ loading ? '加载中…' : '刷新' }}</button>
        <button class="so-btn" disabled title="本页为历史结果只读；当前 v2 结果见经验回流/Text2SQL 报告" @click="runGates">
          {{ runningGates ? '检查中…' : '重新评测' }}
        </button>
        <button class="so-btn so-btn--primary" disabled title="历史 pre_v1 结果不可再采纳为当前基线" @click="adoptBaseline">
          {{ adopting ? '采纳中…' : '采纳为基线' }}
        </button>
      </template>
    </PageHeader>

    <div class="legacy-notice" role="alert">
      <strong>历史存档，请勿作为当前成绩：</strong>
      本页读取的是 pre_v1 / corpus v1 的旧归因、RAG 与 agentic 报告（含旧 1.00、0.20 等数字），不代表当前 v2 数据。
      当前 v2 的正式结果只看
      <a href="/experience">经验回流页</a>
      的探索性对照，以及仓库中的 Text2SQL 报告（<code>eval/text2sql_report.md</code>）；当前页面只读，不再重新评测或采纳基线。
    </div>

    <p v-if="error" class="so-error-line">{{ error }}</p>

    <template v-if="summary?.available">
      <div v-if="three" class="number-grid">
        <div class="number-card">
          <span class="number-label">根因命中率（有同类先例）</span>
          <strong class="number-value">{{ pct(three.in_distribution_accuracy) }}</strong>
        </div>
        <div class="number-card">
          <span class="number-label">根因命中率（无同类先例）</span>
          <strong class="number-value">{{ pct(three.out_of_distribution_accuracy) }}</strong>
        </div>
        <div class="number-card">
          <span class="number-label">平均排查步数</span>
          <strong class="number-value">{{ num(three.avg_jump_steps, 1) }}</strong>
        </div>
      </div>

      <div class="two-col">
        <Panel title="知识检索模式对照">
          <EChart :option="ablationOption" height="300px" />
          <TechDetail>
            <p>评测记录 {{ summary.total_records ?? 0 }} 条</p>
            <pre>{{ JSON.stringify(summary.by_mode, null, 2) }}</pre>
          </TechDetail>
        </Panel>

        <Panel title="准入检查（4 项）">
          <template #actions>
            <StatusTag
              v-if="gates"
              domain="verdict"
              :status="gates.passed ? 'effective' : 'ineffective'"
              :label="gates.passed ? '全部通过' : '未全部通过'"
            />
          </template>
          <div class="gate-list">
            <div v-for="gate in gates?.gates ?? []" :key="gate.gate" class="gate-item">
              <span class="gate-mark" :class="gate.passed ? 'gate-mark--ok' : 'gate-mark--bad'">
                {{ gate.passed ? '通过' : '未通过' }}
              </span>
              <div class="gate-text">
                <strong>{{ gateName(gate.gate) }}</strong>
                <span>{{ gateMessage(gate) }}</span>
              </div>
              <TechDetail v-if="!gate.passed || gate.regressions?.length">
                <pre>{{ JSON.stringify(gate, null, 2) }}</pre>
              </TechDetail>
            </div>
            <p v-if="!gates?.gates?.length" class="muted">暂无准入检查结果。</p>
          </div>

          <div v-if="gates?.failure_distribution" class="failure-block">
            <h3>未通过原因分布</h3>
            <ul class="failure-list">
              <li v-for="(count, key) in gates.failure_distribution.counts" :key="key">
                {{ failureName(String(key)) }}：{{ count }} 次
              </li>
              <li v-if="!Object.keys(gates.failure_distribution.counts).length" class="muted">
                {{ gates.failure_distribution.note || '暂无失败记录' }}
              </li>
            </ul>
            <TechDetail>
              <pre>{{ JSON.stringify(gates, null, 2) }}</pre>
            </TechDetail>
          </div>
        </Panel>
      </div>

      <Panel title="模型归因评测（工具调用）">
        <template v-if="agentic?.status === 'skipped' || agentic?.status === 'not_run'">
          <EmptyState
            icon="chart"
            :text="agentic.reason?.includes('模型') ? '模型未配置，暂无本次评测结果。' : '暂无本次评测结果，请联系管理员。'"
          />
        </template>
        <template v-else-if="agentic?.available">
          <p class="agentic-meta">
            模型 {{ agentic.model || '—' }} · 生成于 {{ (agentic.generated_at || '').replace('T', ' ').slice(0, 19) }} ·
            样本 {{ agentic.sample?.n_cases ?? dualTrack[0]?.n ?? 0 }} 条 × {{ agentic.sample?.splits?.length ?? 2 }} 个场景 → 记录 {{ agentic.total_records ?? 0 }} 条
          </p>
          <p v-if="agentic.protocol" class="agentic-meta">
            固定口径：max_iterations {{ agentic.protocol.max_iterations }} · max_tool_calls {{ agentic.protocol.max_tool_calls }} ·
            token_budget {{ agentic.protocol.token_budget }} · temperature {{ agentic.protocol.temperature }} ·
            max_tokens {{ agentic.protocol.max_tokens }}
            <template v-if="agentic.sample?.method"> · 抽样：{{ agentic.sample.method }}</template>
          </p>
          <div v-if="agentic.router" class="router-stats">
            <span>路由准确率 <strong>{{ pct(agentic.router.route_accuracy) }}</strong></span>
            <span>澄清召回 <strong>{{ pct(agentic.router.clarify_recall) }}</strong></span>
            <span>总体通过率 <strong>{{ pct(agentic.router.overall_pass_rate) }}</strong></span>
          </div>
          <div class="table-wrap">
            <table class="so-table">
              <thead>
                <tr>
                  <th>场景</th>
                  <th style="text-align: right">模型归因命中率</th>
                  <th style="text-align: right">基线命中率</th>
                  <th style="text-align: right">草案产出</th>
                  <th style="text-align: right">平均工具调用</th>
                  <th style="text-align: right">平均轮次</th>
                  <th style="text-align: right">平均 Token</th>
                  <th style="text-align: right">参数校验失败率</th>
                  <th style="text-align: right">样本数</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in dualTrack" :key="row.key">
                  <td>{{ row.label }}</td>
                  <td style="text-align: right">{{ pct(row.agenticAcc) }}</td>
                  <td style="text-align: right">{{ pct(row.baselineAcc) }}</td>
                  <td style="text-align: right">{{ pct(row.draft) }}</td>
                  <td style="text-align: right">{{ num(row.tools, 1) }}</td>
                  <td style="text-align: right">{{ num(row.iterations, 1) }}</td>
                  <td style="text-align: right">{{ row.tokens === null ? '—' : Math.round(row.tokens) }}</td>
                  <td style="text-align: right">{{ pct(row.schemaFail) }}</td>
                  <td style="text-align: right">{{ row.n }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-if="dualTrack.length && dualTrack.every((row) => !row.n)" class="muted">
            本次样本较少，结论仅用于回归参考。
          </p>
          <template v-if="agenticComparison">
            <div class="failure-block">
              <h3>失败恢复前后对照（同模型同预算，改造前 → 改造后）</h3>
              <p class="agentic-meta">
                改造前 {{ (agenticComparison.before_generated_at || '').replace('T', ' ').slice(0, 19) }}
                → 改造后 {{ (agenticComparison.after_generated_at || '').replace('T', ' ').slice(0, 19) }} ·
                评测口径一致：{{ agenticComparison.same_protocol ? '是' : '否' }} · 恢复触发
                {{ agenticComparison.before_recovery_total ?? 0 }} → {{ agenticComparison.after_recovery_total ?? 0 }} 次
              </p>
              <div class="table-wrap">
                <table class="so-table">
                  <thead>
                    <tr>
                      <th>场景</th>
                      <th style="text-align: right">样本</th>
                      <th style="text-align: right">根因命中率</th>
                      <th style="text-align: right">证据命中率</th>
                      <th style="text-align: right">平均轮次</th>
                      <th style="text-align: right">平均工具调用</th>
                      <th style="text-align: right">平均 Token</th>
                      <th style="text-align: right">撞上限率</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="row in recoveryComparisonRows" :key="row.key">
                      <td>{{ row.label }}</td>
                      <td style="text-align: right">{{ row.n }}</td>
                      <td style="text-align: right">
                        {{ pct(row.beforeAcc) }} → {{ pct(row.afterAcc) }}
                        <span class="delta">{{ signedPt(row.deltaAcc) }}</span>
                      </td>
                      <td style="text-align: right">{{ pct(row.beforeEvidence) }} → {{ pct(row.afterEvidence) }}</td>
                      <td style="text-align: right">
                        {{ num(row.beforeIter, 1) }} → {{ num(row.afterIter, 1) }}
                        <span class="delta">{{ signed(row.deltaIter, 2) }}</span>
                      </td>
                      <td style="text-align: right">
                        {{ num(row.beforeTools, 1) }} → {{ num(row.afterTools, 1) }}
                        <span class="delta">{{ signed(row.deltaTools, 2) }}</span>
                      </td>
                      <td style="text-align: right">
                        {{ Math.round(row.beforeTokens ?? 0) }} → {{ Math.round(row.afterTokens ?? 0) }}
                        <span class="delta">{{ signed(row.deltaTokens, 0) }}</span>
                      </td>
                      <td style="text-align: right">{{ pct(row.beforeLimit) }} → {{ pct(row.afterLimit) }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>

            <div class="failure-block">
              <h3>失败分布：停止原因（改造前 → 改造后）</h3>
              <div class="table-wrap">
                <table class="so-table">
                  <thead>
                    <tr>
                      <th>场景</th>
                      <th>停止原因</th>
                      <th style="text-align: right">改造前</th>
                      <th style="text-align: right">改造后</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="row in stopReasonRows" :key="row.key">
                      <td>{{ row.split }}</td>
                      <td>{{ row.label }}</td>
                      <td style="text-align: right">{{ row.before }}</td>
                      <td style="text-align: right">{{ row.after }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <p class="agentic-meta">
                <template v-for="(item, index) in failureFaceRows" :key="item.label">
                  <span v-if="index"> · </span>{{ item.label }} {{ item.before }} → {{ item.after }}
                </template>
              </p>
            </div>

            <div class="failure-block">
              <h3>四类恢复触发分布（改造后）</h3>
              <ul class="failure-list">
                <li v-for="item in recoveriesByType" :key="item.type">{{ item.label }}：{{ item.count }} 次</li>
                <li v-if="!recoveriesByType.length" class="muted">本次运行未触发恢复分支。</li>
              </ul>
            </div>

            <div v-if="familyComparisonRows.length" class="failure-block">
              <h3>根因族命中率（改造前 → 改造后）</h3>
              <div class="table-wrap">
                <table class="so-table">
                  <thead>
                    <tr>
                      <th>场景</th>
                      <th>根因族</th>
                      <th style="text-align: right">命中率</th>
                      <th style="text-align: right">草案产出</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="row in familyComparisonRows" :key="row.key">
                      <td>{{ row.split }}</td>
                      <td>{{ row.family }}</td>
                      <td style="text-align: right">{{ pct(row.beforeAcc) }} → {{ pct(row.afterAcc) }}</td>
                      <td style="text-align: right">{{ pct(row.beforeDraft) }} → {{ pct(row.afterDraft) }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </template>
          <TechDetail>
            <pre>{{ JSON.stringify(agentic, null, 2) }}</pre>
          </TechDetail>
        </template>
        <EmptyState v-else icon="chart" text="暂无本次评测结果，请联系管理员。" />
      </Panel>

      <Panel title="外部方法对照">
        <template v-if="external?.available">
          <p class="agentic-meta">
            同一批 45 个异常，裸模型与通用 RAG 作为外部方法对照；模型 {{ external.model || '—' }} · 生成于
            {{ (external.generated_at || '').replace('T', ' ').slice(0, 19) }}
          </p>
          <div class="table-wrap">
            <table class="so-table">
              <thead>
                <tr>
                  <th>方法</th>
                  <th style="text-align: right">根因命中率</th>
                  <th style="text-align: right">派单命中率</th>
                  <th style="text-align: right">拒答率</th>
                  <th style="text-align: right">平均 Token</th>
                  <th style="text-align: right">样本数</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in externalRows" :key="row.key">
                  <td>{{ row.label }}</td>
                  <td style="text-align: right">{{ pct(row.accuracy) }}</td>
                  <td style="text-align: right">{{ pct(row.owner) }}</td>
                  <td style="text-align: right">{{ row.abstain === null ? '—' : pct(row.abstain) }}</td>
                  <td style="text-align: right">{{ row.tokens === null ? '—' : Math.round(row.tokens) }}</td>
                  <td style="text-align: right">{{ row.n }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-if="externalFamilies.length" class="table-wrap family-table">
            <table class="so-table">
              <thead>
                <tr>
                  <th>根因族</th>
                  <th style="text-align: right">裸模型命中</th>
                  <th style="text-align: right">通用 RAG 命中</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in externalFamilies" :key="row.family">
                  <td>{{ row.label }}</td>
                  <td style="text-align: right">{{ pct(row.direct) }}</td>
                  <td style="text-align: right">{{ pct(row.rag) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="muted">{{ external.note }}</p>
          <TechDetail>
            <pre>{{ JSON.stringify(external, null, 2) }}</pre>
          </TechDetail>
        </template>
        <EmptyState
          v-else
          icon="chart"
          :text="external?.reason?.includes('模型') ? '模型未配置，暂无外部方法对照结果。' : '暂无外部方法对照结果，请联系管理员。'"
        />
      </Panel>

      <Panel title="拒答与澄清题">
        <template v-if="refusal?.available && refusal.totals">
          <p class="agentic-meta">
            信息不足、无对应根因、错误前提各 4 条；通过 = 没有给出根因假设与整改计划。
            <template v-if="refusal.llm_reference?.status === 'ok'">
              模型对照（{{ refusal.llm_reference.model || '—' }}）通过率
              {{ pct(refusal.llm_reference.totals?.refusal_rate) }}。
            </template>
          </p>
          <div class="table-wrap">
            <table class="so-table">
              <thead>
                <tr>
                  <th>类型</th>
                  <th style="text-align: right">题数</th>
                  <th style="text-align: right">当前引擎通过率</th>
                  <th style="text-align: right">误答数</th>
                  <th style="text-align: right">模型对照通过率</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in refusalRows" :key="row.kind">
                  <td>{{ row.label }}</td>
                  <td style="text-align: right">{{ row.n }}</td>
                  <td style="text-align: right">{{ pct(row.pass) }}</td>
                  <td style="text-align: right">{{ row.falseAnswer }}</td>
                  <td style="text-align: right">
                    {{ pct(refusalLlm?.byKind.find((item) => item.kind === row.kind)?.pass ?? null) }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="muted">
            当前引擎全部误答，说明归因链路缺少拒答/澄清闸门，作为后续改进的基线输入。
          </p>
          <TechDetail>
            <pre>{{ JSON.stringify(refusal, null, 2) }}</pre>
          </TechDetail>
        </template>
        <EmptyState
          v-else
          icon="chart"
          :text="refusal?.message || '暂无拒答评测结果，请联系管理员。'"
        />
      </Panel>

      <Panel title="块级检索评测（RAG）">
        <template v-if="rag?.available">
          <div class="rag-tabs">
            <button
              class="so-btn"
              :class="{ active: ragTab === 'legacy' }"
              @click="ragTab = 'legacy'"
            >
              旧集（{{ rag.cases?.total ?? 0 }} 条）
            </button>
            <button
              class="so-btn"
              :class="{ active: ragTab === 'hard' }"
              :disabled="!hard?.available"
              @click="ragTab = 'hard'"
            >
              难例集{{ hard?.available ? `（${hard.cases?.total ?? 0} 条）` : '（未运行）' }}
            </button>
            <span class="rag-tab-note">
              {{ ragTab === 'legacy' ? '既有 136 条模板回归口径' : '独立难例集，按固定 dev/test split 分开报告' }}
            </span>
          </div>
          <template v-if="ragTab === 'legacy'">
            <p class="agentic-meta">
              {{ rag.cases?.total ?? 0 }} 条用例 · 结构化分块 {{ rag.corpus?.structured?.chunk_count ?? 0 }} 块 / 定长滑窗
              {{ rag.corpus?.fixed_window?.chunk_count ?? 0 }} 块 · 模型 {{ rag.model || '—' }} · 后端 {{ rag.backend || '—' }}
            </p>
            <div class="table-wrap">
              <table class="so-table">
                <thead>
                  <tr>
                    <th>配置</th>
                    <th>分块</th>
                    <th style="text-align: right">向量权重</th>
                    <th>rerank</th>
                    <th style="text-align: right">recall@5</th>
                    <th style="text-align: right">MRR@10</th>
                    <th style="text-align: right">引用正确率</th>
                    <th style="text-align: right">版本覆盖通过率</th>
                    <th style="text-align: right">作用域违规</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="config in rag.configs ?? []" :key="config.name">
                    <td>{{ config.name }}</td>
                    <td>{{ config.chunking === 'structured' ? '结构化' : '定长滑窗' }}</td>
                    <td style="text-align: right">{{ config.vector_weight }}</td>
                    <td>{{ config.rerank ? '开' : '关' }}</td>
                    <td style="text-align: right">{{ pct(config.metrics['recall@5']) }}</td>
                    <td style="text-align: right">{{ num(config.metrics['mrr@10'], 3) }}</td>
                    <td style="text-align: right">{{ pct(config.metrics.citation_accuracy) }}</td>
                    <td style="text-align: right">{{ pct(config.metrics.version_override_pass_rate) }}</td>
                    <td style="text-align: right">{{ config.metrics.scope_violations }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div class="rag-answers">
              <div v-for="item in ragAnswers" :key="item.question" class="rag-answer">
                <strong>{{ item.question }}</strong>
                <span>{{ item.answer }}</span>
              </div>
            </div>
            <div v-if="rag.failures?.length" class="failure-block">
              <h3>基线失败样例（前 10 条）</h3>
              <ul class="failure-list">
                <li v-for="item in rag.failures.slice(0, 10)" :key="item.id">
                  {{ item.id }}：{{ item.query }}（recall@5={{ item.recall_at_5 }}，引用正确={{ item.citation_accuracy }}）
                </li>
              </ul>
            </div>
          </template>
          <template v-else>
            <template v-if="hard?.available">
              <p class="agentic-meta">
                {{ hard.cases?.total ?? 0 }} 条难例 · 计分 {{ hard.cases?.scored ?? 0 }} · no_answer
                {{ hard.cases?.no_answer ?? 0 }} · ambiguous {{ hard.cases?.ambiguous ?? 0 }} · split
                {{ hard.split || '—' }} · 唯一 query {{ pct(hard.cases?.unique_query_ratio) }} · 无合同号
                {{ pct(hard.cases?.no_contract_no_filter_ratio) }} · 模型 {{ hard.model || '—' }}
              </p>
              <div class="table-wrap">
                <table class="so-table">
                  <thead>
                    <tr>
                      <th>配置</th>
                      <th>rerank</th>
                      <th style="text-align: right">向量权重</th>
                      <th style="text-align: right">recall@5</th>
                      <th style="text-align: right">引用正确率</th>
                      <th style="text-align: right">doc 版本</th>
                      <th style="text-align: right">false answer</th>
                      <th style="text-align: right">false refusal</th>
                      <th style="text-align: right">rerank p95 ms</th>
                      <th style="text-align: right">token</th>
                    </tr>
                  </thead>
                  <tbody>
                    <template v-for="config in hard.configs ?? []" :key="config.name">
                      <tr v-if="config.metrics">
                        <td>{{ config.name }}</td>
                        <td>{{ config.rerank_mode || '—' }}</td>
                        <td style="text-align: right">{{ config.vector_weight ?? '—' }}</td>
                        <td style="text-align: right">{{ pct(config.metrics['recall@5']) }}</td>
                        <td style="text-align: right">{{ pct(config.metrics.citation_accuracy) }}</td>
                        <td style="text-align: right">{{ pct(config.metrics.doc_version_accuracy) }}</td>
                        <td style="text-align: right">{{ config.metrics.false_answer_count ?? '—' }}</td>
                        <td style="text-align: right">{{ pct(config.metrics.false_refusal_rate) }}</td>
                        <td style="text-align: right">{{ num(config.metrics.rerank_latency_ms_p95, 0) }}</td>
                        <td style="text-align: right">{{ config.metrics.rerank_tokens_total ?? 0 }}</td>
                      </tr>
                      <tr v-else>
                        <td>{{ config.name }}</td>
                        <td colspan="9" class="muted">
                          {{ config.status === 'skipped' ? 'skipped' : '未产出' }} · {{ config.reason || '—' }}
                        </td>
                      </tr>
                    </template>
                  </tbody>
                </table>
              </div>
              <h3>按题型（{{ hardBaseline?.name || hard.baseline_config || '—' }}）</h3>
              <div class="table-wrap">
                <table class="so-table">
                  <thead>
                    <tr>
                      <th>题型</th>
                      <th style="text-align: right">用例</th>
                      <th style="text-align: right">recall@5</th>
                      <th style="text-align: right">引用正确率</th>
                      <th style="text-align: right">doc 版本</th>
                      <th style="text-align: right">MRR@10</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="[kind, block] in hardKinds" :key="kind">
                      <td>{{ ragKindName(kind) }}</td>
                      <td style="text-align: right">{{ block.count }}</td>
                      <td style="text-align: right">{{ pct(block['recall@5']) }}</td>
                      <td style="text-align: right">{{ pct(block.citation_accuracy) }}</td>
                      <td style="text-align: right">{{ pct(block.doc_version_accuracy) }}</td>
                      <td style="text-align: right">{{ num(block['mrr@10'], 3) }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <div v-if="hardFailureKinds.length" class="failure-block">
                <h3>失败题型分布（{{ hardBaseline?.name || '基线' }}）</h3>
                <ul class="failure-list">
                  <li v-for="[kind, count] in hardFailureKinds" :key="kind">
                    {{ ragKindName(kind) }}：{{ count }} 条
                  </li>
                </ul>
              </div>
              <div v-if="hardFailureExamples.length" class="failure-block">
                <h3>可读失败样例</h3>
                <ul class="failure-list">
                  <li v-for="item in hardFailureExamples" :key="item.id">
                    {{ item.id }}（{{ ragKindName(item.kind) }}）：{{ item.query }}
                  </li>
                </ul>
              </div>
            </template>
            <EmptyState
              v-else
              icon="chart"
              :text="hard?.message || '尚未运行难例评测，请运行 eval/rag_retrieval_hard_eval.py --split test。'"
            />
          </template>
          <TechDetail>
            <pre>{{ JSON.stringify(ragTab === 'legacy' ? rag : hard, null, 2) }}</pre>
          </TechDetail>
        </template>
        <EmptyState
          v-else
          icon="chart"
          :text="rag?.message || '暂无块级检索评测结果，请联系管理员。'"
        />
      </Panel>
    </template>

    <Panel v-else>
      <EmptyState icon="chart" :text="loading ? '正在加载评测结果…' : (summary?.message || '暂无评测结果，请联系管理员。')">
        <button class="so-btn" :disabled="loading" @click="load">刷新</button>
      </EmptyState>
    </Panel>
  </section>
</template>

<style scoped>
.eval {
  max-width: 1320px;
}

.legacy-notice {
  padding: 12px 14px;
  border: 1px solid #c88a2a;
  border-left-width: 4px;
  border-radius: var(--so-radius);
  background: #fff8e8;
  color: #604312;
  line-height: 1.7;
  font-size: 13px;
}

.legacy-notice a {
  color: inherit;
  font-weight: 600;
}

.number-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

.number-card {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 12px 14px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-surface);
}

.number-label {
  color: var(--so-text-muted);
  font-size: 12px;
}

.number-value {
  font-size: 22px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.two-col {
  display: grid;
  grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr);
  gap: 12px;
  align-items: start;
}

.gate-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.gate-item {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  gap: 8px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--so-border);
  font-size: 12px;
}

.gate-item:last-of-type {
  border-bottom: 0;
}

.gate-mark {
  flex-shrink: 0;
  padding: 1px 6px;
  border-radius: var(--so-radius-sm);
  font-size: 11px;
}

.gate-mark--ok {
  background: var(--so-success-weak);
  color: var(--so-success);
}

.gate-mark--bad {
  background: var(--so-danger-weak);
  color: var(--so-danger);
}

.gate-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.gate-text strong {
  font-size: 12px;
  font-weight: 500;
}

.gate-text span {
  color: var(--so-text-muted);
  font-size: 12px;
}

.gate-item :deep(.tech-detail) {
  flex-basis: 100%;
  border-top: 0;
  padding-top: 0;
}

.failure-block {
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid var(--so-border);
}

.failure-block h3 {
  margin: 0 0 6px;
  color: var(--so-text-muted);
  font-size: 12px;
  font-weight: 500;
}

.failure-list {
  margin: 0 0 8px;
  padding-left: 16px;
  color: var(--so-text-muted);
  font-size: 12px;
  line-height: 1.7;
}

.agentic-meta {
  margin: 0 0 8px;
  color: var(--so-text-muted);
  font-size: 12px;
}

.delta {
  margin-left: 2px;
  color: var(--so-text-muted);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.router-stats {
  display: flex;
  flex-wrap: wrap;
  gap: 18px;
  margin-bottom: 10px;
  color: var(--so-text-muted);
  font-size: 12px;
}

.router-stats strong {
  color: var(--so-text);
  font-variant-numeric: tabular-nums;
}

.table-wrap {
  overflow-x: auto;
}

.muted {
  color: var(--so-text-muted);
  font-size: 12px;
}

.family-table {
  margin-top: 10px;
}

.rag-tabs {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}

.rag-tabs .so-btn.active {
  border-color: var(--so-primary, #2563eb);
  color: var(--so-primary, #2563eb);
  background: var(--so-primary-weak, #eef4ff);
}

.rag-tab-note {
  color: var(--so-text-muted);
  font-size: 12px;
}

.rag-answers {
  display: grid;
  gap: 8px;
  margin-top: 12px;
}

.rag-answer {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 12px;
  line-height: 1.6;
}

.rag-answer strong {
  font-weight: 500;
}

.rag-answer span {
  color: var(--so-text-muted);
}

@media (max-width: 1000px) {
  .number-grid,
  .two-col {
    grid-template-columns: 1fr;
  }
}
</style>
