/** 界面统一中文状态映射（集中维护，禁止在模板里直接渲染英文枚举）。 */

export type Tone = 'neutral' | 'brand' | 'success' | 'warning' | 'danger'

interface StatusEntry {
  label: string
  tone: Tone
}

const STATUS_MAP: Record<string, Record<string, StatusEntry>> = {
  ticket: {
    PENDING_APPROVAL: { label: '待确认', tone: 'warning' },
    APPROVED: { label: '已批准', tone: 'brand' },
    REJECTED: { label: '已驳回', tone: 'danger' },
    SUBMITTED: { label: '处理中', tone: 'brand' },
    CLOSED: { label: '已关闭', tone: 'success' },
    CANCELLED: { label: '已取消', tone: 'neutral' },
  },
  gate: {
    result_verification: { label: '指标恢复', tone: 'neutral' },
    business_confirmation: { label: '业务确认', tone: 'neutral' },
    consistency: { label: '根因一致', tone: 'neutral' },
    annotation_completeness: { label: '方案完整', tone: 'neutral' },
  },
  verdict: {
    effective: { label: '验证有效', tone: 'success' },
    ineffective: { label: '未通过', tone: 'danger' },
    insufficient: { label: '数据不足', tone: 'warning' },
  },
  priority: {
    URGENT: { label: '紧急', tone: 'danger' },
    HIGH: { label: '高', tone: 'warning' },
    NORMAL: { label: '普通', tone: 'neutral' },
    LOW: { label: '低', tone: 'neutral' },
  },
  active: {
    enabled: { label: '启用中', tone: 'success' },
    disabled: { label: '已停用', tone: 'neutral' },
  },
  contract: {
    PARSED: { label: '已解析', tone: 'success' },
    PARTIAL: { label: '部分解析', tone: 'warning' },
    FAILED: { label: '解析失败', tone: 'danger' },
    PENDING: { label: '待解析', tone: 'neutral' },
  },
  experience: {
    draft: { label: '待审核', tone: 'warning' },
    active: { label: '已发布', tone: 'success' },
    archived: { label: '历史', tone: 'neutral' },
    disabled: { label: '已停用', tone: 'neutral' },
  },
  experience_acceptance: {
    ok: { label: '已完成', tone: 'success' },
    skipped: { label: '已跳过', tone: 'warning' },
    missing: { label: '暂无验收', tone: 'neutral' },
    failed: { label: '验收失败', tone: 'danger' },
  },
}

/** 经验卡操作历史 action 的中文标签。 */
export const EXPERIENCE_ACTION_LABEL: Record<string, string> = {
  rebuild: '重新生成',
  edit: '编辑',
  publish: '发布',
  disable: '停用',
  rollback: '回滚',
}

export function experienceActionLabel(action: string | null | undefined): string {
  if (!action) return '—'
  return EXPERIENCE_ACTION_LABEL[action] ?? action
}

export function statusEntry(domain: string, value: string | null | undefined): StatusEntry {
  if (!value) return { label: '—', tone: 'neutral' }
  return STATUS_MAP[domain]?.[value] ?? { label: value, tone: 'neutral' }
}

export function statusLabel(domain: string, value: string | null | undefined): string {
  return statusEntry(domain, value).label
}

export const KIND_LABEL: Record<string, string> = {
  metric_def: '指标口径',
  dimension_node: '维度层级',
  anomaly_case: '异常案例',
  sop: '处置规则',
  owner_policy: '责任分工',
  evidence_doc: '证据文档',
}

export const SCOPE_KEY_LABEL: Record<string, string> = {
  region: '大区',
  category: '品类',
  industry: '行业',
  enterprise: '企业',
  product: '产品',
  campaign: '活动',
  priority: '优先级',
  assignee_id: '负责人',
}

export const FAMILY_LABEL: Record<string, string> = {
  FIRMWARE_ONBOARDING: '固件发布叠加新客上线',
  CAMPAIGN_EXPIRY: '活动到期回落',
  SLA_BREACH: 'SLA 超期',
  SATISFACTION_DROP: '满意度下降',
  CONTRACT_RISK: '合同履约风险',
}

export const LAYER_LABEL: Record<string, string> = {
  // 后端 agentic trace 的 layer 使用中文层名；映射为自身，避免回落成「处理步骤」。
  路由: '路由',
  模型: '模型',
  工具: '工具',
  恢复: '恢复',
  结论: '结论',
  治理: '治理',
  规划: '规划',
  // 旧英文键（兼容历史消息与回放事件）。
  route: '理解问题',
  router: '理解问题',
  plan: '制定计划',
  retrieve: '查知识',
  tool: '调用工具',
  verify: '核对证据',
  diagnose: '归因分析',
  attribution: '归因分析',
  evidence: '查证据',
  compose: '整理结论',
  answer: '生成结论',
  auth: '权限校验',
  interface: '数据接口',
}

export const ROLE_LABEL: Record<string, string> = {
  'service-ops': '服务运营',
  'sales-ops': '销售运营',
  'contract-ops': '合同运营',
  SERVICE_AGENT: '客服专员',
  CUSTOMER_MANAGER: '客户经理',
  OPS_ADMIN: '运营管理员',
  ENTERPRISE_ADMIN: '企业管理员',
  ENTERPRISE_USER: '企业用户',
}

export const FREQUENCY_LABEL: Record<string, string> = {
  daily: '每日',
  weekly: '每周',
  realtime: '实时',
}

export function roleLabel(role: string | null | undefined): string {
  if (!role) return '—'
  return ROLE_LABEL[role] ?? role
}

export function frequencyLabel(value: string): string {
  return FREQUENCY_LABEL[value] ?? value
}

export function kindLabel(kind: string): string {
  return KIND_LABEL[kind] ?? kind
}

export function scopeText(scope: Record<string, string> | null | undefined): string {
  if (!scope) return ''
  return Object.entries(scope)
    .map(([key, value]) => `${SCOPE_KEY_LABEL[key] ?? key} ${value}`)
    .join(' · ')
}

export function layerLabel(layer: string): string {
  return LAYER_LABEL[layer] ?? '处理步骤'
}

export function familyLabel(family: string): string {
  return FAMILY_LABEL[family] ?? family
}
