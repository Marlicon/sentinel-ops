<script setup lang="ts">
/**
 * 单条条款卡：置信度与告警、人工校正入口、校正记录。
 *
 * 卡片只负责展示与发起动作；校正落库后的列表刷新由父组件接手。
 */
import { computed, ref, watch } from 'vue'

import { contractsApi, type ClauseReview, type ContractClause } from '@/api/contracts'

import ClauseReviewForm from './ClauseReviewForm.vue'
import ClauseReviewList from './ClauseReviewList.vue'
import {
  CONFIDENCE_TEXT,
  clauseWarningLabel,
  confidenceLevel,
  confidencePercent,
  isReviewed,
  sourceLabel,
} from './clauseDisplay'

const props = defineProps<{
  clause: ContractClause
  contractNo: string
  version: string
  selected?: boolean
}>()

const emit = defineEmits<{
  (e: 'select'): void
  (e: 'saved', clause: ContractClause, originalClauseNo: string): void
}>()

const level = computed(() => confidenceLevel(props.clause.confidence))
const warnings = computed(() => props.clause.warnings ?? [])

const showForm = ref(false)
const showReviews = ref(false)
const reviews = ref<ClauseReview[]>([])
const reviewsLoaded = ref(false)
const reviewsLoading = ref(false)
const reviewsError = ref<string | null>(null)

watch(
  () => props.clause.clause_no,
  () => {
    showForm.value = false
    showReviews.value = false
    reviews.value = []
    reviewsLoaded.value = false
    reviewsError.value = null
  },
)

async function loadReviews(): Promise<void> {
  reviewsLoading.value = true
  reviewsError.value = null
  try {
    const result = await contractsApi.listClauseReviews(
      props.contractNo,
      props.version,
      props.clause.clause_no,
    )
    reviews.value = result.items
    reviewsLoaded.value = true
  } catch (err) {
    reviewsError.value = err instanceof Error ? err.message : '校正记录加载失败'
  } finally {
    reviewsLoading.value = false
  }
}

async function toggleReviews(): Promise<void> {
  showReviews.value = !showReviews.value
  if (showReviews.value && !reviewsLoaded.value) await loadReviews()
}

function onSaved(updated: ContractClause, items: ClauseReview[]): void {
  reviews.value = items
  reviewsLoaded.value = true
  reviewsError.value = null
  showForm.value = false
  emit('saved', updated, props.clause.clause_no)
}
</script>

<template>
  <article class="clause-card" :class="{ selected }" @click="emit('select')">
    <header>
      <strong>{{ clause.article_title }} · {{ clause.clause_no }}</strong>
      <span class="muted">第 {{ clause.page }} 页</span>
    </header>

    <div class="badges">
      <span class="badge" :class="`badge--${level}`" :title="CONFIDENCE_TEXT[level]">
        置信度 {{ confidencePercent(clause.confidence) }}
      </span>
      <span class="badge badge--source">来源：{{ sourceLabel(clause.source) }}</span>
      <span v-if="clause.raw_label" class="badge badge--source">原文编号：{{ clause.raw_label }}</span>
      <span v-if="isReviewed(clause)" class="badge badge--reviewed">已人工校正</span>
    </div>

    <p v-if="level === 'low'" class="check check--low">需要人工核对：这条的编号是推断出来的。</p>
    <p v-else-if="level === 'warn'" class="check check--warn">建议抽查：置信度中等，编号或页码可能不准。</p>

    <ul v-if="warnings.length" class="warnings">
      <li v-for="(warning, index) in warnings" :key="index">{{ clauseWarningLabel(warning) }}</li>
    </ul>

    <p class="clause-text">{{ clause.text }}</p>

    <p v-if="isReviewed(clause)" class="review-info">
      校正人 {{ clause.reviewed_by }} · {{ clause.reviewed_at || '时间未记录' }}
      <template v-if="clause.review_note"> · 理由：{{ clause.review_note }}</template>
    </p>

    <div class="actions">
      <button type="button" class="btn" @click.stop="showForm = !showForm">
        {{ showForm ? '收起校正' : '校正' }}
      </button>
      <button type="button" class="btn" @click.stop="toggleReviews">
        {{ showReviews ? '收起校正记录' : '校正记录' }}
      </button>
    </div>

    <ClauseReviewForm
      v-if="showForm"
      :key="clause.clause_no"
      :contract-no="contractNo"
      :version="version"
      :clause="clause"
      @saved="onSaved"
      @cancel="showForm = false"
    />

    <ClauseReviewList
      v-if="showReviews"
      :reviews="reviews"
      :loading="reviewsLoading"
      :error="reviewsError"
    />
  </article>
</template>

<style scoped>
.clause-card {
  margin-top: 8px;
  padding: 10px;
  border: 1px solid var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-surface);
  cursor: pointer;
}

.clause-card.selected {
  border-color: var(--so-brand);
  box-shadow: inset 3px 0 0 var(--so-brand);
}

.clause-card header {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  font-size: 13px;
}

.muted {
  color: var(--so-text-muted);
  font-size: 12px;
}

.badges {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 6px;
}

.badge {
  padding: 1px 6px;
  border: 1px solid var(--so-border);
  border-radius: 4px;
  background: var(--so-bg);
  color: var(--so-text-muted);
  font-size: 11px;
}

.badge--ok {
  border-color: var(--so-success);
  color: var(--so-success);
}

.badge--warn {
  border-color: var(--so-warning);
  color: #b45309;
}

.badge--low {
  border-color: var(--so-danger);
  background: var(--so-danger);
  color: #fff;
}

.badge--reviewed {
  border-color: var(--so-brand);
  color: var(--so-brand);
}

.check {
  margin: 6px 0 0;
  font-size: 12px;
}

.check--low {
  color: var(--so-danger);
  font-weight: 600;
}

.check--warn {
  color: #b45309;
}

.warnings {
  margin: 6px 0 0;
  padding-left: 18px;
  color: var(--so-danger);
  font-size: 12px;
}

.clause-text {
  margin: 8px 0 0;
  white-space: pre-wrap;
  font-size: 13px;
  line-height: 1.6;
}

.review-info {
  margin: 6px 0 0;
  color: var(--so-text-muted);
  font-size: 12px;
}

.actions {
  display: flex;
  gap: 8px;
  margin-top: 8px;
}

.btn {
  padding: 4px 10px;
  border: 1px solid var(--so-border);
  border-radius: 6px;
  background: var(--so-surface);
  font-size: 12px;
  cursor: pointer;
}
</style>
