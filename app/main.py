from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.db import Base, SessionLocal, engine, get_db
from app.grading import (
    finalize_all_expired_attempts,
    finalize_attempt,
    finalize_if_expired,
    grade_snapshot,
    resolve_exam_questions,
    resolve_result_visibility,
    sanitize_snapshot_for_student,
)
from app.models import Attempt, Exam, ExamQuestion, Question, User, ensure_utc, utcnow
from app.security import (
    clear_session_cookie,
    client_ip,
    csrf_token_for_session,
    get_current_user,
    hash_secret,
    new_session_id,
    rate_limiter,
    require_admin,
    require_admin_csrf,
    require_csrf,
    set_session_cookie,
    verify_same_origin,
    verify_secret,
)

logger = logging.getLogger("omnix")
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def seed_initial_admin(db: Session) -> None:
    existing = db.query(User).filter(User.email == settings.admin_email).first()
    if not existing:
        db.add(
            User(
                email=settings.admin_email,
                full_name=settings.admin_name,
                password_hash=hash_secret(settings.admin_password),
                role="admin",
                is_active=True,
            )
        )
        db.commit()


async def _auto_submit_reaper() -> None:
    while True:
        await asyncio.sleep(settings.auto_submit_poll_seconds)
        db = SessionLocal()
        try:
            count = finalize_all_expired_attempts(db)
            if count:
                logger.info("Auto-submitted %d expired attempt(s)", count)
        except Exception:
            db.rollback()
            logger.exception("Error in auto-submit reaper")
        finally:
            db.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        seed_initial_admin(db)
        finalize_all_expired_attempts(db)
    finally:
        db.close()

    reaper_task = asyncio.create_task(_auto_submit_reaper())
    try:
        yield
    finally:
        reaper_task.cancel()
        with suppress(asyncio.CancelledError):
            await reaper_task


app = FastAPI(title="Omnix Online Examination System", version="0.1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------


class RegisterIn(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    full_name: str = Field(min_length=2, max_length=120)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, v: str) -> str:
        val = v.strip().lower()
        if "@" not in val or "." not in val.split("@")[-1]:
            raise ValueError("Valid email address required.")
        return val

    @field_validator("full_name")
    @classmethod
    def clean_name(cls, v: str) -> str:
        val = v.strip()
        if len(val) < 2:
            raise ValueError("Full name must be at least 2 characters.")
        return val


class LoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=128)


class AdminCreateUserIn(RegisterIn):
    role: Literal["admin", "student"] = "student"


class AdminUpdateUserIn(BaseModel):
    is_active: bool | None = None
    role: Literal["admin", "student"] | None = None


