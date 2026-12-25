"""Flask video service backed by PostgreSQL, including automatic zoom processing."""

import csv
import io
import json
import mimetypes
import math
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import psycopg2
from flask import Flask, jsonify, request, send_from_directory, url_for, render_template_string
from psycopg2.extras import RealDictCursor
from werkzeug.utils import secure_filename

from apply_zoom import process_video

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", BASE_DIR / "uploads")).resolve()
ALLOWED_EXTENSIONS = {".webm", ".mp4", ".mov", ".m4v"}
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", 500 * 1024 * 1024))
FFMPEG_PATH = os.environ.get("FFMPEG_PATH", "ffmpeg")


def get_db_connection():
    return psycopg2.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ.get("DB_PORT", "5432")),
        dbname=os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        connect_timeout=int(os.environ.get("DB_CONNECT_TIMEOUT", "5")),
    )


@contextmanager
def database_connection():
    """Commit or roll back a transaction and always close the connection."""
    connection = get_db_connection()
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize_database(max_attempts=60, retry_delay=2):
    last_error = None
    for attempt in range(1, max_attempts + 1):
        try:
            with database_connection() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS videos (
                            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                            company_name TEXT NOT NULL UNIQUE,
                            file_path TEXT NOT NULL,
                            video_url TEXT NOT NULL,
                            processed_video_url TEXT,
                            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        );
                    """)
                    # Migrate databases created by Internship Task 1.
                    cursor.execute("""
                        ALTER TABLE videos
                        ADD COLUMN IF NOT EXISTS processed_video_url TEXT;
                    """)
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS companies (
                            id SERIAL PRIMARY KEY, company_name TEXT NOT NULL UNIQUE,
                            language TEXT, country TEXT, postcode TEXT, city TEXT,
                            street TEXT, house_no TEXT, web TEXT, status INTEGER,
                            impressum_url TEXT, legal_name TEXT, postal_address TEXT,
                            handelsregister TEXT, vat_number TEXT, phone TEXT, email TEXT,
                            responsible_person TEXT, raw_json JSONB,
                            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        );
                    """)
                    cursor.execute("""
                        ALTER TABLE companies
                        ADD COLUMN IF NOT EXISTS url TEXT;
                    """)
                    cursor.execute("""
                        ALTER TABLE companies
                        ADD COLUMN IF NOT EXISTS link_token TEXT;
                    """)
                    cursor.execute("""
                        ALTER TABLE companies
                        ADD COLUMN IF NOT EXISTS video_opened INTEGER NOT NULL DEFAULT 0;
                    """)
                    cursor.execute("""
                        CREATE UNIQUE INDEX IF NOT EXISTS companies_link_token_unique
                        ON companies (link_token) WHERE link_token IS NOT NULL;
                    """)
            print("[INFO] PostgreSQL is ready; schema initialized.")
            return
        except psycopg2.OperationalError as exc:
            last_error = exc
            print(f"[INFO] Waiting for PostgreSQL ({attempt}/{max_attempts}): {exc}")
            if attempt < max_attempts:
                time.sleep(retry_delay)
    raise RuntimeError("PostgreSQL did not become ready.") from last_error


def _save_zoom_sidecar(upload, destination):
    """Validate and save an optional sidecar beside its uploaded video."""
    if upload is None or not upload.filename:
        return None
    try:
        payload = json.load(upload.stream)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("zoom_sidecar must contain valid JSON.") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("events", []), list):
        raise ValueError("zoom_sidecar must be an object containing an events array.")
    sidecar_path = Path(str(destination) + ".zoom.json")
    temporary = Path(str(sidecar_path) + ".uploading")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, sidecar_path)
    return sidecar_path


def process_company_video(company_name):
    """Render the uploaded video's zoom events and persist the processed URL."""
    with database_connection() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                "SELECT file_path FROM videos WHERE company_name = %s LIMIT 1;",
                (company_name,),
            )
            record = cursor.fetchone()
    if record is None:
        return None

    source_path = Path(record["file_path"])
    processed_path = process_video(source_path, ffmpeg=FFMPEG_PATH)
    with database_connection() as connection:
        with connection.cursor() as cursor:
            processed_url = url_for(
                "get_video", filename=processed_path.name, _external=True
            )
            cursor.execute("""
                UPDATE videos
                SET processed_video_url = %s, updated_at = NOW()
                WHERE company_name = %s;
            """, (processed_url, company_name))
    return processed_url


