"use strict";

// ---------------------------------------------------------------------------
// Safe DOM helpers (never interpolate untrusted strings into innerHTML)
// ---------------------------------------------------------------------------

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") {
      node.className = v;
    } else if (k === "dataset") {
      Object.assign(node.dataset, v);
    } else if (k.startsWith("on") && typeof v === "function") {
      node.addEventListener(k.slice(2).toLowerCase(), v);
    } else if (k in node && k !== "list") {
      node[k] = v;
    } else {
      node.setAttribute(k, String(v));
    }
  }
  const list = Array.isArray(children) ? children : [children];
  for (const child of list) {
    if (child === null || child === undefined || child === false) continue;
    node.appendChild(
      child instanceof Node ? child : document.createTextNode(String(child))
    );
  }
  return node;
}

function toast(message, kind = "info") {
  const region = document.getElementById("toast-region");
  const item = el("div", { class: `toast ${kind}` }, message);
  region.appendChild(item);
  setTimeout(() => item.remove(), 4200);
}

function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString();
}

function toDatetimeLocalValue(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(
    d.getHours()
  )}:${pad(d.getMinutes())}`;
}

function formatDurationMMSS(totalSec) {
  const s = Math.max(0, Math.floor(totalSec));
  const hrs = Math.floor(s / 3600);
  const mins = Math.floor((s % 3600) / 60);
  const secs = s % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return hrs > 0 ? `${pad(hrs)}:${pad(mins)}:${pad(secs)}` : `${pad(mins)}:${pad(secs)}`;
}

// ---------------------------------------------------------------------------
// App State & API Client
// ---------------------------------------------------------------------------

const state = {
  user: null,
  csrfToken: "",
  loading: true,
  authMode: "login",
  studentTab: "exams",
  adminTab: "exams",
  exams: [],
  studentAttempts: [],
  activeAttempt: null,
  activeQuestionIdx: 0,
  saveStatus: "Saved",
  integrityWarning: "",
  resultView: null,
  adminQuestions: [],
  adminSubjects: [],
  questionFilters: { q: "", subject: "", difficulty: "" },
  adminExams: [],
  adminUsers: [],
  analyticsView: null,
  modal: null,
};

async function runAction(fn) {
  try {
    await fn();
  } catch (err) {
    if (err.message !== "Unauthorized") {
      toast(err.message || "Action failed", "error");
    }
  }
}

let timerInterval = null;
let attemptDeadlinePerfMs = 0;
let autoSubmitTriggered = false;
let pendingSavePromise = Promise.resolve();
let lastIntegrityEventMs = 0;

async function api(path, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  const headers = { ...(options.headers || {}) };
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (state.csrfToken && ["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
    headers["X-CSRF-Token"] = state.csrfToken;
  }

  const res = await fetch(path, {
    method,
    headers,
    credentials: "same-origin",
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
  });

  if (res.status === 401 && path !== "/api/auth/me" && path !== "/api/auth/login") {
    clearExamRunnerTimers();
    state.user = null;
    state.csrfToken = "";
    state.activeAttempt = null;
    toast("Session ended or signed in elsewhere. Please log in again.", "warning");
    render();
    throw new Error("Unauthorized");
  }

  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: text };
  }

  if (!res.ok) {
    const err = new Error((data && data.detail) || `Request failed (${res.status})`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

// ---------------------------------------------------------------------------
// Lifecycle & Data Loaders
// ---------------------------------------------------------------------------

async function bootstrap() {
  try {
    const me = await api("/api/auth/me");
    state.user = me.user;
    state.csrfToken = me.csrf_token;
    await loadRoleHome();
  } catch {
    state.user = null;
  } finally {
    state.loading = false;
    render();
  }
}

async function loadRoleHome() {
  if (!state.user) return;
  if (state.user.role === "admin") {
    await Promise.all([loadAdminExams(), loadAdminQuestions(), loadAdminUsers()]);
  } else {
    await Promise.all([loadStudentExams(), loadStudentAttempts()]);
  }
}

async function loadStudentExams() {
  const data = await api("/api/exams");
  state.exams = data.exams || [];
}

async function loadStudentAttempts() {
  const data = await api("/api/student/attempts");
  state.studentAttempts = data.attempts || [];
}

async function loadAdminQuestions(filters = {}) {
  const params = new URLSearchParams();
  if (filters.q) params.set("q", filters.q);
  if (filters.subject) params.set("subject", filters.subject);
  if (filters.difficulty) params.set("difficulty", filters.difficulty);
  if (filters.question_type) params.set("question_type", filters.question_type);
  const qs = params.toString() ? `?${params.toString()}` : "";
  const data = await api(`/api/admin/questions${qs}`);
  state.adminQuestions = data.questions || [];
  state.adminSubjects = data.subjects || [];
}

async function loadAdminExams() {
  const data = await api("/api/admin/exams");
  state.adminExams = data.exams || [];
}

async function loadAdminUsers() {
  const data = await api("/api/admin/users");
  state.adminUsers = data.users || [];
}

// ---------------------------------------------------------------------------
// Active Exam Runner & Proctoring Listeners
// ---------------------------------------------------------------------------

function clearExamRunnerTimers() {
  if (timerInterval) {
    clearInterval(timerInterval);
    timerInterval = null;
  }
}

function enterAttempt(attempt) {
  clearExamRunnerTimers();
  state.activeAttempt = attempt;
  state.activeQuestionIdx = 0;
  state.resultView = null;
  state.saveStatus = "Saved";
  state.integrityWarning = "";
  autoSubmitTriggered = false;
  attemptDeadlinePerfMs =
    performance.now() + Math.max(0, attempt.remaining_seconds) * 1000;

  timerInterval = setInterval(() => {
    if (!state.activeAttempt) return;
    const rem = Math.max(0, Math.ceil((attemptDeadlinePerfMs - performance.now()) / 1000));
    state.activeAttempt.remaining_seconds = rem;
    const pill = document.getElementById("exam-timer-pill");
    if (pill) {
      pill.textContent = `Time Left: ${formatDurationMMSS(rem)}`;
      pill.className = "timer-pill";
      if (rem <= 60) pill.classList.add("danger");
      else if (rem <= 300) pill.classList.add("warning");
    }
    if (rem <= 0 && !autoSubmitTriggered) {
      autoSubmitTriggered = true;
      submitActiveAttempt(true);
    }
  }, 500);

  render();
}

async function recordIntegrityEvent(eventType, detail = "") {
  if (!state.activeAttempt) return;
  const now = Date.now();
  if (now - lastIntegrityEventMs < 700) return;
  lastIntegrityEventMs = now;
  try {
    const res = await api(`/api/attempts/${state.activeAttempt.id}/events`, {
      method: "POST",
      body: { event_type: eventType, detail },
    });
    if (state.activeAttempt) {
      state.activeAttempt.tab_switch_count = res.tab_switch_count;
      state.activeAttempt.focus_loss_count = res.focus_loss_count;
      state.integrityWarning = res.warning;
      const warnEl = document.getElementById("integrity-banner");
      if (warnEl) {
        warnEl.textContent = res.warning;
        warnEl.style.display = "block";
      }
      toast(res.warning, "warning");
    }
  } catch (err) {
    if (err.status === 409) {
      await handleAttemptFinalizedOutside();
    }
  }
}

document.addEventListener("visibilitychange", () => {
  if (state.activeAttempt && document.hidden) {
    recordIntegrityEvent("tab_hidden", "Browser tab hidden or switched");
  }
});

window.addEventListener("blur", () => {
  if (state.activeAttempt && !document.hidden) {
    recordIntegrityEvent("window_blur", "Exam window lost focus");
  }
});

async function handleAttemptFinalizedOutside() {
  if (!state.activeAttempt) return;
  const attemptId = state.activeAttempt.id;
  clearExamRunnerTimers();
  state.activeAttempt = null;
  try {
    state.resultView = await api(`/api/attempts/${attemptId}/results`);
  } catch (err) {
    toast(err.message, "error");
  }
  await loadRoleHome();
  render();
}

function selectOption(questionId, optionId, qType) {
  if (!state.activeAttempt) return;
  const key = String(questionId);
  const current = [...(state.activeAttempt.answers[key] || [])];
  let updated;
  if (qType === "multi_choice") {
    const idx = current.indexOf(optionId);
    if (idx >= 0) current.splice(idx, 1);
    else current.push(optionId);
    updated = current;
  } else {
    updated = [optionId];
  }
  if (updated.length > 0) state.activeAttempt.answers[key] = updated;
  else delete state.activeAttempt.answers[key];

  persistSingleAnswer(key, updated);
  render();
}

function clearQuestionAnswer(questionId) {
  if (!state.activeAttempt) return;
  const key = String(questionId);
  delete state.activeAttempt.answers[key];
  persistSingleAnswer(key, []);
  render();
}

function persistSingleAnswer(key, selected) {
  if (!state.activeAttempt) return;
  const attemptId = state.activeAttempt.id;
  state.saveStatus = "Saving...";
  const badge = document.getElementById("autosave-status");
  if (badge) badge.textContent = "Saving...";

  pendingSavePromise = pendingSavePromise
    .catch(() => {})
    .then(async () => {
      try {
        await api(`/api/attempts/${attemptId}/answers`, {
          method: "PUT",
          body: { answers: { [key]: selected } },
        });
        state.saveStatus = "Saved";
        const b = document.getElementById("autosave-status");
        if (b) b.textContent = "Saved";
      } catch (err) {
        if (err.status === 409) {
          await handleAttemptFinalizedOutside();
        } else {
          state.saveStatus = "Save retry needed";
          toast(`Autosave warning: ${err.message}`, "error");
        }
      }
    });
}

async function submitActiveAttempt(isAuto = false) {
  if (!state.activeAttempt) return;
  const attemptId = state.activeAttempt.id;
  if (!isAuto) {
    const unanswered =
      state.activeAttempt.questions.length -
      Object.keys(state.activeAttempt.answers || {}).length;
    const msg =
      unanswered > 0
        ? `You still have ${unanswered} unanswered question(s). Submit exam now?`
        : "Submit your exam now? Answers cannot be changed after submission.";
    if (!window.confirm(msg)) return;
  }

  try {
    await pendingSavePromise;
  } catch {
    // ignore prior transient save error; submit sends full answers
  }

  try {
    const payload = isAuto ? {} : { answers: state.activeAttempt.answers || {} };
    const result = await api(`/api/attempts/${attemptId}/submit`, {
      method: "POST",
      body: payload,
    });
    clearExamRunnerTimers();
    state.activeAttempt = null;
    state.resultView = result;
    toast(
      result.status === "auto_submitted"
        ? "Time expired — exam was auto-submitted."
        : "Exam submitted successfully."
    );
    await loadRoleHome();
    render();
  } catch (err) {
    toast(err.message, "error");
  }
}

// ---------------------------------------------------------------------------
// Auth Views
// ---------------------------------------------------------------------------

function renderAuthView() {
  const isLogin = state.authMode === "login";
  const emailInput = el("input", { type: "email", required: true, placeholder: "you@example.com" });
  const nameInput = el("input", { type: "text", required: true, placeholder: "Full Name" });
  const passInput = el("input", {
    type: "password",
    required: true,
    minLength: isLogin ? 1 : 8,
    placeholder: isLogin ? "Password" : "At least 8 characters",
  });
  const errBox = el("div", { class: "alert alert-danger", style: "display:none" });

  const form = el(
    "form",
    {
      onsubmit: async (e) => {
        e.preventDefault();
        errBox.style.display = "none";
        try {
          const endpoint = isLogin ? "/api/auth/login" : "/api/auth/register";
          const body = isLogin
            ? { email: emailInput.value, password: passInput.value }
            : {
                email: emailInput.value,
                full_name: nameInput.value,
                password: passInput.value,
              };
          const res = await api(endpoint, { method: "POST", body });
          state.user = res.user;
          state.csrfToken = res.csrf_token;
          await loadRoleHome();
          render();
        } catch (err) {
          errBox.textContent = err.message;
          errBox.style.display = "block";
        }
      },
    },
    [
      errBox,
      !isLogin && el("div", { class: "form-group" }, [el("label", {}, "Full Name"), nameInput]),
      el("div", { class: "form-group" }, [el("label", {}, "Email"), emailInput]),
      el("div", { class: "form-group" }, [el("label", {}, "Password"), passInput]),
      el(
        "button",
        { type: "submit", class: "btn btn-primary", style: "width:100%" },
        isLogin ? "Sign In" : "Create Student Account"
      ),
    ]
  );

  return el("div", { class: "auth-wrapper" }, [
    el("div", { class: "card" }, [
      el("div", { class: "brand", style: "margin-bottom:0.75rem" }, [
        el("div", { class: "brand-mark" }, "O"),
        el("span", {}, "Omnix Examination Platform"),
      ]),
      el(
        "p",
        { class: "muted", style: "margin-top:0" },
        "Secure role-based online exams with server-enforced timers and instant grading."
      ),
      el("div", { class: "nav-tabs", style: "margin-bottom:1rem" }, [
        el(
          "button",
          {
            type: "button",
            class: `nav-tab ${isLogin ? "active" : ""}`,
            onclick: () => {
              state.authMode = "login";
              render();
            },
          },
          "Login"
        ),
        el(
          "button",
          {
            type: "button",
            class: `nav-tab ${!isLogin ? "active" : ""}`,
            onclick: () => {
              state.authMode = "register";
              render();
            },
          },
          "Student Registration"
        ),
      ]),
      form,
    ]),
  ]);
}

// ---------------------------------------------------------------------------
// Student Views
// ---------------------------------------------------------------------------

function renderExamRunner() {
  const att = state.activeAttempt;
  const qList = att.questions || [];
  const q = qList[state.activeQuestionIdx] || qList[0];
  const answeredCount = Object.keys(att.answers || {}).length;
  const rem = att.remaining_seconds;
  let timerCls = "timer-pill";
  if (rem <= 60) timerCls += " danger";
  else if (rem <= 300) timerCls += " warning";

  const headerBar = el("header", { class: "runner-bar" }, [
    el("div", {}, [
      el("strong", {}, att.exam_title),
      el(
        "div",
        { class: "muted" },
        `Attempt #${att.attempt_number} · ${answeredCount}/${qList.length} answered`
      ),
    ]),
    el("div", { class: "row" }, [
      el("span", { id: "autosave-status", class: "badge" }, state.saveStatus),
      el(
        "span",
        { id: "exam-timer-pill", class: timerCls, "aria-live": "polite" },
        `Time Left: ${formatDurationMMSS(rem)}`
      ),
      el(
        "button",
        {
          type: "button",
          class: "btn btn-primary",
          onclick: () => submitActiveAttempt(false),
        },
        "Submit Exam"
      ),
    ]),
  ]);

  const warningBanner = el(
    "div",
    {
      id: "integrity-banner",
      class: "alert alert-warning",
      style: state.integrityWarning ? "display:block" : "display:none",
    },
    state.integrityWarning
  );

  const paletteCard = el("aside", { class: "card" }, [
    el("h3", { class: "card-title", style: "margin-bottom:0.75rem" }, "Questions"),
    el(
      "div",
      { class: "palette-grid" },
      qList.map((item, idx) => {
        const isAns = Boolean((att.answers[String(item.question_id)] || []).length);
        const cls = [
          "palette-btn",
          isAns ? "answered" : "",
          idx === state.activeQuestionIdx ? "current" : "",
        ]
          .filter(Boolean)
          .join(" ");
        return el(
          "button",
          {
            type: "button",
            class: cls,
            onclick: () => {
              state.activeQuestionIdx = idx;
              render();
            },
          },
          String(idx + 1)
        );
      })
    ),
    el(
      "p",
      { class: "muted", style: "margin-top:0.85rem; margin-bottom:0" },
      "Leaving this tab or window logs an integrity warning for review."
    ),
  ]);

  const selected = att.answers[String(q.question_id)] || [];
  const isMulti = q.question_type === "multi_choice";
  const negText =
    att.negative_marking_enabled && q.negative_marks > 0
      ? ` · -${q.negative_marks} wrong`
      : "";

  const questionCard = el("section", { class: "card" }, [
    el("div", { class: "card-header" }, [
      el("div", {}, [
        el(
          "span",
          { class: "badge badge-primary" },
          `Question ${state.activeQuestionIdx + 1} of ${qList.length}`
        ),
        " ",
        el("span", { class: "badge" }, isMulti ? "Multiple Select" : "Single Choice"),
        " ",
        el("span", { class: "badge" }, `${q.marks} mark(s)${negText}`),
      ]),
      el("span", { class: "muted" }, `${q.subject} · ${q.difficulty}`),
    ]),
    el("p", { style: "font-size:1.05rem; font-weight:550; margin-top:0" }, q.prompt),
    el(
      "div",
      {},
      q.options.map((opt) => {
        const isChecked = selected.includes(opt.id);
        const input = el("input", {
          type: isMulti ? "checkbox" : "radio",
          name: `q_${q.question_id}`,
          checked: isChecked,
          onchange: () => selectOption(q.question_id, opt.id, q.question_type),
        });
        return el("label", { class: `option-label ${isChecked ? "selected" : ""}` }, [
          input,
          el("span", {}, opt.text),
        ]);
      })
    ),
    el(
      "div",
      { class: "row", style: "justify-content:space-between; margin-top:1rem" },
      [
        el("div", { class: "row" }, [
          el(
            "button",
            {
              type: "button",
              class: "btn",
              disabled: state.activeQuestionIdx === 0,
              onclick: () => {
                state.activeQuestionIdx -= 1;
                render();
              },
            },
            "Previous"
          ),
          el(
            "button",
            {
              type: "button",
              class: "btn",
              disabled: state.activeQuestionIdx >= qList.length - 1,
              onclick: () => {
                state.activeQuestionIdx += 1;
                render();
              },
            },
            "Next"
          ),
        ]),
        el(
          "button",
          {
            type: "button",
            class: "btn btn-sm",
            disabled: selected.length === 0,
            onclick: () => clearQuestionAnswer(q.question_id),
          },
          "Clear Choice"
        ),
      ]
    ),
  ]);

  return [
    headerBar,
    el("main", { class: "main-container" }, [
      warningBanner,
      el("div", { class: "runner-grid" }, [paletteCard, questionCard]),
    ]),
  ];
}

