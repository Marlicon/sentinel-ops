"""E2E 认证桩：模拟项目一 /api/v1/auth/login（仅用于浏览器 E2E，不替代真实项目一）。

与项目一 demo 账号同口径：
- demo_ops_admin / ops_admin / ops_admin_2 -> OPS_ADMIN
- demo_manager -> CUSTOMER_MANAGER
- demo_enterprise_admin -> ENTERPRISE_ADMIN
- demo_service_agent -> SERVICE_AGENT
口令统一 demo-only。
"""
from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USERS = {
    "demo_ops_admin": {"userId": "u-ops", "displayName": "平台运营演示", "enterpriseId": None, "roles": ["OPS_ADMIN"]},
    "ops_admin": {"userId": "u-ops-1", "displayName": "平台运营", "enterpriseId": None, "roles": ["OPS_ADMIN"]},
    "ops_admin_2": {"userId": "u-ops-2", "displayName": "平台运营二号", "enterpriseId": None, "roles": ["OPS_ADMIN"]},
    "demo_manager": {"userId": "u-manager", "displayName": "客户经理演示", "enterpriseId": 1, "roles": ["CUSTOMER_MANAGER"]},
    "demo_enterprise_admin": {"userId": "u-ent", "displayName": "企业管理员演示", "enterpriseId": 1, "roles": ["ENTERPRISE_ADMIN"]},
    "demo_service_agent": {"userId": "u-agent", "displayName": "客服专员演示", "enterpriseId": 1, "roles": ["SERVICE_AGENT"]},
}
PASSWORDS = {name: "demo-only" for name in USERS}


class Handler(BaseHTTPRequestHandler):
    server_version = "MockProjectOne/1.0"

    def log_message(self, fmt, *args):  # noqa: A003 - quiet
        return

    def _json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        if self.path.rstrip("/") in {"/actuator/health", "/health"}:
            self._json(200, {"status": "UP"})
            return
        self._json(404, {"error": "not_found"})

    def do_POST(self):  # noqa: N802
        if self.path.rstrip("/") != "/api/v1/auth/login":
            self._json(404, {"error": "not_found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json(400, {"error": "bad_json"})
            return
        username = str(body.get("username") or "")
        password = str(body.get("password") or "")
        user = USERS.get(username)
        if not user or PASSWORDS.get(username) != password:
            self._json(401, {"error": "invalid_credentials"})
            return
        self._json(200, {
            "data": {
                **user,
                "token": f"mock-project-one-token-{username}",
            },
            "trace_id": "mock-auth-trace",
        })


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18081)
    args = ap.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"mock_project_one listening on 127.0.0.1:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
