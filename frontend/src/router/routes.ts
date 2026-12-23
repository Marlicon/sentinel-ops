import type { RouteRecordRaw } from 'vue-router'

/**
 * 路由表：运营 5 页 + 管理 3 页，影响面图谱为隐藏二级视图（从异常/会话/整改带 ?case= 进入）。
 * 导航由 AppShell 从本表 meta（nav / group / hidden）生成，避免导航与路由漂移。
 */
export const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('@/views/LoginView.vue'),
    meta: { title: '登录', public: true },
  },
  {
    path: '/',
    component: () => import('@/layouts/AppShell.vue'),
    children: [
      { path: '', redirect: { name: 'dashboard' }, meta: { title: '运营总览' } },
      {
        path: 'dashboard',
        name: 'dashboard',
        component: () => import('@/views/DashboardView.vue'),
        meta: { title: '运营总览', nav: '运营总览', group: '运营' },
      },
      {
        path: 'chat',
        name: 'chat',
        component: () => import('@/views/ChatView.vue'),
        meta: { title: '智能助手', nav: '智能助手', group: '运营' },
      },
      {
        path: 'remediation',
        name: 'remediation',
        component: () => import('@/views/RemediationView.vue'),
        meta: { title: '整改跟踪', nav: '整改跟踪', group: '运营' },
      },
      {
        path: 'reports',
        name: 'reports',
        component: () => import('@/views/ReportsView.vue'),
        meta: { title: '报告中心', nav: '报告中心', group: '运营' },
      },
      {
        path: 'contracts',
        name: 'contracts',
        component: () => import('@/views/ContractsView.vue'),
        meta: { title: '合同库', nav: '合同库', group: '运营' },
      },
      {
        path: 'knowledge',
        name: 'knowledge',
        component: () => import('@/views/KnowledgeView.vue'),
        meta: { title: '知识维护', nav: '知识维护', group: '管理' },
      },
      {
        path: 'eval',
        name: 'eval',
        component: () => import('@/views/EvalView.vue'),
        meta: { title: '质量评测', nav: '质量评测', group: '管理' },
      },
      {
        path: 'experience',
        name: 'experience',
        component: () => import('@/views/ExperienceView.vue'),
        meta: { title: '经验回流', nav: '经验回流', group: '管理' },
      },
      {
        path: 'impact',
        name: 'impact',
        component: () => import('@/views/ImpactView.vue'),
        meta: { title: '异常影响面', hidden: true },
      },
    ],
  },
]
