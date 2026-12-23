<script setup lang="ts">
import { computed } from 'vue'

import { statusEntry, type Tone } from '@/utils/labels'

const props = defineProps<{ domain: string; status: string | null | undefined; label?: string }>()

const entry = computed(() => {
  const resolved = statusEntry(props.domain, props.status)
  const tone: Tone = props.label ? toneOf(props.status) : resolved.tone
  return { label: props.label ?? resolved.label, tone }
})

function toneOf(status: string | null | undefined): Tone {
  return statusEntry(props.domain, status).tone
}
</script>

<template>
  <span class="status-tag" :class="`status-tag--${entry.tone}`">{{ entry.label }}</span>
</template>

<style scoped>
.status-tag {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: var(--so-radius-sm);
  font-size: 11px;
  line-height: 1.6;
  white-space: nowrap;
}

.status-tag--neutral {
  background: var(--so-bg);
  color: var(--so-text-muted);
}

.status-tag--brand {
  background: var(--so-brand-weak);
  color: var(--so-brand);
}

.status-tag--success {
  background: var(--so-success-weak);
  color: var(--so-success);
}

.status-tag--warning {
  background: var(--so-warning-weak);
  color: var(--so-warning);
}

.status-tag--danger {
  background: var(--so-danger-weak);
  color: var(--so-danger);
}
</style>