def create_app():
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

    @app.get("/")
    def index():
        return jsonify(
            service="Magento video service",
            status="ok",
            endpoints={
                "upload": "POST /upload",
                "process": "POST /process?company_name=...",
                "get_video_url": "GET /get_video_url?company_name=...",
                "media": "GET /media/<filename>",
                "videos": "GET /videos",
            },
        )


    @app.get("/watch")
    def watch_video():
        token = (request.args.get("id") or "").strip()
        if not token:
            return "Missing video link token.", 400
        if not os.environ.get("VIDEO_LINK_SECRET"):
            app.logger.error("VIDEO_LINK_SECRET is not configured.")
            return "Video links are temporarily unavailable.", 503
        with database_connection() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("""
                    SELECT c.company_name, v.video_url
                    FROM companies c
                    JOIN videos v ON v.company_name = c.company_name
                    WHERE c.link_token = %s
                      AND NULLIF(BTRIM(v.video_url), '') IS NOT NULL
                    LIMIT 1;
                """, (token,))
                record = cursor.fetchone()
        if record is None:
            return "Link invalid or unknown.", 404
        mime_type = mimetypes.guess_type(record["video_url"].split("?", 1)[0])[0]
        if mime_type not in {"video/webm", "video/mp4", "video/quicktime", "video/x-m4v"}:
            mime_type = "application/octet-stream"
        return render_template_string("""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ company_name }} — video</title>
  <style>
    body { font-family: sans-serif; max-width: 760px; margin: 2rem auto; padding: 0 1rem; }
    video { display: block; width: 100%; height: auto; background: #111; }
    #endscreen { margin-top: 1rem; padding: 2rem; background: #f2f2f2; text-align: center; }
  </style>
</head>
<body>
  <h1>{{ company_name }}</h1>
  <video id="player" controls playsinline preload="metadata">
    <source src="{{ video_url }}" type="{{ mime_type }}">
    Your browser does not support HTML5 video.
  </video>
  <div id="endscreen" hidden>
    <a href="https://demo.magento.qaddress.com" target="_blank" rel="noopener">Try our Demo Shop</a>
  </div>
  <script>
    (() => {
      const token = {{ token|tojson }};
      const player = document.getElementById("player");
      let watched = 0;
      let startedAt = null;
      let lastReported = 0;
      function stopClock() {
        if (startedAt !== null) {
          watched += Math.max(0, (Date.now() - startedAt) / 1000);
          startedAt = null;
        }
      }
      function startClock() {
        if (startedAt === null && !player.paused && !player.ended) startedAt = Date.now();
      }
      function report() {
        stopClock();
        const seconds = Math.round(watched * 10) / 10;
        if (seconds <= 0 || seconds <= lastReported) return;
        lastReported = seconds;
        const payload = JSON.stringify({ token, seconds });
        const blob = new Blob([payload], { type: "application/json" });
        if (!navigator.sendBeacon || !navigator.sendBeacon("/watch_progress", blob)) {
          fetch("/watch_progress", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: payload,
            keepalive: true
          }).catch(() => {});
        }
      }
      player.addEventListener("play", startClock);
      player.addEventListener("playing", startClock);
      ["pause", "seeking", "waiting"].forEach(name => player.addEventListener(name, stopClock));
      player.addEventListener("seeked", startClock);
      player.addEventListener("ended", () => {
        report();
        document.getElementById("endscreen").hidden = false;
      });
      window.addEventListener("pagehide", report);
    })();
  </script>
</body>
</html>""",
            company_name=record["company_name"],
            video_url=record["video_url"],
            mime_type=mime_type,
            token=token,
        )

    @app.post("/watch_progress")
    def watch_progress():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="A JSON body is required."), 400
        token = payload.get("token")
        if not isinstance(token, str) or not token.strip():
            return jsonify(error="token is required."), 400
        try:
            seconds = float(payload.get("seconds"))
        except (TypeError, ValueError):
            return jsonify(error="seconds must be a finite non-negative number."), 400
        if not math.isfinite(seconds) or seconds < 0:
            return jsonify(error="seconds must be a finite non-negative number."), 400
        seconds = min(seconds, 24 * 60 * 60)
        with database_connection() as connection:
            with connection.cursor() as cursor:
                if seconds <= 5:
                    cursor.execute("SELECT 1 FROM companies WHERE link_token = %s LIMIT 1;", (token.strip(),))
                    exists = cursor.fetchone() is not None
                else:
                    cursor.execute("""
                        UPDATE companies
                        SET video_opened = GREATEST(video_opened, %s), updated_at = NOW()
                        WHERE link_token = %s
                        RETURNING id;
                    """, (int(math.ceil(seconds)), token.strip()))
                    exists = cursor.fetchone() is not None
        if not exists:
            return jsonify(error="Link invalid or unknown."), 404
        return jsonify(status="ok", counted=seconds > 5), 200

    @app.post("/upload")
    def upload_video():
        company_name = (request.form.get("company_name") or "").strip()
        video_file = request.files.get("file")
        sidecar_file = request.files.get("zoom_sidecar")
        if not company_name:
            return jsonify(error="company_name is required."), 400
        if video_file is None or not video_file.filename:
            return jsonify(error="A file field is required."), 400

        extension = Path(video_file.filename).suffix.lower()
        if extension not in ALLOWED_EXTENSIONS:
            return jsonify(error="Unsupported video file extension."), 400

        safe_company = secure_filename(company_name)[:80] or "recording"
        filename = f"{safe_company}-{uuid.uuid4().hex}{extension}"
        destination = UPLOAD_DIR / filename
        temporary = UPLOAD_DIR / f".{filename}.uploading"
        sidecar_path = None
        database_saved = False

        try:
            video_file.save(temporary)
            if not temporary.is_file() or temporary.stat().st_size == 0:
                return jsonify(error="Uploaded file is empty."), 400

            # Validate the optional sidecar before making the video visible.
            if sidecar_file is not None and sidecar_file.filename:
                try:
                    sidecar_path = _save_zoom_sidecar(sidecar_file, destination)
                except (ValueError, OSError) as exc:
                    return jsonify(error=str(exc)), 400

            os.replace(temporary, destination)
            video_url = url_for("get_video", filename=filename, _external=True)

            with database_connection() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("""
                        INSERT INTO videos
                            (company_name, file_path, video_url, processed_video_url)
                        VALUES (%s, %s, %s, NULL)
                        ON CONFLICT (company_name) DO UPDATE SET
                            file_path = EXCLUDED.file_path,
                            video_url = EXCLUDED.video_url,
                            processed_video_url = NULL,
                            updated_at = NOW();
                    """, (company_name, str(destination), video_url))
            database_saved = True

            # Process immediately so the upload response includes the ready URL.
            processed_video_url = process_company_video(company_name)
            return jsonify(
                company_name=company_name,
                video_url=video_url,
                processed_video_url=processed_video_url,
            ), 200
        except Exception:
            app.logger.exception("Video upload or processing failed for %s", company_name)
            return jsonify(error="Video upload or processing failed."), 500
        finally:
            temporary.unlink(missing_ok=True)
            if not database_saved:
                destination.unlink(missing_ok=True)
                if sidecar_path is not None:
                    sidecar_path.unlink(missing_ok=True)

    @app.post("/process")
    def process_video_endpoint():
        company_name = (request.args.get("company_name") or "").strip()
        if not company_name:
            return jsonify(error="company_name is required."), 400
        try:
            processed_video_url = process_company_video(company_name)
        except Exception:
            app.logger.exception("Video processing failed for %s", company_name)
            return jsonify(error="Video processing failed."), 500
        if processed_video_url is None:
            return jsonify(error="Video not found."), 404
        return jsonify(
            company_name=company_name,
            processed_video_url=processed_video_url,
        ), 200

    @app.get("/get_video_url")
    def get_video_url():
        company_name = (request.args.get("company_name") or "").strip()
        if not company_name:
            return jsonify(error="company_name is required."), 400
        with database_connection() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("""
                    SELECT company_name, video_url, processed_video_url
                    FROM videos WHERE company_name = %s LIMIT 1;
                """, (company_name,))
                record = cursor.fetchone()
        if record is None:
            return jsonify(error="Video not found."), 404
        return jsonify(
            company_name=record["company_name"],
            video_url=record["video_url"],
            processed_video_url=record["processed_video_url"],
        ), 200

    @app.get("/media/<path:filename>")
    def get_video(filename):
        media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        return send_from_directory(
            UPLOAD_DIR, filename, mimetype=media_type, conditional=True
        )

    @app.get("/videos")
    def list_videos():
        with database_connection() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("""
                    SELECT id, company_name, file_path, video_url,
                           processed_video_url, created_at, updated_at
                    FROM videos ORDER BY id DESC;
                """)
                records = cursor.fetchall()
        for record in records:
            record["created_at"] = record["created_at"].isoformat()
            record["updated_at"] = record["updated_at"].isoformat()
        return jsonify(records)

    @app.get("/upload_companies")
    def upload_companies_form():
        return render_template_string("""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Import companies</title></head>
<body><h1>Import companies CSV</h1>
<form method="post" action="{{ url_for('upload_companies') }}" enctype="multipart/form-data">
<label>CSV file <input type="file" name="file" accept=".csv,text/csv" required></label>
<button type="submit">Upload CSV</button></form>
<p><a href="{{ url_for('list_companies') }}">View imported companies</a></p></body></html>""")

    @app.post("/upload_companies")
    def upload_companies():
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            return jsonify(error="A CSV file field named 'file' is required."), 400
        try:
            content = upload.stream.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            return jsonify(error="CSV must use UTF-8 encoding."), 400
        reader = csv.DictReader(io.StringIO(content, newline=""), delimiter=";", quotechar='"')
        required = {"Company Name", "Web"}
        if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
            return jsonify(error="CSV header must include Company Name and Web."), 400
        mapping = {
            "url": "URL", "language": "Language", "country": "Country",
            "postcode": "Postcode", "city": "City", "street": "Street",
            "house_no": "HouseNo", "web": "Web",
        }
        imported = updated = total_rows = 0
        try:
            with database_connection() as connection:
                with connection.cursor() as cursor:
                    for row in reader:
                        total_rows += 1
                        company_name = (row.get("Company Name") or "").strip()
                        if not company_name:
                            raise ValueError(f"CSV row {total_rows + 1}: Company Name is required.")
                        cursor.execute("SELECT 1 FROM companies WHERE company_name = %s", (company_name,))
                        existed = cursor.fetchone() is not None
                        values = {column: (row.get(csv_name) or "").strip() or None for column, csv_name in mapping.items()}
                        cursor.execute("""INSERT INTO companies
                            (company_name, url, language, country, postcode, city, street, house_no, web)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (company_name) DO UPDATE SET
                                url = EXCLUDED.url, language = EXCLUDED.language,
                                country = EXCLUDED.country, postcode = EXCLUDED.postcode,
                                city = EXCLUDED.city, street = EXCLUDED.street,
                                house_no = EXCLUDED.house_no, web = EXCLUDED.web,
                                updated_at = NOW()""",
                            (company_name, values["url"], values["language"], values["country"],
                             values["postcode"], values["city"], values["street"],
                             values["house_no"], values["web"]))
                        if existed:
                            updated += 1
                        else:
                            imported += 1
        except (ValueError, psycopg2.Error) as exc:
            app.logger.exception("Company CSV import failed")
            return jsonify(error=str(exc)), 400 if isinstance(exc, ValueError) else 500
        return jsonify(imported=imported, updated=updated, total_rows=total_rows), 200

    @app.get("/companies")
    def list_companies():
        status_filter = request.args.get("status")
        if status_filter is not None:
            try:
                status_filter = int(status_filter)
                if status_filter not in range(6):
                    raise ValueError
            except ValueError:
                return jsonify(error="status must be an integer from 0 to 5."), 400
        with database_connection() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                query = "SELECT * FROM companies"
                params = ()
                if status_filter is not None:
                    query += " WHERE status = %s"
                    params = (status_filter,)
                query += " ORDER BY id"
                cursor.execute(query, params)
                records = cursor.fetchall()
        for record in records:
            for field in ("created_at", "updated_at"):
                if record.get(field):
                    record[field] = record[field].isoformat()
        return jsonify(records)

    @app.get("/companies/<string:company_name>")
    def get_company(company_name):
        with database_connection() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("SELECT * FROM companies WHERE company_name = %s LIMIT 1", (company_name,))
                record = cursor.fetchone()
        if record is None:
            return jsonify(error="Company not found."), 404
        for field in ("created_at", "updated_at"):
            if record.get(field):
                record[field] = record[field].isoformat()
        return jsonify(record)

    return app


app = create_app()
initialize_database()
