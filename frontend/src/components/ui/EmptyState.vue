<script setup lang="ts">
import Icon from './Icon.vue'

withDefaults(defineProps<{ text: string; icon?: string }>(), { icon: 'inbox' })
</script>

<template>
  <div class="empty-state">
    <Icon :name="icon" :size="20" />
    <p>{{ text }}</p>
    <div v-if="$slots.default" class="empty-state__action">
      <slot />
    </div>
  </div>
</template>

<style scoped>
.empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  padding: 28px 16px;
  color: var(--so-text-weak);
  font-size: 12px;
  text-align: center;
}

.empty-state p {
  margin: 0;
}
</style>
