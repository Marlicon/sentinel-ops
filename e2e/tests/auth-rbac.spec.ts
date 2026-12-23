import { expect, request as pwRequest, test } from '@playwright/test';
import { BASE_URL, apiFetch, csrfOf, login, logout } from './helpers';

test.describe('E1 认证与 RBAC（真实后端 + 桩项目一登录）', () => {
  test('未登录访问受保护页面跳转登录；错误口令不能登录', async ({ page }) => {
    await page.goto('/chat');
    await expect(page).toHaveURL(/\/login\?redirect=%2Fchat|\/login\?redirect=\/chat/);
    await expect(page.getByRole('heading', { name: '登录', exact: true })).toBeVisible();

    await page.getByPlaceholder('请输入账号').fill('demo_ops_admin');
    await page.getByPlaceholder('请输入密码').fill('wrong-password');
    await page.getByRole('button', { name: '登录', exact: true }).click();

    await expect(page.getByRole('alert')).toContainText('用户名或密码错误');
    await expect(page).toHaveURL(/\/login/);
  });

  test('OPS 登录后可见管理入口并进入经验页；退出后受保护路由再次被拦截', async ({ page }) => {
    await login(page, 'demo_ops_admin');
    await expect(page).toHaveURL(/\/dashboard$/);
    await expect(page.getByRole('link', { name: '经验回流' })).toBeVisible();
    await expect(page.getByRole('link', { name: '知识维护' })).toBeVisible();

    await page.getByRole('link', { name: '经验回流' }).click();
    await expect(page).toHaveURL(/\/experience$/);
    await expect(page.getByText('经验回流', { exact: true }).first()).toBeVisible();

    const me = await apiFetch(page, 'GET', '/api/v1/auth/me');
    expect(me.status).toBe(200);
    expect(me.data.authenticated).toBe(true);
    expect(me.data.user.roles).toContain('OPS_ADMIN');

    await logout(page);
    await expect(page).toHaveURL(/\/login$/);
    await page.goto('/experience');
    await expect(page).toHaveURL(/\/login\?redirect=/);
  });

  test('非 OPS 角色（客户经理）可用 Chat，但经验管理写操作被后端拒绝', async ({ page }) => {
    await login(page, 'demo_manager');
    await expect(page).toHaveURL(/\/dashboard$/);
    await page.goto('/chat');
    await expect(page.getByPlaceholder(/输入运营问题/)).toBeVisible();

    const csrf = await csrfOf(page);
    const denied = await apiFetch(page, 'POST', '/api/v1/experience/rebuild', {}, { csrf });
    expect(denied.status).toBe(403);
    expect(denied.error?.reason).toBe('ACCESS_DENIED');

    const me = await apiFetch(page, 'GET', '/api/v1/auth/me');
    expect(me.data.user.roles).toEqual(['CUSTOMER_MANAGER']);
  });

  test('四角色 API 矩阵：仅 OPS_ADMIN 可 rebuild；缺 CSRF/未登录分别 403/401', async () => {
    const roles: Array<[string, string[]]> = [
      ['demo_ops_admin', ['OPS_ADMIN']],
      ['demo_manager', ['CUSTOMER_MANAGER']],
      ['demo_enterprise_admin', ['ENTERPRISE_ADMIN']],
      ['demo_service_agent', ['SERVICE_AGENT']],
    ];
    for (const [username, expectedRoles] of roles) {
      const ctx = await pwRequest.newContext({ baseURL: BASE_URL });
      try {
        const loginRes = await ctx.post('/api/v1/auth/login', { data: { username, password: 'demo-only' } });
        expect(loginRes.status(), `login ${username}`).toBe(200);
        const loginBody = await loginRes.json();
        expect(loginBody.data.user.roles).toEqual(expectedRoles);

        const meRes = await ctx.get('/api/v1/auth/me');
        expect(meRes.status()).toBe(200);
        const csrf = (await meRes.json()).data.csrf_token as string;
        const rebuildRes = await ctx.post('/api/v1/experience/rebuild', {
          data: {},
          headers: { 'X-CSRF-Token': csrf },
        });
        const body = await rebuildRes.json();
        if (expectedRoles.includes('OPS_ADMIN')) {
          expect(rebuildRes.status(), `rebuild ${username}`).toBe(200);
          expect(body.data.created).toBeDefined();
          expect(body.data.unchanged.length + body.data.skipped.length).toBeGreaterThan(0);
        } else {
          expect(rebuildRes.status(), `rebuild ${username}`).toBe(403);
          expect(body.error?.reason).toBe('ACCESS_DENIED');
        }
      } finally {
        await ctx.dispose();
      }
    }

    // 未登录：受保护 API 直接 401
    const anon = await pwRequest.newContext({ baseURL: BASE_URL });
    try {
      const res = await anon.post('/api/v1/experience/rebuild', { data: {} });
      expect(res.status()).toBe(401);
      expect((await res.json()).error?.reason).toBe('AUTH_REQUIRED');
    } finally {
      await anon.dispose();
    }

    // 已登录但缺 CSRF：cookie 写请求 403 CSRF_FAILED
    const ops = await pwRequest.newContext({ baseURL: BASE_URL });
    try {
      await ops.post('/api/v1/auth/login', { data: { username: 'demo_ops_admin', password: 'demo-only' } });
      const res = await ops.post('/api/v1/experience/rebuild', { data: {} });
      expect(res.status()).toBe(403);
      expect((await res.json()).error?.reason).toBe('CSRF_FAILED');
    } finally {
      await ops.dispose();
    }
  });
});
