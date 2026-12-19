# Omnix — Cloud-Based Online Examination System

Secure online examination platform built with FastAPI, SQLAlchemy (SQLite locally / PostgreSQL via `DATABASE_URL` in cloud), and a zero-build vanilla HTML/CSS/JS UI.

## Features

- **Role-based authentication**: Seeded Admin + student self-registration (role strictly locked to `student`), `scrypt` password hashing, HMAC-signed `HttpOnly` session cookies, CSRF origin/token protection, sliding-window auth rate limiting, and single active session enforcement.
- **Question Bank management**: Single-choice, multi-select, and true/false questions with subject, topic tags, difficulty, default marks/negative marks, explanations, filtering, and JSON/CSV bulk import & export.
- **Flexible Exam Assembly**: Manual question selection, random pool draw rules by subject/difficulty/tag, per-student question/option shuffling, configurable negative marking, optional access codes, schedule windows, and max attempts.
- **Timed Exams & Auto-Submission**: Server-authoritative UTC deadlines, per-answer autosave, crash/refresh resume, client countdown, lazy expiration enforcement, and an async background reaper that auto-submits abandoned expired attempts.
- **Integrity Auditing**: Tab-switch and window-blur detection logged with student warnings and admin audit timeline.
- **Result Generation**: Per-exam visibility policies (`immediate_with_review`, `score_only_until_release`, `after_close_or_publish`), admin publish controls, analytics summary, and formula-injection-safe CSV export.

## Local Quickstart

```powershell
uv sync
uv run uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000` (default dev admin: `admin@omnix.local` / `Admin@12345`).

## Cloud Deployment (Render / Docker + Managed Postgres)

1. Push this repository to GitHub and create a Blueprint on Render using `render.yaml` (provisions PostgreSQL + Docker web service with `/health` check), or deploy `Dockerfile` to Fly.io / Railway / any container host.
2. Set required production environment variables:
   - `APP_ENV=production`
   - `DATABASE_URL=postgresql://...`
   - `OMNIX_SESSION_SECRET=<32+ char random string>`
   - `OMNIX_ADMIN_EMAIL=<your admin email>`
   - `OMNIX_ADMIN_PASSWORD=<strong admin password>`
   - `OMNIX_COOKIE_SECURE=true`

## Run Tests

```powershell
uv run pytest -v
```
