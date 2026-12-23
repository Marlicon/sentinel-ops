"""可选语义 rerank：本地交叉编码器或 LLM 重排，不改变候选集合大小。

- 本地交叉编码器依赖 fastembed 的 ``TextCrossEncoder``（fastembed>=0.10 才有）；
  模型没有缓存或初始化失败时抛 ``RerankUnavailable``，由检索层退回词面 rerank，
  并把降级原因写入 metadata；
- LLM 模式复用现有 OpenAI 兼容客户端（feature=rerank），未配置密钥/开关关闭/
  调用失败/输出不合法时同样返回 None，由调用方回退。两条语义路径都只在
  ``rerank_mode=cross_encoder|llm`` 显式开启时被调用，默认链路仍为本地 lexical。
"""

from __future__ import annotations

import json
import os
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CROSS_ENCODER_MODEL = "BAAI/bge-reranker-v2-m3-int8"
_DEFAULT_CACHE_DIR = ROOT / "corpus" / "index" / "fastembed"
_LLM_SYSTEM = """你是合同与制度检索的语义重排器。根据用户问题，对候选块按“能直接支持回答”的程度从高到低排序。
只能使用输入中的候选编号，不要新增候选，不要回答问题；只输出 JSON：{"ranking":[候选编号,...]}。
没有相关候选时输出 {"ranking":[]}。"""
_LLM_MAX_DOC_CHARS = 700


class RerankUnavailable(Exception):
    """本地交叉编码器不可用（依赖/模型/推理失败）。"""


def cross_encoder_model_name() -> str:
    return os.getenv("SENTINEL_RERANK_MODEL", DEFAULT_CROSS_ENCODER_MODEL)


def cross_encoder_cache_dir() -> str:
    return os.getenv("SENTINEL_RERANK_CACHE_DIR", str(_DEFAULT_CACHE_DIR))


@lru_cache(maxsize=2)
def _load_cross_encoder(model_name: str, cache_dir: str):
    try:
        from fastembed.rerank.cross_encoder import TextCrossEncoder
    except Exception as exc:  # ImportError / older fastembed
        raise RerankUnavailable(
            "本地交叉编码器依赖缺失：需要 fastembed>=0.10（TextCrossEncoder）"
        ) from exc
    try:
        return TextCrossEncoder(
            model_name=model_name,
            cache_dir=cache_dir,
            threads=int(os.getenv("SENTINEL_RERANK_THREADS", "2")),
        )
    except Exception as exc:  # model not cached, download failed, unsupported name
        raise RerankUnavailable(
            f"本地交叉编码器不可用：{type(exc).__name__}: {str(exc)[:200]}"
        ) from exc


def cross_encoder_scores(query: str, documents: list[str]) -> list[float]:
    """返回与 documents 等长的相关性分数（越大越相关）。"""
    if not documents:
        return []
    try:
        model = _load_cross_encoder(cross_encoder_model_name(), cross_encoder_cache_dir())
        raw = model.rerank(query, documents, batch_size=16)
        scores = [float(score) for score in raw]
    except RerankUnavailable:
        raise
    except Exception as exc:  # 推理/模型异常一律显式降级
        raise RerankUnavailable(
            f"本地交叉编码器推理失败：{type(exc).__name__}: {str(exc)[:200]}"
        ) from exc
    if len(scores) != len(documents):
        raise RerankUnavailable("本地交叉编码器返回分数数量与候选数不一致")
    return scores


def llm_rerank(
    query: str,
    candidates: list[dict[str, Any]],
    *,
    max_candidates: int = 20,
    model_fn: Any | None = None,
) -> tuple[dict[str, float] | None, dict[str, Any]]:
    """用 LLM 给候选排序；返回 ({chunk_id: 排名分}, metadata)，失败返回 (None, meta)。

    排名分只用名次（越大越好，1.0 为第一），不把模型的绝对概率当校准分。
    """
    if not candidates:
        return {}, {"status": "applied", "candidates": 0, "tokens": 0, "latency_ms": 0}
    pool = candidates[:max_candidates]
    payload = []
    for index, candidate in enumerate(pool, start=1):
        text = str(candidate.get("text") or candidate.get("body") or "")[:_LLM_MAX_DOC_CHARS]
        payload.append(
            {
                "n": index,
                "title": str(candidate.get("title") or "")[:120],
                "text": text,
            }
        )
    user = json.dumps({"query": query, "candidates": payload}, ensure_ascii=False)
    started = time.perf_counter()
    if model_fn is not None:
        try:
            response = model_fn(_LLM_SYSTEM, user)
        except Exception as exc:  # noqa: BLE001
            return None, {
                "status": "skipped", "reason": f"llm_error: {type(exc).__name__}",
                "latency_ms": int((time.perf_counter() - started) * 1000),
            }
    else:
        from app.llm.client import chat_or_none

        response = chat_or_none(
            _LLM_SYSTEM, user, feature="rerank", json_mode=True, max_tokens=500
        )
    latency_ms = int((time.perf_counter() - started) * 1000)
    if response is None:
        return None, {
            "status": "skipped", "reason": "llm_not_configured_or_disabled",
            "latency_ms": latency_ms,
        }
    text = getattr(response, "text", "")
    tokens = int(getattr(response, "prompt_tokens", 0) or 0) + int(
        getattr(response, "completion_tokens", 0) or 0
    )
    try:
        start, end = text.find("{"), text.rfind("}")
        data = json.loads(text[start : end + 1]) if start >= 0 and end > start else {}
    except (ValueError, TypeError):
        data = {}
    ranking = data.get("ranking") if isinstance(data, dict) else None
    if not isinstance(ranking, list):
        return None, {
            "status": "fallback_lexical", "reason": "invalid_model_json",
            "latency_ms": latency_ms, "tokens": tokens,
            "model": getattr(response, "model", None),
        }
    ordered: list[int] = []
    for value in ranking:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if 1 <= number <= len(pool) and number not in ordered:
            ordered.append(number)
    if not ordered:
        return None, {
            "status": "fallback_lexical", "reason": "empty_or_invalid_ranking",
            "latency_ms": latency_ms, "tokens": tokens,
            "model": getattr(response, "model", None),
        }
    # rank 1 → 1.0；未返回的候选保留在末尾
    n = len(ordered)
    scores = {pool[number - 1]["chunk_id"]: 1.0 - (rank / (n + 1)) for rank, number in enumerate(ordered)}
    for candidate in pool:
        scores.setdefault(candidate["chunk_id"], 0.0)
    return scores, {
        "status": "applied",
        "model": getattr(response, "model", None),
        "latency_ms": latency_ms,
        "tokens": tokens,
        "candidates": len(pool),
        "returned": len(ordered),
    }
