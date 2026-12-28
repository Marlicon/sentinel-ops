import { expect, test } from '@playwright/test';
import { apiFetch, apiJson, csrfOf, login, ticketByCase, ticketEvents } from './helpers';

async function pendingConversation(page: any): Promise<{ conversation_id: string; detail: any }> {
  const list = await apiJson(page, 'GET', '/api/v1/chat/conversations?limit=20&offset=0');
  for (const item of list.items ?? []) {
    const detail = await apiJson(page, 'GET', `/api/v1/chat/conversations/${item.conversation_id}`);
    if ((detail.messages ?? []).some((m: any) => m.status === 'awaiting_approval')) {
      return { conversation_id: item.conversation_id, detail };
    }
  }
  throw new Error('未找到 awaiting_approval 的会话');
}

async function pollTicket(page: any, caseId: string, status: string, timeout = 30_000): Promise<any> {
  const deadline = Date.now() + timeout;
  let last: any = null;
  while (Date.now() < deadline) {
    try {
      last = await ticketByCase(page, caseId);
      if (last.status === status) return last;
    } catch { /* retry */ }
    await page.waitForTimeout(400);
  }
  throw new Error(`ticket ${caseId} 未进入 ${status}，最后状态：${JSON.stringify(last)}`);
}

async function openConversationIfNeeded(page: any, marker: RegExp): Promise<void> {
  await page.waitForLoadState('networkidle');
  const markerLoc = page.getByText(marker).first();
  if (await markerLoc.isVisible().catch(() => false)) return;
  const first = page.locator('.conv-title').first();
  if (await first.isVisible().catch(() => false)) {
    await first.click();
  }
  await expect(markerLoc).toBeVisible({ timeout: 15_000 });
}