function renderResultCard(res, backLabel, onBack) {
  const header = el("div", { class: "card-header" }, [
    el("div", {}, [
      el("h2", { class: "card-title" }, `${res.exam_title} — Attempt #${res.attempt_number}`),
      el(
        "div",
        { class: "muted" },
        `Status: ${res.status} · Submitted: ${fmtDate(res.submitted_at)}`
      ),
    ]),
    el("button", { type: "button", class: "btn", onclick: onBack }, backLabel),
  ]);

  const metrics = res.score_visible
    ? el("div", { class: "metrics-grid" }, [
        el("div", { class: "metric-box" }, [
          el("div", { class: "metric-value" }, `${res.score} / ${res.max_score}`),
          el("div", { class: "metric-label" }, "Score"),
        ]),
        el("div", { class: "metric-box" }, [
          el("div", { class: "metric-value" }, `${res.percentage}%`),
          el("div", { class: "metric-label" }, `Pass threshold: ${res.pass_percentage}%`),
        ]),
        el("div", { class: "metric-box" }, [
          el(
            "div",
            { class: "metric-value" },
            el(
              "span",
              { class: `badge ${res.passed ? "badge-success" : "badge-danger"}` },
              res.passed ? "PASSED" : "FAILED"
            )
          ),
          el("div", { class: "metric-label" }, "Outcome"),
        ]),
        el("div", { class: "metric-box" }, [
          el(
            "div",
            { class: "metric-value" },
            `${res.tab_switch_count + res.focus_loss_count}`
          ),
          el("div", { class: "metric-label" }, "Integrity Flags"),
        ]),
      ])
    : null;

  const noticeEl = res.notice
    ? el("div", { class: "alert alert-info" }, res.notice)
    : null;

  const breakdownEls =
    res.review_visible && res.breakdown && res.breakdown.length
      ? res.breakdown.map((item, idx) => {
          const outcomeBadge =
            item.outcome === "correct"
              ? el("span", { class: "badge badge-success" }, `Correct (+${item.earned_marks})`)
              : item.outcome === "incorrect"
              ? el("span", { class: "badge badge-danger" }, `Incorrect (${item.earned_marks})`)
              : el("span", { class: "badge" }, "Unanswered (0)");
          const optById = Object.fromEntries(
            (item.options || []).map((o) => [o.id, o.text])
          );
          const chosenText = (item.selected_option_ids || [])
            .map((id) => optById[id] || id)
            .join(", ");
          const correctText = (item.correct_option_ids || [])
            .map((id) => optById[id] || id)
            .join(", ");

          return el("div", { class: "card" }, [
            el("div", { class: "card-header" }, [
              el("strong", {}, `Q${idx + 1}. ${item.prompt}`),
              outcomeBadge,
            ]),
            el("div", { class: "muted" }, `Your answer: ${chosenText || "None"}`),
            el("div", { class: "muted" }, `Correct answer: ${correctText}`),
            item.explanation &&
              el(
                "p",
                { style: "margin:0.5rem 0 0; font-size:0.9rem" },
                `Explanation: ${item.explanation}`
              ),
          ]);
        })
      : [];

  const auditEls =
    res.integrity_events && res.integrity_events.length
      ? [
          el("div", { class: "card" }, [
            el("h3", { class: "card-title", style: "margin-bottom:0.75rem" }, "Integrity Audit Log"),
            el(
              "table",
              {},
              [
                el("thead", {}, el("tr", {}, [el("th", {}, "Time"), el("th", {}, "Event"), el("th", {}, "Detail")])),
                el(
                  "tbody",
                  {},
                  res.integrity_events.map((ev) =>
                    el("tr", {}, [
                      el("td", {}, fmtDate(ev.at)),
                      el("td", {}, el("span", { class: "badge" }, ev.type)),
                      el("td", {}, ev.detail || "—"),
                    ])
                  )
                ),
              ]
            ),
          ]),
        ]
      : [];

  return el("div", {}, [
    el("div", { class: "card" }, [header, metrics, noticeEl]),
    ...breakdownEls,
    ...auditEls,
  ]);
}

