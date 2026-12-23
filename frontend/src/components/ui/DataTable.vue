<script setup lang="ts">
export interface DataColumn {
  key: string
  label: string
  align?: 'left' | 'right'
  width?: string
  mono?: boolean
}

const props = withDefaults(
  defineProps<{
    columns: DataColumn[]
    rows: Record<string, unknown>[]
    rowKey?: string
    clickable?: boolean
    activeKey?: string | null
    emptyText?: string
  }>(),
  { rowKey: 'id', clickable: false, activeKey: null, emptyText: '暂无数据' },
)

const emit = defineEmits<{ (event: 'row-click', row: Record<string, unknown>): void }>()

function keyOf(row: Record<string, unknown>): string {
  return String(row[props.rowKey] ?? '')
}

function cellText(row: Record<string, unknown>, column: DataColumn): string {
  const value = row[column.key]
  return value === null || value === undefined ? '—' : String(value)
}
</script>

<template>
  <table class="so-table data-table">
    <thead>
      <tr>
        <th
          v-for="column in columns"
          :key="column.key"
          :style="{ textAlign: column.align ?? 'left', width: column.width }"
        >
          {{ column.label }}
        </th>
      </tr>
    </thead>
    <tbody>
      <tr
        v-for="row in rows"
        :key="keyOf(row)"
        :class="{
          'so-table__row--clickable': clickable,
          'is-active': activeKey !== null && keyOf(row) === activeKey,
        }"
        @click="clickable && emit('row-click', row)"
      >
        <td
          v-for="column in columns"
          :key="column.key"
          :class="{ mono: column.mono }"
          :style="{ textAlign: column.align ?? 'left' }"
        >
          <slot :name="`cell-${column.key}`" :row="row" :value="row[column.key]">
            {{ cellText(row, column) }}
          </slot>
        </td>
      </tr>
      <tr v-if="!rows.length">
        <td :colspan="columns.length" class="data-table__empty">{{ emptyText }}</td>
      </tr>
    </tbody>
  </table>
</template>

<style scoped>
.data-table__empty {
  padding: 20px 10px;
  text-align: center;
  color: var(--so-text-weak);
  font-size: 12px;
}
</style>