test.describe('E2 Chat → 证据 → 整改草案 → 人工审批 → 写回台账（确定性桩模型 + 真实编排/SSE/审批）', () => {
  test('批准路径：审批前不落写操作；批准后仅提交一次；刷新后仍为已批准终态', async ({ page }) => {
    test.setTimeout(150_000);
    await login(page, 'demo_ops_admin');
    await page.goto('/chat');
    const newChat = page.getByRole('button', { name: '新建会话' });
    if (await newChat.isEnabled().catch(() => false)) await newChat.click();

    const input = page.getByPlaceholder(/输入运营问题/);
    await expect(input).toBeVisible();
    await input.fill('请对华南 IOT 工单激增做根因诊断并生成整改草案 [E2E-APPROVE]');
    await input.press('Enter');

    // 等待真实后端跑完 3 轮 agent + SSE，并出现待批准草案
    await expect(page.getByRole('button', { name: '批准并提交' })).toBeVisible({ timeout: 50_000 });
    await expect(page.getByRole('button', { name: '拒绝', exact: true })).toBeVisible();
    await expect(page.locator('.approval-lock')).toContainText('当前有待批准草案');
    await expect(input).toBeDisabled();

    // 审批前：台账只有 PENDING_APPROVAL 的 draft，绝不能有 approved/submitted
    const pending = await ticketByCase(page, 'CASE-208');
    expect(pending.status).toBe('PENDING_APPROVAL');
    expect(pending.plan_digest).toBeTruthy();
    expect(pending.evidence_refs).toEqual(['service_ticket#TK-010920']);
    const eventsBefore = await ticketEvents(page, pending.ticket_id);
    expect(eventsBefore.map((e: any) => e.action)).toEqual(['draft']);

    // 服务端审批锁：待审批时新消息被 409 拒绝
    const { conversation_id: convId } = await pendingConversation(page);
    const csrf = await csrfOf(page);
    const blocked = await apiFetch(page, 'POST', '/api/v1/chat/messages', {
      text: '审批前追加问题', conversation_id: convId,
    }, { csrf });
    expect(blocked.status).toBe(409);
    expect(blocked.error?.reason).toBe('APPROVAL_PENDING');

    // 人工批准：真实 resume 接口 + checkpoint 恢复 + B 类本地提交
    await page.getByRole('button', { name: '批准并提交' }).click();
    await expect(page.getByRole('button', { name: '批准并提交' })).toHaveCount(0, { timeout: 40_000 });
    await expect(page.locator('.approval-lock')).toHaveCount(0);

    const approved = await pollTicket(page, 'CASE-208', 'SUBMITTED');
    expect(approved.approval_note ?? '').not.toContain('reject');
    const eventsAfter = await ticketEvents(page, approved.ticket_id);
    const actions = eventsAfter.map((e: any) => e.action);
    expect(actions.filter((a: string) => a === 'approved')).toHaveLength(1);
    expect(actions.filter((a: string) => a === 'submitted')).toHaveLength(1);
    expect(actions.filter((a: string) => a === 'rejected')).toHaveLength(0);
    expect(actions).toEqual(['draft', 'approved', 'submitted']);
    // 台账读回：审批后状态持久化
    const ticketAgain = await ticketByCase(page, 'CASE-208');
    expect(ticketAgain.status).toBe('SUBMITTED');
    expect(ticketAgain.actions).toBeTruthy();

    // 重复 resume：无待审批中断，返回 409，不会二次提交
    const duplicateResume = await apiFetch(page, 'POST', `/api/v1/chat/conversations/${convId}/resume`, {
      approved: true,
    }, { csrf });
    expect(duplicateResume.status).toBe(409);
    expect(duplicateResume.error?.reason).toBe('NO_PENDING_APPROVAL');
    const eventsNoDup = await ticketEvents(page, approved.ticket_id);
    expect(eventsNoDup.filter((e: any) => e.action === 'submitted')).toHaveLength(1);

    // 刷新持久化：重新加载会话，仍是已批准（无待批按钮/审批锁），结论可见
    await page.reload();
    await openConversationIfNeeded(page, /根因：新签客户集中上线|根因：ONBOARDING_WAVE/);
    await expect(page.getByRole('button', { name: '批准并提交' })).toHaveCount(0);
    await expect(page.locator('.approval-lock')).toHaveCount(0);
  });

  test('拒绝路径：草案被拒绝为终态；不产生写回；刷新后仍可见拒绝说明', async ({ page }) => {
    test.setTimeout(150_000);
    await login(page, 'demo_ops_admin');
    await page.goto('/chat');
    const newChat = page.getByRole('button', { name: '新建会话' });
    if (await newChat.isEnabled().catch(() => false)) await newChat.click();

    const input = page.getByPlaceholder(/输入运营问题/);
    await input.fill('请对华南 IOT 工单激增做根因诊断并生成整改草案 [E2E-REJECT]');
    await input.press('Enter');
    await expect(page.getByRole('button', { name: '批准并提交' })).toBeVisible({ timeout: 50_000 });

    const pending = await ticketByCase(page, 'CASE-297');
    expect(pending.status).toBe('PENDING_APPROVAL');
    expect(pending.evidence_refs).toEqual(['service_ticket#TK-009491']);

    await page.getByRole('button', { name: '拒绝', exact: true }).click();
    await expect(page.getByRole('button', { name: '拒绝', exact: true })).toHaveCount(0, { timeout: 30_000 });

    const rejected = await pollTicket(page, 'CASE-297', 'REJECTED');
    const actions = (await ticketEvents(page, rejected.ticket_id)).map((e: any) => e.action);
    expect(actions).toEqual(['draft', 'rejected']);
    expect(actions).not.toContain('approved');
    expect(actions).not.toContain('submitted');
    await expect(page.getByText(/人工审批：已拒绝，草案作废。/)).toBeVisible();

    // 刷新后仍为拒绝终态，且不出现批准按钮
    await page.reload();
    await openConversationIfNeeded(page, /人工审批：已拒绝，草案作废。/);
    await expect(page.getByText(/人工审批：已拒绝，草案作废。/)).toBeVisible();
    await expect(page.getByRole('button', { name: '批准并提交' })).toHaveCount(0);
    const after = await ticketByCase(page, 'CASE-297');
    expect(after.status).toBe('REJECTED');
  });
});
