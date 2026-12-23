"""运行配置自检：full/production 组合不满足安全基线时拒绝启动。"""

from __future__ import annotations

from app.config import Settings, settings


def validate_runtime_settings(config: Settings | None = None) -> None:
    current = config or settings
    errors: list[str] = []
    if current.mode == "full":
        if current.data_source != "project_one":
            errors.append("full 模式必须设置 SENTINEL_DATA_SOURCE=project_one")
        if not current.auth_enabled:
            errors.append("full 模式必须开启认证")
    if current.environment == "production":
        if not current.auth_enabled:
            errors.append("production 必须开启认证")
        if not current.session_cookie_secure:
            errors.append("production 必须设置 SENTINEL_SESSION_COOKIE_SECURE=true")
        if current.mode != "full":
            errors.append("production 必须使用 full 模式")
        if current.data_source != "project_one":
            errors.append("production 必须使用 project_one 数据源")
        if current.cors_origins.strip() == "*":
            errors.append("production 不允许 CORS 通配来源")
    if errors:
        raise RuntimeError("运行配置自检失败：" + "；".join(errors))