function renderStudentDashboard() {
  if (state.resultView) {
    return renderResultCard(state.resultView, "Back to Dashboard", () => {
      state.resultView = null;
      render();
    });
  }

  if (state.studentTab === "history") {
    if (!state.studentAttempts.length) {
      return el("div", { class: "card" }, "You have not attempted any exams yet.");
    }
    return el("div", { class: "card table-wrap" }, [
      el("h2", { class: "card-title", style: "margin-bottom:0.75rem" }, "My Attempts & Results"),
      el("table", {}, [
        el(
          "thead",
          {},
          el("tr", {}, [
            el("th", {}, "Exam"),
            el("th", {}, "Attempt"),
            el("th", {}, "Status"),
            el("th", {}, "Score"),
            el("th", {}, "Outcome"),
            el("th", {}, "Action"),
          ])
        ),
        el(
          "tbody",
          {},
          state.studentAttempts.map((a) =>
            el("tr", {}, [
              el("td", {}, a.exam_title),
              el("td", {}, `#${a.attempt_number}`),
              el("td", {}, el("span", { class: "badge" }, a.status)),
              el(
                "td",
                {},
                a.score_visible ? `${a.score}/${a.max_score} (${a.percentage}%)` : "Held"
              ),
              el(
                "td",
                {},
                a.score_visible
                  ? el(
                      "span",
                      { class: `badge ${a.passed ? "badge-success" : "badge-danger"}` },
                      a.passed ? "Passed" : "Failed"
                    )
                  : "—"
              ),
              el(
                "td",
                {},
                a.status === "in_progress"
                  ? el(
                      "button",
                      {
                        type: "button",
                        class: "btn btn-primary btn-sm",
                        onclick: async () => {
                          const data = await api(`/api/attempts/${a.attempt_id}`);
                          if (data.finalized) {
                            state.resultView = await api(`/api/attempts/${a.attempt_id}/results`);
                            await loadRoleHome();
                            render();
                          } else {
                            enterAttempt(data.attempt);
                          }
                        },
                      },
                      "Resume"
                    )
                  : el(
                      "button",
                      {
                        type: "button",
                        class: "btn btn-sm",
                        onclick: async () => {
                          state.resultView = await api(`/api/attempts/${a.attempt_id}/results`);
                          render();
                        },
                      },
                      "View Result"
                    )
              ),
            ])
          )
        ),
      ]),
    ]);
  }

  if (!state.exams.length) {
    return el("div", { class: "card" }, "No published exams are available right now.");
  }

  const inProgressExam = state.exams.find((ex) => ex.active_attempt_id);
  const resumeBanner = inProgressExam
    ? el("div", { class: "alert alert-warning row", style: "justify-content:space-between" }, [
        el("span", {}, `You have an active attempt in progress for "${inProgressExam.title}".`),
        el(
          "button",
          {
            type: "button",
            class: "btn btn-primary btn-sm",
            onclick: () =>
              runAction(async () => {
                const data = await api(`/api/exams/${inProgressExam.id}/start`, {
                  method: "POST",
                  body: {},
                });
                enterAttempt(data.attempt);
              }),
          },
          "Resume Now"
        ),
      ])
    : null;

  const cards = el(
    "div",
    { class: "grid-2" },
    state.exams.map((ex) => {
      const codeInput = ex.requires_access_code && !ex.active_attempt_id
        ? el("input", {
            type: "password",
            placeholder: "Exam access code",
            style: "max-width:190px",
          })
        : null;

      let actionBtn;
      if (ex.active_attempt_id) {
        actionBtn = el(
          "button",
          {
            type: "button",
            class: "btn btn-primary",
            onclick: () =>
              runAction(async () => {
                const data = await api(`/api/exams/${ex.id}/start`, {
                  method: "POST",
                  body: {},
                });
                enterAttempt(data.attempt);
              }),
          },
          "Resume Exam"
        );
      } else if (ex.can_start) {
        actionBtn = el(
          "button",
          {
            type: "button",
            class: "btn btn-primary",
            onclick: () =>
              runAction(async () => {
                const data = await api(`/api/exams/${ex.id}/start`, {
                  method: "POST",
                  body: { access_code: codeInput ? codeInput.value : null },
                });
                enterAttempt(data.attempt);
              }),
          },
          "Start Exam"
        );
      } else if (ex.latest_attempt_id) {
        actionBtn = el(
          "button",
          {
            type: "button",
            class: "btn",
            onclick: () =>
              runAction(async () => {
                state.resultView = await api(`/api/attempts/${ex.latest_attempt_id}/results`);
                render();
              }),
          },
          "View Result"
        );
      } else {
        actionBtn = el("button", { type: "button", class: "btn", disabled: true }, ex.availability);
      }

      return el("div", { class: "card" }, [
        el("div", { class: "card-header" }, [
          el("div", {}, [
            el("h3", { class: "card-title" }, ex.title),
            el(
              "div",
              { class: "muted" },
              `${ex.question_count} questions · ${ex.duration_minutes} mins · Pass ${ex.pass_percentage}%`
            ),
          ]),
          el(
            "span",
            {
              class: `badge ${
                ex.availability === "open"
                  ? "badge-success"
                  : ex.availability === "upcoming"
                  ? "badge-warning"
                  : ""
              }`,
            },
            ex.availability
          ),
        ]),
        ex.description && el("p", { style: "margin-top:0" }, ex.description),
        el(
          "div",
          { class: "muted", style: "margin-bottom:0.8rem" },
          `Attempts: ${ex.attempts_used}/${ex.max_attempts}` +
            (ex.negative_marking_enabled ? " · Negative marking on" : "") +
            (ex.ends_at ? ` · Closes ${fmtDate(ex.ends_at)}` : "")
        ),
        el("div", { class: "row" }, [codeInput, actionBtn]),
      ]);
    })
  );

  return el("div", {}, [resumeBanner, cards]);
}

