<script setup lang="ts">
/** 默认折叠的技术详情：字段名、编号、摘要与原始返回只在此处出现。 */
withDefaults(defineProps<{ title?: string }>(), { title: '技术详情' })
</script>

<template>
  <details class="tech-detail">
    <summary>{{ title }}</summary>
    <div class="tech-detail__body">
      <slot />
    </div>
  </details>
</template>

<style scoped>
.tech-detail {
  border-top: 1px dashed var(--so-border);
  padding-top: 8px;
  font-size: 12px;
  color: var(--so-text-muted);
}

.tech-detail summary {
  cursor: pointer;
  user-select: none;
  color: var(--so-text-weak);
  font-size: 12px;
}

.tech-detail__body {
  margin-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  word-break: break-all;
}

.tech-detail__body :deep(pre) {
  margin: 0;
  padding: 8px;
  border-radius: var(--so-radius-sm);
  background: var(--so-bg);
  color: var(--so-text-muted);
  font-family: var(--so-mono);
  font-size: 11px;
  line-height: 1.5;
  white-space: pre-wrap;
  overflow: auto;
  max-height: 220px;
}
</style>
