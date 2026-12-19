from __future__ import annotations

import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import app.db as db_mod
import app.main as main_mod
from app.config import load_settings, settings
from app.db import Base, build_engine, normalize_database_url
from app.grading import finalize_all_expired_attempts
from app.models import Attempt, Exam, utcnow
from app.security import rate_limiter


@pytest.fixture()
def client_and_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_omnix.db"
    test_engine = build_engine(f"sqlite:///{db_file}")
    test_session_local = sessionmaker(
        bind=test_engine, autoflush=False, expire_on_commit=False
    )

    monkeypatch.setattr(db_mod, "engine", test_engine)
    monkeypatch.setattr(db_mod, "SessionLocal", test_session_local)
    monkeypatch.setattr(main_mod, "engine", test_engine)
    monkeypatch.setattr(main_mod, "SessionLocal", test_session_local)

    def override_get_db():
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    main_mod.app.dependency_overrides[db_mod.get_db] = override_get_db
    rate_limiter.reset()

    with TestClient(main_mod.app) as client:
        yield client, test_session_local

    main_mod.app.dependency_overrides.clear()
    test_engine.dispose()


def _login(client: TestClient, email: str, password: str) -> dict:
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def _register_student(
    client: TestClient,
    email: str = "student1@example.com",
    full_name: str = "Alice Student",
    password: str = "Pass@12345",
) -> dict:
    r = client.post(
        "/api/auth/register",
        json={
            "email": email,
            "full_name": full_name,
            "password": password,
            "role": "admin",  # attempt privilege escalation; must be ignored
        },
    )
    assert r.status_code == 201, r.text
    data = r.json()
    assert data["user"]["role"] == "student"
    return data


def _csrf(data: dict) -> dict[str, str]:
    return {"X-CSRF-Token": data["csrf_token"]}


