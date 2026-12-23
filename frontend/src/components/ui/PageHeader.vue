<script setup lang="ts">
/** 全站唯一页面标题入口：唯一 h1 + 一句「这页能帮你做什么」+ 右侧主操作。 */
defineProps<{ title: string; description?: string }>()
</script>

<template>
  <header class="page-header">
    <div class="page-header__text">
      <h1>{{ title }}</h1>
      <p v-if="description">{{ description }}</p>
    </div>
    <div v-if="$slots.actions" class="page-header__actions">
      <slot name="actions" />
    </div>
  </header>
</template>

<style scoped>
.page-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}

.page-header h1 {
  margin: 0;
  font-size: 18px;
  line-height: 1.4;
}

.page-header p {
  margin: 2px 0 0;
  color: var(--so-text-muted);
  font-size: 12px;
}

.page-header__actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
</style>
