# CLAUDE.md

Guidance for Claude Code when working in this repository (`ai-security-monitor` / AetherGuard).

---

## 1. Mandatory Project Directives

- **Worldwide AI Ecosystem Focus Only (No Security/CVE Focus)**: Do **NOT** focus on cybersecurity, vulnerabilities, CVEs, exploits, or threat intelligence unless the user explicitly asks. Prioritize:
  1. Trending GitHub repositories & open-source AI agent/automation frameworks
  2. Developer tools & inference runtimes (`vLLM`, `Ollama`, `SGLang`, `llama.cpp`)
  3. Top AI research papers & breakthroughs (arXiv, reasoning, multimodal, test-time compute)
  4. Frontier AI models (open-weights & proprietary releases)
  5. Global sovereign AI, robotics, chips, and regional ecosystems
- **14-Day Freshness Law**: All ingested, surfaced, or reported intelligence must be fresh (`max_ingest_age_days = 14`). Never ingest or surface archive dumps older than 14 days.
- **100% Free & Zero-Cost Architecture ($0/Month Law)**: Never introduce paid APIs, commercial SaaS dependencies, or recurring billing. Use permissive OSS licenses (Apache 2.0, MIT, BSD, CC0), local heuristics/SLMs (Ollama / `llama.cpp`), free public feeds/RPCs, and local SQLite (`data/monitor.db`).
- **No Autonomous PR Merging**: Never run `gh pr merge`. Leave PRs open with the PR URL and a clear diff summary for human review and merge.
- **Mandatory Time Estimate**: Always start every response with `⏱️ **Estimated Time**: ~X minutes`.

---

## 2. System Reality & Architecture

Single SQLite database (`data/monitor.db` with WAL mode, `PRAGMA foreign_keys=ON`, FTS5, and `sqlite-vec`) running on a single Render 1 GB persistent disk ([render.yaml](render.yaml)).

### Code Layout (`src/ai_security_monitor/`)

- `domain/` — Core entities (`Entry`, `Source`, `Analysis`, `CouncilReview`, `Claim`), exceptions, and repository ABCs.
- `application/services/` — Business orchestration:
  - `monitor_service.py` — Feed sweep, deduplication, and ingestion pipeline.
  - `scheduler_service.py` — Background sweep, 5-hour gazette/newspaper compiler, and SQLite backup loop.
  - `llm_budget_service.py` — Database-backed daily LLM spend cap (`llm_receipts` / `llm_budgets`).
  - `cluster_graph_service.py`, `deep_analysis_service.py`, `council_service.py`, `translation_service.py`, `vault_feedback_service.py`.
- `infrastructure/` —
  - `database/` — `connection.py` (lazy engine + WAL + `foreign_keys=ON`), `models.py`, `repositories.py`, `unit_of_work.py`, and `migrations/` (Alembic).
  - `fetchers/` — RSS/Atom, GitHub Trending & Org, Hugging Face, ModelScope, arXiv, Hacker News, X/Twitter (`fetcher_registry`).
  - `analyzers/` — `heuristic_analyzer.py`, `blast_radius_analyzer.py`, `llm_analyzer.py`.
  - `delivery/` — Telegram and Email delivery adapters.
- `presentation/` —
  - `api/` — FastAPI app (`main.py`), rate limiter (`limiter.py`), and routers under `routers/` (`entries.py`, `reels.py`, `sources.py`, `stats.py`, `clusters.py`, `newspaper.py`, `vault.py`, `translation.py`, `backup.py`, `triage.py`, etc.).
  - `cli/main.py` — Typer CLI (`aetherguard` / `ai-security-monitor`).
- `web/` — Static PWA frontend mounted at `/` (`index.html`, `reels.html`, `js/reels.js`, `sw.js`, `manifest.json`).
- `config/` — `settings.py` (Pydantic settings) and `sources.yaml` (feed registry).

---

## 3. Essential Commands (`uv`)

```bash
# Run web server & API (port 8080 per .env)
uv run uvicorn ai_security_monitor.presentation.api.main:app --host 0.0.0.0 --port 8080

# Lint & static type checking
uv run ruff check .
uv run mypy src/ai_security_monitor/

# Run targeted fast tests
uv run pytest tests/unit/test_reels.py tests/unit/test_pwa.py tests/test_unprotected_endpoints_and_budget.py -q

# Run full test suite
uv run pytest

# Verify single linear Alembic migration head
uv run alembic heads
uv run alembic upgrade head

# Scan staged changes for secrets before commit/push
gitleaks protect --staged
```

---

## 4. Engineering & Safety Guardrails

- **Test DB Isolation**: Root `conftest.py` isolates `DATA_DIR` before app imports. Never write tests that mutate `data/monitor.db` or track runtime artifacts (`data/newspapers/`, `data/briefs/`, `data/digests/`) in git.
- **Alembic Migrations**: Keep a strictly linear migration chain (`uv run alembic heads` must output exactly one head). Never edit an already-applied revision.
- **Auth & Cost Protection**: Mutating or LLM/file-writing `POST` endpoints must use `Depends(require_admin_auth)` (`core/auth.py`). `LLMAnalyzer` checks `LLMBudgetService` and degrades cleanly to `HeuristicAnalyzer` when budget is exhausted.
- **HTTP Fetch & Validator Hygiene**: Non-2xx and HTML landing pages on feed endpoints are failures, not 0-entry successes. HTTP `304 Not Modified` on a source with 0 stored entries must discard stale ETag/`Last-Modified` validators and refetch.
- **PWA Cache Discipline**: Whenever `web/reels.html`, `web/js/reels.js`, or `web/index.html` changes, bump `CACHE_NAME` in `web/sw.js` (currently `aetherguard-pwa-v7`), keep cache-busted script query params in sync, and update `tests/unit/test_pwa.py`.
