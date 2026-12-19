from __future__ import annotations

import random
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.models import Attempt, Exam, Question, ensure_utc, utcnow


def resolve_exam_questions(
    db: Session,
    exam: Exam,
    *,
    randomize_for_attempt: bool,
) -> list[dict[str, Any]]:
    """Build concrete question items from pinned exam questions + optional random pools."""
    items: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    for eq in sorted(exam.exam_questions, key=lambda x: (x.sort_order, x.id)):
        q = eq.question
        if not q or q.id in seen_ids:
            continue
        seen_ids.add(q.id)
        items.append(
            _snapshot_item(
                q,
                marks=eq.marks if eq.marks is not None else q.default_marks,
                negative_marks=(
                    eq.negative_marks
                    if eq.negative_marks is not None
                    else q.default_negative_marks
                ),
            )
        )

    pool_rules = exam.random_pool_config or []
    if pool_rules:
        all_questions = db.query(Question).order_by(Question.id.asc()).all()
        for idx, rule in enumerate(pool_rules):
            count = int(rule.get("count", 0))
            if count <= 0:
                continue
            subject = (rule.get("subject") or "").strip().lower()
            difficulty = (rule.get("difficulty") or "").strip().lower()
            tag = (rule.get("tag") or "").strip().lower()

            candidates = []
            for q in all_questions:
                if q.id in seen_ids:
                    continue
                if subject and q.subject.strip().lower() != subject:
                    continue
                if difficulty and q.difficulty.strip().lower() != difficulty:
                    continue
                if tag:
                    tags_lower = {str(t).strip().lower() for t in (q.topic_tags or [])}
                    if tag not in tags_lower:
                        continue
                candidates.append(q)

            if len(candidates) < count:
                raise ValueError(
                    f"Pool rule #{idx + 1} requires {count} questions, "
                    f"but only {len(candidates)} matching unpicked questions exist."
                )

            chosen = (
                random.sample(candidates, count)
                if randomize_for_attempt
                else candidates[:count]
            )
            for q in chosen:
                seen_ids.add(q.id)
                marks = (
                    float(rule["marks"])
                    if rule.get("marks") is not None
                    else q.default_marks
                )
                neg = (
                    float(rule["negative_marks"])
                    if rule.get("negative_marks") is not None
                    else q.default_negative_marks
                )
                items.append(_snapshot_item(q, marks=marks, negative_marks=neg))

    if randomize_for_attempt:
        if exam.shuffle_questions:
            random.shuffle(items)
        if exam.shuffle_options:
            for item in items:
                if item["question_type"] != "true_false":
                    random.shuffle(item["options"])

    return items


def _snapshot_item(
    q: Question,
    *,
    marks: float,
    negative_marks: float,
) -> dict[str, Any]:
    return {
        "question_id": q.id,
        "prompt": q.prompt,
        "question_type": q.question_type,
        "subject": q.subject,
        "difficulty": q.difficulty,
        "options": [
            {"id": str(opt["id"]), "text": str(opt["text"])} for opt in q.options
        ],
        "correct_option_ids": [str(cid) for cid in q.correct_option_ids],
        "marks": float(marks),
        "negative_marks": float(negative_marks),
        "explanation": q.explanation or "",
    }


def sanitize_snapshot_for_student(
    snapshot: list[dict[str, Any]],
    *,
    negative_marking_enabled: bool,
) -> list[dict[str, Any]]:
    """Strip answer keys and explanations before sending questions to a student."""
    return [
        {
            "question_id": item["question_id"],
            "prompt": item["prompt"],
            "question_type": item["question_type"],
            "subject": item["subject"],
            "difficulty": item["difficulty"],
            "options": item["options"],
            "marks": item["marks"],
            "negative_marks": (
                item["negative_marks"] if negative_marking_enabled else 0.0
            ),
        }
        for item in snapshot
    ]


