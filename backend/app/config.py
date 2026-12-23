"""运行配置。

模型接入地址与密钥通过环境变量注入，密钥字段在 .env.example 中保留空位，
由部署者填写，不提交仓库。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


class Settings(BaseSettings):
    """应用配置。字段与环境变量一一对应，前缀 SENTINEL_。"""

    model_config = SettingsConfigDict(
        env_prefix="SENTINEL_",
        env_file=str(ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 运行形态
    mode: Literal["lite", "full"] = "lite"
    host: str = "127.0.0.1"
    port: int = 8000
    log_level: str = "INFO"

    # 模型接入（OpenAI 兼容：OpenCode Console 默认 deepseek-v4.1-flash）
    # 密钥只从环境或 .env 注入，不在仓库中保存
    llm_base_url: str = "https://opencode.ai/inference/openai/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-v4.1-flash"
    llm_fallback_model: str = ""
    llm_timeout_seconds: float = 30.0
    llm_temperature: float = 1.0
    llm_max_tokens: int = 3000
    # OpenCode Go 推理入口要求 x-opencode-session；留空时进程内生成稳定值
    llm_session_id: str = ""
    llm_use_for_planner: bool = True
    llm_use_for_narrative: bool = True
    llm_use_for_verify: bool = False
    # agent loop 主开关与 Router 语义分类开关；rerank 为消融项默认关闭
    llm_use_for_agent: bool = True
    llm_use_for_router: bool = True
    llm_use_for_rerank: bool = False

    # Text2SQL 内部单轮调用：专用 single-shot，不继承主模型的隐式重试/降级
    text2sql_temperature: float = 0.0
    text2sql_send_temperature: bool = True
    text2sql_deadline_seconds: float = 25.0
    text2sql_max_attempts: int = 3

    # agent loop 护栏
    agent_max_iterations: int = 8
    agent_max_tool_calls: int = 16
    agent_tool_result_chars: int = 4000

    # 检索通道权重：向量路提供语义召回，但不得盖过稀疏路的精确信号。
    # 0.3 为实测值：权重 1.0 会让 tech_rag 的 CAMP 族 18 个 case 丢失（门禁拦截），
    # 0.1~0.4 区间相对基线零退步，0.3 时 biz_rag in-dist 证据覆盖 0.600 → 0.633。
    vector_rrf_weight: float = 0.3
    # 2026-12-22 业务检索优化：仅当候选池明确限定为卡片池（anomaly_case / evidence_doc，
    # 如 search_knowledge 传入 kinds）时启用卡片池融合配置；dev 对照里权重 1.0 对机制先例
    # MRR 反而下降、证据类型覆盖也无稳定增益，因此卡片池仍保持 0.3 的保守向量权重。
    vector_rrf_weight_cards: float = 0.3
    # 机制先例：同 metric 卡片融合分软提升（不硬过滤，保留跨指标同机制案例）。
    anomaly_metric_boost: float = 1.3
    # 证据类型定向：primary/secondary 实体类型融合分软提升（3,898 证据池按 query 指标路由）。
    evidence_type_boost_primary: float = 3.0
    evidence_type_boost_secondary: float = 1.5

    # 预算护栏
    max_drill_steps: int = 8
    max_plan_steps: int = 12
    token_budget: int = 120_000
    task_timeout_seconds: int = 120

    # 数据源：snapshot（快照）或 project_one（项目一实时 API）
    data_source: Literal["snapshot", "project_one"] = "snapshot"
    project_one_base_url: str = "http://127.0.0.1:8080"
    project_one_read_token: str = ""
    project_one_write_token: str = ""
    # 后台任务使用的项目一服务账号凭据；配置后优先于上面的静态 token
    project_one_agent_reader_username: str = ""
    project_one_agent_reader_password: str = ""
    project_one_agent_writer_username: str = ""
    project_one_agent_writer_password: str = ""
    project_one_service_token_ttl_seconds: int = 3000
    # 合成异常没有真实企业归属；full 模式写整改单时企业缺失则使用该演示值
    project_one_default_enterprise_id: int | None = None

    # 认证：未显式配置时跟随运行形态，full 默认开启，lite 保持本地免登录演示
    auth_required: bool | None = None
    # 与项目一 Sa-Token 默认 1 小时有效期对齐，避免会话还在但委托令牌已过期
    session_ttl_seconds: int = 3600
    session_cookie_name: str = "sentinel_session"
    session_cookie_secure: bool = False

    # 生产配置与接口安全
    environment: Literal["development", "production"] = "development"
    cors_origins: str = ""
    max_request_bytes: int = 25 * 1024 * 1024
    rate_limit_per_minute: int = 6000
    upload_rate_limit_per_minute: int = 600
    upload_max_pages: int = 200
    # 可选：例如 "clamdscan --no-summary"；配置后上传文件扫描失败即拒收
    upload_scan_command: str = ""
    sse_max_concurrent: int = 20
    retention_conversation_days: int = 90
    retention_report_days: int = 365
    retention_rejected_upload_days: int = 30

    # 本地合成合同演示授权。留空客户 ID 时合同工具拒绝访问；不是生产身份认证。
    contract_demo_tenant: str = "default"
    contract_demo_enterprise_ids: str = ""
    contract_demo_clearance: str = "内部"

    # 扫描件 OCR（上传链路）。没装 rapidocr-onnxruntime 时自动降级为拒收，不报错。
    ocr_enabled: bool = True
    ocr_dpi: int = 200
    ocr_min_score: float = 0.6
    ocr_max_pages: int = 20

    @property
    def llm_configured(self) -> bool:
        """模型密钥是否已配置。未配置时所有增强点自动降级为确定性实现。"""
        return bool(self.llm_api_key.strip())

    @property
    def auth_enabled(self) -> bool:
        if self.auth_required is not None:
            return self.auth_required
        return self.mode == "full"


def _load_settings() -> Settings:
    """Allow explicit runtime-only configuration for live tests without reading .env."""
    env_file = None if os.getenv("SENTINEL_DISABLE_DOTENV") == "1" else str(ENV_FILE)
    return Settings(_env_file=env_file)


settings = _load_settings()
