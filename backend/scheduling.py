import uuid
from datetime import date, datetime, timedelta
from datetime import time as clock
from functools import wraps
from pathlib import Path

from flask import Blueprint, jsonify, request, send_from_directory, session

from database import db
from inputs import body, overlaps, parse_date, parse_time, parse_whole, text, to_hhmm, to_minutes

bp = Blueprint("scheduling", __name__)

SLOT_MINUTES = 30
LAST_WEEKDAY = 4
MAX_DAYS_AHEAD = 366
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
TOPICS = ["Course selection", "Internship", "Graduation", "Career advice", "Other"]
MEETING_MODES = ["In person", "Online"]
MAX_FILE_BYTES = 5 * 1024 * 1024
UPLOAD_DIR = Path(__file__).parent / "uploads"
REJECT_REASON_CONFLICT = "This time slot was reserved for another appointment."

ID = "<int(max=999999999):%s>"


def error(message, status=400):
    return jsonify(error=message), status


def api_login_required(role=None):
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if "user_id" not in session:
                return error("Please log in first.", 401)
            if role and session.get("role") != role:
                return error("You are not allowed to do this.", 403)
            return view(*args, **kwargs)
        return wrapper
    return decorator


def rows_to_list(rows):
    return [dict(r) for r in rows]


def minutes_now():
    now = datetime.now()
    return now.hour * 60 + now.minute


def advisor_of_student(conn, student_id):
    row = conn.execute("SELECT advisor_id FROM students WHERE user_id = ?", (student_id,)).fetchone()
    return row["advisor_id"] if row else None


def approved_ranges(conn, advisor_id, day_iso, exclude_id=None):
    rows = conn.execute(
        "SELECT id, start_time, end_time FROM appointments "
        "WHERE advisor_id = ? AND appt_date = ? AND status = 'approved'",
        (advisor_id, day_iso),
    ).fetchall()
    return [(to_minutes(r["start_time"]), to_minutes(r["end_time"])) for r in rows if r["id"] != exclude_id]


def is_taken(ranges, start, end):
    return any(overlaps(start, end, s, e) for s, e in ranges)


