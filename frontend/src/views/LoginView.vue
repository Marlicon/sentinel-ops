<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import FormField from '@/components/ui/FormField.vue'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const router = useRouter()
const route = useRoute()

const username = ref('')
const password = ref('')
const submitting = ref(false)

function redirectTarget(): string {
  const redirect = route.query.redirect
  return typeof redirect === 'string' && redirect.startsWith('/') && redirect !== '/login'
    ? redirect
    : '/dashboard'
}

async function submit(): Promise<void> {
  if (!username.value.trim() || !password.value) return
  submitting.value = true
  const ok = await auth.login(username.value.trim(), password.value)
  submitting.value = false
  if (ok) await router.replace(redirectTarget())
}

onMounted(async () => {
  if (!auth.loaded) await auth.loadSession()
  if (!auth.authRequired) await router.replace('/dashboard')
})
</script>

<template>
  <main class="login-page">
    <section class="login-layout">
      <div class="login-intro">
        <div class="login-brand">
          <span class="brand-mark" aria-hidden="true">S</span>
          <span>SentinelOps</span>
        </div>
        <h1>政企服务运营监控与优化平台</h1>
        <p>看异常、查口径、解读合同、跟踪整改。</p>
      </div>

      <form class="login-card" @submit.prevent="submit">
        <h2>登录</h2>
        <p class="login-hint">使用平台统一账号登录</p>

        <FormField label="账号">
          <input
            v-model="username"
            class="so-input"
            autocomplete="username"
            placeholder="请输入账号"
          />
        </FormField>
        <FormField label="密码">
          <input
            v-model="password"
            class="so-input"
            type="password"
            autocomplete="current-password"
            placeholder="请输入密码"
          />
        </FormField>
        <p v-if="auth.error" class="so-error-line" role="alert">{{ auth.error }}</p>
        <button class="so-btn so-btn--primary login-submit" type="submit" :disabled="submitting || !username.trim() || !password">
          {{ submitting ? '登录中…' : '登录' }}
        </button>
      </form>
    </section>
  </main>
</template>

<style scoped>
.login-page {
  min-height: 100%;
  display: grid;
  place-items: center;
  padding: 24px;
  background: var(--so-bg);
}

.login-layout {
  display: grid;
  grid-template-columns: minmax(240px, 340px) 340px;
  gap: 48px;
  align-items: center;
}

.login-brand {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 18px;
  font-size: 14px;
  font-weight: 600;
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

.login-intro h1 {
  margin: 0 0 8px;
  font-size: 22px;
  line-height: 1.4;
}

.login-intro p {
  color: var(--so-text-muted);
  font-size: 13px;
}

.login-card {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 24px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius-lg);
  background: var(--so-surface);
}

.login-card h2 {
  margin: 0;
  font-size: 16px;
}

.login-hint {
  margin-top: -10px;
  color: var(--so-text-muted);
  font-size: 12px;
}

.login-submit {
  width: 100%;
  padding: 8px 12px;
}

@media (max-width: 760px) {
  .login-layout {
    grid-template-columns: 1fr;
    gap: 24px;
  }
}
</style>
