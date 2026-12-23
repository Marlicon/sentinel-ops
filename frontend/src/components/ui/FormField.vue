<script setup lang="ts">
defineProps<{ label: string; hint?: string; required?: boolean }>()
</script>

<template>
  <label class="form-field">
    <span class="form-field__label">
      {{ label }}
      <template v-if="required"><span class="form-field__req">*</span></template>
    </span>
    <slot />
    <span v-if="hint" class="form-field__hint">{{ hint }}</span>
  </label>
</template>

<style scoped>
.form-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.form-field__label {
  color: var(--so-text-muted);
  font-size: 12px;
}

.form-field__req {
  color: var(--so-danger);
}

.form-field__hint {
  color: var(--so-text-weak);
  font-size: 11px;
}
</style>
