import { expect, type APIRequestContext, type Page } from '@playwright/test';

export const BASE_URL = process.env.E2E_FRONTEND_URL || 'http://127.0.0.1:5173';

export interface ApiResult<T = any> {
  status: number;
  data: T | null;
  error: any;
  raw: any;
}

export async function login(page: Page, username: string, password = 'demo-only'): Promise<void> {
  await page.goto('/login');
  await page.getByPlaceholder('请输入账号').fill(username);
  await page.getByPlaceholder('请输入密码').fill(password);
  await page.getByRole('button', { name: '登录', exact: true }).click();
  await page.waitForURL(/\/dashboard(?:\?.*)?$/, { timeout: 20_000 });
}

export async function logout(page: Page): Promise<void> {
  await page.getByRole('button', { name: '退出登录' }).click();
  await page.waitForURL(/\/login(?:\?.*)?$/, { timeout: 20_000 });
}

function headersWith(csrf?: string | null): Record<string, string> {
  return csrf ? { 'X-CSRF-Token': csrf } : {};
}

/** 通过已登录浏览器的 cookie + CSRF 调真实 API（走 Vite 代理到隔离后端）。 */
export async function apiFetch(
  page: Page,
  method: string,
  path: string,
  data?: unknown,
  opts: { csrf?: string | null; headers?: Record<string, string> } = {},
): Promise<ApiResult> {
  const response = await page.request.fetch(`${BASE_URL}${path}`, {
    method,
    data: data === undefined ? undefined : data,
    headers: { ...headersWith(opts.csrf), ...(opts.headers || {}) },
  });
  let raw: any = null;
  const text = await response.text();
  try { raw = text ? JSON.parse(text) : null; } catch { raw = text; }
  return { status: response.status(), data: raw?.data ?? null, error: raw?.error ?? null, raw };
}

export async function apiJson(page: Page, method: string, path: string, data?: unknown, opts: { csrf?: string | null } = {}): Promise<any> {
  const result = await apiFetch(page, method, path, data, opts);
  expect(result.status, `${method} ${path} -> ${JSON.stringify(result.raw)}`).toBeLessThan(400);
  return result.data;
}

export async function csrfOf(page: Page): Promise<string> {
  const result = await apiFetch(page, 'GET', '/api/v1/auth/me');
  expect(result.status, `GET /auth/me -> ${JSON.stringify(result.raw)}`).toBe(200);
  const token = result.data?.csrf_token;
  expect(token, 'csrf_token missing').toBeTruthy();
  return String(token);
}

export async function currentConversation(page: Page): Promise<any> {
  const data = await apiJson(page, 'GET', '/api/v1/chat/conversations?limit=20&offset=0');
  const items = data?.items ?? [];
  expect(items.length, 'conversation list empty').toBeGreaterThan(0);
  return items[0];
}

export async function ticketByCase(page: Page, caseId: string): Promise<any> {
  const data = await apiJson(page, 'GET', '/api/v1/actions');
  const items = data?.items ?? [];
  const ticket = items.find((item: any) => item.case_id === caseId);
  expect(ticket, `ticket for ${caseId} not found in ${JSON.stringify(items.map((i: any) => [i.case_id, i.status]))}`).toBeTruthy();
  return ticket;
}

export async function ticketEvents(page: Page, ticketId: string): Promise<any[]> {
  const data = await apiJson(page, 'GET', `/api/v1/actions/${ticketId}/events`);
  return data?.events ?? [];
}

export async function newApiContext(request: APIRequestContext): Promise<APIRequestContext> {
  return request.newContext({ baseURL: BASE_URL });
}