// ---------------------------------------------------------------------------
// Admin Views (Questions, Exams, Analytics, Users)
// ---------------------------------------------------------------------------

function openQuestionModal(existing = null) {
  const isEdit = Boolean(existing);
  const promptIn = el("textarea", { rows: 3, required: true, value: existing ? existing.prompt : "" });
  const typeSel = el(
    "select",
    {},
    ["single_choice", "multi_choice", "true_false"].map((t) =>
      el("option", { value: t, selected: existing && existing.question_type === t }, t)
    )
  );
  const subjectIn = el("input", { type: "text", value: existing ? existing.subject : "General" });
  const diffSel = el(
    "select",
    {},
    ["easy", "medium", "hard"].map((d) =>
      el(
        "option",
        {
          value: d,
          selected: existing ? existing.difficulty === d : d === "medium",
        },
        d
      )
    )
  );
  const tagsIn = el("input", {
    type: "text",
    placeholder: "arrays, security, sql",
    value: existing ? (existing.topic_tags || []).join(", ") : "",
  });
  const marksIn = el("input", {
    type: "number",
    step: "0.5",
    min: "0.5",
    value: existing ? existing.default_marks : 1,
  });
  const negIn = el("input", {
    type: "number",
    step: "0.25",
    min: "0",
    value: existing ? existing.default_negative_marks : 0,
  });
  const expIn = el("textarea", { rows: 2, value: existing ? existing.explanation : "" });

  let optionsState = existing
    ? existing.options.map((o) => ({
        id: o.id,
        text: o.text,
        correct: (existing.correct_option_ids || []).includes(o.id),
      }))
    : [
        { id: "a", text: "", correct: true },
        { id: "b", text: "", correct: false },
        { id: "c", text: "", correct: false },
        { id: "d", text: "", correct: false },
      ];

  const optionsContainer = el("div", {});
  function renderOptionRows() {
    optionsContainer.replaceChildren();
    if (typeSel.value === "true_false") {
      const prevTrue = optionsState.find((o) => o.id === "true")?.correct ?? true;
      optionsState = [
        { id: "true", text: "True", correct: prevTrue },
        { id: "false", text: "False", correct: !prevTrue },
      ];
    }
    const isMulti = typeSel.value === "multi_choice";
    optionsState.forEach((opt, idx) => {
      const textInput = el("input", {
        type: "text",
        value: opt.text,
        placeholder: `Option ${opt.id.toUpperCase()}`,
        disabled: typeSel.value === "true_false",
        oninput: (e) => {
          opt.text = e.target.value;
        },
      });
      const correctControl = el("input", {
        type: isMulti ? "checkbox" : "radio",
        name: "q_correct_pick",
        checked: opt.correct,
        style: "width:auto",
        onchange: () => {
          if (!isMulti) optionsState.forEach((o) => (o.correct = false));
          opt.correct = isMulti ? correctControl.checked : true;
        },
      });
      optionsContainer.appendChild(
        el("div", { class: "row", style: "margin-bottom:0.45rem; flex-wrap:nowrap" }, [
          correctControl,
          textInput,
          typeSel.value !== "true_false" &&
            optionsState.length > 2 &&
            el(
              "button",
              {
                type: "button",
                class: "btn btn-sm",
                onclick: () => {
                  optionsState.splice(idx, 1);
                  renderOptionRows();
                },
              },
              "×"
            ),
        ])
      );
    });
  }

  typeSel.addEventListener("change", renderOptionRows);
  renderOptionRows();

  const errBox = el("div", { class: "alert alert-danger", style: "display:none" });

  state.modal = el("div", { class: "modal-backdrop" }, [
    el("div", { class: "modal-card" }, [
      el("div", { class: "card-header" }, [
        el("h3", { class: "card-title" }, isEdit ? "Edit Question" : "New Question"),
        el(
          "button",
          {
            type: "button",
            class: "btn btn-sm",
            onclick: () => {
              state.modal = null;
              render();
            },
          },
          "Close"
        ),
      ]),
      el(
        "form",
        {
          onsubmit: async (e) => {
            e.preventDefault();
            errBox.style.display = "none";
            try {
              const body = {
                prompt: promptIn.value,
                question_type: typeSel.value,
                subject: subjectIn.value,
                difficulty: diffSel.value,
                topic_tags: tagsIn.value
                  .split(",")
                  .map((s) => s.trim())
                  .filter(Boolean),
                options: optionsState.map((o) => ({ id: o.id, text: o.text })),
                correct_option_ids: optionsState.filter((o) => o.correct).map((o) => o.id),
                default_marks: Number(marksIn.value),
                default_negative_marks: Number(negIn.value),
                explanation: expIn.value,
              };
              if (isEdit) {
                await api(`/api/admin/questions/${existing.id}`, { method: "PUT", body });
              } else {
                await api("/api/admin/questions", { method: "POST", body });
              }
              state.modal = null;
              await loadAdminQuestions();
              toast(isEdit ? "Question updated." : "Question created.");
              render();
            } catch (err) {
              errBox.textContent = err.message;
              errBox.style.display = "block";
            }
          },
        },
        [
          errBox,
          el("div", { class: "form-group" }, [el("label", {}, "Prompt"), promptIn]),
          el("div", { class: "grid-3" }, [
            el("div", { class: "form-group" }, [el("label", {}, "Type"), typeSel]),
            el("div", { class: "form-group" }, [el("label", {}, "Subject"), subjectIn]),
            el("div", { class: "form-group" }, [el("label", {}, "Difficulty"), diffSel]),
          ]),
          el("div", { class: "grid-3" }, [
            el("div", { class: "form-group" }, [el("label", {}, "Tags (comma-separated)"), tagsIn]),
            el("div", { class: "form-group" }, [el("label", {}, "Default Marks"), marksIn]),
            el("div", { class: "form-group" }, [el("label", {}, "Default Negative Marks"), negIn]),
          ]),
          el("div", { class: "form-group" }, [
            el("label", {}, "Options (mark correct option(s))"),
            optionsContainer,
            el(
              "button",
              {
                type: "button",
                class: "btn btn-sm",
                style: "align-self:flex-start",
                onclick: () => {
                  if (typeSel.value === "true_false") return;
                  const nextId = `opt_${Date.now().toString(36).slice(-4)}_${optionsState.length}`;
                  optionsState.push({ id: nextId, text: "", correct: false });
                  renderOptionRows();
                },
              },
              "+ Add Option"
            ),
          ]),
          el("div", { class: "form-group" }, [el("label", {}, "Explanation (optional)"), expIn]),
          el("button", { type: "submit", class: "btn btn-primary" }, isEdit ? "Save Changes" : "Create Question"),
        ]
      ),
    ]),
  ]);
  render();
}

