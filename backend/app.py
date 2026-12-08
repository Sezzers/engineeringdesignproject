import os
from functools import wraps

from flask import Flask, jsonify, redirect, render_template, request, session
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash

from database import db, init_db
from inputs import body, text
from scheduling import bp as scheduling_bp

app = Flask(__name__, template_folder="../frontend", static_folder="../frontend/static")
app.config["MAX_CONTENT_LENGTH"] = 6 * 1024 * 1024
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")
app.register_blueprint(scheduling_bp)
init_db()


@app.errorhandler(Exception)
def api_errors_as_json(err):
    if not request.path.startswith("/api/"):
        if isinstance(err, HTTPException):
            return err
        raise err
    if isinstance(err, HTTPException):
        messages = {404: "Not found.", 405: "This action is not allowed here.",
                    413: "The file is too large. The limit is 5 MB.", 415: "Unsupported request format."}
        return jsonify(error=messages.get(err.code, err.description)), err.code
    app.logger.exception("Unexpected error")
    return jsonify(error="Something went wrong. Please try again."), 500


HOME_BY_ROLE = {"student": "/student", "advisor": "/advisor"}


def login_required(role=None):
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if "user_id" not in session:
                return redirect("/login")
            if role and session.get("role") != role:
                return redirect(HOME_BY_ROLE[session["role"]])
            return view(*args, **kwargs)
        return wrapper
    return decorator


@app.route("/")
def index():
    if "user_id" in session:
        return redirect(HOME_BY_ROLE[session["role"]])
    return redirect("/login")


@app.route("/login")
def login_page():
    if "user_id" in session:
        return redirect(HOME_BY_ROLE[session["role"]])
    return render_template("login.html")


@app.route("/student")
@login_required("student")
def student_home():
    return render_template("student_home.html")


@app.route("/advisor")
@login_required("advisor")
def advisor_home():
    return render_template("advisor_home.html")


@app.route("/api/auth/login", methods=["POST"])
def api_login():
    data = body()
    email = text(data, "email").lower()[:254]
    password = data["password"][:200] if isinstance(data.get("password"), str) else ""
    requested_role = text(data, "role")

    if not email or not password:
        return jsonify(error="Email and password are required."), 400

    with db() as conn:
        user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()

    if user is None or not check_password_hash(user["password_hash"], password):
        return jsonify(error="Invalid email or password."), 401
    if requested_role and requested_role != user["role"]:
        label = "a student" if requested_role == "student" else "an advisor"
        return jsonify(error="This is not " + label + " account."), 403

    session.clear()
    session["user_id"] = user["id"]
    session["role"] = user["role"]
    return jsonify(
        id=user["id"],
        full_name=user["full_name"],
        role=user["role"],
        redirect=HOME_BY_ROLE[user["role"]],
    )


@app.route("/api/auth/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify(ok=True)


@app.route("/api/me")
def api_me():
    if "user_id" not in session:
        return jsonify(error="Not authenticated."), 401

    with db() as conn:
        user = conn.execute(
            "SELECT id, email, full_name, role FROM users WHERE id = ?", (session["user_id"],)
        ).fetchone()
        if user is None:
            session.clear()
            return jsonify(error="Not authenticated."), 401
        result = dict(user)
        if user["role"] == "student":
            advisor = conn.execute(
                """SELECT u.id, u.full_name, u.email, a.department
                   FROM students s
                   JOIN users u ON u.id = s.advisor_id
                   JOIN advisors a ON a.user_id = s.advisor_id
                   WHERE s.user_id = ?""",
                (user["id"],),
            ).fetchone()
            result["advisor"] = dict(advisor) if advisor else None
    return jsonify(result)


if __name__ == "__main__":
    app.run(debug=True)
