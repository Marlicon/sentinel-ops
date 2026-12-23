import { describe, expect, it } from 'vitest'
import { createMemoryHistory, createRouter, type RouteRecordRaw } from 'vue-router'

import { routes } from '@/router/routes'

const shell = routes.find((route) => route.path === '/')
const children = shell?.children ?? []
const stub = { template: '<div />' }

/** 轻量路由：组件替换成空壳，避免单测触发重视图与图表库的异步加载。 */
const testRoutes = routes.map((route) => ({
  ...route,
  component: route.component ? stub : undefined,
  children: route.children?.map((child) => ({ ...child, component: stub })),
})) as RouteRecordRaw[]


describe('路由骨架', () => {
  it('注册 9 条业务路径与 1 条隐藏影响面路由', () => {
    expect(children.map((child) => child.path)).toEqual([
      '',
      'dashboard',
      'chat',
      'remediation',
      'reports',
      'contracts',
      'knowledge',
      'eval',
      'experience',
      'impact',
    ])
  })

  it('隐藏路由不进入导航', () => {
    const hidden = children.filter((child) => child.meta?.hidden === true)
    expect(hidden.map((child) => child.path)).toEqual(['impact'])
  })

  it('导航项与可见业务路由一一对应', () => {
    const navItems = children.filter((child) => child.path && child.meta?.nav)
    expect(navItems.map((child) => child.path)).toEqual([
      'dashboard',
      'chat',
      'remediation',
      'reports',
      'contracts',
      'knowledge',
      'eval',
      'experience',
    ])
    expect(navItems.every((child) => typeof child.meta?.group === 'string')).toBe(true)
  })

  it('每个视图都有标题元信息', () => {
    for (const child of children) {
      expect(child.meta?.title).toBeTruthy()
    }
  })

  it('根路径重定向到 /dashboard', async () => {
    expect(children.find((child) => child.path === '')?.redirect).toEqual({ name: 'dashboard' })
    const router = createRouter({ history: createMemoryHistory(), routes: testRoutes })
    await router.push('/')
    expect(router.currentRoute.value.name).toBe('dashboard')
  })

  it('隐藏影响面路由可按 case 进入', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: testRoutes })
    await router.push('/impact?case=CASE-027')
    expect(router.currentRoute.value.name).toBe('impact')
    expect(router.currentRoute.value.query.case).toBe('CASE-027')
  })
})
