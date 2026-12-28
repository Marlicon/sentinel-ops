"""E2E 确定性模型桩（OpenAI 兼容 /v1/chat/completions）。

只用于浏览器 E2E：在真实后端、真实 LangGraph、真实 SSE/审批链路外面替换模型输出。
流程固定为：
  1) Router（非流式）→ task_type=diagnose；
  2) Agent 第 1 轮（流式）→ fetch_evidence_doc(<真实证据 ref>)；
  3) Agent 第 2 轮（流式）→ create_ticket_draft(FrozenPlan，引用上一步 ref)；
  4) Agent 第 3 轮（流式）→ 纯文本结论（等待人工批准）。

这样 E2 测的是后端编排、证据引用校验、SSE、interrupt/checkpoint、审批与幂等台账，
而不是模型能力；模型调用边界仍走真实 HTTP（OpenAI SDK → 本桩）。
"""
from __future__ import annotations

import argparse
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SCENARIOS = {
    "approve": {
        "case_id": "CASE-208",
        "evidence_ref": "service_ticket#TK-010920",
        "root_cause_label": "ONBOARDING_WAVE",
    },
    "reject": {
        "case_id": "CASE-209",
        "evidence_ref": "service_ticket#TK-009469",
        "root_cause_label": "ONBOARDING_WAVE",
    },
}


def _now() -> int:
    return int(time.time())


def _chunk(delta: dict, finish_reason=None) -> dict:
    return {
        "id": "chatcmpl-e2e-stub",
        "object": "chat.completion.chunk",
        "created": _now(),
        "model": "e2e-stub",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


def _sse(events: list[dict]) -> bytes:
    parts = [f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events]
    parts.append("data: [DONE]\n\n")
    return "".join(parts).encode("utf-8")


def _message_text(messages: list[dict]) -> str:
    chunks: list[str] = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            chunks.append(c)
        elif isinstance(c, list):
            for item in c:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    chunks.append(item["text"])
    return "\n".join(chunks)


def _scenario(messages: list[dict]) -> str:
    text = _message_text(messages)
    return "reject" if ("E2E-REJECT" in text or "拒绝用例" in text) else "approve"


def plan_for(scenario: str) -> dict:
    sc = SCENARIOS[scenario]
    return {
        "case_id": sc["case_id"],
        "root_cause_label": sc["root_cause_label"],
        "owner_role": "service-ops",
        "sop_ref": "SOP-ONBOARDING",
        "actions": ["ACT_ONBOARDING_ENGINEER_ASSIST"],
        "evidence_refs": [sc["evidence_ref"]],
        "impact": {"category": "IOT"},
        "digest": "",
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "MockLLM/1.0"
    log_path: Path | None = None

    def log_message(self, fmt, *args):  # noqa: A003 - quiet
        return

    def _log(self, entry: dict) -> None:
        if self.log_path is None:
            return
        try:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _sse_response(self, events: list[dict]) -> None:
        raw = _sse(events)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        if self.path.rstrip("/") in {"/health", "/v1/health"}:
            self._json(200, {"status": "ok"})
            return
        self._json(404, {"error": "not_found"})

    def do_POST(self):  # noqa: N802
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._json(404, {"error": "not_found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json(400, {"error": "bad_json"})
            return
        messages = body.get("messages") or []
        stream = bool(body.get("stream"))
        tools = body.get("tools") or []
        model = str(body.get("model") or "e2e-stub")
        text = _message_text(messages)
        is_router = (not tools) and ("任务路由器" in text or "任务路由" in text)
        scenario = _scenario(messages)
        tool_messages = [m for m in messages if m.get("role") == "tool"]
        self._log({
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "stream": stream,
            "is_router": is_router,
            "tools": len(tools),
            "tool_messages": len(tool_messages),
            "scenario": scenario,
            "request_marker": "E2E-REJECT" if "E2E-REJECT" in text else ("E2E-APPROVE" if "E2E-APPROVE" in text else ""),
        })

        if is_router:
            task = "diagnose" if ("诊断" in text or "整改" in text or "E2E-" in text) else "query"
            content = json.dumps({
                "task_type": task,
                "complexity": "single",
                "confidence": 0.96,
                "reason": "E2E 确定性路由",
            }, ensure_ascii=False)
            self._json(200, {
                "id": "chatcmpl-e2e-router",
                "object": "chat.completion",
                "created": _now(),
                "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 20, "total_tokens": 40},
            })
            return

        sc = SCENARIOS[scenario]
        # 流式 agent：按 tool 结果数量推进（真实后端每调用一次工具就回传 role=tool）
        if len(tool_messages) == 0:
            name = "fetch_evidence_doc"
            args = json.dumps({"ref": sc["evidence_ref"]}, ensure_ascii=False)
            call_id = f"call_e2e_{scenario}_1"
        elif len(tool_messages) == 1:
            name = "create_ticket_draft"
            args = json.dumps({
                "plan": plan_for(scenario),
                "case_id": sc["case_id"],
                "idempotency_key": f"e2e-{scenario}-draft",
            }, ensure_ascii=False)
            call_id = f"call_e2e_{scenario}_2"
        else:
            content = "根因：ONBOARDING_WAVE。已生成整改草案，等待人工批准。"
            if stream:
                events = [
                    _chunk({"role": "assistant", "content": content}),
                    _chunk({}, "stop"),
                ]
                self._sse_response(events)
            else:
                self._json(200, {
                    "id": "chatcmpl-e2e-final", "object": "chat.completion", "created": _now(), "model": model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 15, "total_tokens": 45},
                })
            return

        if stream:
            events = [
                _chunk({"role": "assistant", "content": None, "tool_calls": [{
                    "index": 0, "id": call_id, "type": "function",
                    "function": {"name": name, "arguments": args},
                }]}),
                _chunk({}, "tool_calls"),
            ]
            self._sse_response(events)
            return
        self._json(200, {
            "id": "chatcmpl-e2e-tool", "object": "chat.completion", "created": _now(), "model": model,
            "choices": [{"index": 0, "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}],
            }, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 20, "total_tokens": 50},
        })


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18082)
    ap.add_argument("--log", default=os.environ.get("E2E_LLM_LOG", ""))
    args = ap.parse_args()
    if args.log:
        Handler.log_path = Path(args.log)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"mock_llm listening on 127.0.0.1:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
