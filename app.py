import csv
import io
import os
import secrets
import socket
import sqlite3
from datetime import date, timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

import qrcode
from qrcode.image.svg import SvgPathImage
from flask import Flask, abort, flash, g, jsonify, make_response, redirect, render_template, request, session, url_for
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename


BASE_DIR = Path(__file__).resolve().parent
DATABASE = BASE_DIR / "afforestation.db"
UPLOAD_DIR = BASE_DIR / "static" / "uploads"
ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY", "dev-only-change-this-secret"),
    MAX_CONTENT_LENGTH=5 * 1024 * 1024,
    PUBLIC_BASE_URL=os.environ.get("GREENTRACK_PUBLIC_URL", "").rstrip("/"),
)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = get_db()
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('admin', 'volunteer'))
        );
        CREATE TABLE IF NOT EXISTS trees (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tag TEXT NOT NULL UNIQUE,
            species TEXT NOT NULL,
            location TEXT NOT NULL,
            latitude REAL,
            longitude REAL,
            planted_on TEXT NOT NULL,
            height_cm REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'Healthy' CHECK (status IN ('Healthy', 'Damaged', 'Dead')),
            notes TEXT NOT NULL DEFAULT '',
            photo TEXT,
            qr_token TEXT UNIQUE,
            condition_assessed_at TEXT,
            created_by INTEGER REFERENCES users(id),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS inspections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tree_id INTEGER NOT NULL REFERENCES trees(id) ON DELETE CASCADE,
            user_id INTEGER REFERENCES users(id),
            inspected_on TEXT NOT NULL,
            height_cm REAL NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('Healthy', 'Damaged', 'Dead')),
            notes TEXT NOT NULL DEFAULT '',
            photo TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS maintenance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tree_id INTEGER NOT NULL REFERENCES trees(id) ON DELETE CASCADE,
            user_id INTEGER REFERENCES users(id),
            activity TEXT NOT NULL,
            performed_on TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    tree_columns = {row["name"] for row in db.execute("PRAGMA table_info(trees)")}
    if "photo" not in tree_columns:
        db.execute("ALTER TABLE trees ADD COLUMN photo TEXT")
    if "qr_token" not in tree_columns:
        db.execute("ALTER TABLE trees ADD COLUMN qr_token TEXT")
    if "condition_assessed_at" not in tree_columns:
        db.execute("ALTER TABLE trees ADD COLUMN condition_assessed_at TEXT")
    for row in db.execute("SELECT id FROM trees WHERE qr_token IS NULL OR qr_token = ''").fetchall():
        db.execute("UPDATE trees SET qr_token = ? WHERE id = ?", (secrets.token_urlsafe(24), row["id"]))
    user_count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if user_count == 0:
        db.executemany(
            "INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
            [
                ("admin", generate_password_hash("admin123"), "admin"),
                ("volunteer", generate_password_hash("volunteer123"), "volunteer"),
            ],
        )
    tree_count = db.execute("SELECT COUNT(*) FROM trees").fetchone()[0]
    if tree_count == 0:
        admin_id = db.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
        today = date.today()
        sample_trees = [
            ("AF-001", "Neem", "Riverside Park", 12.9716, 77.5946, (today - timedelta(days=12)).isoformat(), 142, "Healthy", "", admin_id),
            ("AF-002", "Gulmohar", "East Community Garden", 12.9762, 77.5991, (today - timedelta(days=38)).isoformat(), 96, "Healthy", "", admin_id),
            ("AF-003", "Banyan", "Riverside Park", 12.9693, 77.5912, (today - timedelta(days=67)).isoformat(), 118, "Damaged", "Minor leaf damage; monitor next visit.", admin_id),
            ("AF-004", "Arjun", "School Road", 12.9824, 77.5878, (today - timedelta(days=103)).isoformat(), 0, "Dead", "Replacement recommended.", admin_id),
            ("AF-005", "Indian Almond", "East Community Garden", 12.9791, 77.6027, (today - timedelta(days=148)).isoformat(), 72, "Healthy", "", admin_id),
        ]
        db.executemany(
            "INSERT INTO trees (tag, species, location, latitude, longitude, planted_on, height_cm, status, notes, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            sample_trees,
        )
        tree_ids = {row[0]: row[1] for row in db.execute("SELECT tag, id FROM trees")}
        db.executemany(
            "INSERT INTO maintenance (tree_id, user_id, activity, performed_on, notes) VALUES (?, ?, ?, ?, ?)",
            [
                (tree_ids["AF-001"], admin_id, "Watering", (today - timedelta(days=2)).isoformat(), "Deep watering after a dry week."),
                (tree_ids["AF-003"], admin_id, "Inspection", (today - timedelta(days=3)).isoformat(), "Checked leaf condition and soil."),
                (tree_ids["AF-005"], admin_id, "Mulching", (today - timedelta(days=5)).isoformat(), "Added a fresh mulch ring."),
            ],
        )
    trees_with_unassessed_photos = db.execute(
        "SELECT id, photo FROM trees WHERE photo IS NOT NULL AND condition_assessed_at IS NULL"
    ).fetchall()
    for tree in trees_with_unassessed_photos:
        photo_path = UPLOAD_DIR / tree["photo"]
        if not photo_path.is_file():
            continue
        try:
            status = infer_condition_from_photo(photo_path)
        except ValueError:
            continue
        db.execute(
            "UPDATE trees SET status = ?, condition_assessed_at = CURRENT_TIMESTAMP WHERE id = ?",
            (status, tree["id"]),
        )
    for row in db.execute("SELECT id FROM trees WHERE qr_token IS NULL OR qr_token = ''").fetchall():
        db.execute("UPDATE trees SET qr_token = ? WHERE id = ?", (secrets.token_urlsafe(24), row["id"]))
    db.commit()


