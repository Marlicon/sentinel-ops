import { describe, expect, it } from 'vitest'

import {
  CONFIDENCE_TEXT,
  clauseWarningLabel,
  confidenceLevel,
  confidencePercent,
  isReviewed,
  needsManualCheck,
  parseWarningLabel,
  sourceLabel,
} from './clauseDisplay'

describe('置信度分级', () => {
  it('≥0.9 为正常', () => {
    expect(confidenceLevel(0.95)).toBe('ok')
    expect(confidenceLevel(0.9)).toBe('ok')
    expect(confidenceLevel(1)).toBe('ok')
  })

  it('0.7~0.9 为提示', () => {
    expect(confidenceLevel(0.89)).toBe('warn')
    expect(confidenceLevel(0.8)).toBe('warn')
    expect(confidenceLevel(0.7)).toBe('warn')
  })

  it('<0.7 标红', () => {
    expect(confidenceLevel(0.69)).toBe('low')
    expect(confidenceLevel(0.55)).toBe('low')
    expect(confidenceLevel(0)).toBe('low')
  })

  it('缺失置信度不标红', () => {
    expect(confidenceLevel(null)).toBe('unknown')
    expect(confidenceLevel(undefined)).toBe('unknown')
    expect(confidencePercent(null)).toBe('未评分')
    expect(CONFIDENCE_TEXT.unknown).toBe('未评分')
  })

  it('百分比按整数显示', () => {
    expect(confidencePercent(0.95)).toBe('95%')
    expect(confidencePercent(0.7)).toBe('70%')
  })

  it('低置信条款要求人工核对', () => {
    const base = { clause_no: '1.1', article_no: 1, article_title: '第一条', text: '正文', page: 1 }
    expect(needsManualCheck({ ...base, confidence: 0.55 })).toBe(true)
    expect(needsManualCheck({ ...base, confidence: 0.7 })).toBe(false)
    expect(needsManualCheck(base)).toBe(false)
  })
})

describe('编号来源', () => {
  it('五种来源都有中文说法', () => {
    expect(sourceLabel('explicit')).toBe('显式编号')
    expect(sourceLabel('paren')).toBe('括号编号')
    expect(sourceLabel('arabic')).toBe('阿拉伯编号')
    expect(sourceLabel('decimal_mismatch')).toBe('编号与容器不符')
    expect(sourceLabel('implicit')).toBe('无编号段落')
  })

  it('未知来源原样显示，缺失给兜底', () => {
    expect(sourceLabel('new_kind')).toBe('new_kind')
    expect(sourceLabel(null)).toBe('未知来源')
  })
})

describe('告警文案', () => {
  it('条款级告警码翻成中文', () => {
    expect(clauseWarningLabel('SHORT_TEXT')).toBe('正文过短')
    expect(clauseWarningLabel('UNKNOWN_PAGE')).toBe('页码缺失')
    expect(clauseWarningLabel('OCR_DERIVED')).toBe('OCR 识别所得，请核对原文')
    expect(clauseWarningLabel('OTHER')).toBe('OTHER')
  })

  it('版本级告警拆成说明加细节', () => {
    expect(parseWarningLabel('CONTAINER_NO_REUSED:3->4')).toBe('容器号重复，已顺延：3->4')
    expect(parseWarningLabel('IMPLICIT_CLAUSE:0.1')).toBe('无编号段落被识别为条款：0.1')
    expect(parseWarningLabel('THIN_TEXT_PAGE')).toBe('文本层过薄的页')
    expect(parseWarningLabel('OCR_PAGE:1,2')).toBe('经 OCR 识别的扫描页：1,2')
    expect(parseWarningLabel('OCR_UNAVAILABLE')).toBe('OCR 不可用')
    expect(parseWarningLabel('NEW_CODE:x')).toBe('NEW_CODE：x')
  })
})

describe('校正标记', () => {
  it('reviewed_by 非空才算已校正', () => {
    const base = { clause_no: '1.1', article_no: 1, article_title: '第一条', text: '正文', page: 1 }
    expect(isReviewed(base)).toBe(false)
    expect(isReviewed({ ...base, reviewed_by: '' })).toBe(false)
    expect(isReviewed({ ...base, reviewed_by: '张三' })).toBe(true)
  })
})
