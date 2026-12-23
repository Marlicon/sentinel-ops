import { defineStore } from 'pinia'
import { ref } from 'vue'

import { client, setCsrfToken } from '@/api/client'
import type { AuthSession, AuthUser } from '@/api/types'

/**
 * 项目二会话状态。
 *
 * auth_required 由后端 /auth/me 返回：full 模式为 true，lite 本地演示为 false。
 * CSRF token 只放在内存里，页面刷新后通过 /auth/me 重新取回。
 */
export const useAuthStore = defineStore('auth', () => {
  const loaded = ref(false)
  const loading = ref(false)
  const authRequired = ref(false)
  const authenticated = ref(false)
  const user = ref<AuthUser | null>(null)
  const error = ref<string | null>(null)

  function applySession(session: AuthSession): void {
    authRequired.value = session.auth_required
    authenticated.value = session.authenticated
    user.value = session.user
    setCsrfToken(session.csrf_token)
  }

  async function loadSession(): Promise<void> {
    loading.value = true
    error.value = null
    try {
      applySession(await client.get<AuthSession>('/api/v1/auth/me'))
    } catch (err) {
      error.value = err instanceof Error ? err.message : '认证状态加载失败'
    } finally {
      loaded.value = true
      loading.value = false
    }
  }

  async function login(username: string, password: string): Promise<boolean> {
    loading.value = true
    error.value = null
    try {
      applySession(await client.post<AuthSession>('/api/v1/auth/login', { username, password }))
      return true
    } catch (err) {
      error.value = err instanceof Error ? err.message : '登录失败'
      return false
    } finally {
      loading.value = false
    }
  }

  async function logout(): Promise<void> {
    try {
      await client.post('/api/v1/auth/logout')
    } finally {
      authenticated.value = false
      user.value = null
      setCsrfToken(null)
    }
  }

  return {
    loaded, loading, authRequired, authenticated, user, error,
    loadSession, login, logout,
  }
})
