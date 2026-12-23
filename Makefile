# SentinelOps 工程命令
#
# lite：无 Docker、无项目一，只用本地数据包（默认演示方式；需要按 docs/DATA.md 准备大文件资产）
# full：项目一（Docker Compose）+ 本项目全栈

BACKEND := backend
FRONTEND := frontend
PY := python

.PHONY: help install install-backend install-frontend fetch-data lite dev-backend dev-frontend \
        test test-backend test-frontend e2e lint typecheck build full full-down clean

help:
	@echo "install          安装前后端依赖"
	@echo "fetch-data       从 DATA_RELEASE_BASE 下载公开数据资产（见 docs/DATA.md）"
	@echo "lite             启动后端服务（lite 模式，端口 8000）"
	@echo "dev-frontend     启动前端开发服务器（端口 5173）"
	@echo "test             跑前后端测试"
	@echo "e2e              跑核心浏览器 E2E（需先准备数据资产；e2e 目录 npm install）"
	@echo "lint             后端 ruff 检查"
	@echo "typecheck        前端类型检查"
	@echo "build            构建前端产物"
	@echo "full             启动项目一容器 + 本项目全栈"
	@echo "full-down        停止 full 栈"

install: install-backend install-frontend

install-backend:
	cd $(BACKEND) && $(PY) -m pip install -e ".[dev]"

install-frontend:
	cd $(FRONTEND) && npm ci

fetch-data:
	@test -n "$(DATA_RELEASE_BASE)" || (echo "请设置 DATA_RELEASE_BASE=Release资产URL或本地目录"; exit 1)
	$(PY) -X utf8 scripts/fetch_public_data.py --base-url "$(DATA_RELEASE_BASE)"

lite:
	cd $(BACKEND) && $(PY) -m app.main

dev-backend: lite

dev-frontend:
	cd $(FRONTEND) && npm run dev

test: test-backend test-frontend

test-backend:
	cd $(BACKEND) && $(PY) -m pytest -q

test-frontend:
	cd $(FRONTEND) && npm run test -- --run

e2e:
	cd e2e && npm test

lint:
	cd $(BACKEND) && $(PY) -m ruff check app tests

typecheck:
	cd $(FRONTEND) && npm run typecheck

build:
	cd $(FRONTEND) && npm run build

# 项目一 compose 自带 name: enterprise-ops-platform，其默认网络即 enterprise-ops-platform_default。
ifeq ($(OS),Windows_NT)
PROJECT_ONE_UP := powershell -NoProfile -ExecutionPolicy Bypass -File scripts/project-one-compose.ps1 up
PROJECT_ONE_DOWN := powershell -NoProfile -ExecutionPolicy Bypass -File scripts/project-one-compose.ps1 down
else
PROJECT_ONE_COMPOSE := ../../项目一/docker-compose.yml
PROJECT_ONE_UP := docker compose -f $(PROJECT_ONE_COMPOSE) up -d
PROJECT_ONE_DOWN := docker compose -f $(PROJECT_ONE_COMPOSE) down
endif

full:
ifeq ($(OS),Windows_NT)
	@powershell -NoProfile -Command "if (-not (Test-Path .env)) { Write-Error 'Missing .env; copy .env.example to .env'; exit 1 }"
else
	@test -f .env || (echo "缺少 .env，请先 cp .env.example .env 并填写"; exit 1)
endif
	$(PROJECT_ONE_UP)
	docker compose -f docker/docker-compose.yml up -d --build

full-down:
	docker compose -f docker/docker-compose.yml down
	$(PROJECT_ONE_DOWN)

clean:
	cd $(BACKEND) && rm -rf .pytest_cache .ruff_cache
	cd $(FRONTEND) && rm -rf dist node_modules/.vite
