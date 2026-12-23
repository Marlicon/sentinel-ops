<script setup lang="ts">
/** 内置 16px 线性图标；不引入图标字体或第三方图标库。 */
const props = withDefaults(defineProps<{ name: string; size?: number }>(), { size: 16 })

const PATHS: Record<string, string> = {
  search: 'M7 12a5 5 0 1 0 0-10 5 5 0 0 0 0 10Zm4.2 1.2L14.5 16.5',
  upload: 'M8 10.5V3m0 0L5.2 5.8M8 3l2.8 2.8M3 11v2a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1v-2',
  calendar: 'M4 5.5h8a1 1 0 0 1 1 1V13a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6.5a1 1 0 0 1 1-1Zm2-2v2m4-2v2M3 8.5h10',
  'arrow-right': 'M3 8h10m0 0L9.5 4.5M13 8l-3.5 3.5',
  'arrow-up': 'M8 13V3m0 0L4.5 6.5M8 3l3.5 3.5',
  copy: 'M5.5 5.5V3.8A.8.8 0 0 1 6.3 3h6a.8.8 0 0 1 .8.8v6a.8.8 0 0 1-.8.7H10.5M4 5.5h6a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-6a1 1 0 0 1 1-1Z',
  close: 'M4 4l8 8m0-8l-8 8',
  chart: 'M3 13V7m4 6V3m4 10V9m-9 4h11',
  check: 'M3 8.5l3.2 3L13 4.5',
  warning: 'M8 2.5L14 13H2L8 2.5Zm0 4v3.2m0 1.6v.2',
  inbox: 'M2.5 9.5h3l1 2h3l1-2h3M3.5 3.5h9l1 6v3a1 1 0 0 1-1 1h-9a1 1 0 0 1-1-1v-3l1-6Z',
  plus: 'M8 3v10M3 8h10',
  refresh: 'M13 8a5 5 0 1 1-1.5-3.6M13 3v3h-3',
  logout: 'M6 3H4a1 1 0 0 0-1 1v8a1 1 0 0 0 1 1h2m4-2l3-3-3-3m3 3H6',
  filter: 'M2.5 4h11l-4.2 5v4l-2.6 1V9L2.5 4Z',
  history: 'M3 8a5 5 0 1 0 1.4-3.5M3 3v3h3M8 5.5V8l1.8 1.2',
  pin: 'M8 14s4.5-3.9 4.5-7.2A4.5 4.5 0 0 0 3.5 6.8C3.5 10.1 8 14 8 14Zm0-5.2a1.8 1.8 0 1 0 0-3.6 1.8 1.8 0 0 0 0 3.6Z',
  file: 'M4 2h5l3 3v9H4V2Zm5 0v3h3',
  user: 'M8 8a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5Zm-5 5.5c0-2 2.2-3 5-3s5 1 5 3',
  link: 'M6.5 9.5l3-3m-2 4.5-1 1a2.2 2.2 0 0 1-3.1-3.1l1.8-1.8M9.5 6.5l1-1a2.2 2.2 0 0 1 3.1 3.1l-1.8 1.8',
  report: 'M5 2.5h6l2 2V13a.5.5 0 0 1-.5.5h-7.5A.5.5 0 0 1 4.5 13V3a.5.5 0 0 1 .5-.5Zm0 4h6m-6 2.5h6m-6 2.5h4',
}

const path = () => PATHS[props.name] ?? PATHS.file
</script>

<template>
  <svg
    :width="size"
    :height="size"
    viewBox="0 0 16 16"
    fill="none"
    stroke="currentColor"
    stroke-width="1.4"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
    class="so-icon"
  >
    <path :d="path()" />
  </svg>
</template>

<style scoped>
.so-icon {
  flex-shrink: 0;
  display: inline-block;
  vertical-align: -2px;
}
</style>