def grade_snapshot(
    snapshot: list[dict[str, Any]],
    answers: dict[str, list[str]],
    *,
    negative_marking_enabled: bool,
    pass_percentage: float,
) -> dict[str, Any]:
    total_score = 0.0
    max_score = 0.0
    correct_count = 0
    incorrect_count = 0
    unanswered_count = 0
    breakdown: list[dict[str, Any]] = []

    for item in snapshot:
        qid = str(item["question_id"])
        marks = float(item["marks"])
        neg = float(item["negative_marks"]) if negative_marking_enabled else 0.0
        max_score += marks

        selected = [str(x) for x in answers.get(qid, [])]
        selected_set = set(selected)
        correct_ids = [str(x) for x in item["correct_option_ids"]]
        correct_set = set(correct_ids)

        if not selected_set:
            earned = 0.0
            outcome = "unanswered"
            unanswered_count += 1
        elif selected_set == correct_set:
            earned = marks
            outcome = "correct"
            correct_count += 1
        else:
            earned = -neg
            outcome = "incorrect"
            incorrect_count += 1

        total_score += earned
        breakdown.append(
            {
                "question_id": item["question_id"],
                "prompt": item["prompt"],
                "question_type": item["question_type"],
                "options": item["options"],
                "selected_option_ids": selected,
                "correct_option_ids": correct_ids,
                "marks": marks,
                "negative_marks": neg,
                "earned_marks": round(earned, 2),
                "outcome": outcome,
                "explanation": item.get("explanation", ""),
            }
        )

    score = round(total_score, 2)
    max_score_rounded = round(max_score, 2)
    percentage = (
        round(max(0.0, (score / max_score_rounded) * 100.0), 2)
        if max_score_rounded > 0
        else 0.0
    )
    passed = percentage >= float(pass_percentage)

    return {
        "score": score,
        "max_score": max_score_rounded,
        "percentage": percentage,
        "passed": passed,
        "correct_count": correct_count,
        "incorrect_count": incorrect_count,
        "unanswered_count": unanswered_count,
        "breakdown": breakdown,
    }


def finalize_attempt(
    attempt: Attempt,
    exam: Exam,
    *,
    status_value: str,
    submitted_at: datetime | None = None,
) -> Attempt:
    """Idempotently finalize and grade an in-progress attempt."""
    if attempt.status != "in_progress":
        return attempt

    now = ensure_utc(submitted_at) or utcnow()
    graded = grade_snapshot(
        attempt.question_snapshot or [],
        attempt.answers or {},
        negative_marking_enabled=exam.negative_marking_enabled,
        pass_percentage=exam.pass_percentage,
    )

    attempt.status = status_value
    attempt.submitted_at = now
    attempt.score = graded["score"]
    attempt.max_score = graded["max_score"]
    attempt.percentage = graded["percentage"]
    attempt.passed = graded["passed"]

    events = list(attempt.integrity_events or [])
    events.append(
        {
            "type": status_value,
            "at": now.isoformat(),
            "detail": (
                "Auto-submitted when exam timer expired"
                if status_value == "auto_submitted"
                else "Submitted by student"
            ),
        }
    )
    attempt.integrity_events = events
    return attempt


def finalize_if_expired(db: Session, attempt: Attempt, exam: Exam) -> bool:
    """Check server time against attempt.expires_at; finalize as auto_submitted if expired."""
    if attempt.status != "in_progress":
        return False
    now = utcnow()
    expires_at = ensure_utc(attempt.expires_at)
    if expires_at is not None and now >= expires_at:
        finalize_attempt(
            attempt,
            exam,
            status_value="auto_submitted",
            submitted_at=expires_at,
        )
        db.commit()
        db.refresh(attempt)
        return True
    return False


def finalize_all_expired_attempts(db: Session) -> int:
    """Sweep all expired in-progress attempts across all exams."""
    now = utcnow()
    expired = (
        db.query(Attempt)
        .filter(Attempt.status == "in_progress", Attempt.expires_at <= now)
        .all()
    )
    if not expired:
        return 0

    count = 0
    for attempt in expired:
        exam = db.get(Exam, attempt.exam_id)
        if not exam:
            continue
        expires_at = ensure_utc(attempt.expires_at) or now
        finalize_attempt(
            attempt,
            exam,
            status_value="auto_submitted",
            submitted_at=expires_at,
        )
        count += 1
    db.commit()
    return count


def resolve_result_visibility(
    exam: Exam, *, is_admin: bool
) -> tuple[bool, bool, str]:
    """Return (show_score, show_review, notice)."""
    if is_admin:
        return True, True, ""

    now = utcnow()
    ends_at = ensure_utc(exam.ends_at)
    released = bool(exam.results_published) or (
        ends_at is not None and now >= ends_at
    )

    policy = exam.result_policy
    if policy == "immediate_with_review":
        return True, True, ""
    if policy == "score_only_until_release":
        if released:
            return True, True, ""
        return (
            True,
            False,
            "Answer review is hidden until the exam closes or results are published.",
        )
    if policy == "after_close_or_publish":
        if released:
            return True, True, ""
        return (
            False,
            False,
            "Results are held until the exam closes or the administrator publishes them.",
        )
    return True, True, ""
