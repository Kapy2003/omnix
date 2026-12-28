# Omnix — Cloud-Based Online Examination System

Secure online examination platform built with **FastAPI**, **SQLAlchemy** (SQLite locally / PostgreSQL via `DATABASE_URL` in production), and a zero-build **vanilla HTML/CSS/JS** frontend.

## Features

- **Role-based authentication (`admin` / `student`)**
  - Seeded initial admin via environment variables; student self-registration strictly locks `role` to `student`.
  - `scrypt` password & access-code hashing (`hmac.compare_digest`), HMAC-SHA256 signed `HttpOnly` session cookies, `SameSite=Lax`, and `Secure` flag in production.
  - Per-session CSRF token validation (`X-CSRF-Token`) + same-origin check on state-changing requests.
  - Single active session enforcement (a new login invalidates the previous session cookie).
  - Sliding-window rate limiting on login, registration, and exam access-code checks.
- **Question Bank management**
  - Supports `single_choice`, `multi_choice`, and `true_false` questions with subject, topic tags, difficulty (`easy` / `medium` / `hard`), marks, negative marks, and explanations.
  - Search/filter by text, subject, difficulty, and type.
  - Bulk JSON/CSV import and JSON export.
- **Exam composition & delivery**
  - Manual question selection and/or random pool draw rules by subject, difficulty, and tag (pool rules only draw from *unpicked* questions not already manually selected, preventing duplicates).
  - Per-student question and option shuffling (`true_false` options remain ordered).
  - Question snapshot saved per attempt so bank edits/deletions never corrupt active or past attempts; correct answers and explanations are stripped from active student payloads.
  - Optional schedule window (`starts_at` / `ends_at`), hashed exam access code, negative marking, and `max_attempts` cap.
- **Timed exams, autosave & auto-submission**
  - Server-authoritative UTC deadline (`min(started_at + duration_minutes, ends_at)`).
  - Per-selection answer autosave (`PUT /api/attempts/{id}/answers`) with refresh/crash resume.
  - Client countdown anchored to `server_now` / `remaining_seconds` via `performance.now()`.
  - Dual auto-submission: lazy finalization (`finalize_if_expired`) on any attempt read/write **plus** an asyncio background reaper (`_auto_submit_reaper`) for abandoned expired attempts.
- **Integrity auditing**
  - Logs `tab_hidden`, `window_blur`, `fullscreen_exit`, and `copy_attempt` events with student warning notices and an admin timeline view (flags attempts for review without abruptly kicking students out).
- **Result generation & analytics**
  - Per-exam visibility policy: `immediate_with_review`, `score_only_until_release`, or `after_close_or_publish`, plus manual admin publish/unpublish toggle.
  - Admin metrics (attempt counts, pass rate, average/min/max %, auto-submitted count, flagged count) and formula-injection-safe CSV export.

## Project Structure

```text
omnix/
├── app/
│   ├── config.py        # Env configuration & production safety checks
│   ├── db.py            # SQLAlchemy engine (SQLite pragmas & Postgres URL normalization)
│   ├── models.py        # User, Question, Exam, ExamQuestion, Attempt
│   ├── security.py      # scrypt hashing, cookies, CSRF, RBAC, rate limiter
│   ├── grading.py       # Pool assembly, snapshot sanitization, grading, auto-submit
│   └── main.py          # FastAPI routes, static mount, lifespan & reaper loop
├── static/
│   ├── index.html       # Entry page
│   ├── styles.css       # Responsive UI styles
│   └── app.js           # Safe DOM-built SPA (zero innerHTML interpolation)
├── tests/
│   └── test_omnix.py    # End-to-end API & security test suite
├── Dockerfile           # Non-root production container (--workers 1)
├── render.yaml          # Render Blueprint (web service + free Postgres)
├── .env.example         # Environment variable template
├── pyproject.toml       # Project & pytest configuration
└── requirements.txt     # Runtime dependencies
```

## Local Quickstart

Requires Python **3.11+** (`uv` recommended, or `pip`).