function openImportModal() {
  const modeSel = el("select", {}, [
    el("option", { value: "json" }, "JSON array of questions"),
    el("option", { value: "csv" }, "CSV (prompt,question_type,subject,difficulty,topic_tags,options,correct_options,default_marks,default_negative_marks,explanation)"),
  ]);
  const textArea = el("textarea", {
    rows: 10,
    placeholder:
      '[{"prompt":"2+2?","question_type":"single_choice","subject":"Math","difficulty":"easy","options":[{"id":"a","text":"3"},{"id":"b","text":"4"}],"correct_option_ids":["b"]}]',
  });
  const errBox = el("div", { class: "alert alert-danger", style: "display:none" });

  state.modal = el("div", { class: "modal-backdrop" }, [
    el("div", { class: "modal-card" }, [
      el("div", { class: "card-header" }, [
        el("h3", { class: "card-title" }, "Bulk Import Questions"),
        el("button", { type: "button", class: "btn btn-sm", onclick: () => { state.modal = null; render(); } }, "Close"),
      ]),
      errBox,
      el("div", { class: "form-group" }, [el("label", {}, "Format"), modeSel]),
      el("div", { class: "form-group" }, [el("label", {}, "Paste JSON or CSV"), textArea]),
      el(
        "button",
        {
          type: "button",
          class: "btn btn-primary",
          onclick: async () => {
            errBox.style.display = "none";
            try {
              const body =
                modeSel.value === "json"
                  ? { questions: JSON.parse(textArea.value) }
                  : { csv_text: textArea.value };
              const res = await api("/api/admin/questions/import", { method: "POST", body });
              state.modal = null;
              await loadAdminQuestions();
              toast(`Imported ${res.imported_count} question(s).`);
              render();
            } catch (err) {
              errBox.textContent = err.message;
              errBox.style.display = "block";
            }
          },
        },
        "Import"
      ),
    ]),
  ]);
  render();
}

