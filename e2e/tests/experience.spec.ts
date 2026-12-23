import { expect, test } from '@playwright/test';
import { apiJson, login } from './helpers';

async function counts(page: any): Promise<{ draft: number; active: number; disabled: number; archived: number; total: number }> {
  const data = await apiJson(page, 'GET', '/api/v1/experience/cards');
  return data.counts;
}

test.describe('E3 经验治理闭环（真实后端 + 隔离治理库；增量刷新只产 draft → 审核发布 → 停用 → 回滚）', () => {
  test('重建不覆盖 draft；编辑并发布；Agent active 切换；停用与回滚审计可追溯', async ({ page }) => {
    test.setTimeout(180_000);
    await login(page, 'demo_ops_admin');

    // 启动器已在隔离库上执行一次增量刷新：15 active + 1 changed draft（新 CASE-901/outcomes）
    const before = await apiJson(page, 'GET', '/api/v1/experience/cards');
    expect(before.counts.active).toBe(15);
    expect(before.counts.draft).toBe(1);
    expect(before.counts.disabled).toBe(0);
    const draft = before.items.find((item: any) => item.status === 'draft');
    expect(draft, '增量刷新应产生 draft').toBeTruthy();
    const mechanismId = draft.mechanism_id as string;
    const oldActive = before.items.find((item: any) => item.mechanism_id === mechanismId && item.status === 'active');
    expect(oldActive, '被新结果影响的机制应原有 active 版本').toBeTruthy();
    expect(oldActive.id).not.toBe(draft.id);

    await page.goto('/experience');
    await expect(page.getByText('经验回流', { exact: true }).first()).toBeVisible();
    await expect(page.locator('.stat-card', { hasText: '待审核草稿' }).locator('.stat-value')).toHaveText('1');
    await expect(page.locator('.stat-card', { hasText: '已发布' }).locator('.stat-value')).toHaveText('15');

    // 1) 重建按钮：已有 draft 时只跳过，不覆盖、不打断 active
    await page.getByRole('button', { name: '重新生成草稿' }).click();
    await expect(page.locator('.notice')).toContainText('重新生成完成', { timeout: 30_000 });
    await expect(page.locator('.notice')).toContainText('created 0');
    await expect(page.locator('.notice')).toContainText('skipped 1');
    expect(await counts(page)).toMatchObject({ draft: 1, active: 15, disabled: 0 });
    // 原 draft 的 scenario 未被重建覆盖
    const draftBeforeEdit = await apiJson(page, 'GET', `/api/v1/experience/cards/${encodeURIComponent(draft.id)}`);
    const originalScenario = draftBeforeEdit.card.applicable_scenario as string;

    // 2) 待审核筛选 → 打开 draft → 编辑保存
    await page.locator('.filter-btn', { hasText: '待审核' }).click();
    await expect(page.locator('.list-summary')).toContainText('当前 1 张');
    const draftRow = page.locator('tbody tr', { hasText: mechanismId }).first();
    await expect(draftRow).toBeVisible();
    await draftRow.click();
    await expect(page.getByRole('button', { name: '编辑', exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: `发布 v${draft.version}` })).toBeVisible();
    await page.getByRole('button', { name: '编辑', exact: true }).click();

    const scenarioInput = page.getByPlaceholder('一句话说明何时适用这张经验卡');
    await expect(scenarioInput).toBeVisible();
    const editedScenario = `E2E复核：${originalScenario}`;
    await scenarioInput.fill(editedScenario);
    await page.getByRole('button', { name: '保存草稿', exact: true }).click();
    await expect(page.getByRole('button', { name: `发布 v${draft.version}` })).toBeVisible({ timeout: 20_000 });
    await expect.poll(async () => {
      const data = await apiJson(page, 'GET', `/api/v1/experience/cards/${encodeURIComponent(draft.id)}`);
      return data.card.applicable_scenario;
    }).toBe(editedScenario);
    expect(await counts(page)).toMatchObject({ draft: 1, active: 15 });
    // 保存草稿只改 draft，不改变旧 active
    const stillOld = await apiJson(page, 'GET', `/api/v1/experience/cards/${encodeURIComponent(oldActive.id)}`);
    expect(stillOld.card.status).toBe('active');
    expect(stillOld.card.applicable_scenario).toBe(originalScenario);

    // 3) 发布 v2：旧 active 自动归档，新版本成为 active
    await page.getByRole('button', { name: `发布 v${draft.version}` }).click();
    await page.getByPlaceholder('例如：核对来源与动作统计后确认发布').fill('E2E 发布：核对来源与统计后确认');
    await page.getByRole('button', { name: '确认发布', exact: true }).click();
    await expect.poll(async () => (await counts(page)).draft, { timeout: 20_000 }).toBe(0);
    await expect(page.getByRole('button', { name: '停用', exact: true })).toBeVisible({ timeout: 20_000 });
    let afterPublish = await apiJson(page, 'GET', '/api/v1/experience/cards');
    expect(afterPublish.counts).toMatchObject({ draft: 0, active: 15, disabled: 0, archived: 1 });
    const activeItem = afterPublish.items.find((item: any) => item.id === draft.id);
    expect(activeItem?.status).toBe('active');
    expect(activeItem?.applicable_scenario).toBe(editedScenario);
    const archivedOld = afterPublish.items.find((item: any) => item.id === oldActive.id);
    expect(archivedOld?.status).toBe('archived');

    // 4) 停用：active 卡变为 disabled，Agent 不再检索（active 计数 15→14）
    await page.getByRole('button', { name: '停用', exact: true }).click();
    await page.getByPlaceholder('例如：动作口径需重新核对').fill('E2E 停用：动作口径复核');
    await page.getByRole('button', { name: '确认停用', exact: true }).click();
    await expect.poll(async () => (await counts(page)).disabled, { timeout: 20_000 }).toBe(1);
    await expect.poll(async () => (await counts(page)).active).toBe(14);
    await expect(page.getByRole('button', { name: `回滚到 v${draft.version}` })).toBeVisible({ timeout: 20_000 });
    const afterDisable = await apiJson(page, 'GET', '/api/v1/experience/cards');
    expect(afterDisable.items.find((item: any) => item.id === draft.id)?.status).toBe('disabled');

    // 5) 回滚：重新启用 v2 为 active
    await page.getByRole('button', { name: `回滚到 v${draft.version}` }).click();
    await page.getByPlaceholder('例如：恢复上一版已验证的处置口径').fill('E2E 回滚：恢复已验证版本');
    await page.getByRole('button', { name: '确认回滚', exact: true }).click();
    await expect.poll(async () => (await counts(page)).active, { timeout: 20_000 }).toBe(15);
    await expect.poll(async () => (await counts(page)).disabled).toBe(0);
    await expect(page.getByRole('button', { name: '停用', exact: true })).toBeVisible({ timeout: 20_000 });

    const final = await apiJson(page, 'GET', '/api/v1/experience/cards');
    expect(final.counts).toMatchObject({ draft: 0, active: 15, disabled: 0, archived: 1 });
    expect(final.items.find((item: any) => item.id === draft.id)?.status).toBe('active');
    expect(final.items.find((item: any) => item.id === oldActive.id)?.status).toBe('archived');

    // 6) 历史审计：edit/publish/disable/rollback 均落库，版本/哈希可回查
    const detail = await apiJson(page, 'GET', `/api/v1/experience/cards/${encodeURIComponent(draft.id)}`);
    const historyActions = (detail.history ?? []).map((h: any) => h.action ?? h.event ?? h.kind);
    for (const expected of ['edit', 'publish', 'disable', 'rollback']) {
      expect(historyActions, `history missing ${expected}: ${JSON.stringify(historyActions)}`).toContain(expected);
    }
    expect(detail.card.content_hash).toBeTruthy();
    expect(detail.card.published_by || detail.history.length).toBeTruthy();
  });
});
