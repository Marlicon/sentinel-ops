<script setup lang="ts">
/** 白底内容容器：1px 分隔线 + 可选标题行。 */
defineProps<{ title?: string; flush?: boolean }>()
</script>

<template>
  <section class="panel" :class="{ 'panel--flush': flush }">
    <header v-if="title || $slots.actions" class="panel__head">
      <h2 v-if="title">{{ title }}</h2>
      <slot v-if="$slots.actions" name="actions" />
    </header>
    <slot />
  </section>
</template>

<style scoped>
.panel {
  background: var(--so-surface);
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  padding: 16px;
  min-width: 0;
}

.panel--flush {
  padding: 0;
}

.panel__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.panel--flush .panel__head {
  padding: 12px 16px;
  margin-bottom: 0;
  border-bottom: 1px solid var(--so-border);
}

.panel__head h2 {
  margin: 0;
  font-size: 14px;
  line-height: 1.4;
}
</style>