function openExamModal(existing = null) {
  const isEdit = Boolean(existing);
  const titleIn = el("input", { type: "text", required: true, value: existing ? existing.title : "" });
  const descIn = el("textarea", { rows: 2, value: existing ? existing.description : "" });
  const durIn = el("input", { type: "number", min: "1", max: "600", value: existing ? existing.duration_minutes : 30 });
  const maxAttIn = el("input", { type: "number", min: "1", max: "20", value: existing ? existing.max_attempts : 1 });
  const passIn = el("input", { type: "number", min: "0", max: "100", value: existing ? existing.pass_percentage : 50 });
  const startsIn = el("input", { type: "datetime-local", value: existing ? toDatetimeLocalValue(existing.starts_at) : "" });
  const endsIn = el("input", { type: "datetime-local", value: existing ? toDatetimeLocalValue(existing.ends_at) : "" });
  const codeIn = el("input", {
    type: "text",
    placeholder: existing && existing.requires_access_code ? "Leave blank to keep existing" : "Optional access code",
  });
  const clearCodeChk = el("input", { type: "checkbox" });
  const shuffleQChk = el("input", { type: "checkbox", checked: existing ? existing.shuffle_questions : true });
  const shuffleOChk = el("input", { type: "checkbox", checked: existing ? existing.shuffle_options : true });
  const negChk = el("input", { type: "checkbox", checked: existing ? existing.negative_marking_enabled : false });
  const policySel = el(
    "select",
    {},
    [
      ["immediate_with_review", "Immediate score & review"],
      ["score_only_until_release", "Score immediate, review after close/publish"],
      ["after_close_or_publish", "Hold all results until close/publish"],
    ].map(([val, label]) =>
      el("option", { value: val, selected: existing && existing.result_policy === val }, label)
    )
  );
  const statusSel = el(
    "select",
    {},
    ["draft", "published", "archived"].map((s) =>
      el("option", { value: s, selected: existing && existing.status === s }, s)
    )
  );

  const selectedIds = new Set(
    existing ? (existing.questions || []).map((q) => q.question_id) : []
  );
  const poolRules = existing && existing.random_pool_config
    ? existing.random_pool_config.map((r) => ({ ...r }))
    : [];

  const poolBox = el("div", {});
  function renderPoolRules() {
    poolBox.replaceChildren();
    if (poolRules.length) {
      poolBox.appendChild(
        el("div", { class: "row muted", style: "margin-bottom:0.3rem; font-size:0.78rem" }, [
          el("div", { style: "flex:1" }, "Subject (blank = any)"),
          el("div", { style: "width:140px" }, "Difficulty"),
          el("div", { style: "width:90px" }, "Count"),
          el("div", { style: "width:70px" }, ""),
        ])
      );
    }
    poolRules.forEach((rule, idx) => {
      const subIn = el("input", {
        type: "text",
        placeholder: "Any subject",
        value: rule.subject || "",
        oninput: (e) => { rule.subject = e.target.value || null; },
      });
      const diffSel = el(
        "select",
        {
          onchange: (e) => { rule.difficulty = e.target.value || null; },
        },
        [
          el("option", { value: "", selected: !rule.difficulty }, "Any difficulty"),
          ...["easy", "medium", "hard"].map((d) =>
            el("option", { value: d, selected: rule.difficulty === d }, d)
          ),
        ]
      );
      const countIn = el("input", {
        type: "number",
        min: "1",
        value: rule.count || 1,
        oninput: (e) => { rule.count = Number(e.target.value || 1); },
      });
      poolBox.appendChild(
        el("div", { class: "row", style: "margin-bottom:0.45rem" }, [
          el("div", { style: "flex:1" }, subIn),
          el("div", { style: "width:140px" }, diffSel),
          el("div", { style: "width:90px" }, countIn),
          el(
            "button",
            {
              type: "button",
              class: "btn btn-sm",
              onclick: () => {
                poolRules.splice(idx, 1);
                renderPoolRules();
              },
            },
            "Remove"
          ),
        ])
      );
    });
  }
  renderPoolRules();

  const errBox = el("div", { class: "alert alert-danger", style: "display:none" });

  state.modal = el("div", { class: "modal-backdrop" }, [
    el("div", { class: "modal-card" }, [
      el("div", { class: "card-header" }, [
        el("h3", { class: "card-title" }, isEdit ? "Edit Exam" : "Create Exam"),
        el("button", { type: "button", class: "btn btn-sm", onclick: () => { state.modal = null; render(); } }, "Close"),
      ]),
      el(
        "form",
        {
          onsubmit: async (e) => {
            e.preventDefault();
            errBox.style.display = "none";
            try {
              const body = {
                title: titleIn.value,
                description: descIn.value,
                duration_minutes: Number(durIn.value),
                max_attempts: Number(maxAttIn.value),
                pass_percentage: Number(passIn.value),
                starts_at: startsIn.value ? new Date(startsIn.value).toISOString() : null,
                ends_at: endsIn.value ? new Date(endsIn.value).toISOString() : null,
                access_code: codeIn.value.trim() || null,
                clear_access_code: clearCodeChk.checked,
                shuffle_questions: shuffleQChk.checked,
                shuffle_options: shuffleOChk.checked,
                negative_marking_enabled: negChk.checked,
                result_policy: policySel.value,
                status: statusSel.value,
                questions: Array.from(selectedIds).map((qid) => ({ question_id: qid })),
                random_pool_config: poolRules.map((r) => ({
                  subject: r.subject || null,
                  difficulty: r.difficulty || null,
                  tag: r.tag || null,
                  count: Number(r.count || 1),
                })),
              };
              if (isEdit) {
                await api(`/api/admin/exams/${existing.id}`, { method: "PUT", body });
              } else {
                await api("/api/admin/exams", { method: "POST", body });
              }
              state.modal = null;
              await loadAdminExams();
              toast(isEdit ? "Exam updated." : "Exam created.");
              render();
            } catch (err) {
              errBox.textContent = err.message;
              errBox.style.display = "block";
            }
          },
        },
        [
          errBox,
          el("div", { class: "form-group" }, [el("label", {}, "Exam Title"), titleIn]),
          el("div", { class: "form-group" }, [el("label", {}, "Description"), descIn]),
          el("div", { class: "grid-3" }, [
            el("div", { class: "form-group" }, [el("label", {}, "Duration (mins)"), durIn]),
            el("div", { class: "form-group" }, [el("label", {}, "Max Attempts"), maxAttIn]),
            el("div", { class: "form-group" }, [el("label", {}, "Pass %"), passIn]),
          ]),
          el("div", { class: "grid-2" }, [
            el("div", { class: "form-group" }, [el("label", {}, "Opens At (optional)"), startsIn]),
            el("div", { class: "form-group" }, [el("label", {}, "Closes At (optional)"), endsIn]),
          ]),
          el("div", { class: "grid-3" }, [
            el("div", { class: "form-group" }, [el("label", {}, "Result Policy"), policySel]),
            el("div", { class: "form-group" }, [el("label", {}, "Status"), statusSel]),
            el("div", { class: "form-group" }, [
              el("label", {}, "Access Code"),
              codeIn,
              isEdit &&
                existing.requires_access_code &&
                el("label", { class: "checkbox-row", style: "margin-top:0.25rem" }, [
                  clearCodeChk,
                  "Clear existing access code",
                ]),
            ]),
          ]),
          el("div", { class: "row", style: "margin-bottom:0.85rem" }, [
            el("label", { class: "checkbox-row" }, [shuffleQChk, "Shuffle questions"]),
            el("label", { class: "checkbox-row" }, [shuffleOChk, "Shuffle options"]),
            el("label", { class: "checkbox-row" }, [negChk, "Enable negative marking"]),
          ]),
          el("div", { class: "form-group" }, [
            el("label", {}, `Select Questions from Bank (${state.adminQuestions.length} available)`),
            el(
              "div",
              { class: "picker-list" },
              state.adminQuestions.length
                ? state.adminQuestions.map((q) => {
                    const chk = el("input", {
                      type: "checkbox",
                      checked: selectedIds.has(q.id),
                      style: "width:auto",
                      onchange: () => {
                        if (chk.checked) selectedIds.add(q.id);
                        else selectedIds.delete(q.id);
                      },
                    });
                    return el("label", { class: "picker-item" }, [
                      el("span", { class: "row" }, [chk, el("span", {}, q.prompt)]),
                      el("span", { class: "badge" }, `${q.subject} · ${q.difficulty}`),
                    ]);
                  })
                : el("div", { class: "muted" }, "Add questions to Question Bank first or use Random Pool rules below.")
            ),
          ]),
          el("div", { class: "form-group" }, [
            el("div", { class: "row", style: "justify-content:space-between" }, [
              el("label", {}, "Random Pool Draw Rules (optional)"),
              el(
                "button",
                {
                  type: "button",
                  class: "btn btn-sm",
                  onclick: () => {
                    poolRules.push({ subject: null, difficulty: null, count: 1 });
                    renderPoolRules();
                  },
                },
                "+ Add Pool Rule"
              ),
            ]),
            poolBox,
          ]),
          el("button", { type: "submit", class: "btn btn-primary" }, isEdit ? "Save Exam" : "Create Exam"),
        ]
      ),
    ]),
  ]);
  render();
}

