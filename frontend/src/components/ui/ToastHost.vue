<script setup lang="ts">
import Icon from './Icon.vue'
import { dismissToast, toastState } from './toast'
</script>

<template>
  <div class="toast-host" role="status" aria-live="polite">
    <TransitionGroup name="toast">
      <div v-for="item in toastState.items" :key="item.id" class="toast" :class="`toast--${item.tone}`">
        <span>{{ item.text }}</span>
        <button type="button" class="toast__close" aria-label="关闭提示" @click="dismissToast(item.id)">
          <Icon name="close" :size="12" />
        </button>
      </div>
    </TransitionGroup>
  </div>
</template>

<style scoped>
.toast-host {
  position: fixed;
  top: 14px;
  left: 50%;
  z-index: 90;
  transform: translateX(-50%);
  display: flex;
  flex-direction: column;
  gap: 6px;
  pointer-events: none;
}

.toast {
  display: flex;
  align-items: center;
  gap: 10px;
  max-width: min(560px, 80vw);
  padding: 8px 10px 8px 14px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-surface);
  color: var(--so-text);
  font-size: 12px;
  box-shadow: 0 4px 14px rgba(22, 25, 29, 0.12);
  pointer-events: auto;
}

.toast--success {
  border-color: #b7dccb;
}

.toast--danger {
  border-color: #e7b8b4;
  color: var(--so-danger);
}

.toast__close {
  display: grid;
  place-items: center;
  border: 0;
  background: transparent;
  color: var(--so-text-weak);
  cursor: pointer;
}

.toast-enter-active,
.toast-leave-active {
  transition: opacity 0.15s, transform 0.15s;
}

.toast-enter-from,
.toast-leave-to {
  opacity: 0;
  transform: translateY(-4px);
}
</style>
