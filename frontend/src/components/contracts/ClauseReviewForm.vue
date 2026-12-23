<script setup lang="ts">
/**
 * 人工校正表单：改条款号 / 页码 / 正文，必须填校正人与校正理由。
 *
 * 校验只挡「明显填错」的情况，冲突与不存在之类的判断交给后端，
 * 后端返回的 error.message 原样显示，条款号冲突额外说明原因。
 */
import { computed, ref } from 'vue'

import { ApiError } from '@/api/client'
import {
  contractsApi,
  type ClausePatchPayload,
  type ClauseReview,
  type ContractClause,
} from '@/api/contracts'

const props = defineProps<{
  contractNo: string
  version: string
  clause: ContractClause
}>()

const emit = defineEmits<{
  (e: 'saved', clause: ContractClause, reviews: ClauseReview[]): void
  (e: 'cancel'): void
}>()

const clauseNo = ref(props.clause.clause_no)
const page = ref(String(props.clause.page))
const text = ref(props.clause.text)
const actor = ref('')
const note = ref('')
const submitting = ref(false)
const error = ref<string | null>(null)

/** 只提交真正改过的字段；没改的字段不传，后端保持原值。 */
const payload = computed<ClausePatchPayload>(() => {
  const patch: ClausePatchPayload = { actor: actor.value.trim(), note: note.value.trim() }
  const nextNo = clauseNo.value.trim()
  if (nextNo && nextNo !== props.clause.clause_no) patch.clause_no = nextNo
  const nextPage = Number(page.value)
  if (Number.isInteger(nextPage) && nextPage >= 1 && nextPage !== props.clause.page) {
    patch.page = nextPage
  }
  if (text.value !== props.clause.text) patch.text = text.value
  return patch
})

const hasChange = computed(
  () => Object.keys(payload.value).some((key) => key !== 'actor' && key !== 'note'),
)

function describeError(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.detail.reason === 'CLAUSE_NO_CONFLICT') {
      return `版本内已存在该条款号，不能改成重复编号。${err.detail.message}`
    }
    return err.detail.message
  }
  return err instanceof Error ? err.message : '校正提交失败'
}

async function submit(): Promise<void> {
  error.value = null
  if (!actor.value.trim()) {
    error.value = '请填写校正人'
    return
  }
  if (!note.value.trim()) {
    error.value = '请填写校正理由，校正必须留痕'
    return
  }
  if (!clauseNo.value.trim()) {
    error.value = '条款号不能为空'
    return
  }
  const nextPage = Number(page.value)
  if (!Number.isInteger(nextPage) || nextPage < 1) {
    error.value = '页码需为正整数'
    return
  }
  if (!text.value.trim()) {
    error.value = '条款正文不能为空'
    return
  }
  if (!hasChange.value) {
    error.value = '没有修改任何字段'
    return
  }

  submitting.value = true
  try {
    const result = await contractsApi.patchClause(
      props.contractNo,
      props.version,
      props.clause.clause_no,
      payload.value,
    )
    emit('saved', result.clause, result.reviews ?? [])
  } catch (err) {
    error.value = describeError(err)
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <form class="review-form" @submit.prevent="submit">
    <div class="fields">
      <label>
        条款号
        <input v-model="clauseNo" name="clause_no" />
      </label>
      <label>
        页码
        <input v-model="page" name="page" type="number" min="1" />
      </label>
      <label>
        校正人
        <input v-model="actor" name="actor" placeholder="如：张三" />
      </label>
    </div>
    <label>
      正文
      <textarea v-model="text" name="text" rows="5"></textarea>
    </label>
    <label>
      校正理由（必填）
      <textarea
        v-model="note"
        name="note"
        rows="2"
        placeholder="说明为什么改，例如：原文编号是「（三）」，解析器合成了 3.2"
      ></textarea>
    </label>
    <p v-if="error" class="form-error" role="alert">{{ error }}</p>
    <div class="actions">
      <button type="submit" class="btn btn--primary" :disabled="submitting">
        {{ submitting ? '提交中…' : '提交校正' }}
      </button>
      <button type="button" class="btn" :disabled="submitting" @click="emit('cancel')">取消</button>
    </div>
  </form>
</template>

<style scoped>
.review-form {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 10px;
  padding: 10px;
  border: 1px dashed var(--so-border);
  border-radius: var(--so-radius);
  background: var(--so-bg);
}

.fields {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: 8px;
}

label {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--so-text-muted);
}

input,
textarea {
  padding: 6px 8px;
  border: 1px solid var(--so-border);
  border-radius: 6px;
  background: var(--so-surface);
  color: var(--so-text);
  font: inherit;
  font-size: 13px;
}

textarea {
  resize: vertical;
  line-height: 1.6;
}

.form-error {
  margin: 0;
  font-size: 12px;
  color: var(--so-danger);
}

.actions {
  display: flex;
  gap: 8px;
}

.btn {
  padding: 4px 10px;
  border: 1px solid var(--so-border);
  border-radius: 6px;
  background: var(--so-surface);
  font-size: 12px;
  cursor: pointer;
}

.btn--primary {
  border-color: var(--so-brand);
  background: var(--so-brand);
  color: #fff;
}

.btn:disabled {
  cursor: wait;
  opacity: 0.65;
}
</style>