### Using `uv`

```bash
uv sync
uv run uvicorn app.main:app --reload
```

### Using `pip`

```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000` (health check at `http://127.0.0.1:8000/health`).

- **Default development admin**: `admin@omnix.local` / `Admin@12345`
- Students register directly from the **Student Registration** tab.
- To customize local settings, copy `.env.example` to `.env`.

### Using Docker

```bash
docker build -t omnix .
docker run --rm -p 8000:8000 \
  -e APP_ENV=production \
  -e DATABASE_URL=postgresql://user:pass@host:5432/omnix \
  -e OMNIX_SESSION_SECRET=$(python -c "import secrets; print(secrets.token_hex(32))") \
  -e OMNIX_ADMIN_EMAIL=admin@omnix.local \
  -e OMNIX_ADMIN_PASSWORD=ChangeThisStrongPassword1 \
  -e OMNIX_COOKIE_SECURE=true \
  omnix
```

## Cloud Deployment

### Option 1: Render Blueprint (recommended free setup)

1. Push this repo to GitHub.
2. Open [dashboard.render.com/blueprints/new](https://dashboard.render.com/blueprints/new), connect this repository (branch `main`).
3. Render reads `render.yaml` and creates:
   - `omnix-db` (PostgreSQL, `plan: free`)
   - `omnix-exam-platform` (Docker web service, `plan: free`, health check `/health`, auto-generated `OMNIX_SESSION_SECRET`, `APP_ENV=production`, `OMNIX_COOKIE_SECURE=true`, `OMNIX_ADMIN_EMAIL=admin@omnix.local`)
4. Enter a strong **`OMNIX_ADMIN_PASSWORD`** (`>= 8` chars, not `Admin@12345`) when prompted and deploy.
5. Verify `<your-service-url>/health` returns `{"status":"ok","database":"ok"}`, then sign in at `/`.

**Render free-tier notes**
- Render's free PostgreSQL expires after **30 days**. For longer persistence, set `DATABASE_URL` in the Render web service's Environment tab to a free external PostgreSQL database (e.g., Neon or Supabase).
- Render's free web service spins down after 15 minutes of inactivity. While asleep, the background reaper pauses, but lazy expiration (`finalize_if_expired`) still blocks late answers and auto-submits at the original `expires_at` on wake.

### Option 2: Any Docker Host (Railway, Fly.io, Cloud Run, VPS)

Deploy `Dockerfile` with a PostgreSQL `DATABASE_URL` and the production environment variables below. `app/db.py` automatically normalizes `postgres://` and `postgresql://` URLs to `postgresql+psycopg://`.

## Environment Variables

| Variable | Default | Required in `production` | Notes |
| --- | --- | --- | --- |
| `APP_ENV` | `development` | Recommended (`production`) | Enables strict secret/password checks and secure cookie default. |
| `DATABASE_URL` | `sqlite:///./omnix.db` | Yes (Postgres) | Accepts `sqlite:///...`, `postgres://...`, or `postgresql://...`. |
| `OMNIX_SESSION_SECRET` | dev fallback | **Yes (`>= 32` chars)** | HMAC signing key for session & CSRF tokens. |
| `OMNIX_ADMIN_EMAIL` | `admin@omnix.local` | Optional | Initial seeded admin login email. |
| `OMNIX_ADMIN_NAME` | `Omnix Admin` | Optional | Display name for the seeded admin. |
| `OMNIX_ADMIN_PASSWORD` | `Admin@12345` (dev only) | **Yes (`>= 8` chars)** | Must not be `Admin@12345` in production. |
| `OMNIX_COOKIE_SECURE` | `false` (`true` in prod) | Optional | Requires HTTPS when `true` (set `false` only for local HTTP testing). |
| `OMNIX_SESSION_TTL_SECONDS` | `43200` | Optional | Session lifetime in seconds (default 12 hours). |
| `OMNIX_AUTO_SUBMIT_POLL_SECONDS` | `5` | Optional | Background expiry sweep interval in seconds (min `1`). |
| `OMNIX_RATE_LIMIT_MAX_ATTEMPTS` | `15` | Optional | Max attempts per rate-limit window (min `3`). |
| `OMNIX_RATE_LIMIT_WINDOW_SECONDS` | `60` | Optional | Sliding rate-limit window in seconds (min `10`). |
| `PORT` | `8000` | Optional | Container listen port (used by `Dockerfile` and PaaS hosts). |

## Bulk CSV Import Format

Header row accepted by `POST /api/admin/questions/import` (`csv_text`):

```csv
prompt,question_type,subject,difficulty,topic_tags,options,correct_options,default_marks,default_negative_marks,explanation
"Python is dynamically typed.",true_false,Python,easy,"basics,types",True|False,True,2,0.5,"Types are checked at runtime."
"Which status means Unauthorized?",single_choice,Web,easy,"http,auth",200|401|500,401,4,1,"401 indicates missing or invalid auth."
```

- `options`: pipe-separated text (`A|B|C|D`, assigned IDs `a`, `b`, `c`, `d`...) or a JSON array of `{"id","text"}` objects.
- `correct_options`: pipe-separated option IDs or exact option texts.

## API Overview

| Group | Endpoints |
| --- | --- |
| Health & UI | `GET /health`, `GET /` |
| Auth | `POST /api/auth/register`, `POST /api/auth/login`, `POST /api/auth/logout`, `GET /api/auth/me` |
| Admin Users | `GET /api/admin/users`, `POST /api/admin/users`, `PATCH /api/admin/users/{user_id}` |
| Admin Question Bank | `GET /api/admin/questions`, `POST /api/admin/questions`, `PUT /api/admin/questions/{question_id}`, `DELETE /api/admin/questions/{question_id}`, `POST /api/admin/questions/import`, `GET /api/admin/questions/export` |
| Admin Exams & Reports | `GET /api/admin/exams`, `GET /api/admin/exams/{exam_id}`, `POST /api/admin/exams`, `PUT /api/admin/exams/{exam_id}`, `DELETE /api/admin/exams/{exam_id}`, `POST /api/admin/exams/{exam_id}/publish-results`, `GET /api/admin/exams/{exam_id}/analytics`, `GET /api/admin/exams/{exam_id}/results.csv`, `GET /api/admin/attempts/{attempt_id}` |
| Student Exams & Attempts | `GET /api/exams`, `GET /api/student/attempts`, `POST /api/exams/{exam_id}/start`, `GET /api/attempts/{attempt_id}`, `PUT /api/attempts/{attempt_id}/answers`, `POST /api/attempts/{attempt_id}/events`, `POST /api/attempts/{attempt_id}/submit`, `GET /api/attempts/{attempt_id}/results` |

Authenticated mutating endpoints (`POST`, `PUT`, `PATCH`, `DELETE`) require the `X-CSRF-Token` header returned by `/api/auth/login`, `/api/auth/register`, or `/api/auth/me`.

## Running Tests

```bash
uv run pytest -v
```

`tests/test_omnix.py` covers health/URL normalization, auth/RBAC/CSRF/single-session/rate limiting, Question Bank CRUD + CSV/JSON import/export, exam assembly + random pool draw, zero answer leakage, schedule windows & deadline capping, cross-student isolation, answer validation, result visibility policies, admin user management, formula-safe CSV export, production config guards, and the background auto-submit reaper loop.

## Database & Scaling Notes

- **Schema creation**: On startup, `lifespan` runs `Base.metadata.create_all(bind=engine)` and seeds the initial admin user. There is no migration tool (Alembic) — fresh databases work automatically, while modifying columns on an existing database with live data requires manual `ALTER TABLE` SQL or adding Alembic.
- **Single-worker design**: `Dockerfile` runs Uvicorn with `--workers 1` because `RateLimiter` in `app/security.py` is in-memory per process. For horizontal multi-replica scaling, move rate limiting to Redis (or an edge WAF) and avoid redundant reaper loops.
