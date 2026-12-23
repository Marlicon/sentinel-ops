<script setup lang="ts">
import { computed } from 'vue'
import { RouterLink, RouterView, useRoute, useRouter } from 'vue-router'

import Icon from '@/components/ui/Icon.vue'
import ToastHost from '@/components/ui/ToastHost.vue'
import { routes } from '@/router/routes'
import { useAppStore } from '@/stores/app'
import { useAuthStore } from '@/stores/auth'

const route = useRoute()
const router = useRouter()
const appStore = useAppStore()
const auth = useAuthStore()

interface NavItem {
  path: string
  label: string
  group: string
}

const navItems = computed<NavItem[]>(() => {
  const shell = routes.find((item) => item.path === '/')
  return (shell?.children ?? [])
    .filter((child) => child.path && typeof child.meta?.nav === 'string' && !child.meta?.hidden)
    .map((child) => ({
      path: `/${child.path}`,
      label: String(child.meta?.nav),
      group: String(child.meta?.group ?? '运营'),
    }))
})

const groups = computed(() => {
  const result: Array<{ name: string; items: NavItem[] }> = []
  for (const item of navItems.value) {
    const existing = result.find((group) => group.name === item.group)
    if (existing) existing.items.push(item)
    else result.push({ name: item.group, items: [item] })
  }
  return result
})

const currentTitle = computed(() => (route.meta.title as string | undefined) ?? 'SentinelOps')

const envLabel = computed(() => (appStore.dataSource === 'snapshot' ? '演示数据' : '实时数据'))

const envDetail = computed(() => {
  const mode = appStore.mode === 'full' ? '完整模式' : '演示模式'
  const source = appStore.dataSource === 'snapshot' ? '快照数据' : '项目一实时数据'
  const model = appStore.llmConfigured ? '模型已配置' : '模型未配置'
  const version = appStore.version ? ` · 版本 ${appStore.version}` : ''
  return `${mode} · ${source} · ${model}${version}`
})

const displayName = computed(() => auth.user?.display_name || auth.user?.username || '当前用户')

async function logout(): Promise<void> {
  await auth.logout()
  await router.push({ name: 'login' })
}
</script>

<template>
  <div class="shell">
    <aside class="sidebar">
      <div class="brand">
        <span class="brand-mark" aria-hidden="true">S</span>
        <div class="brand-text">
          <span class="brand-name">SentinelOps</span>
          <span class="brand-sub">政企服务运营</span>
        </div>
      </div>

      <nav class="nav" aria-label="主导航">
        <div v-for="group in groups" :key="group.name" class="nav-group">
          <div class="nav-group__title">{{ group.name }}</div>
          <RouterLink
            v-for="item in group.items"
            :key="item.path"
            :to="item.path"
            class="nav-item"
            active-class="nav-item--active"
          >
            {{ item.label }}
          </RouterLink>
        </div>
      </nav>

      <div v-if="auth.authenticated" class="sidebar-user">
        <span class="sidebar-user__icon"><Icon name="user" :size="14" /></span>
        <span class="sidebar-user__name" :title="displayName">{{ displayName }}</span>
        <button type="button" class="sidebar-user__out" title="退出登录" aria-label="退出登录" @click="logout">
          <Icon name="logout" :size="14" />
        </button>
      </div>
    </aside>

    <div class="main">
      <header class="topbar">
        <span class="topbar__crumb">{{ currentTitle }}</span>
        <span class="env-dot" :title="envDetail">
          <i :class="{ 'env-dot__dot--live': appStore.dataSource !== 'snapshot' }" class="env-dot__dot" />
          {{ envLabel }}
        </span>
      </header>
      <main class="content" :class="{ 'content--chat': route.name === 'chat' }">
        <RouterView />
      </main>
    </div>

    <ToastHost />
  </div>
</template>

<style scoped>
.shell {
  display: flex;
  height: 100%;
}

.sidebar {
  width: var(--so-sidebar-width);
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  background: var(--so-surface);
  border-right: 1px solid var(--so-border);
}

.brand {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 14px 14px 12px;
  border-bottom: 1px solid var(--so-border);
}

.brand-mark {
  display: grid;
  place-items: center;
  width: 26px;
  height: 26px;
  border-radius: var(--so-radius-sm);
  background: var(--so-brand);
  color: #fff;
  font-size: 12px;
  font-weight: 600;
}

.brand-text {
  display: flex;
  flex-direction: column;
  line-height: 1.25;
}

.brand-name {
  font-size: 13px;
  font-weight: 600;
}

.brand-sub {
  color: var(--so-text-weak);
  font-size: 11px;
}

.nav {
  flex: 1;
  overflow: auto;
  padding: 10px 8px;
}

.nav-group + .nav-group {
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--so-border);
}

.nav-group__title {
  padding: 0 8px 4px;
  color: var(--so-text-weak);
  font-size: 11px;
}

.nav-item {
  display: block;
  padding: 6px 10px;
  border-radius: var(--so-radius-sm);
  color: var(--so-text-muted);
  font-size: 13px;
  line-height: 1.5;
}

.nav-item:hover {
  background: var(--so-bg);
  color: var(--so-text);
  text-decoration: none;
}

.nav-item--active {
  background: var(--so-brand-weak);
  color: var(--so-brand);
  font-weight: 600;
}

.sidebar-user {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 10px 12px;
  border-top: 1px solid var(--so-border);
  color: var(--so-text-muted);
  font-size: 12px;
}

.sidebar-user__icon {
  display: grid;
  place-items: center;
  color: var(--so-text-weak);
}

.sidebar-user__name {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sidebar-user__out {
  display: grid;
  place-items: center;
  padding: 3px;
  border: 0;
  border-radius: var(--so-radius-sm);
  background: transparent;
  color: var(--so-text-weak);
  cursor: pointer;
}

.sidebar-user__out:hover {
  background: var(--so-bg);
  color: var(--so-text);
}

.main {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.topbar {
  height: 40px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 20px;
  background: var(--so-surface);
  border-bottom: 1px solid var(--so-border);
}

.topbar__crumb {
  color: var(--so-text-muted);
  font-size: 12px;
}

.env-dot {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--so-text-weak);
  font-size: 11px;
  cursor: default;
}

.env-dot__dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--so-text-weak);
}

.env-dot__dot--live {
  background: var(--so-success);
}

.content {
  flex: 1;
  overflow: auto;
  padding: 20px;
}

/* 会话页自己管理滚动：内容区不再套外层 padding，避免双滚动条 */
.content--chat {
  padding: 0;
  overflow: hidden;
}
</style>