def test_health_and_url_normalization(client_and_db):
    client, _ = client_and_db
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "database": "ok"}
    assert normalize_database_url("postgres://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert normalize_database_url("postgresql://u:p@h/db") == "postgresql+psycopg://u:p@h/db"


def test_auth_rbac_csrf_single_session_and_rate_limit(client_and_db):
    client, _ = client_and_db
    admin = _login(client, settings.admin_email, settings.admin_password)
    assert admin["user"]["role"] == "admin"

    # CSRF check rejects state-changing calls without X-CSRF-Token
    r_no_csrf = client.post(
        "/api/admin/questions",
        json={
            "prompt": "2+2?",
            "question_type": "single_choice",
            "options": [{"id": "a", "text": "3"}, {"id": "b", "text": "4"}],
            "correct_option_ids": ["b"],
        },
    )
    assert r_no_csrf.status_code == 403

    # Register student on separate client cookie jar; verify role lock & RBAC
    with TestClient(main_mod.app) as student_client:
        s1 = _register_student(student_client)
        r_forbidden = student_client.get("/api/admin/questions")
        assert r_forbidden.status_code == 403

        # Logging in from a second client invalidates the first session
        with TestClient(main_mod.app) as second_client:
            _login(second_client, "student1@example.com", "Pass@12345")
            r_stale = student_client.get("/api/auth/me")
            assert r_stale.status_code == 401
            assert "superseded" in r_stale.json()["detail"].lower()

        # Cross-origin blocked on login
        r_origin = student_client.post(
            "/api/auth/login",
            headers={"Origin": "https://evil.example.com"},
            json={"email": "student1@example.com", "password": "Pass@12345"},
        )
        assert r_origin.status_code == 403

        # Rate limiter triggers after repeated failed attempts
        rate_limiter.reset()
        for _ in range(settings.rate_limit_max_attempts):
            bad = student_client.post(
                "/api/auth/login",
                json={"email": "student1@example.com", "password": "wrong"},
            )
            assert bad.status_code == 401
        throttled = student_client.post(
            "/api/auth/login",
            json={"email": "student1@example.com", "password": "wrong"},
        )
        assert throttled.status_code == 429
        _ = s1


def test_question_bank_crud_import_export_and_exam_flow(client_and_db):
    client, _ = client_and_db
    admin = _login(client, settings.admin_email, settings.admin_password)
    headers = _csrf(admin)

    # Create single_choice, multi_choice, and CSV-imported true_false questions
    q1 = client.post(
        "/api/admin/questions",
        headers=headers,
        json={
            "prompt": "Which HTTP status means Unauthorized?",
            "question_type": "single_choice",
            "subject": "Web",
            "topic_tags": ["http", "auth"],
            "difficulty": "easy",
            "options": [
                {"id": "a", "text": "200"},
                {"id": "b", "text": "401"},
                {"id": "c", "text": "500"},
            ],
            "correct_option_ids": ["b"],
            "default_marks": 4,
            "default_negative_marks": 1,
            "explanation": "401 indicates missing/invalid authentication.",
        },
    )
    assert q1.status_code == 201, q1.text
    q1_id = q1.json()["question"]["id"]

    q2 = client.post(
        "/api/admin/questions",
        headers=headers,
        json={
            "prompt": "Select prime numbers.",
            "question_type": "multi_choice",
            "subject": "Math",
            "topic_tags": ["primes"],
            "difficulty": "medium",
            "options": [
                {"id": "a", "text": "2"},
                {"id": "b", "text": "3"},
                {"id": "c", "text": "4"},
            ],
            "correct_option_ids": ["a", "b"],
            "default_marks": 4,
            "default_negative_marks": 1,
        },
    )
    assert q2.status_code == 201, q2.text
    q2_id = q2.json()["question"]["id"]

    csv_payload = (
        "prompt,question_type,subject,difficulty,topic_tags,options,correct_options,default_marks,default_negative_marks,explanation\n"
        '"Python is dynamically typed.",true_false,Python,easy,"basics,types",True|False,True,2,0.5,"Types are checked at runtime."\n'
    )
    imp = client.post(
        "/api/admin/questions/import",
        headers=headers,
        json={"csv_text": csv_payload},
    )
    assert imp.status_code == 201, imp.text
    assert imp.json()["imported_count"] == 1

    exp = client.get("/api/admin/questions/export")
    assert exp.status_code == 200
    assert len(exp.json()["questions"]) == 3

    # Create exam combining 2 pinned questions + 1 random Python pool draw + access code + negative marking
    ex_resp = client.post(
        "/api/admin/exams",
        headers=headers,
        json={
            "title": "Midterm Security & CS",
            "description": "Timed exam test",
            "duration_minutes": 30,
            "access_code": "SECRET99",
            "max_attempts": 1,
            "pass_percentage": 50.0,
            "shuffle_questions": True,
            "shuffle_options": True,
            "negative_marking_enabled": True,
            "result_policy": "immediate_with_review",
            "status": "published",
            "questions": [
                {"question_id": q1_id},
                {"question_id": q2_id},
            ],
            "random_pool_config": [
                {"subject": "Python", "difficulty": "easy", "count": 1}
            ],
        },
    )
    assert ex_resp.status_code == 201, ex_resp.text
    exam_id = ex_resp.json()["exam"]["id"]
    assert ex_resp.json()["exam"]["question_count"] == 3

    # Updating the same exam with overlapping pinned questions works cleanly
    upd = client.put(
        f"/api/admin/exams/{exam_id}",
        headers=headers,
        json={
            "title": "Midterm Security & CS v2",
            "description": "Updated",
            "duration_minutes": 30,
            "max_attempts": 1,
            "pass_percentage": 50.0,
            "shuffle_questions": True,
            "shuffle_options": True,
            "negative_marking_enabled": True,
            "result_policy": "immediate_with_review",
            "status": "published",
            "questions": [{"question_id": q1_id}, {"question_id": q2_id}],
            "random_pool_config": [
                {"subject": "Python", "difficulty": "easy", "count": 1}
            ],
        },
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["exam"]["requires_access_code"] is True

    # Student flow with separate client
    with TestClient(main_mod.app) as sc:
        stu = _register_student(sc, email="s_exam@example.com", full_name="=EVIL_CSV_NAME")
        sh = _csrf(stu)

        # Wrong access code blocked
        bad_start = sc.post(f"/api/exams/{exam_id}/start", headers=sh, json={"access_code": "NOPE"})
        assert bad_start.status_code == 403

        # Correct access code starts attempt
        start = sc.post(f"/api/exams/{exam_id}/start", headers=sh, json={"access_code": "SECRET99"})
        assert start.status_code == 200, start.text
        att = start.json()["attempt"]
        att_id = att["id"]
        assert len(att["questions"]) == 3

        # Security check: zero answer key or explanation leakage in active attempt
        for item in att["questions"]:
            assert "correct_option_ids" not in item
            assert "explanation" not in item

        # Autosave: q1 correct (+4), q2 wrong (-1), q3 unanswered (0) -> 3 / 10 = 30% (fail)
        q1_item = next(x for x in att["questions"] if x["question_id"] == q1_id)
        q2_item = next(x for x in att["questions"] if x["question_id"] == q2_id)
        opt_401 = next(o["id"] for o in q1_item["options"] if o["text"] == "401")
        opt_4 = next(o["id"] for o in q2_item["options"] if o["text"] == "4")

        save1 = sc.put(
            f"/api/attempts/{att_id}/answers",
            headers=sh,
            json={"answers": {str(q1_id): [opt_401], str(q2_id): [opt_4]}},
        )
        assert save1.status_code == 200

        # Resume preserves saved answers
        resumed = sc.post(f"/api/exams/{exam_id}/start", headers=sh, json={})
        assert resumed.status_code == 200
        assert resumed.json()["attempt"]["id"] == att_id
        assert resumed.json()["attempt"]["answers"][str(q1_id)] == [opt_401]

        # Integrity event logging
        ev = sc.post(
            f"/api/attempts/{att_id}/events",
            headers=sh,
            json={"event_type": "tab_hidden", "detail": "Switched tab"},
        )
        assert ev.status_code == 200
        assert ev.json()["tab_switch_count"] == 1

        # Submit and verify deterministic negative marking score
        sub = sc.post(f"/api/attempts/{att_id}/submit", headers=sh, json={})
        assert sub.status_code == 200
        res = sub.json()
        assert res["status"] == "submitted"
        assert res["score"] == 3.0
        assert res["max_score"] == 10.0
        assert res["percentage"] == 30.0
        assert res["passed"] is False
        assert len(res["breakdown"]) == 3

        # Max attempts enforced
        second_try = sc.post(
            f"/api/exams/{exam_id}/start", headers=sh, json={"access_code": "SECRET99"}
        )
        assert second_try.status_code == 403

    # Admin analytics & formula-injection-safe CSV export
    ana = client.get(f"/api/admin/exams/{exam_id}/analytics")
    assert ana.status_code == 200
    assert ana.json()["metrics"]["total_attempts"] == 1
    assert ana.json()["metrics"]["flagged_count"] == 1

    csv_resp = client.get(f"/api/admin/exams/{exam_id}/results.csv")
    assert csv_resp.status_code == 200
    assert "'=EVIL_CSV_NAME" in csv_resp.text


def test_auto_submission_on_expiry_and_result_visibility_policies(client_and_db):
    client, SessionMaker = client_and_db
    admin = _login(client, settings.admin_email, settings.admin_password)
    headers = _csrf(admin)

    q = client.post(
        "/api/admin/questions",
        headers=headers,
        json={
            "prompt": "Capital of France?",
            "question_type": "single_choice",
            "subject": "Geo",
            "difficulty": "easy",
            "options": [{"id": "a", "text": "Paris"}, {"id": "b", "text": "Rome"}],
            "correct_option_ids": ["a"],
            "default_marks": 5,
        },
    ).json()["question"]

    ex = client.post(
        "/api/admin/exams",
        headers=headers,
        json={
            "title": "Held Results Exam",
            "duration_minutes": 10,
            "max_attempts": 1,
            "pass_percentage": 60.0,
            "result_policy": "after_close_or_publish",
            "status": "published",
            "questions": [{"question_id": q["id"]}],
        },
    ).json()["exam"]

    with TestClient(main_mod.app) as sc:
        stu = _register_student(sc, email="timer@example.com", full_name="Timer Tester")
        sh = _csrf(stu)
        att = sc.post(f"/api/exams/{ex['id']}/start", headers=sh, json={}).json()["attempt"]
        att_id = att["id"]

        # Student saves an answer before timer runs out
        r_save = sc.put(
            f"/api/attempts/{att_id}/answers",
            headers=sh,
            json={"answers": {str(q["id"]): ["a"]}},
        )
        assert r_save.status_code == 200

        # Simulate server timer expiration and run background reaper sweep
        with SessionMaker() as db:
            db_att = db.get(Attempt, att_id)
            assert db_att is not None
            db_att.expires_at = utcnow() - timedelta(seconds=2)
            db.commit()

            swept = finalize_all_expired_attempts(db)
            assert swept == 1

        # Late answer save after expiry must be rejected (409)
        late = sc.put(
            f"/api/attempts/{att_id}/answers",
            headers=sh,
            json={"answers": {str(q["id"]): ["b"]}},
        )
        assert late.status_code == 409

        # Held result policy hides score & breakdown until admin publishes
        held_res = sc.get(f"/api/attempts/{att_id}/results")
        assert held_res.status_code == 200
        held_data = held_res.json()
        assert held_data["status"] == "auto_submitted"
        assert held_data["score_visible"] is False
        assert held_data["score"] is None
        assert held_data["breakdown"] == []

        # Admin publishes results -> student now sees full auto-graded score (5/5 = 100%)
        pub = client.post(
            f"/api/admin/exams/{ex['id']}/publish-results",
            headers=headers,
            json={"published": True},
        )
        assert pub.status_code == 200

        released = sc.get(f"/api/attempts/{att_id}/results").json()
        assert released["score_visible"] is True
        assert released["review_visible"] is True
        assert released["score"] == 5.0
        assert released["percentage"] == 100.0
        assert released["passed"] is True


def test_schedule_windows_deadline_cap_isolation_and_score_only_policy(client_and_db):
    client, SessionMaker = client_and_db
    admin = _login(client, settings.admin_email, settings.admin_password)
    headers = _csrf(admin)

    q = client.post(
        "/api/admin/questions",
        headers=headers,
        json={
            "prompt": "HTTP runs over which default port?",
            "question_type": "single_choice",
            "subject": "Net",
            "difficulty": "easy",
            "options": [{"id": "a", "text": "80"}, {"id": "b", "text": "22"}],
            "correct_option_ids": ["a"],
            "default_marks": 2,
        },
    ).json()["question"]

    now = utcnow()
    # Upcoming exam cannot be started
    upcoming = client.post(
        "/api/admin/exams",
        headers=headers,
        json={
            "title": "Upcoming Exam",
            "duration_minutes": 15,
            "starts_at": (now + timedelta(hours=1)).isoformat(),
            "ends_at": (now + timedelta(hours=2)).isoformat(),
            "status": "published",
            "questions": [{"question_id": q["id"]}],
        },
    ).json()["exam"]

    # Exam ending in 3 minutes caps a 60-minute duration to ends_at
    ending_soon = client.post(
        "/api/admin/exams",
        headers=headers,
        json={
            "title": "Closing Soon Exam",
            "duration_minutes": 60,
            "starts_at": (now - timedelta(minutes=5)).isoformat(),
            "ends_at": (now + timedelta(minutes=3)).isoformat(),
            "result_policy": "score_only_until_release",
            "status": "published",
            "questions": [{"question_id": q["id"]}],
        },
    ).json()["exam"]

    with TestClient(main_mod.app) as sc1, TestClient(main_mod.app) as sc2:
        s1 = _register_student(sc1, email="s1_iso@example.com", full_name="Student One")
        s2 = _register_student(sc2, email="s2_iso@example.com", full_name="Student Two")
        sh1, sh2 = _csrf(s1), _csrf(s2)

        assert sc1.post(f"/api/exams/{upcoming['id']}/start", headers=sh1, json={}).status_code == 403

        att = sc1.post(f"/api/exams/{ending_soon['id']}/start", headers=sh1, json={}).json()["attempt"]
        att_id = att["id"]
        # Capped remaining seconds must be <= 180s (3 min), not 3600s
        assert 0 < att["remaining_seconds"] <= 185

        # Cross-student isolation
        assert sc2.get(f"/api/attempts/{att_id}").status_code == 403
        assert sc2.put(f"/api/attempts/{att_id}/answers", headers=sh2, json={"answers": {str(q["id"]): ["a"]}}).status_code == 403
        assert sc2.post(f"/api/attempts/{att_id}/submit", headers=sh2, json={}).status_code == 403

        # Answer validation rejects bogus option IDs and multi-selection on single_choice
        assert sc1.put(f"/api/attempts/{att_id}/answers", headers=sh1, json={"answers": {str(q["id"]): ["bad_opt"]}}).status_code == 422
        assert sc1.put(f"/api/attempts/{att_id}/answers", headers=sh1, json={"answers": {str(q["id"]): ["a", "b"]}}).status_code == 422

        # Submit with correct answer
        sub = sc1.post(
            f"/api/attempts/{att_id}/submit",
            headers=sh1,
            json={"answers": {str(q["id"]): ["a"]}},
        )
        assert sub.status_code == 200
        res = sub.json()
        # score_only_until_release shows score immediately, hides answer breakdown
        assert res["score_visible"] is True
        assert res["review_visible"] is False
        assert res["score"] == 2.0
        assert res["breakdown"] == []

        # Deleting the question from the bank does not erase historical snapshot/results
        assert client.delete(f"/api/admin/questions/{q['id']}", headers=headers).status_code == 200

        # Once admin publishes results, review breakdown is unlocked from snapshot
        assert client.post(
            f"/api/admin/exams/{ending_soon['id']}/publish-results",
            headers=headers,
            json={"published": True},
        ).status_code == 200
        unlocked = sc1.get(f"/api/attempts/{att_id}/results").json()
        assert unlocked["review_visible"] is True
        assert len(unlocked["breakdown"]) == 1
        assert unlocked["breakdown"][0]["correct_option_ids"] == ["a"]


def test_admin_user_management_reaper_loop_and_prod_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Verify production config refuses missing secret / default password
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("OMNIX_SESSION_SECRET", "short")
    monkeypatch.setenv("OMNIX_ADMIN_PASSWORD", "Admin@12345")
    with pytest.raises(RuntimeError):
        load_settings()

    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.delenv("OMNIX_SESSION_SECRET", raising=False)
    monkeypatch.delenv("OMNIX_ADMIN_PASSWORD", raising=False)

    # Verify background reaper task auto-submits expired attempt without any HTTP request
    db_file = tmp_path / "reaper.db"
    test_engine = build_engine(f"sqlite:///{db_file}")
    test_session_local = sessionmaker(
        bind=test_engine, autoflush=False, expire_on_commit=False
    )
    monkeypatch.setattr(db_mod, "engine", test_engine)
    monkeypatch.setattr(db_mod, "SessionLocal", test_session_local)
    monkeypatch.setattr(main_mod, "engine", test_engine)
    monkeypatch.setattr(main_mod, "SessionLocal", test_session_local)
    monkeypatch.setattr(main_mod, "settings", replace(settings, auto_submit_poll_seconds=1))

    def override_get_db():
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    main_mod.app.dependency_overrides[db_mod.get_db] = override_get_db
    rate_limiter.reset()

    with TestClient(main_mod.app) as client:
        admin = _login(client, settings.admin_email, settings.admin_password)
        ah = _csrf(admin)

        created_stu = client.post(
            "/api/admin/users",
            headers=ah,
            json={
                "email": "managed@example.com",
                "full_name": "Managed Student",
                "password": "Password@99",
                "role": "student",
            },
        )
        assert created_stu.status_code == 201
        stu_id = created_stu.json()["user"]["id"]

        # Self-disable blocked
        assert client.patch(
            f"/api/admin/users/{admin['user']['id']}",
            headers=ah,
            json={"is_active": False},
        ).status_code == 400

        q = client.post(
            "/api/admin/questions",
            headers=ah,
            json={
                "prompt": "1+1?",
                "question_type": "single_choice",
                "options": [{"id": "a", "text": "2"}, {"id": "b", "text": "3"}],
                "correct_option_ids": ["a"],
            },
        ).json()["question"]
        ex = client.post(
            "/api/admin/exams",
            headers=ah,
            json={
                "title": "Reaper Exam",
                "duration_minutes": 10,
                "status": "published",
                "questions": [{"question_id": q["id"]}],
            },
        ).json()["exam"]

        with TestClient(main_mod.app) as sc:
            s_login = _login(sc, "managed@example.com", "Password@99")
            sh = _csrf(s_login)
            att_id = sc.post(f"/api/exams/{ex['id']}/start", headers=sh, json={}).json()["attempt"]["id"]
            assert sc.put(
                f"/api/attempts/{att_id}/answers",
                headers=sh,
                json={"answers": {str(q["id"]): ["a"]}},
            ).status_code == 200

            with test_session_local() as db:
                att = db.get(Attempt, att_id)
                assert att is not None
                att.expires_at = utcnow() - timedelta(seconds=1)
                db.commit()

            # Wait briefly for the background reaper task to run automatically
            deadline = time.monotonic() + 3.0
            final_status = "in_progress"
            while time.monotonic() < deadline:
                with test_session_local() as db:
                    att = db.get(Attempt, att_id)
                    if att and att.status != "in_progress":
                        final_status = att.status
                        break
                time.sleep(0.2)
            assert final_status == "auto_submitted"

            # Disabling user immediately revokes their active session
            assert client.patch(
                f"/api/admin/users/{stu_id}",
                headers=ah,
                json={"is_active": False},
            ).status_code == 200
            assert sc.get("/api/auth/me").status_code == 401

    main_mod.app.dependency_overrides.clear()
    test_engine.dispose()
