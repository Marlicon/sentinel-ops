// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

import ArtifactCard from './ArtifactCard.vue'
import type { ChatArtifact, SqlResultPayload } from '@/api/chat'

const SQL =
  "SELECT o.order_id, o.amount, o.status\nFROM sales_order o\nWHERE o.created_at >= '2026-01-01'\nORDER BY o.amount DESC\nLIMIT 3"
const NORMALIZED_SQL =
  "SELECT o.order_id, o.amount, o.status FROM sales_order o WHERE o.created_at >= '2026-01-01' ORDER BY o.amount DESC LIMIT 4"

function sqlArtifact(payload: SqlResultPayload, overrides: Partial<ChatArtifact> = {}): ChatArtifact {
  return {
    artifact_id: 'artifact-sql-1',
    conversation_id: 'conv-1',
    message_id: 'msg-1',
    type: 'sql_result',
    title: `SQL 查询结果 · ${payload.row_count ?? 0} 行`,
    payload,
    evidence_refs: [],
    created_at: '2026-12-21T10:00:00',
    ...overrides,
  }
}

function answeredPayload(overrides: SqlResultPayload = {}): SqlResultPayload {
  return {
    status: 'answered',
    sql: SQL,
    columns: [
      { name: '订单编号', type: 'VARCHAR' },
      { name: '金额', type: 'DECIMAL' },
      { name: '状态', type: 'VARCHAR' },
      { name: '备注', type: 'VARCHAR' },
    ],
    rows: [
      ['SO-001', 12800.5, 'PAID', null],
      ['SO-002', 9900, 'PAID', '加急'],
      ['SO-003', '未知', 'NEW', null],
    ],
    row_count: 3,
    truncated: false,
    query_id: 't2s-20261221-abc123',
    dataset_version: 'sentinelops_data_v2',
    data_as_of: '2026-09-30',
    execution_ms: 42.6,
    normalized_sql: NORMALIZED_SQL,
    attempts: [
      { attempt: 1, stage: 'llm', ok: true, request_id: 't2s-req-a1' },
      {
        attempt: 1,
        stage: 'upstream',
        ok: false,
        error_reason: 'SQL_LIMIT_INVALID',
        request_id: 't2s-req-a1',
      },
      { attempt: 2, stage: 'upstream', ok: true, query_id: 't2s-20261221-abc123', execution_ms: 42.6 },
    ],
    usage: { prompt_tokens: 1234, completion_tokens: 88 },
    request_ids: ['t2s-req-a1', 't2s-req-a2'],
    message: '查询完成，共返回 3 行。',
    explanation: '时间窗：2026 年上半年',
    ...overrides,
  }
}

afterEach(() => {
  Reflect.deleteProperty(navigator, 'clipboard')
  vi.restoreAllMocks()
})