function renderAdminQuestionsTab() {
  const searchIn = el("input", {
    type: "text",
    placeholder: "Search prompt, subject, tag...",
    value: state.questionFilters.q,
    oninput: (e) => {
      state.questionFilters.q = e.target.value;
    },
  });
  const subSel = el(
    "select",
    {
      onchange: (e) => {
        state.questionFilters.subject = e.target.value;
      },
    },
    [
      el("option", { value: "", selected: !state.questionFilters.subject }, "All subjects"),
      ...state.adminSubjects.map((s) =>
        el("option", { value: s, selected: state.questionFilters.subject === s }, s)
      ),
    ]
  );
  const diffSel = el(
    "select",
    {
      onchange: (e) => {
        state.questionFilters.difficulty = e.target.value;
      },
    },
    [
      el("option", { value: "", selected: !state.questionFilters.difficulty }, "All difficulties"),
      ...["easy", "medium", "hard"].map((d) =>
        el("option", { value: d, selected: state.questionFilters.difficulty === d }, d)
      ),
    ]
  );

  const applyFilter = () =>
    runAction(async () => {
      await loadAdminQuestions(state.questionFilters);
      render();
    });

  return el("div", {}, [
    el("div", { class: "card" }, [
      el("div", { class: "card-header" }, [
        el("h2", { class: "card-title" }, `Question Bank (${state.adminQuestions.length})`),
        el("div", { class: "row" }, [
          el(
            "button",
            { type: "button", class: "btn", onclick: () => openImportModal() },
            "Bulk Import"
          ),
          el(
            "button",
            {
              type: "button",
              class: "btn",
              onclick: async () => {
                const data = await api("/api/admin/questions/export");
                const blob = new Blob([JSON.stringify(data.questions, null, 2)], {
                  type: "application/json",
                });
                const url = URL.createObjectURL(blob);
                const a = el("a", { href: url, download: "omnix-questions.json" });
                document.body.appendChild(a);
                a.click();
                a.remove();
                URL.revokeObjectURL(url);
              },
            },
            "Export JSON"
          ),
          el(
            "button",
            {
              type: "button",
              class: "btn btn-primary",
              onclick: () => openQuestionModal(null),
            },
            "+ New Question"
          ),
        ]),
      ]),
      el("div", { class: "grid-3" }, [
        searchIn,
        subSel,
        el("div", { class: "row" }, [
          el("div", { style: "flex:1" }, diffSel),
          el("button", { type: "button", class: "btn", onclick: applyFilter }, "Filter"),
        ]),
      ]),
    ]),
    el("div", { class: "card table-wrap" }, [
      state.adminQuestions.length
        ? el("table", {}, [
            el(
              "thead",
              {},
              el("tr", {}, [
                el("th", {}, "Prompt"),
                el("th", {}, "Type"),
                el("th", {}, "Subject / Tags"),
                el("th", {}, "Difficulty"),
                el("th", {}, "Marks"),
                el("th", {}, "Actions"),
              ])
            ),
            el(
              "tbody",
              {},
              state.adminQuestions.map((q) =>
                el("tr", {}, [
                  el("td", {}, q.prompt),
                  el("td", {}, el("span", { class: "badge" }, q.question_type)),
                  el(
                    "td",
                    {},
                    `${q.subject}${q.topic_tags.length ? ` (${q.topic_tags.join(", ")})` : ""}`
                  ),
                  el("td", {}, q.difficulty),
                  el("td", {}, `+${q.default_marks} / -${q.default_negative_marks}`),
                  el("td", {}, [
                    el("div", { class: "row" }, [
                      el(
                        "button",
                        {
                          type: "button",
                          class: "btn btn-sm",
                          onclick: () => openQuestionModal(q),
                        },
                        "Edit"
                      ),
                      el(
                        "button",
                        {
                          type: "button",
                          class: "btn btn-danger btn-sm",
                          onclick: () =>
                            runAction(async () => {
                              if (!window.confirm("Delete this question from the bank?")) return;
                              await api(`/api/admin/questions/${q.id}`, { method: "DELETE" });
                              await loadAdminQuestions(state.questionFilters);
                              toast("Question deleted.");
                              render();
                            }),
                        },
                        "Delete"
                      ),
                    ]),
                  ]),
                ])
              )
            ),
          ])
        : el("p", { class: "muted", style: "margin:0" }, "No questions found."),
    ]),
  ]);
}

function renderAdminExamsTab() {
  if (state.resultView) {
    return renderResultCard(state.resultView, "Back to Analytics", () => {
      state.resultView = null;
      render();
    });
  }

  if (state.analyticsView) {
    const data = state.analyticsView;
    const m = data.metrics;
    return el("div", {}, [
      el("div", { class: "card" }, [
        el("div", { class: "card-header" }, [
          el("div", {}, [
            el("h2", { class: "card-title" }, `${data.exam.title} — Results & Analytics`),
            el(
              "div",
              { class: "muted" },
              `Policy: ${data.exam.result_policy} · Published manually: ${
                data.exam.results_published ? "Yes" : "No"
              }`
            ),
          ]),
          el("div", { class: "row" }, [
            el(
              "button",
              {
                type: "button",
                class: "btn",
                onclick: async () => {
                  const nextPub = !data.exam.results_published;
                  await api(`/api/admin/exams/${data.exam.id}/publish-results`, {
                    method: "POST",
                    body: { published: nextPub },
                  });
                  state.analyticsView = await api(`/api/admin/exams/${data.exam.id}/analytics`);
                  await loadAdminExams();
                  toast(nextPub ? "Results published to students." : "Results un-published.");
                  render();
                },
              },
              data.exam.results_published ? "Unpublish Results" : "Publish Results"
            ),
            el(
              "a",
              {
                class: "btn",
                href: `/api/admin/exams/${data.exam.id}/results.csv`,
              },
              "Download CSV"
            ),
            el(
              "button",
              {
                type: "button",
                class: "btn",
                onclick: () => {
                  state.analyticsView = null;
                  render();
                },
              },
              "Back"
            ),
          ]),
        ]),
        el("div", { class: "metrics-grid" }, [
          el("div", { class: "metric-box" }, [
            el("div", { class: "metric-value" }, String(m.total_attempts)),
            el("div", { class: "metric-label" }, "Total Attempts"),
          ]),
          el("div", { class: "metric-box" }, [
            el("div", { class: "metric-value" }, `${m.pass_rate}%`),
            el("div", { class: "metric-label" }, "Pass Rate"),
          ]),
          el("div", { class: "metric-box" }, [
            el("div", { class: "metric-value" }, `${m.average_percentage}%`),
            el("div", { class: "metric-label" }, "Average Score"),
          ]),
          el("div", { class: "metric-box" }, [
            el("div", { class: "metric-value" }, String(m.auto_submitted_count)),
            el("div", { class: "metric-label" }, "Auto-Submitted"),
          ]),
          el("div", { class: "metric-box" }, [
            el("div", { class: "metric-value" }, String(m.flagged_count)),
            el("div", { class: "metric-label" }, "Flagged Attempts"),
          ]),
        ]),
      ]),
      el("div", { class: "card table-wrap" }, [
        data.attempts.length
          ? el("table", {}, [
              el(
                "thead",
                {},
                el("tr", {}, [
                  el("th", {}, "Student"),
                  el("th", {}, "Attempt"),
                  el("th", {}, "Status"),
                  el("th", {}, "Score"),
                  el("th", {}, "Flags"),
                  el("th", {}, "Action"),
                ])
              ),
              el(
                "tbody",
                {},
                data.attempts.map((a) =>
                  el("tr", {}, [
                    el("td", {}, `${a.student_name} (${a.student_email})`),
                    el("td", {}, `#${a.attempt_number}`),
                    el("td", {}, el("span", { class: "badge" }, a.status)),
                    el(
                      "td",
                      {},
                      a.score !== null ? `${a.score}/${a.max_score} (${a.percentage}%)` : "In progress"
                    ),
                    el(
                      "td",
                      {},
                      a.tab_switch_count + a.focus_loss_count > 0
                        ? el(
                            "span",
                            { class: "badge badge-warning" },
                            `Tab ${a.tab_switch_count} / Blur ${a.focus_loss_count}`
                          )
                        : "Clean"
                    ),
                    el(
                      "td",
                      {},
                      el(
                        "button",
                        {
                          type: "button",
                          class: "btn btn-sm",
                          onclick: async () => {
                            state.resultView = await api(`/api/admin/attempts/${a.attempt_id}`);
                            render();
                          },
                        },
                        "Inspect"
                      )
                    ),
                  ])
                )
              ),
            ])
          : el("p", { class: "muted", style: "margin:0" }, "No attempts recorded yet."),
      ]),
    ]);
  }

  return el("div", {}, [
    el("div", { class: "card" }, [
      el("div", { class: "card-header", style: "margin-bottom:0" }, [
        el("h2", { class: "card-title" }, `Exams (${state.adminExams.length})`),
        el(
          "button",
          {
            type: "button",
            class: "btn btn-primary",
            onclick: () => openExamModal(null),
          },
          "+ New Exam"
        ),
      ]),
    ]),
    el("div", { class: "card table-wrap" }, [
      state.adminExams.length
        ? el("table", {}, [
            el(
              "thead",
              {},
              el("tr", {}, [
                el("th", {}, "Title"),
                el("th", {}, "Status"),
                el("th", {}, "Questions"),
                el("th", {}, "Duration"),
                el("th", {}, "Attempts"),
                el("th", {}, "Actions"),
              ])
            ),
            el(
              "tbody",
              {},
              state.adminExams.map((ex) =>
                el("tr", {}, [
                  el("td", {}, [
                    el("strong", {}, ex.title),
                    ex.requires_access_code && el("span", { class: "badge", style: "margin-left:0.4rem" }, "Code"),
                  ]),
                  el(
                    "td",
                    {},
                    el(
                      "span",
                      {
                        class: `badge ${
                          ex.status === "published" ? "badge-success" : ""
                        }`,
                      },
                      ex.status
                    )
                  ),
                  el("td", {}, String(ex.question_count)),
                  el("td", {}, `${ex.duration_minutes}m`),
                  el(
                    "td",
                    {},
                    `${ex.total_attempts || 0}` +
                      (ex.flagged_attempts ? ` (${ex.flagged_attempts} flagged)` : "")
                  ),
                  el("td", {}, [
                    el("div", { class: "row" }, [
                      el(
                        "button",
                        {
                          type: "button",
                          class: "btn btn-sm",
                          onclick: () =>
                            runAction(async () => {
                              const detail = await api(`/api/admin/exams/${ex.id}`);
                              openExamModal(detail.exam);
                            }),
                        },
                        "Edit"
                      ),
                      el(
                        "button",
                        {
                          type: "button",
                          class: "btn btn-sm",
                          onclick: () =>
                            runAction(async () => {
                              state.analyticsView = await api(`/api/admin/exams/${ex.id}/analytics`);
                              render();
                            }),
                        },
                        "Analytics"
                      ),
                      el(
                        "button",
                        {
                          type: "button",
                          class: "btn btn-danger btn-sm",
                          onclick: () =>
                            runAction(async () => {
                              if (!window.confirm(`Delete exam "${ex.title}" and all its attempts?`)) return;
                              await api(`/api/admin/exams/${ex.id}`, { method: "DELETE" });
                              await loadAdminExams();
                              toast("Exam deleted.");
                              render();
                            }),
                        },
                        "Delete"
                      ),
                    ]),
                  ]),
                ])
              )
            ),
          ])
        : el("p", { class: "muted", style: "margin:0" }, "No exams created yet."),
    ]),
  ]);
}

