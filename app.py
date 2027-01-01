#!/usr/bin/env python3
"""Firm daily work tracker for a CA firm (15 staff, ~600 clients).

What it does
------------
- Login: admin (Narayan) sees everything; staff see only their own work.
- Companies list (name, GSTIN, PAN, TAN, contact, assigned employee)
  with search; each company page shows its full work history, pending first.
- Daily work entry: date, employee, company, work type, work done today,
  pending work, due date, status, and a Notes field.
  Notes is available for every work type and is REQUIRED when the work
  type is "Other", so the admin can read exactly what that work was.
  Notes are shown prominently in the work list, dashboard and company
  history, are searchable, and are included in the CSV export.
- Dashboard: today done, pending, overdue, waiting for client.
  Admin also sees employee-wise pending counts.
- Work list tabs: Today / Pending / Overdue / Done / All, plus filters.
- Admin can add staff users and export all work to CSV.

Data backend
------------
If DATABASE_URL is set, data lives in that PostgreSQL database (use this
on Render with Neon, like the bill tracker, so data survives restarts).
Otherwise data lives in a local SQLite file (work_tracker.db) next to
this file. PostgreSQL needs psycopg2-binary (see requirements.txt).

Run locally:
    pip install -r requirements.txt
    python3 app.py
Then open http://127.0.0.1:8001
First login:  admin / change-me-123   (change it at once: Users page)
"""
import csv
import io
import os
import sqlite3
from datetime import date, datetime
from functools import wraps

from flask import (Flask, Response, abort, flash, g, redirect,
                   render_template_string, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))
PROBLEMS = ["No Problem", "URGENT", "Waiting for Client Documents", "Client Not Responding", "Portal Not Working", "Data Mismatch", "Payment / Fees Issue", "Other Problem"]
WORK_TYPES = ["Company Registration", "Data Entry", "GST Annual Returns",
              "GST Appeals", "GST Monthly Return", "GST Notice Reply",
              "GST Quarterly Return", "GST Registration",
              "Income Tax Appeals", "Income Tax Notice Reply",
              "Income Tax Return", "Partnership Registration", "Preparation of Financial Statements",
              "Profession Tax Annual Return Filing",
              "Profession Tax Registration", "ROC Return",
              "TDS Quarterly Return", "Visiting Clients", "Other"]
STATUSES = ["Unassigned", "Pending", "In Progress", "Done", "Waiting for Client"]
ADMIN_USERNAME = "admin"
ADMIN_DEFAULT_PASSWORD = "change-me-123"

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except Exception:  # pragma: no cover - only needed with DATABASE_URL
    psycopg2 = None


# --------------------------------------------------------------------------
# Database layer: same code on SQLite (local) and PostgreSQL (Render/Neon)
# --------------------------------------------------------------------------
class Con:
    def __init__(self, raw, is_pg):
        self.raw = raw
        self.is_pg = is_pg

    def execute(self, sql, params=()):
        if self.is_pg:
            sql = sql.replace("?", "%s")
            cur = self.raw.cursor(cursor_factory=RealDictCursor)
        else:
            cur = self.raw.cursor()
        cur.execute(sql, params)
        return cur

    def insert(self, sql, params=()):
        """INSERT and return the new row id on both backends."""
        if self.is_pg:
            cur = self.execute(sql + " RETURNING id", params)
            return cur.fetchone()["id"]
        cur = self.execute(sql, params)
        return cur.lastrowid

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        self.raw.close()


def connect(db_path=None):
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if database_url and db_path is None:
        if psycopg2 is None:
            raise RuntimeError("DATABASE_URL is set but psycopg2 is not installed")
        if database_url.startswith("postgres://"):
            database_url = "postgresql://" + database_url[len("postgres://"):]
        return Con(psycopg2.connect(database_url), True)
    path = db_path or os.environ.get(
        "WORK_TRACKER_DB", os.path.join(BASE, "work_tracker.db"))
    raw = sqlite3.connect(path)
    raw.row_factory = sqlite3.Row
    return Con(raw, False)


SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        display_name TEXT NOT NULL DEFAULT '',
        role TEXT NOT NULL DEFAULT 'staff'
    )""",
    """CREATE TABLE IF NOT EXISTS companies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        gstin TEXT NOT NULL DEFAULT '',
        pan TEXT NOT NULL DEFAULT '',
        tan TEXT NOT NULL DEFAULT '',
        contact TEXT NOT NULL DEFAULT '',
        assigned_to TEXT NOT NULL DEFAULT '',
        owner_name TEXT NOT NULL DEFAULT '',
        created_by TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS work (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        work_date TEXT NOT NULL,
        employee TEXT NOT NULL,
        company_id INTEGER NOT NULL,
        work_type TEXT NOT NULL DEFAULT 'Other',
        work_done TEXT NOT NULL DEFAULT '',
        pending_work TEXT NOT NULL DEFAULT '',
        due_date TEXT NOT NULL DEFAULT '',
        due_dates TEXT NOT NULL DEFAULT '',
        waiting_proof TEXT NOT NULL DEFAULT '',
        pending_documents TEXT NOT NULL DEFAULT '',
        pending_doc_notes TEXT NOT NULL DEFAULT '',
        proof_notes TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'Pending',
        notes TEXT NOT NULL DEFAULT '',
        remarks TEXT NOT NULL DEFAULT '',
        problem TEXT NOT NULL DEFAULT 'No Problem',
        problem_notes TEXT NOT NULL DEFAULT '',
        problem_by TEXT NOT NULL DEFAULT '',
        problem_at TEXT NOT NULL DEFAULT '',
        created_by TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT ''
    )""",
]


def init_db(con):
    for stmt in SCHEMA:
        if con.is_pg:
            stmt = stmt.replace("INTEGER PRIMARY KEY AUTOINCREMENT",
                                "SERIAL PRIMARY KEY")
        con.execute(stmt)
    try:
        con.execute("ALTER TABLE companies ADD COLUMN IF NOT EXISTS owner_name TEXT NOT NULL DEFAULT ''" if con.is_pg else "ALTER TABLE companies ADD COLUMN owner_name TEXT NOT NULL DEFAULT ''")
        con.commit()
    except Exception:
        try: con.rollback()
        except Exception: pass
    for col, ddl in [("problem", "TEXT NOT NULL DEFAULT 'No Problem'"), ("problem_notes", "TEXT NOT NULL DEFAULT ''"), ("problem_by", "TEXT NOT NULL DEFAULT ''"), ("problem_at", "TEXT NOT NULL DEFAULT ''"), ("due_dates", "TEXT NOT NULL DEFAULT ''"), ("waiting_proof", "TEXT NOT NULL DEFAULT ''"), ("pending_documents", "TEXT NOT NULL DEFAULT ''"), ("pending_doc_notes", "TEXT NOT NULL DEFAULT ''"), ("proof_notes", "TEXT NOT NULL DEFAULT ''")]:
        try:
            con.execute(f"ALTER TABLE work ADD COLUMN IF NOT EXISTS {col} {ddl}" if con.is_pg else f"ALTER TABLE work ADD COLUMN {col} {ddl}")
            con.commit()
        except Exception:
            try: con.rollback()
            except Exception: pass
    row = con.execute("SELECT COUNT(*) AS n FROM users").fetchone()
    if row["n"] == 0:
        con.execute(
            "INSERT INTO users (username, password_hash, display_name, role) "
            "VALUES (?, ?, ?, 'admin')",
            (ADMIN_USERNAME,
             generate_password_hash(os.environ.get(
                 "ADMIN_PASSWORD", ADMIN_DEFAULT_PASSWORD)),
             "Narayan Bijur"))
    con.commit()


def today_str():
    return date.today().isoformat()


def is_overdue(row):
    return (row["status"] != "Done" and bool(row["due_date"])
            and row["due_date"] < today_str())


def display_status(row):
    return "Overdue" if is_overdue(row) else row["status"]


# --------------------------------------------------------------------------
# Page layout: warm paper / ink, big tap targets, simple English, no heavy JS
# --------------------------------------------------------------------------
CSS = """
*{box-sizing:border-box}
body{margin:0;font-family:Georgia,'Times New Roman',serif;background:#faf6ee;color:#1b2a4a;font-size:17px;line-height:1.45}
a{color:#1b2a4a}
header{background:#1b2a4a;color:#f5eeda;padding:12px 16px}
header .brand{font-size:22px;font-weight:bold;color:#e8d5b5}
header nav{margin-top:8px;display:flex;flex-wrap:wrap;gap:8px}
header nav a{color:#fff;text-decoration:none;background:#2a3d63;padding:10px 16px;border-radius:8px;min-height:48px;display:inline-flex;align-items:center}
header nav a:hover{background:#c9a227;color:#1b2a4a}
main{max-width:1080px;margin:0 auto;padding:16px}
h1{font-size:26px;margin:8px 0 14px} h2{font-size:21px;margin:22px 0 10px}
.card{background:#fffdf7;border:1px solid #e3d9c2;border-radius:10px;padding:16px;margin:0 0 14px;box-shadow:0 1px 3px rgba(27,42,74,.08)}
.flash{background:#fdf3d7;border:1px solid #c9a227;border-radius:8px;padding:12px 16px;margin:0 0 14px}
.error{background:#fde8e8;border-color:#c0392b}
label{display:block;font-weight:bold;margin:14px 0 6px}
input,select,textarea{width:100%;padding:12px;font-size:17px;border:1px solid #b9ac8d;border-radius:8px;background:#fff;min-height:48px;font-family:inherit}
textarea{min-height:96px}
textarea.notes{min-height:140px;background:#fffbe9;border:2px solid #c9a227}
.btn{display:inline-flex;align-items:center;justify-content:center;background:#1b2a4a;color:#fff;border:0;border-radius:8px;
 padding:12px 22px;font-size:17px;min-height:52px;cursor:pointer;text-decoration:none;font-family:inherit;margin:6px 6px 6px 0}
.btn.gold{background:#c9a227;color:#1b2a4a;font-weight:bold}
.btn.green{background:#2e7d32;color:#fff}
.btn.red{background:#b03a2e;color:#fff}
.btn.small{min-height:44px;padding:8px 14px;font-size:15px}
.tabs{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 14px}
.tabs a{padding:12px 18px;border:2px solid #1b2a4a;border-radius:999px;text-decoration:none;min-height:48px;display:inline-flex;align-items:center;background:#fffdf7}
.tabs a.on{background:#1b2a4a;color:#e8d5b5;font-weight:bold}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.kpi{background:#fffdf7;border:1px solid #e3d9c2;border-top:6px solid #c9a227;border-radius:10px;padding:14px;text-align:center}
.kpi .n{font-size:36px;font-weight:bold}
.kpi.red{border-top-color:#c0392b}.kpi.green{border-top-color:#2e7d32}.kpi.purple{border-top-color:#7c3aed}
.badge{display:inline-block;padding:3px 12px;border-radius:999px;font-size:14px;font-weight:bold;background:#e8eef7}
.badge.Pending{background:#fdeeda}.badge.Done{background:#dff2e0}.badge.Overdue{background:#fbdcdc;color:#8b1a1a}
.badge.Waiting{background:#e9e2fb}
.work{border-left:6px solid #c9a227}
.work.overdue{border-left-color:#c0392b}
.work .meta{color:#5a6a86;font-size:15px}
.notes-box{background:#fffbe9;border:1px solid #c9a227;border-radius:8px;padding:12px 14px;margin:10px 0;white-space:pre-wrap;word-break:break-word}
.notes-box .notes-title{font-weight:bold;color:#8a6d1a;margin-bottom:4px}
table{width:100%;border-collapse:collapse;background:#fffdf7}
th,td{border:1px solid #e3d9c2;padding:10px;text-align:left;vertical-align:top}
th{background:#1b2a4a;color:#e8d5b5}
.filters{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;align-items:end}
.muted{color:#5a6a86}.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
@media(max-width:640px){body{font-size:16px}main{padding:10px}.btn{width:100%}.btn.small{width:auto}}
"""

BASE_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }} - Firm Work Tracker</title><style>{{ css }}
input,select,textarea{font-size:18px!important;padding:14px!important;min-height:52px}
textarea{min-height:90px}
.btn{font-size:18px;padding:14px 20px;min-height:52px}
nav a{font-size:17px;padding:10px 12px;display:inline-block}
@media(max-width:600px){body{font-size:17px} .kpis{grid-template-columns:1fr 1fr} h1{font-size:24px}}
</style></head>
<body>
{% if user %}
<header>
  <div class="brand">Firm Work Tracker</div>
  <div>{{ user.display_name or user.username }} ({{ user.role }})</div>
  <nav>
    <a href="{{ url_for('dashboard') }}">Dashboard</a><a href="/report-problem">⚠ Report Problem</a>
    <a href="{{ url_for('work_list') }}">Work</a>
    <a href="{{ url_for('work_new') }}">+ Add Today's Work</a>
    <a href="{{ url_for('companies') }}">Companies</a>
    {% if user.role == 'admin' %}
    <a href="{{ url_for('assign_task') }}">Assign Task</a>
    <a href="{{ url_for('daily_report') }}">Daily Report</a>
    <a href="{{ url_for('users') }}">Staff Users</a>
    <a href="{{ url_for('export_csv') }}">Export CSV</a>
    {% endif %}
    <a href="{{ url_for('logout') }}">Logout</a>
  </nav>
</header>
{% endif %}
<main>
{% for cat, msg in get_flashed_messages(with_categories=true) %}
  <div class="flash {{ cat }}">{{ msg }}</div>
{% endfor %}
{{ body|safe }}
</main></body></html>"""


def page(title, body_template, **ctx):
    user = session.get("user")
    body = render_template_string(body_template, user=user, **ctx)
    return render_template_string(BASE_HTML, title=title, css=CSS,
                                  user=user, body=body)


WORK_CARD = """
<div class="card work {% if w.display_status == 'Overdue' %}overdue{% endif %}">
  <div class="row">
    <strong>{{ w.company_name }}</strong>
    <span class="badge">{{ w.work_type }}</span>
    <span class="badge {{ w.display_status.split()[0] }}">{{ w.display_status }}</span>
  </div>
  <div class="meta">{{ w.work_date }} &middot; {{ w.employee }}
    {% if w.due_dates %}<br><b>Due dates: {{ w.due_dates }}</b>{% elif w.due_date %}&middot; Due: {{ w.due_date }}{% endif %}</div>
  {% if w.work_done %}<p><strong>Done:</strong> {{ w.work_done }}</p>{% endif %}
  {% if w.pending_work %}<p><strong>Pending:</strong> {{ w.pending_work }}</p>{% endif %}
  {% if w.notes %}
  <div class="notes-box"><div class="notes-title">Notes</div>{{ w.notes }}</div>
  {% endif %}
  {% if w.problem and w.problem != 'No Problem' %}<div style="background:#fde8e8;border:2px solid #c0392b;border-radius:8px;padding:12px;margin:10px 0"><strong style="color:#8b1a1a">⚠ PROBLEM: {{ w.problem }}</strong>{% if w.problem_notes %}<br>{{ w.problem_notes }}{% endif %}{% if w.problem_by %}<br><b>Reported by: {{ w.problem_by }}{% if w.problem_at %} at {{ w.problem_at }}{% endif %}</b>{% endif %}<form method="post" action="{{ url_for('work_problem_solved', work_id=w.id) }}"><button class="btn green small" type="submit">✓ Mark Problem Solved</button></form></div>{% endif %}
  {% if w.pending_documents %}<p><b>Pending documents: {{ w.pending_documents }}</b>{% if w.pending_doc_notes %}<br>Notes: {{ w.pending_doc_notes }}{% endif %}</p>{% endif %}
  {% if w.waiting_proof %}<p><b>Waiting proof: {{ w.waiting_proof }}</b> (proof with staff, logged){% if w.proof_notes %}<br>Proof notes: {{ w.proof_notes }}{% endif %}</p>{% endif %}
  {% if w.remarks %}<p class="muted"><strong>Remarks:</strong> {{ w.remarks }}</p>{% endif %}
  <form method="post" action="{{ url_for('work_status', work_id=w.id) }}" class="row">
    <select name="status" style="width:auto;flex:1">
      {% for st in ["Unassigned","Pending","In Progress","Waiting for Client","Done"] %}<option {{ 'selected' if w.status==st else '' }}>{{ st }}</option>{% endfor %}
    </select>
    <select name="waiting_proof" style="width:auto;flex:1">
      <option value="">Waiting proof - select</option>
      {% for pr in ["Emailed","Called","Texted / WhatsApp","Emailed + Called","Emailed + Texted","Called + Texted","All - Emailed, Called, Texted"] %}<option {{ 'selected' if w.waiting_proof==pr else '' }}>{{ pr }}</option>{% endfor %}
    </select>
    <input name="pending_documents" placeholder="Pending documents" value="{{ w.pending_documents }}" style="flex:2">
    <button class="btn small" type="submit">Update Status</button>
  </form>
  <details><summary style="padding:10px;cursor:pointer"><b>⚠ Problem? Tap here - instant</b></summary>
    <form method="post" action="{{ url_for('work_problem', work_id=w.id) }}">
      <select name="problem">
        <option>No Problem</option><option>URGENT</option><option>Waiting for Client Documents</option><option>Client Not Responding</option><option>Portal Not Working</option><option>Data Mismatch</option><option>Payment / Fees Issue</option><option>Other Problem</option>
      </select>
      <textarea name="problem_notes" rows="8" placeholder="Write problem notes here - no character limit">{{ w.problem_notes }}</textarea>
      <button class="btn red small" type="submit">Save Problem</button>
    </form></details>
  <div class="row">
    {% if w.status == 'Unassigned' %}
    <form method="post" action="{{ url_for('work_pickup', work_id=w.id) }}">
      <button class="btn gold small" type="submit">Pick Up This Work</button></form>
    {% elif w.status != 'Done' %}
    <form method="post" action="{{ url_for('work_done', work_id=w.id) }}">
      <button class="btn green small" type="submit">Mark Done</button></form>
    {% endif %}
    <a class="btn small" href="{{ url_for('work_edit', work_id=w.id) }}">Edit / Reassign</a>
    {% if user and user.role == 'admin' %}<form method="post" action="{{ url_for('work_delete', work_id=w.id) }}"
          onsubmit="return confirm('Delete this work entry?')">
      <button class="btn red small" type="submit">Delete</button></form>{% endif %}
  </div>
</div>
"""


# --------------------------------------------------------------------------
# App factory (factory makes testing with a temporary database easy)
# --------------------------------------------------------------------------
def create_app(db_path=None):
    app = Flask(__name__)
    app.secret_key = os.environ.get("SECRET_KEY", "change-this-secret-key")
    app.config["DB_PATH"] = db_path

    def db():
        if "con" not in g:
            g.con = connect(app.config["DB_PATH"])
        return g.con

    @app.teardown_appcontext
    def close_db(exc=None):
        con = g.pop("con", None)
        if con is not None:
            con.close()

    with app.app_context():
        init_db(db())

    # ----- helpers -------------------------------------------------------
    def current_user():
        return session.get("user")

    def is_admin():
        u = current_user()
        return bool(u and u["role"] == "admin")

    def login_required(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not current_user():
                return redirect(url_for("login"))
            return fn(*args, **kwargs)
        return wrapper

    def admin_required(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not current_user():
                return redirect(url_for("login"))
            if not is_admin():
                abort(403)
            return fn(*args, **kwargs)
        return wrapper

    def staff_usernames():
        rows = db().execute(
            "SELECT username, display_name, role FROM users ORDER BY username"
        ).fetchall()
        return [dict(r) for r in rows]

    def visible_companies():
        """All staff can see/click all companies to select work.
        Work entries themselves remain own-only for staff."""
        rows = db().execute(
            "SELECT * FROM companies ORDER BY name").fetchall()
        return [dict(r) for r in rows]

    def all_work_types():
        # Custom work types only for person who added them (avoid confusion)
        me = current_user()["username"] if current_user() else ""
        rows = db().execute("SELECT DISTINCT work_type FROM work WHERE created_by = ? OR employee = ?", (me, me)).fetchall()
        extra = sorted(set(r["work_type"] for r in rows if r["work_type"] and r["work_type"] not in WORK_TYPES))
        return WORK_TYPES[:-1] + extra + ["Other"]

    def enrich(rows):
        out = []
        for r in rows:
            d = dict(r)
            d["display_status"] = display_status(d)
            out.append(d)
        return out

    def fetch_work(where="", params=(), order=None):
        sql = ("SELECT w.*, c.name AS company_name FROM work w "
               "JOIN companies c ON c.id = w.company_id ")
        if where:
            sql += "WHERE " + where + " "
        sql += "ORDER BY " + (order or
                "CASE WHEN w.status = 'Done' THEN 1 ELSE 0 END, "
                "w.due_date = '', w.due_date, w.work_date DESC, w.id DESC")
        return enrich(db().execute(sql, params).fetchall())

    def scope_clause():
        """Staff see only own work; admin sees all."""
        if is_admin():
            return "", ()
        return "w.employee = ?", (current_user()["username"],)

    def get_work_or_404(work_id):
        rows = fetch_work("w.id = ?", (work_id,))
        if not rows:
            abort(404)
        w = rows[0]
        if not is_admin() and w["employee"] != current_user()["username"] and w["status"] != "Unassigned":
            abort(403)
        return w

    # ----- login / logout -------------------------------------------------
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            username = request.form.get("username", "").strip().lower()
            password = request.form.get("password", "")
            row = db().execute(
                "SELECT * FROM users WHERE username = ?",
                (username,)).fetchone()
            if row and check_password_hash(row["password_hash"], password):
                session["user"] = {
                    "username": row["username"],
                    "display_name": row["display_name"],
                    "role": row["role"],
                }
                return redirect(url_for("dashboard"))
            flash("Wrong username or password.", "error")
        return page("Login", """
        <h1>Firm Work Tracker - Login</h1>
        <div class="card">
        <form method="post">
          <label>Username</label>
          <input name="username" autocomplete="username" required>
          <label>Password</label>
          <input name="password" type="password"
                 autocomplete="current-password" required>
          <p><button class="btn gold" type="submit">Login</button></p>
        </form></div>""")

    @app.route("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/")
    @login_required
    def dashboard():
        scope, params = scope_clause()
        joiner = " AND " if scope else ""
        today = today_str()

        def count(extra, extra_params=()):
            where = (scope + joiner + extra) if extra else scope
            sql = "SELECT COUNT(*) AS n FROM work w"
            if where:
                sql += " WHERE " + where
            return db().execute(sql, params + extra_params).fetchone()["n"]

        kpis = {
            "today_done": count("w.work_date = ? AND w.status = 'Done'",
                                (today,)),
            "pending": count("w.status = 'Pending'"),
            "working": count("w.status = 'In Progress'"),
            "overdue": count("w.status != 'Done' AND w.due_date != '' "
                             "AND w.due_date < ?", (today,)),
            "waiting": count("w.status = 'Waiting for Client'"),
            "problems": count("w.status != 'Done' AND w.problem != 'No Problem' AND w.problem != ''"),
            "urgent": count("w.status != 'Done' AND w.problem = 'URGENT'"),
            "pool": db().execute("SELECT COUNT(*) AS n FROM work WHERE status='Unassigned'").fetchone()["n"],
            "due": count("w.status != 'Done' AND w.due_date != '' AND w.due_date >= ?", (today,)),
        }
        duplicates = []
        if is_admin():
            rows = db().execute("SELECT lower(name) AS n, COUNT(*) AS c FROM companies GROUP BY lower(name) HAVING COUNT(*) > 1").fetchall()
            duplicates = [dict(r) for r in rows]
            rows2 = db().execute("SELECT gstin AS n, COUNT(*) AS c FROM companies WHERE gstin != '' GROUP BY gstin HAVING COUNT(*) > 1").fetchall()
            duplicates += [{"n": "GSTIN " + r["n"], "c": r["c"]} for r in rows2]
        employee_pending = []
        if is_admin():
            rows = db().execute(
                "SELECT employee, COUNT(*) AS n FROM work "
                "WHERE status != 'Done' GROUP BY employee ORDER BY n DESC"
            ).fetchall()
            employee_pending = [dict(r) for r in rows]
        # Latest entries, notes shown prominently (not hidden).
        recent = fetch_work(scope, params,
                            order="w.work_date DESC, w.id DESC")[:10]
        problems_list = fetch_work(
            (scope + " AND " if scope else "") + "w.status != 'Done' AND w.problem != 'No Problem' AND w.problem != ''",
            params, order="CASE WHEN w.problem='URGENT' THEN 0 ELSE 1 END, w.due_date")[:20]
        pool = fetch_work("w.status = 'Unassigned'", (), order="w.due_date, w.id")[:30]
        my_pending = fetch_work(
            (scope + " AND " if scope else "") + "w.status NOT IN ('Done','Unassigned')",
            params, order="w.due_date, w.work_date")[:20]
        return page("Dashboard", """
        <h1>Dashboard - {{ today }}</h1>
        <div class="kpis">
          <div class="kpi green"><div class="n">{{ k.today_done }}</div>
            Done Today</div>
          <div class="kpi"><div class="n">{{ k.pending }}</div>Pending</div>
          <div class="kpi green"><div class="n">{{ k.working }}</div>Currently Working</div>
          <div class="kpi red"><div class="n">{{ k.overdue }}</div>Overdue</div>
          <div class="kpi purple"><div class="n">{{ k.waiting }}</div>
            Waiting for Client</div>
          <div class="kpi red"><div class="n">{{ k.problems }}</div>
            Problems ({{ k.urgent }} Urgent)</div>
          <div class="kpi"><div class="n">{{ k.pool }}</div>Work Pool</div>
          <a href="{{ url_for('due_list') }}" style="text-decoration:none"><div class="kpi"><div class="n">{{ k.due }}</div>Due</div></a>
        </div>
        {% if duplicates %}<div style="background:#fde8e8;border:2px solid #c0392b;border-radius:8px;padding:12px;margin:10px 0"><strong>⚠ Duplicate companies found:</strong>{% for d in duplicates %}<br>{{ d.n }} - {{ d.c }} times{% endfor %}<br>Please check Companies list and remove/merge duplicate.</div>{% endif %}
        <p><a class="btn gold" href="{{ url_for('work_new') }}">
          + Add Today's Work</a>
          <a class="btn" href="{{ url_for('work_new', pool=1) }}">+ Add to Work Pool (Unassigned)</a></p>
        {% if employee_pending %}
        <h2>Employee-wise Pending</h2>
        <div class="card"><table>
          <tr><th>Employee</th><th>Pending Work</th></tr>
          {% for e in employee_pending %}
          <tr><td>{{ e.employee }}</td><td>{{ e.n }}</td></tr>
          {% endfor %}
        </table></div>
        {% endif %}
        <h2 style="color:#8b1a1a">⚠ Problems / Urgent - solve these</h2>
        {% for w in problems_list %}""" + WORK_CARD + """{% else %}
        <div class="card">No problems. Good.</div>{% endfor %}
        <h2>Work Pool - Unassigned ({{ k.pool }})</h2>
        {% for w in pool %}""" + WORK_CARD + """{% else %}
        <div class="card">No unassigned work.</div>{% endfor %}
        <h2>My Pending Work - carry forward till Done</h2>
        {% for w in my_pending %}""" + WORK_CARD + """{% else %}
        <div class="card">No pending work. Good.</div>{% endfor %}
        <h2>Latest Work (with Notes)</h2>
        {% for w in recent %}""" + WORK_CARD + """{% else %}
        <div class="card">No work entries yet.</div>{% endfor %}
        """, k=kpis, today=today, employee_pending=employee_pending,
            recent=recent, my_pending=my_pending, problems_list=problems_list, duplicates=duplicates, pool=pool)


    @app.route("/report")
    @login_required
    def daily_report():
        if not is_admin():
            abort(403)
        today = today_str()
        works = fetch_work("w.work_date = ?", (today,), order="w.employee, w.id")
        pending = fetch_work("w.status != 'Done'", (), order="w.due_date, w.employee")
        overdue = [w for w in pending if w.get("due_date") and w["due_date"] < today]
        staff = staff_usernames()
        entered = sorted(set(w["employee"] for w in works))
        not_entered = [u for u in staff if u["username"] not in entered and u["role"] != "admin"]
        return page("Daily Report", """
        <h1>Daily Report - {{ today }}</h1>
        <div class="card">
          <b>Done today:</b> {{ works|selectattr('status','equalto','Done')|list|length }} |
          <b>Entries today:</b> {{ works|length }} |
          <b>Total pending:</b> {{ pending|length }} |
          <b>Overdue:</b> {{ overdue|length }} | <b style='color:#8b1a1a'>Problems/Urgent:</b> {{ pending|selectattr('problem','ne','No Problem')|list|length }}
        </div>
        <h2>Who has not entered work today</h2>
        <div class="card">{% for u in not_entered %}{{ u.display_name or u.username }}<br>{% else %}All staff entered work today.{% endfor %}</div>
        <h2>Today's Work (employee-wise, with Notes)</h2>
        {% for w in works %}""" + WORK_CARD + """{% else %}<div class="card">No work entered today.</div>{% endfor %}
        <h2>Pending / Overdue</h2>
        {% for w in pending %}""" + WORK_CARD + """{% else %}<div class="card">Nothing pending.</div>{% endfor %}
        """, today=today, works=works, pending=pending, overdue=overdue, not_entered=not_entered)

    # ----- work list --------------------------------------------------------

    @app.route("/due")
    @login_required
    def due_list():
        scope, params = scope_clause()
        rows = fetch_work((scope + " AND " if scope else "") + "w.status != 'Done' AND (w.due_date != '' OR w.due_dates != '')", params, order="w.due_date, w.id")
        from datetime import date as _date
        today = _date.today()
        items = []
        for w in rows:
            entries = []
            if w.get("due_dates"):
                for part in w["due_dates"].split("; "):
                    if ": " in part:
                        work_name, d = part.rsplit(": ", 1)
                        entries.append((work_name, d))
            elif w.get("due_date"):
                entries.append((w["work_type"], w["due_date"]))
            for work_name, d in entries:
                try:
                    days = (_date.fromisoformat(d) - today).days
                except Exception:
                    days = None
                items.append({"company": w["company_name"], "work": work_name, "due": d, "days": days, "employee": w["employee"], "status": w["status"]})
        items.sort(key=lambda x: x["due"])
        overdue_items = []
        upcoming_items = [i for i in items if i["days"] is None or i["days"] >= 0]
        return page("Due - Days Left", """
        <h1>Due - Days Left</h1>
        <div class="kpis"><div class="kpi red"><div class="n">{{ overdue_items|length }}</div>Overdue</div>
        <div class="kpi"><div class="n">{{ upcoming_items|length }}</div>Due / Upcoming</div></div>
        <h2 style="color:#8b1a1a">Overdue</h2>
        <div class="card" style="border:3px solid #c0392b;background:#fde8e8"><table>
        <tr><th>Company</th><th>Work</th><th>Due Date</th><th>Days</th><th>Employee</th><th>Status</th></tr>
        {% for i in overdue_items %}
        <tr><td><b>{{ i.company }}</b></td><td>{{ i.work }}</td><td>{{ i.due }}</td>
        <td><b style="color:#c0392b">{{ -i.days }} days overdue</b></td><td>{{ i.employee }}</td><td>{{ i.status }}</td></tr>
        {% else %}<tr><td colspan="6">No overdue work. Good.</td></tr>{% endfor %}
        </table></div>
        <h2>Due / Upcoming</h2>
        <div class="card"><table>
        <tr><th>Company</th><th>Work</th><th>Due Date</th><th>Days Left</th><th>Employee</th><th>Status</th></tr>
        {% for i in upcoming_items %}
        <tr><td><b>{{ i.company }}</b></td><td>{{ i.work }}</td><td>{{ i.due }}</td>
        <td>{% if i.days is none %}-{% elif i.days < 0 %}<b style="color:#c0392b">{{ -i.days }} days overdue</b>{% elif i.days == 0 %}<b style="color:#c0392b">Due today</b>{% else %}<b>{{ i.days }} days left</b>{% endif %}</td>
        <td>{{ i.employee }}</td><td>{{ i.status }}</td></tr>
        {% else %}<tr><td colspan="6">No due dates.</td></tr>{% endfor %}
        </table></div>
        """, items=items, overdue_items=overdue_items, upcoming_items=upcoming_items)

    @app.route("/work")
    @login_required
    def work_list():
        tab = request.args.get("tab", "today")
        today = today_str()
        clauses, params = [], []
        scope, scope_params = scope_clause()
        if scope:
            clauses.append(scope)
            params.extend(scope_params)
        if tab == "today":
            clauses.append("w.work_date = ?")
            params.append(today)
        elif tab == "pending":
            clauses.append("w.status IN ('Pending', 'In Progress', "
                           "'Waiting for Client')")
        elif tab == "overdue":
            clauses.append("w.status != 'Done' AND w.due_date != '' "
                           "AND w.due_date < ?")
            params.append(today)
        elif tab == "done":
            clauses.append("w.status = 'Done'")
        # filters
        f_date = request.args.get("date", "").strip()
        f_employee = request.args.get("employee", "").strip()
        f_company = request.args.get("company", "").strip()
        f_status = request.args.get("status", "").strip()
        f_type = request.args.get("work_type", "").strip()
        f_search = request.args.get("search", "").strip()
        if f_date:
            clauses.append("w.work_date = ?")
            params.append(f_date)
        if f_employee and is_admin():
            clauses.append("w.employee = ?")
            params.append(f_employee)
        if f_company:
            clauses.append("w.company_id = ?")
            params.append(f_company)
        if f_status == "Overdue":
            clauses.append("w.status != 'Done' AND w.due_date != '' "
                           "AND w.due_date < ?")
            params.append(today)
        elif f_status in STATUSES:
            clauses.append("w.status = ?")
            params.append(f_status)
        if f_type in WORK_TYPES:
            clauses.append("w.work_type = ?")
            params.append(f_type)
        if f_search:
            like = "%" + f_search.lower() + "%"
            clauses.append(
                "(LOWER(c.name) LIKE ? OR LOWER(w.work_done) LIKE ? OR "
                "LOWER(w.pending_work) LIKE ? OR LOWER(w.notes) LIKE ? OR "
                "LOWER(w.remarks) LIKE ? OR LOWER(w.employee) LIKE ?)")
            params.extend([like] * 6)
        works = fetch_work(" AND ".join(clauses), tuple(params))
        return page("Work", """
        <h1>Work</h1>
        <div class="tabs">
          {% for t, label in [('today','Today'), ('pending','Pending'),
              ('overdue','Overdue'), ('done','Done'), ('all','All')] %}
          <a class="{{ 'on' if tab == t else '' }}"
             href="{{ url_for('work_list', tab=t) }}">{{ label }}</a>
          {% endfor %}
        </div>
        <div class="card">
        <form method="get">
          <input type="hidden" name="tab" value="{{ tab }}">
          <div class="filters">
            <div><label>Date</label>
              <input type="date" name="date" value="{{ f.date }}"></div>
            {% if user.role == 'admin' %}
            <div><label>Assign to Employee</label><select name="employee">
              <option value="">All employees</option>
              {% for u in users %}
              <option value="{{ u.username }}"
                {{ 'selected' if f.employee == u.username else '' }}>
                {{ u.display_name or u.username }}</option>{% endfor %}
            </select></div>{% endif %}
            <div><label>Company Name</label><select name="company">
              <option value="">All companies</option>
              {% for c in companies %}
              <option value="{{ c.id }}"
                {{ 'selected' if f.company == c.id|string else '' }}>
                {{ c.name }}</option>{% endfor %}
            </select></div>
            <div><label>Status</label><select name="status">
              <option value="">All statuses</option>
              {% for s in statuses + ['Overdue'] %}
              <option {{ 'selected' if f.status == s else '' }}>{{ s }}</option>
              {% endfor %}</select></div>
            <div><label>Work Type</label><select name="work_type">
              <option value="">All types</option>
              {% for t in work_types %}
              <option {{ 'selected' if f.work_type == t else '' }}>{{ t }}</option>
              {% endfor %}</select></div>
            <div><label>Search (incl. Notes)</label>
              <input name="search" value="{{ f.search }}"
                     placeholder="Company, work, notes..."></div>
          </div>
          <p><button class="btn" type="submit">Search / Filter</button>
             <a class="btn gold" href="{{ url_for('work_new') }}">
               + Add Today's Work</a></p>
        </form></div>
        <p class="muted">{{ works|length }} entr{{ 'y' if works|length == 1 else 'ies' }}</p>
        {% for w in works %}""" + WORK_CARD + """{% else %}
        <div class="card">No work found.</div>{% endfor %}
        """, tab=tab, works=works, users=staff_usernames(),
            companies=visible_companies(), statuses=STATUSES,
            work_types=all_work_types(),
            f={"date": f_date, "employee": f_employee, "company": f_company,
               "status": f_status, "work_type": f_type, "search": f_search})

    # ----- add / edit work ---------------------------------------------------
    WORK_FORM = """
    <h1>{{ heading }}</h1>
    <div class="card">
    <form method="post">
      <div style="position:sticky;top:0;background:#fff8e6;padding:10px;border:2px solid #b8860b;border-radius:10px;z-index:5;text-align:center">
        <b>Update work as soon as done. Do not wait for day end.</b><br>
        <button class="btn gold" type="submit" name="save_action" value="save" style="font-size:20px;padding:14px 28px;margin-top:8px">💾 SAVE NOW</button>
        <button class="btn" type="submit" name="save_action" value="save_add" style="font-size:18px;padding:14px 20px;margin-top:8px">Save &amp; Add Another</button>
      </div>
      <label>Date</label>
      <input type="date" name="work_date" value="{{ w.work_date }}" required>
      <label>Assign / Reassign to Employee</label>
      <select name="employee">
        {% for u in users %}
        <option value="{{ u.username }}"
          {{ 'selected' if w.employee == u.username else '' }}>
          {{ u.display_name or u.username }} ({{ u.username }})</option>
        {% endfor %}
      </select>
      <label>Company Name</label>
      <select name="company_id">
        <option value="">-- Select company --</option>
        {% for c in companies %}
        <option value="{{ c.id }}"
          {{ 'selected' if w.company_id == c.id else '' }}>{{ c.name }}{% if c.owner_name %} ({{ c.owner_name }}){% endif %}</option>
        {% endfor %}
      </select>
      <label>Or add new company (type name here)</label>
      <input name="new_company" placeholder="New company name, if not in list">
      <label>Proprietor / Partner / Director Name *</label>
      <input name="new_company_owner" placeholder="Proprietor / Partner / Director name - compulsory for new company">
      <label>Select Work / Task (tap one or more)</label>
      <div id="work_type_buttons">
        {% for t in work_types %}
        <label style="display:inline-block;margin:4px;padding:14px 18px;border:2px solid #b8860b;border-radius:10px;font-size:18px;cursor:pointer">
          <input type="checkbox" name="work_type" value="{{ t }}" {{ 'checked' if t in (w.work_type or '').split(', ') else '' }} style="width:22px;height:22px"> {{ t }}
        </label>
        {% endfor %}
      </div>
      <label>Or add new work / task here (type your own)</label>
      <input name="new_work_type" placeholder="Example: Bank reconciliation, PF, ESI, Loan work">
      <label>1. Work Done</label>
      <textarea name="work_done">{{ w.work_done }}</textarea>
      <label>2. Pending Work</label>
      <textarea name="pending_work">{{ w.pending_work }}</textarea>
      <label>Notes (write details here)
        <span id="notes_required" class="muted"></span></label>
      <textarea name="notes" class="notes"
        rows="8" placeholder="Write full details here. No character limit. Compulsory if Work Type is Other.">{{ w.notes }}</textarea>
      <label>Problem? (select if any)</label>
      <select name="problem">
        {% for pr in problems %}<option {{ 'selected' if w.problem == pr else '' }}>{{ pr }}</option>{% endfor %}
      </select>
      <label>Problem Notes (write problem here, Narayan sir will see)</label>
      <textarea name="problem_notes" class="notes" rows="8" placeholder="Example: URGENT - client documents not received, portal error... No character limit">{{ w.problem_notes }}</textarea>
      <label>Due Date (optional - leave blank if no due date)</label>
      <input type="date" name="due_date" value="{{ w.due_date }}">
      <div id="due-dates-box"></div>
      <input type="hidden" name="due_dates_existing" value="{{ w.due_dates }}">
      <details><summary style="font-size:18px;padding:12px;cursor:pointer"><b>More details (status, remarks) - tap to open</b></summary>
      <label>Status</label>
      <select name="status">
        {% for s in statuses %}
        <option {{ 'selected' if w.status == s else '' }}>{{ s }}</option>
        {% endfor %}
      </select>
      <label>Waiting for Client - Proof (staff keeps proof, only log here)</label>
      <select name="waiting_proof">
        <option value="">Select proof</option>
        {% for pr in ["Emailed","Called","Texted / WhatsApp","Emailed + Called","Emailed + Texted","Called + Texted","All - Emailed, Called, Texted"] %}<option {{ 'selected' if w.waiting_proof==pr else '' }}>{{ pr }}</option>{% endfor %}
      </select>
      <label>Pending Documents (select, for Waiting for Client)</label>
      <div>
      {% for doc in ["Bank Statement","Sales Invoices","Purchase Invoices","GST Data","TDS Data","PAN / Aadhaar","Address Proof","Rent Agreement","Loan Statement","Cash Book","Ledger","Other"] %}
      <label style="display:inline-block;margin:4px;padding:12px;border:2px solid #b8860b;border-radius:10px"><input type="checkbox" name="pending_doc" value="{{ doc }}" {{ 'checked' if doc in (w.pending_documents or '').split(', ') else '' }} style="width:22px;height:22px"> {{ doc }}</label>
      {% endfor %}</div>
      <label>Other Pending Documents / Notes</label>
      <textarea name="pending_doc_notes" rows="4" placeholder="Other documents and notes - compulsory if Other selected">{{ w.pending_doc_notes }}</textarea>
      <label>Proof Notes</label>
      <textarea name="proof_notes" rows="4" placeholder="Example: Emailed on 31 Dec, called Mr X, WhatsApp sent">{{ w.proof_notes }}</textarea>
      <label>Remarks</label>
      <textarea name="remarks">{{ w.remarks }}</textarea></details>
      <p style="text-align:center"><button class="btn gold" type="submit" name="save_action" value="save" style="font-size:22px;padding:16px 36px">💾 SAVE NOW</button></p>
      <p style="text-align:center"><button class="btn" type="submit" name="save_action" value="save_add" style="font-size:18px;padding:14px 24px">Save &amp; Add Another Work</button></p>
    </form></div>
    <script>
      // Small helper only: show that Notes is compulsory for "Other".
      // The server also checks this, so it cannot be bypassed.
      var wt = {get value(){var r=[...document.querySelectorAll('input[name=work_type]:checked')].map(x=>x.value); return r.includes('Other')?'Other':'';}}; document.querySelectorAll('input[name=work_type]').forEach(function(r){r.addEventListener('change',checkNotes)});
      var nr = document.getElementById('notes_required');
      function checkNotes(){ nr.textContent =
        (wt.value === 'Other') ? '- COMPULSORY for Other' : '(optional)'; }
      checkNotes();
    </script>
    """

    def read_work_form(existing=None):
        """Validate the work form. Returns (data dict, error or None)."""
        form = request.form
        selected = form.getlist("work_type")
        custom = form.get("new_work_type", "").strip()
        if custom:
            selected.append(custom)
        work_type = ", ".join(selected) if selected else "Other"
        work_type = work_type[:200]
        notes = form.get("notes", "").strip()
        if "Other" in work_type.split(", ") and not notes:
            return None, ("Notes is compulsory when Work Type is Other. "
                          "Please write the details in Notes.")
        status = form.get("status", "Pending")
        if status not in STATUSES:
            status = "Pending"
        if is_admin() or existing is not None:
            employee = form.get("employee", "").strip() \
                or current_user()["username"]
        else:
            employee = current_user()["username"]
        # Company: existing dropdown, or quick-add a new one.
        company_id = form.get("company_id", "").strip()
        new_company = form.get("new_company", "").strip()
        con = db()
        if new_company and not form.get("new_company_owner", "").strip():
            # Allow if company already exists with owner on record
            existing_co = con.execute("SELECT id, owner_name FROM companies WHERE LOWER(name) = ?", (new_company.lower(),)).fetchone()
            if not existing_co or not existing_co["owner_name"]:
                return None, "Proprietor / Partner / Director name is compulsory for new company. Please write it."
        if new_company:
            row = con.execute(
                "SELECT id FROM companies WHERE LOWER(name) = ?",
                (new_company.lower(),)).fetchone()
            if row:
                company_id = row["id"]
            else:
                company_id = con.insert(
                    "INSERT INTO companies (name, owner_name, assigned_to, created_by) "
                    "VALUES (?, ?, ?, ?)",
                    (new_company, form.get("new_company_owner","").strip(), employee, current_user()["username"]))
                con.commit()
        if not company_id:
            return None, "Please select a company, or type a new company name."
        data = {
            "work_date": form.get("work_date", "").strip() or today_str(),
            "employee": employee,
            "company_id": int(company_id),
            "work_type": work_type,
            "work_done": form.get("work_done", "").strip(),
            "pending_work": form.get("pending_work", "").strip(),
            "due_date": form.get("due_date", "").strip(),
            "due_dates": "; ".join(f"{w}: {d}" for w, d in zip(form.getlist("due_work_for"), form.getlist("due_date_for")) if d),
            "status": status,
            "notes": notes,
            "remarks": form.get("remarks", "").strip(),
            "problem": form.get("problem", "No Problem").strip() or "No Problem",
            "problem_notes": form.get("problem_notes", "").strip(),
            "waiting_proof": form.get("waiting_proof", "").strip(),
            "pending_documents": ", ".join(form.getlist("pending_doc")) or form.get("pending_documents", "").strip(),
            "pending_doc_notes": form.get("pending_doc_notes", "").strip(),
            "proof_notes": form.get("proof_notes", "").strip(),
        }
        if data.get("status") == "Waiting for Client" and (not data.get("waiting_proof") or not data.get("pending_documents")):
            return None, "Waiting for Client: write pending documents and select proof - Emailed / Called / Texted. Staff keeps proof, only log it here."
        if "Other" in (data.get("pending_documents") or "").split(", ") and not data.get("pending_doc_notes"):
            return None, "Pending Documents Other selected: write other documents in notes."
        if data.get("due_dates") and not data.get("due_date"):
            _ds = [part.rsplit(": ",1)[-1] for part in data["due_dates"].split("; ")]
            if _ds: data["due_date"] = min(_ds)
        return data, None

    @app.route("/assign")
    @login_required
    def assign_task():
        if not is_admin():
            abort(403)
        return redirect(url_for("work_new", assign=1))

    @app.route("/work/new", methods=["GET", "POST"])
    @login_required
    def work_new():
        blank = {"work_date": today_str(),
                 "employee": current_user()["username"],
                 "company_id": int(request.args["company_id"]) if request.args.get("company_id","").isdigit() else None,
                 "work_type": request.args.get("work_type") if request.args.get("work_type") in WORK_TYPES else "Data Entry",
                 "work_done": "", "pending_work": "",
                 "due_date": "", "due_dates": "", "waiting_proof": "", "pending_documents": "", "pending_doc_notes": "", "proof_notes": "", "status": "Unassigned" if request.args.get("pool") else "Pending", "notes": "",
                 "remarks": "", "problem": "No Problem", "problem_notes": ""}
        if request.method == "POST":
            data, error = read_work_form()
            if error:
                flash(error, "error")
                blank.update({k: request.form.get(k, blank.get(k, ""))
                              for k in blank})
                blank["company_id"] = request.form.get("company_id") or None
                if blank["company_id"]:
                    blank["company_id"] = int(blank["company_id"])
            else:
                now = datetime.now().isoformat(timespec="seconds")
                con = db()
                con.insert(
                    "INSERT INTO work (work_date, employee, company_id, "
                    "work_type, work_done, pending_work, due_date, due_dates, waiting_proof, pending_documents, pending_doc_notes, proof_notes, status, "
                    "notes, remarks, problem, problem_notes, problem_by, problem_at, created_by, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (data["work_date"], data["employee"], data["company_id"],
                     data["work_type"], data["work_done"],
                     data["pending_work"], data["due_date"], data.get("due_dates",""), data.get("waiting_proof",""), data.get("pending_documents",""), data.get("pending_doc_notes",""), data.get("proof_notes",""), data["status"],
                     data["notes"], data["remarks"], data["problem"], data["problem_notes"],
                     current_user()["username"] if data["problem"] != "No Problem" else "",
                     datetime.now().strftime("%d-%b %I:%M %p") if data["problem"] != "No Problem" else "",
                     current_user()["username"], now, now))
                con.commit()
                flash("Work saved at " + datetime.now().strftime("%I:%M %p") + ".")
                if request.form.get("save_action") == "save_add":
                    return redirect(url_for("work_new"))
                return redirect(url_for("work_list", tab="today"))
        return page("Add Work", WORK_FORM, heading=("Assign Task to Employee" if request.args.get("assign") else "Add Today's Work"),
                    w=blank, users=staff_usernames(),
                    companies=visible_companies(), work_types=all_work_types(),
                    statuses=STATUSES, problems=PROBLEMS)

    @app.route("/work/<int:work_id>/edit", methods=["GET", "POST"])
    @login_required
    def work_edit(work_id):
        w = get_work_or_404(work_id)
        if request.method == "POST":
            data, error = read_work_form(existing=w)
            if error:
                flash(error, "error")
            else:
                now = datetime.now().isoformat(timespec="seconds")
                if data["employee"] != w["employee"]:
                    hist = f"Reassigned from {w['employee']} to {data['employee']} by {current_user()['username']} on {today_str()}."
                    data["remarks"] = (data["remarks"] + " " + hist).strip()
                con = db()
                con.execute(
                    "UPDATE work SET work_date = ?, employee = ?, "
                    "company_id = ?, work_type = ?, work_done = ?, "
                    "pending_work = ?, due_date = ?, due_dates = ?, waiting_proof = ?, pending_documents = ?, pending_doc_notes = ?, proof_notes = ?, status = ?, notes = ?, "
                    "remarks = ?, problem = ?, problem_notes = ?, problem_by = ?, problem_at = ?, updated_at = ? WHERE id = ?",
                    (data["work_date"], data["employee"], data["company_id"],
                     data["work_type"], data["work_done"],
                     data["pending_work"], data["due_date"], data.get("due_dates",""), data.get("waiting_proof",""), data.get("pending_documents",""), data.get("pending_doc_notes",""), data.get("proof_notes",""), data["status"],
                     data["notes"], data["remarks"], data["problem"], data["problem_notes"],
                     current_user()["username"] if data["problem"] != "No Problem" else "",
                     datetime.now().strftime("%d-%b %I:%M %p") if data["problem"] != "No Problem" else "",
                     now, work_id))
                con.commit()
                flash("Work updated at " + datetime.now().strftime("%I:%M %p") + ".")
                if request.form.get("save_action") == "save_add":
                    return redirect(url_for("work_new"))
                return redirect(url_for("work_list", tab="all"))
        return page("Edit Work", WORK_FORM, heading="Edit Work", w=w,
                    users=staff_usernames(), companies=visible_companies(),
                    work_types=all_work_types(), statuses=STATUSES, problems=PROBLEMS)

    @app.route("/work/<int:work_id>/done", methods=["POST"])
    @login_required
    def work_done(work_id):
        get_work_or_404(work_id)
        con = db()
        con.execute("UPDATE work SET status = 'Done', updated_at = ? "
                    "WHERE id = ?",
                    (datetime.now().isoformat(timespec="seconds"), work_id))
        con.commit()
        flash("Marked Done.")
        return redirect(request.referrer or url_for("work_list"))

    @app.route("/work/<int:work_id>/pickup", methods=["POST"])
    @login_required
    def work_pickup(work_id):
        get_work_or_404(work_id)
        con = db()
        con.execute("UPDATE work SET status='Pending', employee=?, updated_at=? WHERE id=? AND status='Unassigned'",
                    (current_user()["username"], datetime.now().isoformat(timespec="seconds"), work_id))
        con.commit()
        flash("Work picked up. It is now in your Pending list.")
        return redirect(url_for("dashboard"))


    @app.route("/report-problem", methods=["GET","POST"])
    @login_required
    def report_problem():
        con=db()
        companies=con.execute("SELECT * FROM companies ORDER BY name").fetchall()
        if request.method=="POST":
            cid=request.form.get("company_id")
            prob=request.form.get("problem","Other Problem")
            notes=request.form.get("problem_notes","").strip()
            if not cid:
                flash("Select company first.")
            elif prob=="Other Problem" and not notes:
                flash("Write problem notes for Other Problem.")
            else:
                con.execute("""INSERT INTO work (date,employee,company_id,work_type,work_done,pending,status,problem,problem_notes,problem_by,problem_at,created_by,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (today_str(), current_user()["username"], cid, "Other", "", "Problem reported", "In Progress", prob, notes, current_user()["username"], datetime.now().strftime("%d-%b %I:%M %p"), current_user()["username"], datetime.now().isoformat(timespec="seconds"), datetime.now().isoformat(timespec="seconds")))
                con.commit(); flash("Problem reported. Narayan sir will see it."); return redirect(url_for("dashboard"))
        opts="".join([f'<option value="{c["id"]}">{c["name"]} ({c["owner_name"]})</option>' for c in companies])
        probs="".join([f"<option>{x}</option>" for x in PROBLEMS if x!="No Problem"])
        return render_template_string(BASE.replace("{% block body %}{% endblock %}", f"""
        <div class="card"><h2>⚠ Report Problem</h2>
        <form method="post">
        <label>Company (select dropdown)</label><select name="company_id" required><option value="">Select company</option>{opts}</select>
        <label>Problem (select dropdown)</label><select name="problem">{probs}</select>
        <label>Problem Notes</label><textarea name="problem_notes" rows="8" placeholder="Write problem here - no character limit"></textarea>
        <button class="btn red" type="submit">Save Problem</button></form></div>"""), user=current_user())

    @app.route("/work/<int:work_id>/problem", methods=["POST"])
    @login_required
    def work_problem(work_id):
        get_work_or_404(work_id)
        con = db()
        prob = request.form.get("problem","No Problem")
        con.execute("UPDATE work SET problem=?, problem_notes=?, problem_by=?, problem_at=?, updated_at=? WHERE id=?",
                    (prob, request.form.get("problem_notes","").strip(),
                     current_user()["username"] if prob != "No Problem" else "",
                     datetime.now().strftime("%d-%b %I:%M %p") if prob != "No Problem" else "",
                     datetime.now().isoformat(timespec="seconds"), work_id))
        con.commit()
        flash("Problem saved. Narayan sir will see it on dashboard.")
        return redirect(request.referrer or url_for("dashboard"))

    @app.route("/work/<int:work_id>/problem-solved", methods=["POST"])
    @login_required
    def work_problem_solved(work_id):
        w = get_work_or_404(work_id)
        con = db()
        hist = f"Problem solved ({w['problem']}: {w['problem_notes']}) by {current_user()['username']} on {today_str()}."
        remarks = ((w["remarks"] or "") + " " + hist).strip()
        con.execute("UPDATE work SET problem='No Problem', problem_notes='', problem_by='', problem_at='', remarks=?, updated_at=? WHERE id=?",
                    (remarks, datetime.now().isoformat(timespec="seconds"), work_id))
        con.commit()
        flash("Problem marked solved and removed from Problems list.")
        return redirect(request.referrer or url_for("dashboard"))

    @app.route("/work/<int:work_id>/status", methods=["POST"])
    @login_required
    def work_status(work_id):
        get_work_or_404(work_id)
        st = request.form.get("status", "Pending")
        if st not in STATUSES:
            st = "Pending"
        proof = request.form.get("waiting_proof", "").strip()
        pend_docs = request.form.get("pending_documents", "").strip()
        if st == "Waiting for Client" and (not proof or not pend_docs):
            flash("Waiting for Client: write pending documents and select proof - Emailed / Called / Texted. Staff keeps proof, only log it.")
            return redirect(request.referrer or url_for("dashboard"))
        con = db()
        wrow = con.execute("SELECT remarks FROM work WHERE id=?", (work_id,)).fetchone()
        remarks = (wrow["remarks"] if wrow else "") or ""
        if proof:
            log = f"Waiting proof: {proof} by {current_user()['username']} on {datetime.now().strftime('%d-%b %I:%M %p')} (proof with staff)."
            remarks = (remarks + " " + log).strip()
        status_log = f"[{datetime.now().strftime('%d-%b %I:%M %p')}] {current_user()['username']} set status: {st}."
        remarks = (remarks + " " + status_log).strip()
        if st != "Unassigned":
            con.execute("UPDATE work SET status=?, waiting_proof=?, pending_documents=?, remarks=?, employee=CASE WHEN status='Unassigned' THEN ? ELSE employee END, updated_at=? WHERE id=?",
                        (st, proof, pend_docs, remarks, current_user()["username"], datetime.now().isoformat(timespec="seconds"), work_id))
        else:
            con.execute("UPDATE work SET status=?, waiting_proof=?, pending_documents=?, remarks=?, updated_at=? WHERE id=?",
                        (st, proof, pend_docs, remarks, datetime.now().isoformat(timespec="seconds"), work_id))
        con.commit()
        flash("Status updated to " + st + ".")
        return redirect(request.referrer or url_for("dashboard"))

    @app.route("/work/<int:work_id>/delete", methods=["POST"])
    @login_required
    def work_delete(work_id):
        if not is_admin():
            abort(403)
        get_work_or_404(work_id)
        con = db()
        con.execute("DELETE FROM work WHERE id = ?", (work_id,))
        con.commit()
        flash("Work entry deleted.")
        return redirect(url_for("work_list", tab="all"))

    # ----- companies ---------------------------------------------------------
    @app.route("/companies")
    @login_required
    def companies():
        search = request.args.get("search", "").strip()
        rows = visible_companies()
        if search:
            s = search.lower()
            rows = [c for c in rows if s in c["name"].lower()
                    or s in (c["gstin"] or "").lower()
                    or s in (c["pan"] or "").lower() or s in (c.get("owner_name") or "").lower()]
        # Pending count per company (scoped: staff count only own work).
        scope, params = scope_clause()
        sql = ("SELECT w.company_id, COUNT(*) AS n FROM work w "
               "WHERE w.status != 'Done'")
        if scope:
            sql += " AND " + scope
        sql += " GROUP BY w.company_id"
        pending = {r["company_id"]: r["n"]
                   for r in db().execute(sql, params).fetchall()}
        for c in rows:
            c["pending_count"] = pending.get(c["id"], 0)
        return page("Companies", """
        <h1>Companies ({{ rows|length }})</h1>
        <div class="card"><form method="get" class="row">
          <input name="search" value="{{ search }}"
                 placeholder="Search company name, GSTIN or PAN"
                 style="flex:1;min-width:220px">
          <button class="btn" type="submit">Search</button>
          <a class="btn gold" href="{{ url_for('company_new') }}">
            + Add Company</a>
        </form></div>
        {% for c in rows %}
        <div class="card">
          <strong><a href="{{ url_for('company_detail', company_id=c.id) }}">
            {{ c.name }}{% if c.owner_name %} ({{ c.owner_name }}){% endif %}</a></strong>
          {% if c.pending_count %}
            <span class="badge Pending">{{ c.pending_count }} pending</span>
          {% endif %}
          <p><a class="btn gold" href="{{ url_for('work_new', company_id=c.id) }}">+ Add Work for this Company</a></p>
          <div class="meta muted">
            {% if c.gstin %}GSTIN: {{ c.gstin }} &middot; {% endif %}
            {% if c.pan %}PAN: {{ c.pan }} &middot; {% endif %}
            {% if c.tan %}TAN: {{ c.tan }} &middot; {% endif %}
            {% if c.contact %}Contact: {{ c.contact }} &middot; {% endif %}
            {% if c.assigned_to %}Assigned: {{ c.assigned_to }}{% endif %}
          </div>
        </div>
        {% else %}<div class="card">No companies found.</div>{% endfor %}
        """, rows=rows, search=search)

    COMPANY_FORM = """
    <h1>{{ heading }}</h1>
    <div class="card"><form method="post">
      <label>Company Name *</label>
      <input name="name" value="{{ c.name }}" required>
      <label>Proprietor / Partner / Director Name *</label>
      <input name="owner_name" value="{{ c.owner_name }}" placeholder="Proprietor / Partner / Director name - compulsory" required>
      <label>GSTIN</label><input name="gstin" value="{{ c.gstin }}">
      <label>PAN</label><input name="pan" value="{{ c.pan }}">
      <label>TAN</label><input name="tan" value="{{ c.tan }}">
      <label>Contact (person / phone / email)</label>
      <input name="contact" value="{{ c.contact }}">
      <label>Assigned Employee</label>
      <select name="assigned_to">
        <option value="">-- Not assigned --</option>
        {% for u in users %}
        <option value="{{ u.username }}"
          {{ 'selected' if c.assigned_to == u.username else '' }}>
          {{ u.display_name or u.username }}</option>{% endfor %}
      </select>
      <p><button class="btn gold" type="submit">Save Company</button></p>
    </form></div>
    """

    def read_company_form():
        form = request.form
        return {
            "name": form.get("name", "").strip(),
            "owner_name": form.get("owner_name", "").strip(),
            "gstin": form.get("gstin", "").strip().upper(),
            "pan": form.get("pan", "").strip().upper(),
            "tan": form.get("tan", "").strip().upper(),
            "contact": form.get("contact", "").strip(),
            "assigned_to": form.get("assigned_to", "").strip(),
        }

    @app.route("/companies/new", methods=["GET", "POST"])
    @login_required
    def company_new():
        blank = {"name": "", "owner_name": "", "gstin": "", "pan": "", "tan": "",
                 "contact": "", "assigned_to": ""}
        if request.method == "POST":
            data = read_company_form()
            if not data["name"] or not data["owner_name"]:
                flash("Company name and Proprietor / Partner / Director name are compulsory.", "error")
                blank = data
            else:
                con = db()
                cid = con.insert(
                    "INSERT INTO companies (name, owner_name, gstin, pan, tan, contact, "
                    "assigned_to, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (data["name"], data["owner_name"], data["gstin"], data["pan"], data["tan"],
                     data["contact"], data["assigned_to"],
                     current_user()["username"]))
                con.commit()
                dup = db().execute("SELECT COUNT(*) AS n FROM companies WHERE lower(name)=lower(?)", (data["name"],)).fetchone()["n"]
                flash("Company added." + (" WARNING: Duplicate company name already exists!" if dup > 1 else ""))
                return redirect(url_for("company_detail", company_id=cid))
        return page("Add Company", COMPANY_FORM, heading="Add Company",
                    c=blank, users=staff_usernames())

    @app.route("/companies/<int:company_id>")
    @login_required
    def company_detail(company_id):
        row = db().execute("SELECT * FROM companies WHERE id = ?",
                           (company_id,)).fetchone()
        if not row:
            abort(404)
        company = dict(row)
        scope, params = scope_clause()
        where = "w.company_id = ?"
        all_params = (company_id,)
        if scope:
            where += " AND " + scope
            all_params = (company_id,) + params
        # Pending first, then newest. Notes shown on every card.
        works = fetch_work(where, all_params)
        return page(company["name"], """
        <h1>{{ c.name }}{% if c.owner_name %} ({{ c.owner_name }}){% endif %}</h1>
        <div class="card">
          {% if c.gstin %}<div>GSTIN: {{ c.gstin }}</div>{% endif %}
          {% if c.pan %}<div>PAN: {{ c.pan }}</div>{% endif %}
          {% if c.tan %}<div>TAN: {{ c.tan }}</div>{% endif %}
          {% if c.contact %}<div>Contact: {{ c.contact }}</div>{% endif %}
          {% if c.assigned_to %}<div>Assigned: {{ c.assigned_to }}</div>{% endif %}
          <p><a class="btn small"
                href="{{ url_for('company_edit', company_id=c.id) }}">
               Edit Company</a>
             <a class="btn gold" href="{{ url_for('work_new', company_id=c.id) }}">
               + Add Work</a></p>
          <h3>Select Work / Task:</h3>
          <p>{% for t in work_types %}<a class="btn" style="margin:4px" href="{{ url_for('work_new', company_id=c.id, work_type=t) }}">{{ t }}</a>{% endfor %}</p>
        </div>
        <h2>Work History - Pending First ({{ works|length }})</h2>
        {% for w in works %}""" + WORK_CARD + """{% else %}
        <div class="card">No work recorded for this company yet.</div>
        {% endfor %}
        """, c=company, works=works, work_types=all_work_types())

    @app.route("/companies/<int:company_id>/edit", methods=["GET", "POST"])
    @login_required
    def company_edit(company_id):
        row = db().execute("SELECT * FROM companies WHERE id = ?",
                           (company_id,)).fetchone()
        if not row:
            abort(404)
        company = dict(row)
        if request.method == "POST":
            data = read_company_form()
            if not data["name"] or not data["owner_name"]:
                flash("Company name and Proprietor / Partner / Director name are compulsory.", "error")
                company.update(data)
            else:
                con = db()
                con.execute(
                    "UPDATE companies SET name = ?, owner_name = ?, gstin = ?, pan = ?, "
                    "tan = ?, contact = ?, assigned_to = ? WHERE id = ?",
                    (data["name"], data["owner_name"], data["gstin"], data["pan"], data["tan"],
                     data["contact"], data["assigned_to"], company_id))
                con.commit()
                flash("Company updated.")
                return redirect(url_for("company_detail",
                                        company_id=company_id))
        return page("Edit Company", COMPANY_FORM, heading="Edit Company",
                    c=company, users=staff_usernames())

    # ----- staff users (admin) ------------------------------------------------
    @app.route("/users", methods=["GET", "POST"])
    @admin_required
    def users():
        if request.method == "POST":
            username = request.form.get("username", "").strip().lower()
            display = request.form.get("display_name", "").strip()
            password = request.form.get("password", "")
            role = request.form.get("role", "staff")
            if role not in ("staff", "admin"):
                role = "staff"
            if not username or not password:
                flash("Username and password are required.", "error")
            else:
                con = db()
                exists = con.execute(
                    "SELECT id FROM users WHERE username = ?",
                    (username,)).fetchone()
                if exists:
                    flash("That username already exists.", "error")
                else:
                    con.insert(
                        "INSERT INTO users (username, password_hash, "
                        "display_name, role) VALUES (?, ?, ?, ?)",
                        (username, generate_password_hash(password),
                         display, role))
                    con.commit()
                    flash("User added: " + username)
        return page("Staff Users", """
        <h1>Staff Users</h1>
        <div class="card"><table>
          <tr><th>Username</th><th>Name</th><th>Role</th></tr>
          {% for u in users %}
          <tr><td>{{ u.username }}</td><td>{{ u.display_name }}</td>
              <td>{{ u.role }}</td></tr>{% endfor %}
        </table></div>
        <h2>Add Staff User</h2>
        <div class="card"><form method="post">
          <label>Username (for login, no spaces)</label>
          <input name="username" required>
          <label>Full Name</label><input name="display_name">
          <label>Password</label>
          <input name="password" type="text" required>
          <label>Role</label>
          <select name="role"><option>staff</option><option>admin</option>
          </select>
          <p><button class="btn gold" type="submit">Add User</button></p>
        </form></div>
        <h2>Change My Password</h2>
        <div class="card">
          <form method="post" action="{{ url_for('change_password') }}">
          <label>New Password</label>
          <input name="password" type="password" required>
          <p><button class="btn" type="submit">Change Password</button></p>
        </form></div>
        """, users=staff_usernames())

    @app.route("/change-password", methods=["POST"])
    @login_required
    def change_password():
        password = request.form.get("password", "")
        if not password:
            flash("Password cannot be empty.", "error")
        else:
            con = db()
            con.execute("UPDATE users SET password_hash = ? WHERE username = ?",
                        (generate_password_hash(password),
                         current_user()["username"]))
            con.commit()
            flash("Password changed.")
        return redirect(url_for("users") if is_admin()
                        else url_for("dashboard"))

    # ----- CSV export (admin, includes Notes) ---------------------------------
    @app.route("/export.csv")
    @admin_required
    def export_csv():
        works = fetch_work(order="w.work_date DESC, w.id DESC")
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Date", "Employee", "Company", "Work Type",
                         "Work Done", "Pending Work", "Notes", "Due Date",
                         "Status", "Remarks"])
        for w in works:
            writer.writerow([w["work_date"], w["employee"],
                             w["company_name"], w["work_type"],
                             w["work_done"], w["pending_work"], w["notes"],
                             w["due_date"], w["display_status"],
                             w["remarks"]])
        return Response(
            out.getvalue(), mimetype="text/csv",
            headers={"Content-Disposition":
                     "attachment; filename=firm-work-export.csv"})

    return app


app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8001"))
    app.run(host="0.0.0.0", port=port)