describe('ArtifactCard · sql_result 工件', () => {
  it('渲染结果表、NULL、数字对齐、版本/asOf/queryId/耗时与 SQL 折叠', async () => {
    const artifact = sqlArtifact(
      answeredPayload({
        truncated: true,
        message: '查询完成，共返回 3 行；按当前上限仅展示前 3 行。',
      }),
    )
    const wrapper = mount(ArtifactCard, { props: { artifact } })

    const text = wrapper.text()
    expect(text).toContain('数据查询')
    expect(text).toContain('SQL 查询结果 · 3 行')
    expect(text).toContain('查询成功')
    expect(text).toContain('共 3 行')
    expect(text).toContain('t2s-20261221-abc123')
    expect(text).toContain('2026-09-30')
    expect(text).toContain('sentinelops_data_v2')
    expect(text).toContain('43 ms')
    expect(text).toContain('尝试次数')
    expect(text).toContain('3 次')
    expect(text).toContain('查询完成，共返回 3 行')
    expect(text).toContain('口径说明：时间窗：2026 年上半年')

    // 表头按 columns 渲染，含列类型
    expect(wrapper.findAll('thead th .sql-col-name').map((node) => node.text())).toEqual([
      '订单编号',
      '金额',
      '状态',
      '备注',
    ])
    expect(wrapper.findAll('thead th .sql-col-type').map((node) => node.text())).toEqual([
      'VARCHAR',
      'DECIMAL',
      'VARCHAR',
      'VARCHAR',
    ])

    // 行与 NULL
    const rows = wrapper.findAll('tbody tr')
    expect(rows).toHaveLength(3)
    expect(rows[0]!.findAll('td').map((cell) => cell.text())).toEqual(['SO-001', '12800.5', 'PAID', '—'])
    expect(rows[1]!.findAll('td').map((cell) => cell.text())).toEqual(['SO-002', '9900', 'PAID', '加急'])
    expect(rows[2]!.findAll('td').map((cell) => cell.text())).toEqual(['SO-003', '未知', 'NEW', '—'])

    // NULL 单元格有弱化样式；数字（含 DECIMAL 列）右对齐
    expect(rows[0]!.findAll('td')[3]!.classes()).toContain('sql-cell--null')
    expect(rows[0]!.findAll('td')[1]!.classes()).toContain('sql-cell--num')
    expect(rows[0]!.findAll('td')[1]!.classes()).not.toContain('sql-cell--null')
    expect(wrapper.find('.sql-table-wrap').exists()).toBe(true)

    // 截断提示：温和中性，不显示为错误
    expect(text).toContain('结果已截断')
    expect(text).toContain('仅返回前 3 行')
    expect(text).toContain('并非错误')
    expect(wrapper.find('.sql-truncated-tag').exists()).toBe(true)

    // SQL 默认折叠；主 SQL 与服务端 normalized_sql 分开标注
    const details = wrapper.findAll('details.sql-details')
    expect(details.length).toBeGreaterThanOrEqual(2)
    expect(details[0]!.attributes('open')).toBeUndefined()
    expect(details[0]!.find('summary').text()).toContain('查看 SQL（模型最终候选）')
    const sqlBlocks = details[0]!.findAll('.sql-block')
    expect(sqlBlocks).toHaveLength(2)
    expect(sqlBlocks[0]!.text()).toContain('模型最终候选 SQL')
    expect(sqlBlocks[0]!.find('pre.sql-code').text()).toBe(SQL)
    expect(sqlBlocks[0]!.text()).not.toContain('LIMIT 4')
    expect(sqlBlocks[1]!.text()).toContain('服务端执行 SQL（含截断探针）')
    expect(sqlBlocks[1]!.find('pre.sql-code').text()).toBe(NORMALIZED_SQL)
    expect(details[0]!.findAll('pre.sql-code')).toHaveLength(2)

    // 尝试详情默认折叠，不含 token
    const attempts = wrapper.find('details.sql-attempts')
    expect(attempts.exists()).toBe(true)
    expect(attempts.find('summary').text()).toContain('执行详情（3 次尝试）')
    expect(attempts.text()).toContain('SQL_LIMIT_INVALID')
    expect(attempts.text()).toContain('项目一执行')
    expect(attempts.text()).toContain('t2s-req-a1')
    expect(text).not.toContain('prompt_tokens')

    // 复制按钮：写入模型最终候选 SQL 原文
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    })
    const copyButton = wrapper.find('button.sql-copy')
    expect(copyButton.exists()).toBe(true)
    expect(copyButton.text()).toBe('复制 SQL')
    await copyButton.trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledTimes(1)
    expect(writeText).toHaveBeenCalledWith(SQL)
    expect(wrapper.find('button.sql-copy').text()).toBe('已复制')

    wrapper.unmount()
  })

  it('0 行结果保留表头并明确展示“0 行”，不显示截断与空表行', () => {
    const wrapper = mount(ArtifactCard, {
      props: {
        artifact: sqlArtifact({
          status: 'answered',
          sql: 'SELECT order_id, amount FROM sales_order WHERE 1 = 0',
          columns: [
            { name: '订单编号', type: 'VARCHAR' },
            { name: '金额', type: 'DECIMAL' },
          ],
          rows: [],
          row_count: 0,
          truncated: false,
          query_id: 't2s-20261221-empty',
          dataset_version: 'sentinelops_data_v2',
          data_as_of: '2026-09-30',
          execution_ms: 8,
          attempts: [],
          message: '查询完成，没有符合条件的记录。',
        }),
      },
    })

    const text = wrapper.text()
    expect(text).toContain('SQL 查询结果 · 0 行')
    expect(text).toContain('共 0 行')
    expect(text).toContain('0 行：没有符合条件的记录。')
    expect(text).toContain('查询完成，没有符合条件的记录。')
    expect(wrapper.findAll('thead th')).toHaveLength(2)
    expect(wrapper.findAll('tbody tr')).toHaveLength(0)
    expect(wrapper.find('.sql-empty').exists()).toBe(true)
    expect(text).not.toContain('结果已截断')
    expect(wrapper.find('details.sql-attempts').exists()).toBe(false)
    expect(text).toContain('0 次')
    wrapper.unmount()
  })

  it('clarify/refused 非 answered 状态只展示消息块，不渲染空表与 SQL', () => {
    const clarify = mount(ArtifactCard, {
      props: {
        artifact: sqlArtifact(
          {
            status: 'clarify',
            message: '请补充要查询的时间范围。',
            missing: ['time_range'],
            columns: [],
            rows: [],
            row_count: 0,
          },
          { title: 'SQL 查询结果 · 0 行' },
        ),
      },
    })
    expect(clarify.text()).toContain('待澄清')
    expect(clarify.text()).toContain('请补充要查询的时间范围。')
    expect(clarify.text()).toContain('需补充信息：time_range')
    expect(clarify.find('table.sql-table').exists()).toBe(false)
    expect(clarify.find('details.sql-details').exists()).toBe(false)
    expect(clarify.text()).not.toContain('0 行：没有符合条件的记录')
    expect(clarify.find('.sql-message-block').exists()).toBe(true)
    clarify.unmount()

    const refused = mount(ArtifactCard, {
      props: {
        artifact: sqlArtifact({
          status: 'refused',
          message: '仅支持只读查询，无法执行数据修改。',
          refusal_code: 'SQL_WRITE_NOT_ALLOWED',
        }),
      },
    })
    expect(refused.text()).toContain('已拒绝')
    expect(refused.text()).toContain('仅支持只读查询，无法执行数据修改。')
    expect(refused.text()).toContain('拒绝原因码：SQL_WRITE_NOT_ALLOWED')
    expect(refused.find('table.sql-table').exists()).toBe(false)
    expect(refused.find('details.sql-details').exists()).toBe(false)
    refused.unmount()
  })

  it('兼容列宽与行不一致、缺失字段与字符串列，不因宽容读取崩溃', () => {
    const wrapper = mount(ArtifactCard, {
      props: {
        artifact: sqlArtifact({
          status: 'answered',
          sql: 'SELECT 1',
          columns: ['名称', { name: '数量' }],
          rows: [['甲'], ['乙', 2, '额外单元格']],
          row_count: 2,
        }),
      },
    })
    const text = wrapper.text()
    expect(text).toContain('名称')
    expect(text).toContain('数量')
    expect(text).toContain('查询成功')
    // 缺失的 data_as_of/dataset_version/execution_ms 降级为 —
    expect(text).toContain('数据截至—')
    expect(text).toContain('数据版本—')
    expect(wrapper.findAll('tbody tr')).toHaveLength(2)
    expect(wrapper.findAll('tbody tr')[0]!.findAll('td')).toHaveLength(2)
    expect(wrapper.findAll('tbody tr')[0]!.findAll('td')[1]!.text()).toBe('—')
    expect(wrapper.find('details.sql-attempts').exists()).toBe(false)
    wrapper.unmount()
  })

  it('不破坏既有 metric 工件分支', () => {
    const artifact: ChatArtifact = {
      artifact_id: 'artifact-metric-1',
      conversation_id: 'conv-1',
      message_id: 'msg-1',
      type: 'metric',
      title: '工单量',
      payload: {
        total: 100,
        agg: 'sum',
        slices: [{ region: '华东', value: 60 }],
        raw_ref: 'metric://ticket_count',
      },
      evidence_refs: [],
      created_at: '2026-12-21T10:00:00',
    }
    const wrapper = mount(ArtifactCard, { props: { artifact } })
    expect(wrapper.text()).toContain('取数结果')
    expect(wrapper.text()).toContain('100')
    expect(wrapper.text()).toContain('metric://ticket_count')
    expect(wrapper.find('table.sql-table').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('ArtifactCard · evidence 引用工件', () => {
  function evidenceArtifact(
    payload: Record<string, unknown>,
    overrides: Partial<ChatArtifact> = {},
  ): ChatArtifact {
    return {
      artifact_id: 'artifact-evidence-1',
      conversation_id: 'conv-1',
      message_id: 'msg-1',
      type: 'evidence',
      title: '引用',
      payload,
      evidence_refs: [],
      created_at: '2026-12-21T10:00:00',
      ...overrides,
    }
  }

  it('citations 与 evidence_refs 都为空的旧卡整张隐藏，不渲染空白卡', () => {
    const empty = mount(ArtifactCard, {
      props: { artifact: evidenceArtifact({ citations: [] }, { evidence_refs: [] }) },
    })
    expect(empty.find('.card').exists()).toBe(false)
    expect(empty.text()).toBe('')
    empty.unmount()

    const blankItems = mount(ArtifactCard, {
      props: {
        artifact: evidenceArtifact({ citations: ['', '  '], evidence_refs: [] }, { evidence_refs: [''] }),
      },
    })
    expect(blankItems.find('.card').exists()).toBe(false)
    blankItems.unmount()
  })

  it('旧卡只有 artifact.evidence_refs 时仍展示引用，不变成空卡', () => {
    const wrapper = mount(ArtifactCard, {
      props: {
        artifact: evidenceArtifact(
          { citations: [] },
          { evidence_refs: ['ticket://CASE-027', 'metric://ticket_count'] },
        ),
      },
    })
    expect(wrapper.find('.card--evidence').exists()).toBe(true)
    expect(wrapper.text()).toContain('引用')
    expect(wrapper.findAll('.list .ref').map((node) => node.text())).toEqual([
      'ticket://CASE-027',
      'metric://ticket_count',
    ])
    wrapper.unmount()
  })

  it('对象形式的 citations 压成可读文本，不渲染 [object Object]', () => {
    const wrapper = mount(ArtifactCard, {
      props: {
        artifact: evidenceArtifact({
          citations: [
            { title: '固件发布叠加新客上线', ref: 'KB-001', snippet: '发布后激活率下降' },
            '纯文本引用',
          ],
        }),
      },
    })
    const text = wrapper.text()
    expect(text).toContain('固件发布叠加新客上线 · 发布后激活率下降')
    expect(text).toContain('纯文本引用')
    expect(text).not.toContain('[object Object]')
    wrapper.unmount()
  })

  it('新后端 evidence 工件优先展示 payload.evidence_citations 的标题与摘要', () => {
    const wrapper = mount(ArtifactCard, {
      props: {
        artifact: evidenceArtifact(
          {
            citations: ['KB-001'],
            evidence_citations: [
              {
                source: 'knowledge',
                ref: 'KB-001',
                title: '固件发布叠加新客上线',
                snippet: '发布后激活率下降',
              },
              { source: 'policy', ref: 'POL-007#4.2', title: 'SLA 超期处置规范', snippet: '超期须升级' },
            ],
          },
          { evidence_refs: ['KB-001', 'POL-007#4.2'] },
        ),
      },
    })
    const text = wrapper.text()
    expect(wrapper.findAll('.list .ref').map((node) => node.text())).toEqual([
      '固件发布叠加新客上线 · 发布后激活率下降',
      'SLA 超期处置规范 · 超期须升级',
    ])
    expect(text).toContain('引用')
    wrapper.unmount()

    // 只有 evidence_citations 对象、citations/evidence_refs 为空时也不隐藏
    const onlyStructured = mount(ArtifactCard, {
      props: {
        artifact: evidenceArtifact(
          {
            citations: [],
            evidence_citations: [{ source: 'knowledge', title: '仅结构化引用', snippet: '摘要' }],
          },
          { evidence_refs: [] },
        ),
      },
    })
    expect(onlyStructured.find('.card--evidence').exists()).toBe(true)
    expect(onlyStructured.text()).toContain('仅结构化引用 · 摘要')
    onlyStructured.unmount()
  })
})