function renderAdminUsersTab() {
  const nameIn = el("input", { type: "text", required: true, placeholder: "Student or Admin Name" });
  const emailIn = el("input", { type: "email", required: true, placeholder: "user@example.com" });
  const passIn = el("input", { type: "password", required: true, minLength: 8, placeholder: "Min 8 chars" });
  const roleSel = el("select", {}, [
    el("option", { value: "student" }, "student"),
    el("option", { value: "admin" }, "admin"),
  ]);

  return el("div", {}, [
    el("div", { class: "card" }, [
      el("h3", { class: "card-title", style: "margin-bottom:0.75rem" }, "Create Account"),
      el(
        "form",
        {
          class: "grid-3",
          onsubmit: async (e) => {
            e.preventDefault();
            try {
              await api("/api/admin/users", {
                method: "POST",
                body: {
                  full_name: nameIn.value,
                  email: emailIn.value,
                  password: passIn.value,
                  role: roleSel.value,
                },
              });
              nameIn.value = "";
              emailIn.value = "";
              passIn.value = "";
              await loadAdminUsers();
              toast("User created.");
              render();
            } catch (err) {
              toast(err.message, "error");
            }
          },
        },
        [nameIn, emailIn, passIn, roleSel, el("button", { type: "submit", class: "btn btn-primary" }, "Create User")]
      ),
    ]),
    el("div", { class: "card table-wrap" }, [
      el("h3", { class: "card-title", style: "margin-bottom:0.75rem" }, `Users (${state.adminUsers.length})`),
      el("table", {}, [
        el("thead", {}, el("tr", {}, [el("th", {}, "Name"), el("th", {}, "Email"), el("th", {}, "Role"), el("th", {}, "Status"), el("th", {}, "Action")])),
        el(
          "tbody",
          {},
          state.adminUsers.map((u) =>
            el("tr", {}, [
              el("td", {}, u.full_name),
              el("td", {}, u.email),
              el("td", {}, el("span", { class: "badge" }, u.role)),
              el(
                "td",
                {},
                el(
                  "span",
                  { class: `badge ${u.is_active ? "badge-success" : "badge-danger"}` },
                  u.is_active ? "Active" : "Disabled"
                )
              ),
              el(
                "td",
                {},
                u.id !== state.user.id
                  ? el(
                      "button",
                      {
                        type: "button",
                        class: "btn btn-sm",
                        onclick: async () => {
                          await api(`/api/admin/users/${u.id}`, {
                            method: "PATCH",
                            body: { is_active: !u.is_active },
                          });
                          await loadAdminUsers();
                          render();
                        },
                      },
                      u.is_active ? "Disable" : "Enable"
                    )
                  : "Current User"
              ),
            ])
          )
        ),
      ]),
    ]),
  ]);
}

// ---------------------------------------------------------------------------
// Root Render
// ---------------------------------------------------------------------------

function render() {
  const root = document.getElementById("app");
  root.replaceChildren();

  if (state.loading) {
    root.appendChild(el("div", { class: "main-container" }, "Loading Omnix..."));
    return;
  }

  if (!state.user) {
    root.appendChild(renderAuthView());
    return;
  }

  if (state.activeAttempt) {
    for (const node of renderExamRunner()) root.appendChild(node);
    return;
  }

  const isAdmin = state.user.role === "admin";
  const tabs = isAdmin
    ? [
        ["exams", "Exams & Results"],
        ["questions", "Question Bank"],
        ["users", "Users"],
      ]
    : [
        ["exams", "Available Exams"],
        ["history", "My Results"],
      ];

  const activeTab = isAdmin ? state.adminTab : state.studentTab;

  const topbar = el("header", { class: "topbar" }, [
    el("div", { class: "brand" }, [
      el("div", { class: "brand-mark" }, "O"),
      el("span", {}, "Omnix"),
    ]),
    el(
      "nav",
      { class: "nav-tabs" },
      tabs.map(([id, label]) =>
        el(
          "button",
          {
            type: "button",
            class: `nav-tab ${activeTab === id ? "active" : ""}`,
            onclick: () => {
              state.resultView = null;
              state.analyticsView = null;
              if (isAdmin) state.adminTab = id;
              else state.studentTab = id;
              render();
            },
          },
          label
        )
      )
    ),
    el("div", { class: "user-bar" }, [
      el("span", {}, `${state.user.full_name} (${state.user.role})`),
      el(
        "button",
        {
          type: "button",
          class: "btn btn-sm",
          onclick: () =>
            runAction(async () => {
              await api("/api/auth/logout", { method: "POST" });
              state.user = null;
              state.csrfToken = "";
              state.resultView = null;
              state.analyticsView = null;
              render();
            }),
        },
        "Logout"
      ),
    ]),
  ]);

  let content;
  if (isAdmin) {
    if (state.adminTab === "questions") content = renderAdminQuestionsTab();
    else if (state.adminTab === "users") content = renderAdminUsersTab();
    else content = renderAdminExamsTab();
  } else {
    content = renderStudentDashboard();
  }

  root.appendChild(topbar);
  root.appendChild(el("main", { class: "main-container" }, content));
  if (state.modal) root.appendChild(state.modal);
}

bootstrap();