def build_slots(conn, advisor_id, day):
    iso = day.isoformat()
    closed = conn.execute(
        "SELECT 1 FROM blocked_dates WHERE advisor_id = ? AND blocked_date = ?", (advisor_id, iso)
    ).fetchone()
    if day.weekday() > LAST_WEEKDAY or closed:
        return []

    rules = conn.execute(
        "SELECT * FROM availability WHERE advisor_id = ? AND weekday = ? AND valid_from <= ? AND valid_to >= ?",
        (advisor_id, day.weekday(), iso, iso),
    ).fetchall()
    booked = approved_ranges(conn, advisor_id, iso)
    now = datetime.now()

    slots = {}
    for rule in rules:
        t, end = to_minutes(rule["start_time"]), to_minutes(rule["end_time"])
        while t + SLOT_MINUTES <= end:
            past = datetime.combine(day, clock(t // 60, t % 60)) <= now
            taken = is_taken(booked, t, t + SLOT_MINUTES)
            slots[t] = {
                "start_time": to_hhmm(t),
                "end_time": to_hhmm(t + SLOT_MINUTES),
                "meeting_mode": rule["meeting_mode"],
                "location": rule["location"],
                "available": not past and not taken,
                "reason": "Past" if past else ("Booked" if taken else ""),
            }
            t += SLOT_MINUTES
    return [slots[t] for t in sorted(slots)]


def can_access_appointment(conn, appt_id):
    appt = conn.execute(
        "SELECT a.*, s.full_name AS student_name, v.full_name AS advisor_name "
        "FROM appointments a JOIN users s ON s.id = a.student_id JOIN users v ON v.id = a.advisor_id "
        "WHERE a.id = ? AND ? IN (a.student_id, a.advisor_id)",
        (appt_id, session["user_id"]),
    ).fetchone()
    return appt


def cancel_appointments(conn, appts, reason):
    cancelled = {}
    for a in appts:
        conn.execute(
            "UPDATE appointments SET status = 'rejected', decision_reason = ? WHERE id = ?", (reason, a["id"])
        )
        cancelled.setdefault(a["student_id"], []).append(
            "%s %s-%s" % (a["appt_date"], a["start_time"], a["end_time"])
        )
    return cancelled


def notify_students(conn, advisor_id, headline, cancelled, note):
    note_text = " Note: " + note if note else ""
    for s in conn.execute("SELECT user_id FROM students WHERE advisor_id = ?", (advisor_id,)).fetchall():
        times = cancelled.get(s["user_id"])
        lost = " Your appointment (%s) was cancelled." % ", ".join(times) if times else ""
        conn.execute(
            "INSERT INTO notifications (user_id, message) VALUES (?, ?)", (s["user_id"], headline + lost + note_text)
        )


def advisor_name(conn):
    row = conn.execute("SELECT full_name FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    return row["full_name"] if row else "Your advisor"


@bp.route("/api/availability-rules", methods=["GET"])
@api_login_required("advisor")
def list_rules():
    today = date.today()
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM availability WHERE advisor_id = ? ORDER BY weekday, start_time", (session["user_id"],)
        ).fetchall()
    active = []
    for r in rows:
        v_from, v_to = parse_date(r["valid_from"]), parse_date(r["valid_to"])
        last_day = v_to - timedelta(days=(v_to.weekday() - r["weekday"]) % 7)
        if last_day >= today and last_day >= v_from:
            active.append(dict(r))
    return jsonify(active)


def validate_rule(d):
    weekday = parse_whole(d.get("weekday"))
    start, end = parse_time(d.get("start_time")), parse_time(d.get("end_time"))
    valid_from, valid_to = parse_date(d.get("valid_from")), parse_date(d.get("valid_to"))
    mode = text(d, "meeting_mode") or MEETING_MODES[0]
    today = date.today()

    if weekday is None or not 0 <= weekday <= LAST_WEEKDAY:
        return None, "Please choose a weekday (Monday to Friday)."
    if start is None or end is None:
        return None, "Start and end time must be real times like 13:00."
    if to_minutes(end) - to_minutes(start) < SLOT_MINUTES:
        return None, "The end time must be at least %d minutes after the start time." % SLOT_MINUTES
    if valid_from is None or valid_to is None:
        return None, "Please enter valid start and end dates."
    if valid_from < today:
        return None, "Start date cannot be in the past."
    if valid_to < valid_from:
        return None, "The end date cannot be before the start date."
    if valid_to > today + timedelta(days=MAX_DAYS_AHEAD):
        return None, "The end date can be at most one year from today."
    if mode not in MEETING_MODES:
        return None, "Meeting type must be one of: " + ", ".join(MEETING_MODES) + "."

    last_day = valid_to - timedelta(days=(valid_to.weekday() - weekday) % 7)
    if last_day < valid_from:
        return None, "The selected date range does not include a %s." % WEEKDAY_NAMES[weekday]
    if valid_from == today and weekday == today.weekday() and to_minutes(start) <= minutes_now():
        return None, "That start time has already passed today. Choose a later time (now is %s)." % to_hhmm(minutes_now())

    return {
        "weekday": weekday, "start_time": start, "end_time": end, "valid_from": valid_from.isoformat(),
        "valid_to": valid_to.isoformat(), "meeting_mode": mode, "location": text(d, "location")[:200],
    }, None


@bp.route("/api/availability-rules", methods=["POST"])
@api_login_required("advisor")
def add_rule():
    rule, problem = validate_rule(body())
    if problem:
        return error(problem)

    with db() as conn:
        for r in conn.execute(
            "SELECT * FROM availability WHERE advisor_id = ? AND weekday = ?", (session["user_id"], rule["weekday"])
        ).fetchall():
            same_dates = r["valid_from"] <= rule["valid_to"] and r["valid_to"] >= rule["valid_from"]
            if same_dates and overlaps(
                to_minutes(rule["start_time"]), to_minutes(rule["end_time"]),
                to_minutes(r["start_time"]), to_minutes(r["end_time"]),
            ):
                return error("This overlaps with an availability you already added for that day.", 409)

        cur = conn.execute(
            "INSERT INTO availability (advisor_id, weekday, start_time, end_time, valid_from, valid_to, "
            "meeting_mode, location) VALUES (:advisor, :weekday, :start_time, :end_time, :valid_from, "
            ":valid_to, :meeting_mode, :location)",
            {**rule, "advisor": session["user_id"]},
        )
    return jsonify(id=cur.lastrowid), 201


@bp.route("/api/availability-rules/" + ID % "rule_id", methods=["DELETE"])
@api_login_required("advisor")
def delete_rule(rule_id):
    note = text(body(), "reason")[:300]
    with db() as conn:
        rule = conn.execute(
            "SELECT * FROM availability WHERE id = ? AND advisor_id = ?", (rule_id, session["user_id"])
        ).fetchone()
        if rule is None:
            return error("Availability not found.", 404)
        conn.execute("DELETE FROM availability WHERE id = ?", (rule_id,))

        label = "%s %s-%s (%s to %s)" % (
            WEEKDAY_NAMES[rule["weekday"]], rule["start_time"], rule["end_time"], rule["valid_from"], rule["valid_to"]
        )
        rule_start, rule_end = to_minutes(rule["start_time"]), to_minutes(rule["end_time"])
        upcoming = conn.execute(
            "SELECT * FROM appointments WHERE advisor_id = ? AND status IN ('pending', 'approved') "
            "AND appt_date >= ? AND appt_date >= ? AND appt_date <= ?",
            (session["user_id"], date.today().isoformat(), rule["valid_from"], rule["valid_to"]),
        ).fetchall()
        affected = [
            a for a in upcoming
            if parse_date(a["appt_date"]).weekday() == rule["weekday"]
            and overlaps(to_minutes(a["start_time"]), to_minutes(a["end_time"]), rule_start, rule_end)
        ]
        reason = "Advisor removed availability (%s)." % label + (" " + note if note else "")
        cancelled = cancel_appointments(conn, affected, reason)
        notify_students(conn, session["user_id"], "%s removed availability for %s." % (advisor_name(conn), label),
                        cancelled, note)
    return jsonify(ok=True, cancelled=len(affected))


@bp.route("/api/blocked-dates", methods=["GET"])
@api_login_required("advisor")
def list_blocked():
    with db() as conn:
        rows = conn.execute(
            "SELECT id, blocked_date FROM blocked_dates WHERE advisor_id = ? ORDER BY blocked_date",
            (session["user_id"],),
        ).fetchall()
    return jsonify(rows_to_list(rows))


@bp.route("/api/blocked-dates", methods=["POST"])
@api_login_required("advisor")
def add_blocked():
    d = body()
    day, note = parse_date(d.get("date")), text(d, "reason")[:300]
    if day is None:
        return error("Please choose a valid date.")
    if day < date.today():
        return error("You cannot close a date in the past.")
    if day.weekday() > LAST_WEEKDAY:
        return error("Weekends are already closed.")
    if day > date.today() + timedelta(days=MAX_DAYS_AHEAD):
        return error("You can only close dates within the next year.")

    with db() as conn:
        if conn.execute(
            "SELECT 1 FROM blocked_dates WHERE advisor_id = ? AND blocked_date = ?", (session["user_id"], day.isoformat())
        ).fetchone():
            return error("This date is already closed.", 409)
        conn.execute(
            "INSERT INTO blocked_dates (advisor_id, blocked_date) VALUES (?, ?)", (session["user_id"], day.isoformat())
        )
        affected = conn.execute(
            "SELECT * FROM appointments WHERE advisor_id = ? AND appt_date = ? AND status IN ('pending', 'approved')",
            (session["user_id"], day.isoformat()),
        ).fetchall()
        reason = "Advisor closed %s." % day.isoformat() + (" " + note if note else "")
        cancelled = cancel_appointments(conn, affected, reason)
        notify_students(conn, session["user_id"], "%s closed %s for appointments." % (advisor_name(conn), day.isoformat()),
                        cancelled, note)
    return jsonify(ok=True), 201


@bp.route("/api/blocked-dates/" + ID % "blocked_id", methods=["DELETE"])
@api_login_required("advisor")
def delete_blocked(blocked_id):
    with db() as conn:
        row = conn.execute(
            "SELECT blocked_date FROM blocked_dates WHERE id = ? AND advisor_id = ?", (blocked_id, session["user_id"])
        ).fetchone()
        if row is None:
            return error("Closed date not found.", 404)
        if parse_date(row["blocked_date"]) < date.today():
            return error("You cannot reopen a date that has already passed.")
        conn.execute("DELETE FROM blocked_dates WHERE id = ?", (blocked_id,))
    return jsonify(ok=True)


@bp.route("/api/topics")
@api_login_required()
def topics():
    return jsonify(TOPICS)


@bp.route("/api/availability")
@api_login_required("student")
def student_slots():
    day = parse_date(request.args.get("date"))
    if day is None:
        return error("Please choose a valid date.")
    with db() as conn:
        advisor_id = advisor_of_student(conn, session["user_id"])
        if advisor_id is None:
            return error("No advisor is assigned to you.", 404)
        return jsonify(build_slots(conn, advisor_id, day))


@bp.route("/api/appointments", methods=["POST"])
@api_login_required("student")
def create_appointment():
    d = body()
    day, start = parse_date(d.get("date")), parse_time(d.get("start_time"))
    topic, description = text(d, "topic"), text(d, "description")

    if not topic:
        return error("Please choose a meeting topic.")
    if topic not in TOPICS:
        return error("This topic is not valid.")
    if len(description) > 500:
        return error("The description can be at most 500 characters.")
    if day is None or start is None:
        return error("Please choose a valid date and time.")
    if day < date.today():
        return error("You cannot request an appointment in the past.")
    if day.weekday() > LAST_WEEKDAY:
        return error("Appointments can only be booked on weekdays (Monday to Friday).")

    with db() as conn:
        advisor_id = advisor_of_student(conn, session["user_id"])
        if advisor_id is None:
            return error("No advisor is assigned to you.", 404)

        slot = next((s for s in build_slots(conn, advisor_id, day) if s["start_time"] == start), None)
        if slot is None:
            return error("Your advisor is not available at this time.", 409)
        if not slot["available"]:
            return error("This time has already passed." if slot["reason"] == "Past" else "This time is already booked.", 409)

        s, e = to_minutes(slot["start_time"]), to_minutes(slot["end_time"])
        mine = conn.execute(
            "SELECT start_time, end_time FROM appointments "
            "WHERE student_id = ? AND appt_date = ? AND status IN ('pending', 'approved')",
            (session["user_id"], day.isoformat()),
        ).fetchall()
        if any(overlaps(s, e, to_minutes(r["start_time"]), to_minutes(r["end_time"])) for r in mine):
            return error("You already have a request at this time.", 409)

        cur = conn.execute(
            "INSERT INTO appointments (student_id, advisor_id, appt_date, start_time, end_time, topic, description) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (session["user_id"], advisor_id, day.isoformat(), slot["start_time"], slot["end_time"], topic, description),
        )
    return jsonify(id=cur.lastrowid, status="pending"), 201


@bp.route("/api/my-appointments")
@api_login_required()
def my_appointments():
    column = "student_id" if session["role"] == "student" else "advisor_id"
    with db() as conn:
        rows = conn.execute(
            "SELECT a.*, s.full_name AS student_name, v.full_name AS advisor_name, "
            "(SELECT COUNT(*) FROM files f WHERE f.appointment_id = a.id) AS file_count "
            "FROM appointments a JOIN users s ON s.id = a.student_id JOIN users v ON v.id = a.advisor_id "
            "WHERE a.%s = ? ORDER BY a.appt_date, a.start_time" % column,
            (session["user_id"],),
        ).fetchall()
    return jsonify(rows_to_list(rows))


@bp.route("/api/appointments/" + ID % "appt_id")
@api_login_required()
def appointment_detail(appt_id):
    with db() as conn:
        appt = can_access_appointment(conn, appt_id)
    return jsonify(dict(appt)) if appt else error("Appointment not found.", 404)


@bp.route("/api/appointments/" + ID % "appt_id", methods=["PATCH"])
@api_login_required("advisor")
def decide_appointment(appt_id):
    d = body()
    status, reason = d.get("status"), text(d, "reason")[:300]
    if status not in ("approved", "rejected"):
        return error("Status must be 'approved' or 'rejected'.")

    with db(immediate=True) as conn:
        appt = conn.execute(
            "SELECT * FROM appointments WHERE id = ? AND advisor_id = ?", (appt_id, session["user_id"])
        ).fetchone()
        if appt is None:
            return error("Appointment not found.", 404)
        if appt["status"] != "pending":
            return error("This request has already been answered.", 409)

        if status == "rejected":
            conn.execute(
                "UPDATE appointments SET status = 'rejected', decision_reason = ? WHERE id = ?",
                (reason or "Rejected by the advisor.", appt_id),
            )
            return jsonify(id=appt_id, status="rejected")

        s, e = to_minutes(appt["start_time"]), to_minutes(appt["end_time"])
        if is_taken(approved_ranges(conn, session["user_id"], appt["appt_date"], exclude_id=appt_id), s, e):
            return error("Another appointment is already approved for this time.", 409)

        conn.execute("UPDATE appointments SET status = 'approved' WHERE id = ?", (appt_id,))
        others = conn.execute(
            "SELECT id, start_time, end_time FROM appointments "
            "WHERE advisor_id = ? AND appt_date = ? AND status = 'pending' AND id != ?",
            (session["user_id"], appt["appt_date"], appt_id),
        ).fetchall()
        clashing = [o["id"] for o in others if overlaps(s, e, to_minutes(o["start_time"]), to_minutes(o["end_time"]))]
        for other_id in clashing:
            conn.execute(
                "UPDATE appointments SET status = 'rejected', decision_reason = ? WHERE id = ?",
                (REJECT_REASON_CONFLICT, other_id),
            )
    return jsonify(id=appt_id, status="approved", auto_rejected=clashing)


@bp.route("/api/appointments/" + ID % "appt_id" + "/files")
@api_login_required()
def list_files(appt_id):
    with db() as conn:
        if can_access_appointment(conn, appt_id) is None:
            return error("Appointment not found.", 404)
        rows = conn.execute(
            "SELECT f.id, f.original_name, f.size_bytes, f.uploaded_at, u.full_name AS uploader_name "
            "FROM files f JOIN users u ON u.id = f.uploader_id WHERE f.appointment_id = ? ORDER BY f.id",
            (appt_id,),
        ).fetchall()
    return jsonify(rows_to_list(rows))


@bp.route("/api/appointments/" + ID % "appt_id" + "/files", methods=["POST"])
@api_login_required()
def upload_file(appt_id):
    with db() as conn:
        if can_access_appointment(conn, appt_id) is None:
            return error("Appointment not found.", 404)

        f = request.files.get("file")
        if f is None or not f.filename:
            return error("Please choose a file.")
        if not f.filename.lower().endswith(".pdf"):
            return error("Only PDF files are accepted.")

        data = f.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            return error("The file is too large. The limit is 5 MB.", 413)
        if not data:
            return error("The file is empty.")
        if not data.startswith(b"%PDF-"):
            return error("This file is not a valid PDF.")

        UPLOAD_DIR.mkdir(exist_ok=True)
        stored = uuid.uuid4().hex + ".pdf"
        (UPLOAD_DIR / stored).write_bytes(data)
        cur = conn.execute(
            "INSERT INTO files (appointment_id, uploader_id, original_name, stored_name, size_bytes, mime_type) "
            "VALUES (?, ?, ?, ?, ?, 'application/pdf')",
            (appt_id, session["user_id"], Path(f.filename).name[:200], stored, len(data)),
        )
    return jsonify(id=cur.lastrowid), 201


@bp.route("/api/files/" + ID % "file_id" + "/download")
@api_login_required()
def download_file(file_id):
    with db() as conn:
        row = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
        if row is None or can_access_appointment(conn, row["appointment_id"]) is None:
            return error("File not found.", 404)
    return send_from_directory(
        UPLOAD_DIR, row["stored_name"], as_attachment=True, download_name=row["original_name"]
    )


@bp.route("/api/notifications")
@api_login_required("student")
def list_notifications():
    with db() as conn:
        rows = conn.execute(
            "SELECT id, message, created_at FROM notifications WHERE user_id = ? AND is_read = 0 ORDER BY id DESC",
            (session["user_id"],),
        ).fetchall()
    return jsonify(rows_to_list(rows))


@bp.route("/api/notifications/" + ID % "notif_id" + "/read", methods=["POST"])
@api_login_required("student")
def mark_notification_read(notif_id):
    with db() as conn:
        conn.execute("UPDATE notifications SET is_read = 1 WHERE id = ? AND user_id = ?", (notif_id, session["user_id"]))
    return jsonify(ok=True)


@bp.route("/api/notifications/read-all", methods=["POST"])
@api_login_required("student")
def mark_all_notifications_read():
    with db() as conn:
        conn.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (session["user_id"],))
    return jsonify(ok=True)
