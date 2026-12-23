<script setup lang="ts">
/** 校正记录：谁、什么时候、为什么改，以及改前改后的字段对照。 */
import type { ClauseReview } from '@/api/contracts'

withDefaults(
  defineProps<{
    reviews: ClauseReview[]
    loading?: boolean
    error?: string | null
  }>(),
  { loading: false, error: null },
)

const FIELDS: Array<{ key: string; label: string }> = [
  { key: 'clause_no', label: '条款号' },
  { key: 'article_no', label: '条号' },
  { key: 'article_title', label: '条标题' },
  { key: 'page', label: '页码' },
  { key: 'text', label: '正文' },
]

function cell(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—'
  return String(value)
}

function changedFields(review: ClauseReview): Array<{ key: string; label: string }> {
  const before = review.before ?? {}
  const after = review.after ?? {}
  return FIELDS.filter((field) => cell(before[field.key]) !== cell(after[field.key]))
}
</script>

<template>
  <div class="review-list">
    <p v-if="loading" class="muted">正在加载校正记录…</p>
    <p v-else-if="error" class="review-error" role="alert">{{ error }}</p>
    <p v-else-if="!reviews.length" class="muted">这条条款还没有校正记录。</p>
    <ol v-else>
      <li v-for="review in reviews" :key="review.review_id" class="review-item">
        <p class="review-head">
          <strong>{{ review.actor || '未署名' }}</strong>
          <span class="muted"> · {{ review.created_at }}</span>
        </p>
        <p class="review-note">理由：{{ review.note }}</p>
        <details>
          <summary>查看变更前后（{{ changedFields(review).length }} 项）</summary>
          <table v-if="changedFields(review).length">
            <thead>
              <tr><th>字段</th><th>校正前</th><th>校正后</th></tr>
            </thead>
            <tbody>
              <tr v-for="field in changedFields(review)" :key="field.key">
                <th scope="row">{{ field.label }}</th>
                <td class="before">{{ cell(review.before?.[field.key]) }}</td>
                <td class="after">{{ cell(review.after?.[field.key]) }}</td>
              </tr>
            </tbody>
          </table>
          <p v-else class="muted">没有字段变化。</p>
        </details>
      </li>
    </ol>
  </div>
</template>

<style scoped>
.review-list {
  margin-top: 8px;
  font-size: 12px;
}

.review-list ol {
  margin: 0;
  padding-left: 18px;
}

.review-item {
  margin-top: 6px;
}

.review-head,
.review-note {
  margin: 0;
}

.review-note {
  white-space: pre-wrap;
}

.review-error {
  margin: 0;
  color: var(--so-danger);
}

.muted {
  margin: 0;
  color: var(--so-text-muted);
}

summary {
  cursor: pointer;
  color: var(--so-text-muted);
}

table {
  width: 100%;
  margin-top: 4px;
  border-collapse: collapse;
  table-layout: fixed;
}

th,
td {
  padding: 4px 6px;
  border: 1px solid var(--so-border);
  text-align: left;
  vertical-align: top;
  white-space: pre-wrap;
  word-break: break-word;
}

thead th {
  background: var(--so-bg);
  color: var(--so-text-muted);
  font-weight: 600;
}

tbody th {
  width: 64px;
  color: var(--so-text-muted);
  font-weight: 400;
}

.before {
  color: var(--so-text-muted);
}

.after {
  color: var(--so-success);
}
</style>
