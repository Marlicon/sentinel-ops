"""API 路由。"""

from fastapi import APIRouter

from app.api.action import router as action_router
from app.api.auth import router as auth_router
from app.api.chat import router as chat_router
from app.api.contracts import router as contracts_router
from app.api.dashboard import router as dashboard_router
from app.api.eval import router as eval_router
from app.api.experience import router as experience_router
from app.api.governance import router as governance_router
from app.api.harness import router as harness_router
from app.api.health import router as health_router
from app.api.knowledge import router as knowledge_router
from app.api.llm import router as llm_router
from app.api.rectification import router as rectification_router
from app.api.reports import router as reports_router
from app.api.route import router as route_router
from app.api.tasks import router as tasks_router
from app.api.tools import router as tools_router

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(health_router)
api_router.include_router(auth_router)
api_router.include_router(route_router)
api_router.include_router(chat_router)
api_router.include_router(contracts_router)
api_router.include_router(dashboard_router)
api_router.include_router(tasks_router)
api_router.include_router(governance_router)
api_router.include_router(llm_router)
api_router.include_router(action_router)
api_router.include_router(rectification_router)
api_router.include_router(reports_router)
api_router.include_router(knowledge_router)
api_router.include_router(harness_router)
api_router.include_router(eval_router)
api_router.include_router(experience_router)
api_router.include_router(tools_router)