@app.before_request
def ensure_database_and_csrf():
    if not DATABASE.exists():
        init_db()
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(24)
    if request.method == "POST":
        submitted = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
        if not secrets.compare_digest(submitted, session["csrf_token"]):
            abort(400, "Invalid form token. Refresh the page and try again.")


@app.context_processor
def inject_globals():
    return {
        "current_user": session.get("user"),
        "today": date.today().isoformat(),
        "today_label": f"{date.today():%A}, let's get growing".upper(),
    }


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user"):
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if session["user"]["role"] != "admin":
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def valid_status(value):
    return value in {"Healthy", "Damaged", "Dead"}


def save_uploaded_photo(image):
    if not image or not image.filename:
        return None, None
    original_name = secure_filename(image.filename)
    extension = original_name.rsplit(".", 1)[-1].lower() if "." in original_name else ""
    if extension not in ALLOWED_EXTENSIONS:
        raise ValueError("Photos must be JPG, PNG, or WEBP files.")
    condition = infer_condition_from_photo(image)
    photo_name = f"{secrets.token_hex(12)}.{extension}"
    image.save(UPLOAD_DIR / photo_name)
    return photo_name, condition


def infer_condition_from_photo(image_source):
    source = getattr(image_source, "stream", image_source)
    is_stream = hasattr(source, "seek")
    try:
        if is_stream:
            source.seek(0)
        with Image.open(source) as image:
            image = ImageOps.exif_transpose(image).convert("HSV")
            image.thumbnail((160, 160))
            width, height = image.size
            pixels = list(image.get_flattened_data())
            green_pixels = sum(1 for hue, saturation, value in pixels if 38 <= hue <= 145 and saturation >= 55 and value >= 40)
            crop = image.crop((width // 4, height // 6, width * 3 // 4, height * 19 // 20))
            crop_pixels = list(crop.get_flattened_data())
            exposed_wood = sum(
                1
                for hue, saturation, value in crop_pixels
                if 5 <= hue <= 38 and saturation >= 70 and value >= 85
            )
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as error:
        raise ValueError("The uploaded file is not a readable image.") from error
    finally:
        if is_stream:
            source.seek(0)
    green_ratio = green_pixels / max(1, len(pixels))
    wood_ratio = exposed_wood / max(1, len(crop_pixels))
    if wood_ratio >= 0.10:
        return "Damaged"
    if green_ratio >= 0.08:
        return "Healthy"
    return "Dead"


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("user"):
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        user = get_db().execute("SELECT * FROM users WHERE username = ?", (request.form.get("username", "").strip(),)).fetchone()
        if user and check_password_hash(user["password_hash"], request.form.get("password", "")):
            session.clear()
            session["user"] = {"id": user["id"], "username": user["username"], "role": user["role"]}
            session["csrf_token"] = secrets.token_hex(24)
            target = request.args.get("next", "")
            parsed_target = urlsplit(target)
            if target.startswith("/") and not parsed_target.netloc and not parsed_target.scheme:
                return redirect(target)
            return redirect(url_for("dashboard"))
        flash("Username or password is incorrect.", "error")
    return render_template("login.html")


@app.post("/logout")
@login_required
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/")
@login_required
def dashboard():
    db = get_db()
    totals = db.execute(
        "SELECT COUNT(*) AS total, SUM(status = 'Healthy') AS healthy, SUM(status = 'Damaged') AS damaged, SUM(status = 'Dead') AS dead FROM trees"
    ).fetchone()
    total = totals["total"] or 0
    living = (totals["healthy"] or 0) + (totals["damaged"] or 0)
    survival_rate = round(living / total * 100) if total else 0
    trees = db.execute("SELECT * FROM trees ORDER BY planted_on DESC, id DESC").fetchall()
    maintenance = db.execute(
        "SELECT m.*, t.tag, t.species, u.username FROM maintenance m JOIN trees t ON t.id = m.tree_id LEFT JOIN users u ON u.id = m.user_id ORDER BY m.performed_on DESC, m.id DESC LIMIT 5"
    ).fetchall()
    month_labels = []
    for offset in range(5, -1, -1):
        month_number = date.today().month - offset
        year = date.today().year
        while month_number <= 0:
            month_number += 12
            year -= 1
        month_labels.append(f"{year:04d}-{month_number:02d}")
    monthly = db.execute(
        "SELECT substr(planted_on, 1, 7) AS month, COUNT(*) AS count FROM trees WHERE planted_on >= ? GROUP BY month ORDER BY month",
        (f"{month_labels[0]}-01",),
    ).fetchall()
    monthly_counts = {row["month"]: row["count"] for row in monthly}
    return render_template(
        "dashboard.html",
        page="dashboard",
        totals=totals,
        total=total,
        survival_rate=survival_rate,
        trees=trees,
        maintenance=maintenance,
        chart_labels=month_labels,
        chart_values=[monthly_counts.get(month, 0) for month in month_labels],
    )


@app.route("/trees", methods=["GET", "POST"])
@login_required
def trees_page():
    db = get_db()
    if request.method == "POST":
        if session["user"]["role"] != "admin":
            abort(403)
        tag = request.form.get("tag", "").strip().upper()
        species = request.form.get("species", "").strip()
        location = request.form.get("location", "").strip()
        planted_on = request.form.get("planted_on", "")
        latitude = request.form.get("latitude", "").strip()
        longitude = request.form.get("longitude", "").strip()
        photo_name = None
        photo_condition = None
        try:
            if not all((tag, species, location, planted_on)):
                raise ValueError("Complete all required fields.")
            date.fromisoformat(planted_on)
            lat = float(latitude) if latitude else None
            lon = float(longitude) if longitude else None
            if (lat is None) != (lon is None) or (lat is not None and not (-90 <= lat <= 90 and -180 <= lon <= 180)):
                raise ValueError("Enter both valid map coordinates, or leave both blank.")
            photo_name, photo_condition = save_uploaded_photo(request.files.get("photo"))
            status = photo_condition or "Healthy"
            db.execute(
                "INSERT INTO trees (tag, species, location, latitude, longitude, planted_on, status, photo, qr_token, condition_assessed_at, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CASE WHEN ? IS NULL THEN NULL ELSE CURRENT_TIMESTAMP END, ?)",
                (tag, species, location, lat, lon, planted_on, status, photo_name, secrets.token_urlsafe(24), photo_condition, session["user"]["id"]),
            )
            db.commit()
            if photo_condition:
                flash(f"Tree {tag} registered. Photo estimate: {photo_condition}. Please verify in the field.", "success")
            else:
                flash(f"Tree {tag} has been registered.", "success")
            return redirect(url_for("trees_page"))
        except ValueError as error:
            db.rollback()
            flash(str(error), "error")
        except sqlite3.IntegrityError:
            db.rollback()
            if photo_name:
                (UPLOAD_DIR / photo_name).unlink(missing_ok=True)
            flash("That tree tag is already in use.", "error")
    search = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "")
    query = "SELECT * FROM trees WHERE (tag LIKE ? OR species LIKE ? OR location LIKE ?)"
    params = [f"%{search}%"] * 3
    if status_filter in {"Healthy", "Damaged", "Dead"}:
        query += " AND status = ?"
        params.append(status_filter)
    query += " ORDER BY planted_on DESC, id DESC"
    return render_template("trees.html", page="trees", trees=db.execute(query, params).fetchall(), search=search, status_filter=status_filter)


@app.route("/trees/<int:tree_id>", methods=["GET", "POST"])
@login_required
def tree_detail(tree_id):
    db = get_db()
    tree = db.execute("SELECT * FROM trees WHERE id = ?", (tree_id,)).fetchone()
    if tree is None:
        abort(404)
    if request.method == "POST":
        try:
            inspected_on = request.form.get("inspected_on", "")
            height_cm = float(request.form.get("height_cm", ""))
            status = request.form.get("status", "")
            notes = request.form.get("notes", "").strip()
            if not valid_status(status) or height_cm < 0:
                raise ValueError("Enter a valid condition and a non-negative height.")
            date.fromisoformat(inspected_on)
            photo_name, photo_condition = save_uploaded_photo(request.files.get("photo"))
            recorded_status = photo_condition or status
            db.execute(
                "INSERT INTO inspections (tree_id, user_id, inspected_on, height_cm, status, notes, photo) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tree_id, session["user"]["id"], inspected_on, height_cm, recorded_status, notes, photo_name),
            )
            db.execute(
                "UPDATE trees SET height_cm = ?, status = ?, notes = ?, condition_assessed_at = CASE WHEN ? IS NULL THEN condition_assessed_at ELSE CURRENT_TIMESTAMP END WHERE id = ?",
                (height_cm, recorded_status, notes, photo_condition, tree_id),
            )
            db.commit()
            if photo_condition:
                flash(f"Inspection saved. Photo estimate: {photo_condition}. Please verify in the field.", "success")
            else:
                flash("Inspection saved and tree status updated.", "success")
            return redirect(url_for("tree_detail", tree_id=tree_id))
        except (ValueError, TypeError) as error:
            db.rollback()
            flash(str(error) or "Enter a valid height.", "error")
    inspections = db.execute(
        "SELECT i.*, u.username FROM inspections i LEFT JOIN users u ON u.id = i.user_id WHERE i.tree_id = ? ORDER BY i.inspected_on DESC, i.id DESC",
        (tree_id,),
    ).fetchall()
    maintenance = db.execute(
        "SELECT m.*, u.username FROM maintenance m LEFT JOIN users u ON u.id = m.user_id WHERE m.tree_id = ? ORDER BY m.performed_on DESC, m.id DESC",
        (tree_id,),
    ).fetchall()
    return render_template("tree_detail.html", page="trees", tree=tree, inspections=inspections, maintenance=maintenance)


@app.post("/trees/<int:tree_id>/maintenance")
@login_required
def add_maintenance(tree_id):
    db = get_db()
    if not db.execute("SELECT id FROM trees WHERE id = ?", (tree_id,)).fetchone():
        abort(404)
    activity = request.form.get("activity", "").strip()
    performed_on = request.form.get("performed_on", "")
    notes = request.form.get("notes", "").strip()
    try:
        if not activity:
            raise ValueError("Choose a maintenance activity.")
        date.fromisoformat(performed_on)
        db.execute(
            "INSERT INTO maintenance (tree_id, user_id, activity, performed_on, notes) VALUES (?, ?, ?, ?, ?)",
            (tree_id, session["user"]["id"], activity, performed_on, notes),
        )
        db.commit()
        flash("Maintenance activity recorded.", "success")
    except ValueError as error:
        db.rollback()
        flash(str(error), "error")
    return redirect(url_for("tree_detail", tree_id=tree_id))


@app.get("/trees/<int:tree_id>/qr.svg")
@login_required
def tree_qr(tree_id):
    tree = get_db().execute("SELECT qr_token FROM trees WHERE id = ?", (tree_id,)).fetchone()
    if not tree:
        abort(404)
    code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=5, border=2)
    scan_path = url_for("public_tree", token=tree["qr_token"])
    public_base = app.config["PUBLIC_BASE_URL"]
    if public_base:
        scan_url = f"{public_base}{scan_path}"
    else:
        host = request.host.split(":", 1)[0].strip("[]")
        if host in {"127.0.0.1", "localhost"}:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
                    connection.connect(("192.0.2.1", 80))
                    host = connection.getsockname()[0]
            except OSError:
                pass
            port = request.environ.get("SERVER_PORT", "5000")
            scan_url = f"{request.scheme}://{host}:{port}{scan_path}"
        else:
            scan_url = url_for("public_tree", token=tree["qr_token"], _external=True)
    code.add_data(scan_url)
    code.make(fit=True)
    image = code.make_image(image_factory=SvgPathImage, fill_color="#26342b", back_color="#ffffff")
    output = io.BytesIO()
    image.save(output)
    response = make_response(output.getvalue())
    response.headers["Content-Type"] = "image/svg+xml"
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


@app.get("/scan/<token>")
def public_tree(token):
    tree = get_db().execute("SELECT * FROM trees WHERE qr_token = ?", (token,)).fetchone()
    if tree is None:
        abort(404)
    return render_template("public_tree.html", tree=tree, public_page=True)


@app.get("/reports.csv")
@login_required
def reports():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Tree tag", "Species", "Location", "Planted on", "Height (cm)", "Status", "Latest inspection", "Inspection notes"])
    rows = get_db().execute(
        "SELECT t.*, (SELECT MAX(i.inspected_on) FROM inspections i WHERE i.tree_id = t.id) AS latest_inspection FROM trees t ORDER BY t.tag"
    )
    for row in rows:
        writer.writerow([row["tag"], row["species"], row["location"], row["planted_on"], row["height_cm"], row["status"], row["latest_inspection"] or "", row["notes"]])
    response = make_response("\ufeff" + output.getvalue())
    response.headers["Content-Type"] = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = f"attachment; filename=afforestation-report-{date.today().isoformat()}.csv"
    return response


with app.app_context():
    init_db()


if __name__ == "__main__":
    app.run(host=os.environ.get("GREENTRACK_HOST", "0.0.0.0"), debug=os.environ.get("FLASK_DEBUG") == "1")