class QuestionOptionIn(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    text: str = Field(min_length=1, max_length=1000)


class QuestionIn(BaseModel):
    prompt: str = Field(min_length=3, max_length=4000)
    question_type: Literal["single_choice", "multi_choice", "true_false"]
    subject: str = Field(default="General", min_length=1, max_length=100)
    topic_tags: list[str] = Field(default_factory=list)
    difficulty: Literal["easy", "medium", "hard"] = "medium"
    options: list[QuestionOptionIn] = Field(default_factory=list)
    correct_option_ids: list[str] = Field(min_length=1)
    default_marks: float = Field(default=1.0, gt=0, le=1000)
    default_negative_marks: float = Field(default=0.0, ge=0, le=1000)
    explanation: str | None = Field(default="", max_length=4000)


class QuestionImportIn(BaseModel):
    questions: list[QuestionIn] | None = None
    csv_text: str | None = None


class ExamQuestionRefIn(BaseModel):
    question_id: int
    marks: float | None = Field(default=None, gt=0, le=1000)
    negative_marks: float | None = Field(default=None, ge=0, le=1000)


class PoolRuleIn(BaseModel):
    subject: str | None = Field(default=None, max_length=100)
    difficulty: Literal["easy", "medium", "hard"] | None = None
    tag: str | None = Field(default=None, max_length=100)
    count: int = Field(ge=1, le=200)
    marks: float | None = Field(default=None, gt=0, le=1000)
    negative_marks: float | None = Field(default=None, ge=0, le=1000)


class ExamIn(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    description: str = Field(default="", max_length=4000)
    duration_minutes: int = Field(ge=1, le=600)
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    access_code: str | None = Field(default=None, max_length=64)
    clear_access_code: bool = False
    max_attempts: int = Field(default=1, ge=1, le=20)
    pass_percentage: float = Field(default=50.0, ge=0, le=100)
    shuffle_questions: bool = True
    shuffle_options: bool = True
    negative_marking_enabled: bool = False
    result_policy: Literal[
        "immediate_with_review",
        "score_only_until_release",
        "after_close_or_publish",
    ] = "immediate_with_review"
    status: Literal["draft", "published", "archived"] = "draft"
    questions: list[ExamQuestionRefIn] = Field(default_factory=list)
    random_pool_config: list[PoolRuleIn] = Field(default_factory=list)


class PublishResultsIn(BaseModel):
    published: bool


class StartExamIn(BaseModel):
    access_code: str | None = None


class SaveAnswersIn(BaseModel):
    answers: dict[str, list[str]] = Field(default_factory=dict)


class SubmitExamIn(BaseModel):
    answers: dict[str, list[str]] | None = None


class IntegrityEventIn(BaseModel):
    event_type: Literal["tab_hidden", "window_blur", "fullscreen_exit", "copy_attempt"]
    detail: str = Field(default="", max_length=200)


# ---------------------------------------------------------------------------
# Helpers & serializers
# ---------------------------------------------------------------------------


def _serialize_user(user: User) -> dict[str, Any]:
    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "is_active": user.is_active,
        "created_at": ensure_utc(user.created_at).isoformat() if user.created_at else None,
    }


def _normalize_question_payload(payload: QuestionIn) -> dict[str, Any]:
    options = [
        {"id": opt.id.strip(), "text": opt.text.strip()}
        for opt in payload.options
        if opt.id.strip() and opt.text.strip()
    ]
    if payload.question_type == "true_false" and not options:
        options = [
            {"id": "true", "text": "True"},
            {"id": "false", "text": "False"},
        ]
    if len(options) < 2:
        raise HTTPException(
            status_code=422, detail="At least 2 non-empty options are required."
        )
    option_ids = [o["id"] for o in options]
    if len(set(option_ids)) != len(option_ids):
        raise HTTPException(status_code=422, detail="Option IDs must be unique.")

    correct = [c.strip() for c in payload.correct_option_ids if c.strip()]
    if not correct or any(c not in option_ids for c in correct):
        raise HTTPException(
            status_code=422,
            detail="correct_option_ids must reference valid option IDs.",
        )
    if payload.question_type in {"single_choice", "true_false"} and len(correct) != 1:
        raise HTTPException(
            status_code=422,
            detail=f"{payload.question_type} requires exactly 1 correct option.",
        )

    tags = []
    seen_tags = set()
    for t in payload.topic_tags:
        clean = t.strip()
        if clean and clean.lower() not in seen_tags:
            seen_tags.add(clean.lower())
            tags.append(clean)

    return {
        "prompt": payload.prompt.strip(),
        "question_type": payload.question_type,
        "subject": payload.subject.strip() or "General",
        "topic_tags": tags,
        "difficulty": payload.difficulty,
        "options": options,
        "correct_option_ids": list(dict.fromkeys(correct)),
        "default_marks": float(payload.default_marks),
        "default_negative_marks": float(payload.default_negative_marks),
        "explanation": (payload.explanation or "").strip(),
    }


def _serialize_question(q: Question) -> dict[str, Any]:
    return {
        "id": q.id,
        "prompt": q.prompt,
        "question_type": q.question_type,
        "subject": q.subject,
        "topic_tags": q.topic_tags or [],
        "difficulty": q.difficulty,
        "options": q.options,
        "correct_option_ids": q.correct_option_ids,
        "default_marks": q.default_marks,
        "default_negative_marks": q.default_negative_marks,
        "explanation": q.explanation or "",
        "created_at": ensure_utc(q.created_at).isoformat() if q.created_at else None,
    }


def _parse_csv_questions(csv_text: str) -> list[QuestionIn]:
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    if not reader.fieldnames:
        raise HTTPException(status_code=422, detail="CSV must include a header row.")
    items: list[QuestionIn] = []
    for row_num, row in enumerate(reader, start=2):
        prompt = (row.get("prompt") or "").strip()
        if not prompt:
            continue
        qtype = (row.get("question_type") or "single_choice").strip()
        raw_opts = (row.get("options") or "").strip()
        options: list[QuestionOptionIn] = []
        if raw_opts.startswith("["):
            parsed = json.loads(raw_opts)
            options = [QuestionOptionIn(**o) for o in parsed]
        elif raw_opts:
            parts = [p.strip() for p in raw_opts.split("|") if p.strip()]
            options = [
                QuestionOptionIn(id=chr(ord("a") + i), text=text_val)
                for i, text_val in enumerate(parts)
            ]

        raw_correct = (row.get("correct_options") or "").strip()
        correct_tokens = [c.strip() for c in raw_correct.split("|") if c.strip()]
        if qtype == "true_false" and not options:
            options = [
                QuestionOptionIn(id="true", text="True"),
                QuestionOptionIn(id="false", text="False"),
            ]
        opt_by_id = {o.id.lower(): o.id for o in options}
        opt_by_text = {o.text.lower(): o.id for o in options}
        resolved_correct = []
        for tok in correct_tokens:
            low = tok.lower()
            if low in opt_by_id:
                resolved_correct.append(opt_by_id[low])
            elif low in opt_by_text:
                resolved_correct.append(opt_by_text[low])
            else:
                raise HTTPException(
                    status_code=422,
                    detail=f"Row {row_num}: unknown correct option '{tok}'.",
                )

        tags = [t.strip() for t in (row.get("topic_tags") or "").split(",") if t.strip()]
        items.append(
            QuestionIn(
                prompt=prompt,
                question_type=qtype,  # type: ignore[arg-type]
                subject=(row.get("subject") or "General").strip() or "General",
                topic_tags=tags,
                difficulty=(row.get("difficulty") or "medium").strip() or "medium",  # type: ignore[arg-type]
                options=options,
                correct_option_ids=resolved_correct,
                default_marks=float(row.get("default_marks") or 1.0),
                default_negative_marks=float(row.get("default_negative_marks") or 0.0),
                explanation=(row.get("explanation") or "").strip(),
            )
        )
    if not items:
        raise HTTPException(status_code=422, detail="No valid question rows found in CSV.")
    return items


def _exam_availability(exam: Exam, now: datetime) -> str:
    starts = ensure_utc(exam.starts_at)
    ends = ensure_utc(exam.ends_at)
    if starts and now < starts:
        return "upcoming"
    if ends and now >= ends:
        return "closed"
    return "open"


def _exam_question_count(exam: Exam) -> int:
    pool_count = sum(int(r.get("count", 0)) for r in (exam.random_pool_config or []))
    return len(exam.exam_questions) + pool_count


def _serialize_exam_admin(exam: Exam) -> dict[str, Any]:
    return {
        "id": exam.id,
        "title": exam.title,
        "description": exam.description,
        "duration_minutes": exam.duration_minutes,
        "starts_at": ensure_utc(exam.starts_at).isoformat() if exam.starts_at else None,
        "ends_at": ensure_utc(exam.ends_at).isoformat() if exam.ends_at else None,
        "requires_access_code": bool(exam.access_code_hash),
        "max_attempts": exam.max_attempts,
        "pass_percentage": exam.pass_percentage,
        "shuffle_questions": exam.shuffle_questions,
        "shuffle_options": exam.shuffle_options,
        "negative_marking_enabled": exam.negative_marking_enabled,
        "result_policy": exam.result_policy,
        "results_published": exam.results_published,
        "status": exam.status,
        "question_count": _exam_question_count(exam),
        "questions": [
            {
                "question_id": eq.question_id,
                "sort_order": eq.sort_order,
                "marks": eq.marks,
                "negative_marks": eq.negative_marks,
                "prompt": eq.question.prompt if eq.question else "",
                "subject": eq.question.subject if eq.question else "",
                "difficulty": eq.question.difficulty if eq.question else "",
            }
            for eq in sorted(exam.exam_questions, key=lambda x: (x.sort_order, x.id))
        ],
        "random_pool_config": exam.random_pool_config or [],
        "created_at": ensure_utc(exam.created_at).isoformat() if exam.created_at else None,
    }


def _apply_exam_fields(db: Session, exam: Exam, payload: ExamIn) -> None:
    starts = ensure_utc(payload.starts_at)
    ends = ensure_utc(payload.ends_at)
    if starts and ends and starts >= ends:
        raise HTTPException(
            status_code=422, detail="starts_at must be earlier than ends_at."
        )

    exam.title = payload.title.strip()
    exam.description = payload.description.strip()
    exam.duration_minutes = payload.duration_minutes
    exam.starts_at = starts
    exam.ends_at = ends
    if payload.clear_access_code:
        exam.access_code_hash = None
    elif payload.access_code and payload.access_code.strip():
        exam.access_code_hash = hash_secret(payload.access_code.strip())
    exam.max_attempts = payload.max_attempts
    exam.pass_percentage = payload.pass_percentage
    exam.shuffle_questions = payload.shuffle_questions
    exam.shuffle_options = payload.shuffle_options
    exam.negative_marking_enabled = payload.negative_marking_enabled
    exam.result_policy = payload.result_policy
    exam.status = payload.status
    exam.random_pool_config = [r.model_dump() for r in payload.random_pool_config]

    seen_qids: set[int] = set()
    new_links: list[ExamQuestion] = []
    for order, ref in enumerate(payload.questions):
        if ref.question_id in seen_qids:
            continue
        q = db.get(Question, ref.question_id)
        if not q:
            raise HTTPException(
                status_code=404, detail=f"Question {ref.question_id} not found."
            )
        seen_qids.add(ref.question_id)
        new_links.append(
            ExamQuestion(
                question=q,
                sort_order=order,
                marks=ref.marks,
                negative_marks=ref.negative_marks,
            )
        )
    if exam.id is not None:
        exam.exam_questions.clear()
        db.flush()
    exam.exam_questions.extend(new_links)

    if exam.status == "published":
        try:
            resolved = resolve_exam_questions(db, exam, randomize_for_attempt=False)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not resolved:
            raise HTTPException(
                status_code=422,
                detail="Published exam must include at least 1 question or valid random pool.",
            )


def _remaining_seconds(attempt: Attempt) -> int:
    if attempt.status != "in_progress":
        return 0
    now = utcnow()
    expires = ensure_utc(attempt.expires_at) or now
    return max(0, int((expires - now).total_seconds()))


def _serialize_active_attempt(attempt: Attempt, exam: Exam) -> dict[str, Any]:
    return {
        "id": attempt.id,
        "exam_id": exam.id,
        "exam_title": exam.title,
        "exam_description": exam.description,
        "attempt_number": attempt.attempt_number,
        "status": attempt.status,
        "started_at": ensure_utc(attempt.started_at).isoformat(),
        "expires_at": ensure_utc(attempt.expires_at).isoformat(),
        "server_now": utcnow().isoformat(),
        "remaining_seconds": _remaining_seconds(attempt),
        "negative_marking_enabled": exam.negative_marking_enabled,
        "questions": sanitize_snapshot_for_student(
            attempt.question_snapshot or [],
            negative_marking_enabled=exam.negative_marking_enabled,
        ),
        "answers": attempt.answers or {},
        "tab_switch_count": attempt.tab_switch_count,
        "focus_loss_count": attempt.focus_loss_count,
    }


def _validate_and_merge_answers(
    attempt: Attempt, incoming: dict[str, list[str]]
) -> dict[str, list[str]]:
    by_qid = {
        str(item["question_id"]): item for item in (attempt.question_snapshot or [])
    }
    merged = dict(attempt.answers or {})

    for qid_raw, selected_raw in incoming.items():
        qid = str(qid_raw)
        item = by_qid.get(qid)
        if not item:
            raise HTTPException(
                status_code=422, detail=f"Question {qid} is not part of this attempt."
            )
        valid_opt_ids = {str(o["id"]) for o in item["options"]}
        clean_selected = list(dict.fromkeys(str(s) for s in selected_raw))
        if any(s not in valid_opt_ids for s in clean_selected):
            raise HTTPException(
                status_code=422,
                detail=f"Invalid option selected for question {qid}.",
            )
        if item["question_type"] in {"single_choice", "true_false"} and len(clean_selected) > 1:
            raise HTTPException(
                status_code=422,
                detail=f"Question {qid} allows at most 1 selected option.",
            )
        if clean_selected:
            merged[qid] = clean_selected
        else:
            merged.pop(qid, None)
    return merged


def _build_result_payload(
    attempt: Attempt, exam: Exam, *, is_admin: bool
) -> dict[str, Any]:
    show_score, show_review, notice = resolve_result_visibility(exam, is_admin=is_admin)
    payload: dict[str, Any] = {
        "attempt_id": attempt.id,
        "exam_id": exam.id,
        "exam_title": exam.title,
        "student_id": attempt.student_id,
        "attempt_number": attempt.attempt_number,
        "status": attempt.status,
        "started_at": ensure_utc(attempt.started_at).isoformat(),
        "submitted_at": (
            ensure_utc(attempt.submitted_at).isoformat() if attempt.submitted_at else None
        ),
        "result_policy": exam.result_policy,
        "results_published": exam.results_published,
        "score_visible": show_score,
        "review_visible": show_review,
        "notice": notice,
        "tab_switch_count": attempt.tab_switch_count,
        "focus_loss_count": attempt.focus_loss_count,
    }
    if show_score:
        payload.update(
            {
                "score": attempt.score,
                "max_score": attempt.max_score,
                "percentage": attempt.percentage,
                "passed": attempt.passed,
                "pass_percentage": exam.pass_percentage,
            }
        )
    else:
        payload.update(
            {
                "score": None,
                "max_score": None,
                "percentage": None,
                "passed": None,
                "pass_percentage": exam.pass_percentage,
            }
        )

    if show_review:
        graded = grade_snapshot(
            attempt.question_snapshot or [],
            attempt.answers or {},
            negative_marking_enabled=exam.negative_marking_enabled,
            pass_percentage=exam.pass_percentage,
        )
        payload["summary"] = {
            "correct_count": graded["correct_count"],
            "incorrect_count": graded["incorrect_count"],
            "unanswered_count": graded["unanswered_count"],
        }
        payload["breakdown"] = graded["breakdown"]
    else:
        payload["summary"] = None
        payload["breakdown"] = []

    if is_admin:
        payload["integrity_events"] = attempt.integrity_events or []
    return payload


def _csv_safe(value: Any) -> str:
    text_val = "" if value is None else str(value)
    if text_val and text_val[0] in {"=", "+", "-", "@", "\t", "\r"}:
        return "'" + text_val
    return text_val


# ---------------------------------------------------------------------------
# Health & Static Entrypoint
# ---------------------------------------------------------------------------


@app.get("/health")
def health(db: Session = Depends(get_db)) -> dict[str, str]:
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    return {"status": "ok", "database": "ok"}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


# ---------------------------------------------------------------------------
# Auth & User Management
# ---------------------------------------------------------------------------


@app.post("/api/auth/register", status_code=201)
def register(
    payload: RegisterIn,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    verify_same_origin(request)
    rate_limiter.check("register", client_ip(request))

    if db.query(User).filter(User.email == payload.email).first():
        raise HTTPException(status_code=409, detail="Email already registered.")

    sid = new_session_id()
    user = User(
        email=payload.email,
        full_name=payload.full_name,
        password_hash=hash_secret(payload.password),
        role="student",
        is_active=True,
        active_session_id=sid,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    csrf = set_session_cookie(response, user.id, sid)
    return {"user": _serialize_user(user), "csrf_token": csrf}


@app.post("/api/auth/login")
def login(
    payload: LoginIn,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    verify_same_origin(request)
    ip = client_ip(request)
    email = payload.email.strip().lower()
    rate_limiter.check("login", f"{ip}:{email}")

    user = db.query(User).filter(User.email == email).first()
    if not user or not verify_secret(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account has been disabled.")

    sid = new_session_id()
    user.active_session_id = sid
    db.commit()
    csrf = set_session_cookie(response, user.id, sid)
    return {"user": _serialize_user(user), "csrf_token": csrf}


@app.post("/api/auth/logout")
def logout(
    response: Response,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    user.active_session_id = None
    db.commit()
    clear_session_cookie(response)
    return {"ok": True}


@app.get("/api/auth/me")
def me(user: User = Depends(get_current_user)) -> dict[str, Any]:
    csrf = csrf_token_for_session(user.id, user.active_session_id or "")
    return {"user": _serialize_user(user), "csrf_token": csrf}


@app.get("/api/admin/users")
def list_users(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    users = db.query(User).order_by(User.id.asc()).all()
    return {"users": [_serialize_user(u) for u in users]}


@app.post("/api/admin/users", status_code=201)
def admin_create_user(
    payload: AdminCreateUserIn,
    _admin: User = Depends(require_admin_csrf),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if db.query(User).filter(User.email == payload.email).first():
        raise HTTPException(status_code=409, detail="Email already registered.")
    user = User(
        email=payload.email,
        full_name=payload.full_name,
        password_hash=hash_secret(payload.password),
        role=payload.role,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"user": _serialize_user(user)}


@app.patch("/api/admin/users/{user_id}")
def admin_update_user(
    user_id: int,
    payload: AdminUpdateUserIn,
    admin: User = Depends(require_admin_csrf),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")
    if target.id == admin.id:
        if payload.is_active is False or (payload.role and payload.role != "admin"):
            raise HTTPException(
                status_code=400, detail="Cannot disable or demote your own admin account."
            )
    if payload.is_active is not None:
        target.is_active = payload.is_active
        if not target.is_active:
            target.active_session_id = None
    if payload.role is not None:
        target.role = payload.role
    db.commit()
    db.refresh(target)
    return {"user": _serialize_user(target)}


# ---------------------------------------------------------------------------
# Question Bank (Admin)
# ---------------------------------------------------------------------------


@app.get("/api/admin/questions")
def list_questions(
    q: str = Query(default=""),
    subject: str = Query(default=""),
    difficulty: str = Query(default=""),
    question_type: str = Query(default=""),
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    items = db.query(Question).order_by(Question.id.desc()).all()
    q_low = q.strip().lower()
    sub_low = subject.strip().lower()
    diff_low = difficulty.strip().lower()
    type_low = question_type.strip().lower()

    filtered = []
    for item in items:
        if sub_low and item.subject.strip().lower() != sub_low:
            continue
        if diff_low and item.difficulty.strip().lower() != diff_low:
            continue
        if type_low and item.question_type.strip().lower() != type_low:
            continue
        if q_low:
            haystack = " ".join(
                [item.prompt, item.subject, *(str(t) for t in (item.topic_tags or []))]
            ).lower()
            if q_low not in haystack:
                continue
        filtered.append(_serialize_question(item))

    subjects = sorted({item.subject for item in items if item.subject})
    return {"questions": filtered, "subjects": subjects}


@app.post("/api/admin/questions", status_code=201)
def create_question(
    payload: QuestionIn,
    admin: User = Depends(require_admin_csrf),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    data = _normalize_question_payload(payload)
    question = Question(**data, created_by_id=admin.id)
    db.add(question)
    db.commit()
    db.refresh(question)
    return {"question": _serialize_question(question)}


@app.put("/api/admin/questions/{question_id}")
def update_question(
    question_id: int,
    payload: QuestionIn,
    _admin: User = Depends(require_admin_csrf),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    question = db.get(Question, question_id)
    if not question:
        raise HTTPException(status_code=404, detail="Question not found.")
    data = _normalize_question_payload(payload)
    for k, v in data.items():
        setattr(question, k, v)
    question.updated_at = utcnow()
    db.commit()
    db.refresh(question)
    return {"question": _serialize_question(question)}


@app.delete("/api/admin/questions/{question_id}")
def delete_question(
    question_id: int,
    _admin: User = Depends(require_admin_csrf),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    question = db.get(Question, question_id)
    if not question:
        raise HTTPException(status_code=404, detail="Question not found.")
    db.delete(question)
    db.commit()
    return {"ok": True}


@app.post("/api/admin/questions/import", status_code=201)
def import_questions(
    payload: QuestionImportIn,
    admin: User = Depends(require_admin_csrf),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    raw_items: list[QuestionIn] = []
    if payload.questions:
        raw_items.extend(payload.questions)
    if payload.csv_text and payload.csv_text.strip():
        raw_items.extend(_parse_csv_questions(payload.csv_text))
    if not raw_items:
        raise HTTPException(
            status_code=422, detail="Provide 'questions' list or 'csv_text'."
        )

    created = []
    for item in raw_items:
        data = _normalize_question_payload(item)
        q = Question(**data, created_by_id=admin.id)
        db.add(q)
        created.append(q)
    db.commit()
    for q in created:
        db.refresh(q)
    return {
        "imported_count": len(created),
        "questions": [_serialize_question(q) for q in created],
    }


@app.get("/api/admin/questions/export")
def export_questions(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    items = db.query(Question).order_by(Question.id.asc()).all()
    return {
        "questions": [
            {
                "prompt": q.prompt,
                "question_type": q.question_type,
                "subject": q.subject,
                "topic_tags": q.topic_tags or [],
                "difficulty": q.difficulty,
                "options": q.options,
                "correct_option_ids": q.correct_option_ids,
                "default_marks": q.default_marks,
                "default_negative_marks": q.default_negative_marks,
                "explanation": q.explanation or "",
            }
            for q in items
        ]
    }


# ---------------------------------------------------------------------------
# Exam Management (Admin)
# ---------------------------------------------------------------------------


@app.get("/api/admin/exams")
def admin_list_exams(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    finalize_all_expired_attempts(db)
    exams = (
        db.query(Exam)
        .options(selectinload(Exam.exam_questions).selectinload(ExamQuestion.question))
        .order_by(Exam.id.desc())
        .all()
    )
    attempts = db.query(Attempt).all()
    stats_by_exam: dict[int, dict[str, int]] = {}
    for att in attempts:
        entry = stats_by_exam.setdefault(
            att.exam_id, {"total_attempts": 0, "flagged_attempts": 0}
        )
        entry["total_attempts"] += 1
        if att.tab_switch_count > 0 or att.focus_loss_count > 0:
            entry["flagged_attempts"] += 1

    out = []
    for ex in exams:
        d = _serialize_exam_admin(ex)
        d.update(stats_by_exam.get(ex.id, {"total_attempts": 0, "flagged_attempts": 0}))
        out.append(d)
    return {"exams": out}


@app.get("/api/admin/exams/{exam_id}")
def admin_get_exam(
    exam_id: int,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    exam = (
        db.query(Exam)
        .options(selectinload(Exam.exam_questions).selectinload(ExamQuestion.question))
        .filter(Exam.id == exam_id)
        .first()
    )
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found.")
    return {"exam": _serialize_exam_admin(exam)}


@app.post("/api/admin/exams", status_code=201)
def admin_create_exam(
    payload: ExamIn,
    admin: User = Depends(require_admin_csrf),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    exam = Exam(title=payload.title.strip(), duration_minutes=payload.duration_minutes, created_by_id=admin.id)
    db.add(exam)
    _apply_exam_fields(db, exam, payload)
    db.commit()
    exam = (
        db.query(Exam)
        .options(selectinload(Exam.exam_questions).selectinload(ExamQuestion.question))
        .filter(Exam.id == exam.id)
        .first()
    )
    return {"exam": _serialize_exam_admin(exam)}  # type: ignore[arg-type]


@app.put("/api/admin/exams/{exam_id}")
def admin_update_exam(
    exam_id: int,
    payload: ExamIn,
    _admin: User = Depends(require_admin_csrf),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    exam = (
        db.query(Exam)
        .options(selectinload(Exam.exam_questions).selectinload(ExamQuestion.question))
        .filter(Exam.id == exam_id)
        .first()
    )
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found.")
    _apply_exam_fields(db, exam, payload)
    exam.updated_at = utcnow()
    db.commit()
    exam = (
        db.query(Exam)
        .options(selectinload(Exam.exam_questions).selectinload(ExamQuestion.question))
        .filter(Exam.id == exam.id)
        .first()
    )
    return {"exam": _serialize_exam_admin(exam)}  # type: ignore[arg-type]


@app.post("/api/admin/exams/{exam_id}/publish-results")
def admin_publish_results(
    exam_id: int,
    payload: PublishResultsIn,
    _admin: User = Depends(require_admin_csrf),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    exam = db.get(Exam, exam_id)
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found.")
    exam.results_published = payload.published
    exam.updated_at = utcnow()
    db.commit()
    return {"exam_id": exam.id, "results_published": exam.results_published}


@app.delete("/api/admin/exams/{exam_id}")
def admin_delete_exam(
    exam_id: int,
    _admin: User = Depends(require_admin_csrf),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    exam = db.get(Exam, exam_id)
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found.")
    db.delete(exam)
    db.commit()
    return {"ok": True}


@app.get("/api/admin/exams/{exam_id}/analytics")
def admin_exam_analytics(
    exam_id: int,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    finalize_all_expired_attempts(db)
    exam = (
        db.query(Exam)
        .options(selectinload(Exam.exam_questions).selectinload(ExamQuestion.question))
        .filter(Exam.id == exam_id)
        .first()
    )
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found.")

    attempts = (
        db.query(Attempt)
        .options(selectinload(Attempt.student))
        .filter(Attempt.exam_id == exam_id)
        .order_by(Attempt.started_at.desc())
        .all()
    )
    finished = [a for a in attempts if a.status in {"submitted", "auto_submitted"}]
    percentages = [float(a.percentage or 0.0) for a in finished]
    passed_count = sum(1 for a in finished if a.passed)
    flagged_count = sum(
        1 for a in attempts if a.tab_switch_count > 0 or a.focus_loss_count > 0
    )

    return {
        "exam": _serialize_exam_admin(exam),
        "metrics": {
            "total_attempts": len(attempts),
            "in_progress_count": sum(1 for a in attempts if a.status == "in_progress"),
            "submitted_count": sum(1 for a in attempts if a.status == "submitted"),
            "auto_submitted_count": sum(
                1 for a in attempts if a.status == "auto_submitted"
            ),
            "pass_count": passed_count,
            "pass_rate": (
                round((passed_count / len(finished)) * 100.0, 2) if finished else 0.0
            ),
            "average_percentage": (
                round(sum(percentages) / len(percentages), 2) if percentages else 0.0
            ),
            "highest_percentage": max(percentages) if percentages else 0.0,
            "lowest_percentage": min(percentages) if percentages else 0.0,
            "flagged_count": flagged_count,
        },
        "attempts": [
            {
                "attempt_id": a.id,
                "student_id": a.student_id,
                "student_name": a.student.full_name if a.student else "Unknown",
                "student_email": a.student.email if a.student else "",
                "attempt_number": a.attempt_number,
                "status": a.status,
                "started_at": ensure_utc(a.started_at).isoformat(),
                "submitted_at": (
                    ensure_utc(a.submitted_at).isoformat() if a.submitted_at else None
                ),
                "score": a.score,
                "max_score": a.max_score,
                "percentage": a.percentage,
                "passed": a.passed,
                "tab_switch_count": a.tab_switch_count,
                "focus_loss_count": a.focus_loss_count,
            }
            for a in attempts
        ],
    }


@app.get("/api/admin/exams/{exam_id}/results.csv")
def admin_export_results_csv(
    exam_id: int,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    finalize_all_expired_attempts(db)
    exam = db.get(Exam, exam_id)
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found.")

    attempts = (
        db.query(Attempt)
        .options(selectinload(Attempt.student))
        .filter(Attempt.exam_id == exam_id)
        .order_by(Attempt.started_at.desc())
        .all()
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "attempt_id",
            "student_name",
            "student_email",
            "attempt_number",
            "status",
            "started_at",
            "submitted_at",
            "score",
            "max_score",
            "percentage",
            "passed",
            "tab_switches",
            "focus_losses",
        ]
    )
    for a in attempts:
        writer.writerow(
            [
                a.id,
                _csv_safe(a.student.full_name if a.student else ""),
                _csv_safe(a.student.email if a.student else ""),
                a.attempt_number,
                _csv_safe(a.status),
                ensure_utc(a.started_at).isoformat(),
                ensure_utc(a.submitted_at).isoformat() if a.submitted_at else "",
                a.score if a.score is not None else "",
                a.max_score if a.max_score is not None else "",
                a.percentage if a.percentage is not None else "",
                a.passed if a.passed is not None else "",
                a.tab_switch_count,
                a.focus_loss_count,
            ]
        )

    buf.seek(0)
    filename = f"omnix-exam-{exam_id}-results.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/admin/attempts/{attempt_id}")
def admin_attempt_detail(
    attempt_id: int,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    attempt = db.get(Attempt, attempt_id)
    if not attempt:
        raise HTTPException(status_code=404, detail="Attempt not found.")
    exam = db.get(Exam, attempt.exam_id)
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found.")
    finalize_if_expired(db, attempt, exam)
    if attempt.status == "in_progress":
        data = _serialize_active_attempt(attempt, exam)
        data["integrity_events"] = attempt.integrity_events or []
        return data
    payload = _build_result_payload(attempt, exam, is_admin=True)
    student = db.get(User, attempt.student_id)
    payload["student_name"] = student.full_name if student else "Unknown"
    payload["student_email"] = student.email if student else ""
    return payload


# ---------------------------------------------------------------------------
# Student Exams, Live Attempt, Autosave, Proctoring Events, Submit & Results
# ---------------------------------------------------------------------------


@app.get("/api/exams")
def student_list_exams(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    finalize_all_expired_attempts(db)
    now = utcnow()
    exams = (
        db.query(Exam)
        .options(selectinload(Exam.exam_questions))
        .filter(Exam.status == "published")
        .order_by(Exam.id.desc())
        .all()
    )
    my_attempts = (
        db.query(Attempt)
        .filter(Attempt.student_id == user.id)
        .order_by(Attempt.attempt_number.asc())
        .all()
    )
    by_exam: dict[int, list[Attempt]] = {}
    for att in my_attempts:
        by_exam.setdefault(att.exam_id, []).append(att)

    items = []
    for ex in exams:
        att_list = by_exam.get(ex.id, [])
        active = next((a for a in att_list if a.status == "in_progress"), None)
        latest = att_list[-1] if att_list else None
        availability = _exam_availability(ex, now)
        can_start = (
            active is not None
            or (availability == "open" and len(att_list) < ex.max_attempts)
        )
        items.append(
            {
                "id": ex.id,
                "title": ex.title,
                "description": ex.description,
                "duration_minutes": ex.duration_minutes,
                "starts_at": ensure_utc(ex.starts_at).isoformat() if ex.starts_at else None,
                "ends_at": ensure_utc(ex.ends_at).isoformat() if ex.ends_at else None,
                "requires_access_code": bool(ex.access_code_hash),
                "max_attempts": ex.max_attempts,
                "pass_percentage": ex.pass_percentage,
                "negative_marking_enabled": ex.negative_marking_enabled,
                "result_policy": ex.result_policy,
                "question_count": _exam_question_count(ex),
                "attempts_used": len(att_list),
                "active_attempt_id": active.id if active else None,
                "latest_attempt_id": latest.id if latest else None,
                "latest_status": latest.status if latest else None,
                "availability": availability,
                "can_start": can_start,
            }
        )
    return {"exams": items, "server_now": now.isoformat()}


@app.get("/api/student/attempts")
def student_attempt_history(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    finalize_all_expired_attempts(db)
    attempts = (
        db.query(Attempt)
        .filter(Attempt.student_id == user.id)
        .order_by(Attempt.started_at.desc())
        .all()
    )
    exam_map = {
        e.id: e
        for e in db.query(Exam)
        .filter(Exam.id.in_({a.exam_id for a in attempts} or {-1}))
        .all()
    }
    results = []
    for att in attempts:
        exam = exam_map.get(att.exam_id)
        if not exam:
            continue
        if att.status == "in_progress":
            results.append(
                {
                    "attempt_id": att.id,
                    "exam_id": exam.id,
                    "exam_title": exam.title,
                    "attempt_number": att.attempt_number,
                    "status": att.status,
                    "started_at": ensure_utc(att.started_at).isoformat(),
                    "remaining_seconds": _remaining_seconds(att),
                    "score_visible": False,
                    "score": None,
                    "max_score": None,
                    "percentage": None,
                    "passed": None,
                }
            )
        else:
            res = _build_result_payload(att, exam, is_admin=False)
            results.append(res)
    return {"attempts": results}


@app.post("/api/exams/{exam_id}/start")
def start_exam(
    exam_id: int,
    payload: StartExamIn,
    request: Request,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    exam = (
        db.query(Exam)
        .options(selectinload(Exam.exam_questions).selectinload(ExamQuestion.question))
        .filter(Exam.id == exam_id)
        .first()
    )
    if not exam or exam.status != "published":
        raise HTTPException(status_code=404, detail="Exam not found or not published.")

    existing = (
        db.query(Attempt)
        .filter(Attempt.exam_id == exam_id, Attempt.student_id == user.id)
        .order_by(Attempt.attempt_number.asc())
        .all()
    )
    for att in existing:
        if att.status == "in_progress":
            expired = finalize_if_expired(db, att, exam)
            if not expired:
                if att.session_id != (user.active_session_id or ""):
                    events = list(att.integrity_events or [])
                    events.append(
                        {
                            "type": "session_handoff",
                            "at": utcnow().isoformat(),
                            "detail": "Attempt resumed on a new authenticated session",
                        }
                    )
                    att.integrity_events = events
                    att.session_id = user.active_session_id or ""
                    db.commit()
                    db.refresh(att)
                return {"attempt": _serialize_active_attempt(att, exam)}

    now = utcnow()
    starts = ensure_utc(exam.starts_at)
    ends = ensure_utc(exam.ends_at)
    if starts and now < starts:
        raise HTTPException(status_code=403, detail="Exam window has not opened yet.")
    if ends and now >= ends:
        raise HTTPException(status_code=403, detail="Exam window has closed.")

    if len(existing) >= exam.max_attempts:
        raise HTTPException(
            status_code=403, detail="Maximum attempt limit reached for this exam."
        )

    if exam.access_code_hash:
        rate_limiter.check("exam_code", f"{client_ip(request)}:{user.id}:{exam.id}")
        code = (payload.access_code or "").strip()
        if not code or not verify_secret(code, exam.access_code_hash):
            raise HTTPException(status_code=403, detail="Invalid exam access code.")

    try:
        snapshot = resolve_exam_questions(db, exam, randomize_for_attempt=True)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not snapshot:
        raise HTTPException(status_code=409, detail="Exam has no questions.")

    expires_at = now + timedelta(minutes=exam.duration_minutes)
    if ends and ends < expires_at:
        expires_at = ends

    attempt = Attempt(
        exam_id=exam.id,
        student_id=user.id,
        attempt_number=len(existing) + 1,
        status="in_progress",
        session_id=user.active_session_id or "",
        started_at=now,
        expires_at=expires_at,
        question_snapshot=snapshot,
        answers={},
        integrity_events=[
            {
                "type": "exam_started",
                "at": now.isoformat(),
                "detail": f"Attempt #{len(existing) + 1} started",
            }
        ],
    )
    db.add(attempt)
    db.commit()
    db.refresh(attempt)
    return {"attempt": _serialize_active_attempt(attempt, exam)}


def _load_owned_attempt(
    db: Session, attempt_id: int, user: User, *, allow_admin: bool = False
) -> tuple[Attempt, Exam]:
    attempt = db.get(Attempt, attempt_id)
    if not attempt:
        raise HTTPException(status_code=404, detail="Attempt not found.")
    if attempt.student_id != user.id and not (allow_admin and user.role == "admin"):
        raise HTTPException(status_code=403, detail="Access denied to this attempt.")
    exam = db.get(Exam, attempt.exam_id)
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found.")
    finalize_if_expired(db, attempt, exam)
    return attempt, exam


@app.get("/api/attempts/{attempt_id}")
def get_attempt(
    attempt_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    attempt, exam = _load_owned_attempt(db, attempt_id, user, allow_admin=True)
    if attempt.status != "in_progress":
        return {"attempt": _serialize_active_attempt(attempt, exam), "finalized": True}
    return {"attempt": _serialize_active_attempt(attempt, exam), "finalized": False}


@app.put("/api/attempts/{attempt_id}/answers")
def save_answers(
    attempt_id: int,
    payload: SaveAnswersIn,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    attempt, exam = _load_owned_attempt(db, attempt_id, user)
    if attempt.status != "in_progress":
        raise HTTPException(
            status_code=409,
            detail=f"Attempt already finalized ({attempt.status}).",
        )
    merged = _validate_and_merge_answers(attempt, payload.answers)
    attempt.answers = merged
    db.commit()
    db.refresh(attempt)
    return {
        "saved": True,
        "answered_count": len(merged),
        "remaining_seconds": _remaining_seconds(attempt),
    }


@app.post("/api/attempts/{attempt_id}/events")
def log_integrity_event(
    attempt_id: int,
    payload: IntegrityEventIn,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    attempt, _exam = _load_owned_attempt(db, attempt_id, user)
    if attempt.status != "in_progress":
        raise HTTPException(
            status_code=409,
            detail=f"Attempt already finalized ({attempt.status}).",
        )

    if payload.event_type == "tab_hidden":
        attempt.tab_switch_count += 1
    elif payload.event_type in {"window_blur", "fullscreen_exit"}:
        attempt.focus_loss_count += 1

    events = list(attempt.integrity_events or [])
    if len(events) < 200:
        events.append(
            {
                "type": payload.event_type,
                "at": utcnow().isoformat(),
                "detail": payload.detail.strip(),
            }
        )
        attempt.integrity_events = events

    db.commit()
    db.refresh(attempt)
    total_flags = attempt.tab_switch_count + attempt.focus_loss_count
    return {
        "tab_switch_count": attempt.tab_switch_count,
        "focus_loss_count": attempt.focus_loss_count,
        "warning": (
            f"Integrity notice: {total_flags} focus/tab violation(s) logged for administrator review."
        ),
    }


@app.post("/api/attempts/{attempt_id}/submit")
def submit_attempt(
    attempt_id: int,
    payload: SubmitExamIn | None = None,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    attempt, exam = _load_owned_attempt(db, attempt_id, user)
    if attempt.status == "in_progress":
        if payload and payload.answers:
            attempt.answers = _validate_and_merge_answers(attempt, payload.answers)
        finalize_attempt(attempt, exam, status_value="submitted")
        db.commit()
        db.refresh(attempt)

    return _build_result_payload(attempt, exam, is_admin=(user.role == "admin"))


@app.get("/api/attempts/{attempt_id}/results")
def get_attempt_results(
    attempt_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    attempt, exam = _load_owned_attempt(db, attempt_id, user, allow_admin=True)
    if attempt.status == "in_progress":
        raise HTTPException(
            status_code=409, detail="Attempt is still in progress."
        )
    return _build_result_payload(attempt, exam, is_admin=(user.role == "admin"))
