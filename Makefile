# FactoryPulse AI: local developer commands (requires Docker and uv).
.PHONY: help up down db migrate seed reseed api test test-unit lint typecheck check stack logs streaming workers sim smoke

BACKEND := cd backend &&

help:            ## Show this help
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-12s %s\n", $$1, $$2}'

db:              ## Start PostgreSQL only
	docker compose up -d --wait postgres

migrate: db      ## Apply database migrations
	$(BACKEND) uv run alembic upgrade head

seed: migrate    ## Seed the small synthetic profile (fails if data exists)
	$(BACKEND) uv run fp-seed seed --profile small

reseed: migrate  ## Wipe tenant data and reseed (PROFILE=small|medium|large)
	$(BACKEND) uv run fp-seed seed --profile $(or $(PROFILE),small) --reset

api:             ## Run the API with auto-reload on http://localhost:8000
	$(BACKEND) uv run uvicorn --factory factorypulse.api.app:app_factory --reload --port 8000

up: seed api     ## db + migrate + seed + run API

stack:           ## Run everything in containers: postgres, emulators, api, streaming workers
	docker compose up -d --build

streaming:       ## Start the Event Hubs emulator + Azurite (about 20 s to become ready)
	docker compose up -d azurite eventhubs

workers: streaming  ## Run all streaming workers in one local process (Ctrl-C to stop)
	$(BACKEND) uv run fp-worker all

sim:             ## Stream healthy telemetry in real time (SCENARIO=mixed DURATION=3600 SPEED=1 to vary)
	$(BACKEND) uv run fp-sim run --scenario $(or $(SCENARIO),healthy) --duration $(or $(DURATION),3600) --speed $(or $(SPEED),1)

smoke:           ## 3-minute live fault scenario (needs `make workers` running in another terminal)
	$(BACKEND) uv run fp-sim run --scenario-file ../deploy/local/scenarios/smoke.yaml --duration 200

down:            ## Stop containers (keeps data volume)
	docker compose down

logs:            ## Tail container logs
	docker compose logs -f

test: db         ## Run all backend tests (streaming e2e runs when the emulator is up: make streaming)
	$(BACKEND) uv run pytest

test-unit:       ## Run unit tests only (no database)
	$(BACKEND) uv run pytest tests/unit

lint:            ## Ruff lint + format check
	$(BACKEND) uv run ruff check src tests migrations && uv run ruff format --check src tests migrations

typecheck:       ## mypy (strict)
	$(BACKEND) uv run mypy

check: lint typecheck test  ## Everything CI runs
