<script setup lang="ts">
import Icon from './Icon.vue'

withDefaults(
  defineProps<{ open: boolean; title: string; width?: string; subtitle?: string }>(),
  { width: '620px' },
)

const emit = defineEmits<{ (event: 'close'): void }>()
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="drawer-mask" @click.self="emit('close')">
      <aside class="drawer" :style="{ width }" role="dialog" aria-modal="true" :aria-label="title">
        <header class="drawer__head">
          <div>
            <h2>{{ title }}</h2>
            <p v-if="subtitle">{{ subtitle }}</p>
          </div>
          <button type="button" class="drawer__close" aria-label="关闭" @click="emit('close')">
            <Icon name="close" />
          </button>
        </header>
        <div class="drawer__body">
          <slot />
        </div>
        <footer v-if="$slots.footer" class="drawer__foot">
          <slot name="footer" />
        </footer>
      </aside>
    </div>
  </Teleport>
</template>

<style scoped>
.drawer-mask {
  position: fixed;
  inset: 0;
  z-index: 60;
  display: flex;
  justify-content: flex-end;
  background: rgba(22, 25, 29, 0.28);
}

.drawer {
  display: flex;
  flex-direction: column;
  max-width: 92vw;
  height: 100%;
  background: var(--so-surface);
  border-left: 1px solid var(--so-border);
  box-shadow: -6px 0 24px rgba(22, 25, 29, 0.12);
}

.drawer__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 16px 20px;
  border-bottom: 1px solid var(--so-border);
}

.drawer__head h2 {
  margin: 0;
  font-size: 15px;
}

.drawer__head p {
  margin: 2px 0 0;
  color: var(--so-text-muted);
  font-size: 12px;
}

.drawer__close {
  display: grid;
  place-items: center;
  padding: 4px;
  border: 0;
  border-radius: var(--so-radius-sm);
  background: transparent;
  color: var(--so-text-muted);
  cursor: pointer;
}

.drawer__close:hover {
  background: var(--so-bg);
  color: var(--so-text);
}

.drawer__body {
  flex: 1;
  overflow: auto;
  padding: 16px 20px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.drawer__foot {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding: 12px 20px;
  border-top: 1px solid var(--so-border);
}
</style>
