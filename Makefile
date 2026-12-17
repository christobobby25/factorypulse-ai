# FactoryPulse AI: local developer commands (requires Docker and uv).
.PHONY: help up down db migrate seed reseed api test test-unit lint typecheck check stack logs streaming workers sim smoke \
	agents demo web web-check e2e openapi infra-check bench-db bench-up bench-down bench-queries bench-load bench-locust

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

agents:          ## Run the agent worker and action executor locally (Ctrl-C to stop; playbook model by default)
	$(BACKEND) (uv run fp-worker agent & uv run fp-worker executor & wait)

demo:            ## Raise a fresh overheating incident on the demo line (KIND=overheating|abnormal_vibration|...)
	$(BACKEND) uv run fp-demo incident --kind $(or $(KIND),overheating)

web:             ## Run the web app with hot reload on http://localhost:5173 (proxies /api to :8000)
	cd frontend && npm install --no-audit --no-fund && npm run dev

web-check:       ## Web app: typecheck, unit tests, build, and check the generated API types are current
	$(BACKEND) uv run fp-openapi --check
	cd frontend && npm run typecheck && npm test && npm run build && npm run gen:api && git diff --exit-code src/api/schema.d.ts

e2e:             ## Playwright end-to-end demo flow (needs the stack: docker compose up -d)
	cd frontend && npx playwright install chromium && npm run e2e

DEMO_WORKERS := stream-processor ts-sink correlator agent-worker executor sim-runner mcp-server

# The container stack keeps its dev signing key and demo identities in the `devstate` volume, so it is seeded from
# inside the api container: a host-side `make seed` writes them to backend/.dev, which the containers do not see.
SEED_IN_STACK := docker compose run --rm --no-deps api fp-seed seed

stack-seed:      ## Seed the container stack (first run): demo tenants, and the identities its sign-in page offers
	$(SEED_IN_STACK) --profile $(or $(PROFILE),small)

demo-reset:      ## Clean demo state for the container stack: stop the workers, reseed, start them again
	docker compose stop $(DEMO_WORKERS)
	$(SEED_IN_STACK) --profile small --reset
	docker compose start $(DEMO_WORKERS)

walkthrough: demo-reset  ## Record the demo walkthrough (docs/demo-script.md): video + README screenshots
	cd frontend && npx playwright install chromium \
		&& FP_WALKTHROUGH_SHOTS=../docs/images npx playwright test -c playwright.walkthrough.config.ts
	mkdir -p docs/media && docker run --rm -v "$(CURDIR):/w" -w /w linuxserver/ffmpeg:latest -y -loglevel error \
		-i "$$(ls frontend/walkthrough/out/*/video.webm | head -1)" -c:v libx264 -crf 26 -preset slow \
		-pix_fmt yuv420p -movflags +faststart -an docs/media/walkthrough.mp4
	@ls -lh docs/media/walkthrough.mp4

openapi:         ## Regenerate contracts/openapi.json and the web app's API types
	$(BACKEND) uv run fp-openapi
	cd frontend && npm run gen:api

infra-check:     ## Terraform fmt/validate, tflint and Checkov in Docker (never touches Azure)
	infra/scripts/check.sh

check: lint typecheck test web-check  ## Everything CI runs (except e2e and infra-check)

# ---- Benchmarks (M10, docs/benchmarks.md): a separate database, factorypulse_bench, with the large profile.
BENCH_ENV := FP_DATABASE_URL=postgresql+psycopg://fp_app_login:fp_app_dev@localhost:5432/factorypulse_bench \
	FP_DATABASE_OWNER_URL=postgresql+psycopg://fp_owner:fp_owner_dev@localhost:5432/factorypulse_bench \
	FP_WORKER_DATABASE_URL=postgresql+psycopg://fp_worker_login:fp_worker_dev@localhost:5432/factorypulse_bench \
	FP_DEV_STATE_DIR=.dev/bench
BENCH_COMPOSE := docker compose -f docker-compose.yml -f bench/compose.bench.yml
LOCUST_ARGS ?= -u 100 -r 10 -t 5m

bench-db: db     ## Benchmark DB: large profile (5,000 machines) + 17 h of history at 30 s (51M readings)
	docker compose exec -T postgres psql -U fp_owner -d postgres \
		-c "DROP DATABASE IF EXISTS factorypulse_bench WITH (FORCE)" -c "CREATE DATABASE factorypulse_bench"
	$(BACKEND) $(BENCH_ENV) uv run alembic upgrade head
	$(BACKEND) $(BENCH_ENV) uv run fp-seed seed --profile large
	$(BACKEND) $(BENCH_ENV) uv run fp-sim backfill --hours $(or $(HOURS),17) --interval 30

bench-up:        ## Switch the container stack to the benchmark DB
	$(BENCH_COMPOSE) up -d --wait migrate api stream-processor ts-sink correlator agent-worker executor mcp-server sim-runner

bench-down:      ## Switch the container stack back to the demo DB
	docker compose up -d --wait migrate api stream-processor ts-sink correlator agent-worker executor mcp-server sim-runner

bench-queries:   ## Time-series query latency on the backfilled store
	$(BACKEND) $(BENCH_ENV) uv run fp-bench queries --iterations $(or $(ITERATIONS),200) $(if $(END),--end $(END))

bench-load:      ## 5,000 msg/s ingestion, detection and agent latency (needs bench-up; DURATION=2700)
	bench/load.sh

bench-locust:    ## Locust: 100 concurrent users on the benchmark DB (needs bench-up)
	uvx --from locust locust -f bench/locustfile.py --headless $(LOCUST_ARGS) --host http://localhost:8000 \
		--csv bench/results/$$(date -u +%Y-%m-%d)-locust --html bench/results/$$(date -u +%Y-%m-%d)-locust.html
