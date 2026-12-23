"""E2E 隔离后端启动器：真实 FastAPI 应用 + 临时 DB + 认证开启 + 桩模型/桩认证。

用法（由 e2e/run.mjs 调用）：
    E2E_RUN_DIR=... E2E_BACKEND_PORT=... python e2e/backend_server.py

所有运行数据（会话、审批台账、运行状态、checkpoint、认证会话、经验治理库、报告）
都落在 E2E_RUN_DIR 下；不触碰仓库 data/ 下的开发数据。冻结只读数据仍用 data/baseline_v2
与 corpus_v2。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

RUN_DIR = Path(os.environ["E2E_RUN_DIR"]).resolve()
RUN_DIR.mkdir(parents=True, exist_ok=True)

# 环境变量必须在导入 app.config 之前生效（config 在导入时实例化 Settings）
os.environ.setdefault("SENTINEL_DISABLE_DOTENV", "1")
os.environ.setdefault("SENTINEL_MODE", "lite")
os.environ.setdefault("SENTINEL_DATA_SOURCE", "snapshot")
os.environ.setdefault("SENTINEL_AUTH_REQUIRED", "true")
os.environ.setdefault("SENTINEL_LLM_API_KEY", "e2e-stub-key")
os.environ.setdefault("SENTINEL_LLM_MODEL", "e2e-stub")
os.environ.setdefault("SENTINEL_LLM_USE_FOR_AGENT", "true")
os.environ.setdefault("SENTINEL_LLM_USE_FOR_ROUTER", "true")
os.environ.setdefault("SENTINEL_LLM_TEMPERATURE", "0")
os.environ.setdefault("SENTINEL_LLM_MAX_TOKENS", "1200")
os.environ.setdefault("SENTINEL_EXPERIENCE_DB_PATH", str(RUN_DIR / "experience.sqlite"))
os.environ.setdefault("SENTINEL_EXPERIENCE_PACK_DIR", str(ROOT / "data" / "baseline_v2"))

from app.common import data_paths  # noqa: E402

# 在导入持有模块级路径对象的模块之前，把运行态路径切到临时目录
data_paths.AGENT_RUNS_DB_PATH = RUN_DIR / "agent_runs.sqlite"
data_paths.EXPERIENCE_DB_PATH = RUN_DIR / "experience.sqlite"

from app.actions import store as action_store  # noqa: E402
from app.agent import agentic_graph, run_state, session_registry  # noqa: E402
from app.agent.conversation import ConversationStore  # noqa: E402
from app.api import chat as chat_api  # noqa: E402
from app.config import settings  # noqa: E402
from app.report import store as report_store  # noqa: E402
from app.security import sessions  # noqa: E402

action_store.DB_PATH = RUN_DIR / "actions.db"
report_store.DB_PATH = RUN_DIR / "reports.db"
report_store.EXPORT_DIR = RUN_DIR / "report_exports"
sessions.DB_PATH = RUN_DIR / "auth_sessions.sqlite"
session_registry.DB_PATH = RUN_DIR / "agent_sessions.sqlite"
run_state.run_state_store.path = RUN_DIR / "agent_runs.sqlite"
agentic_graph.CHECKPOINT_PATH = RUN_DIR / "agent_checkpoints.sqlite"
agentic_graph.default_saver.cache_clear()
chat_api.set_store(ConversationStore(RUN_DIR / "conversations.sqlite"))

# 校验运行配置（环境变量已设置）
if not settings.auth_enabled:
    raise SystemExit("E2E backend requires auth_enabled=true")
if "127.0.0.1" not in settings.llm_base_url and "localhost" not in settings.llm_base_url:
    raise SystemExit("E2E backend refuses non-local LLM base url")

from app.main import app  # noqa: E402
import uvicorn  # noqa: E402


def main() -> None:
    host = os.environ.get("E2E_BACKEND_HOST", "127.0.0.1")
    port = int(os.environ.get("E2E_BACKEND_PORT", "8000"))
    print(f"e2e backend listening on {host}:{port} run_dir={RUN_DIR}", flush=True)
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
