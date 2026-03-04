import json
import os
import uuid

from flask import Flask, jsonify, make_response, request, send_file

from scraper import parse_opml_content, run_for_feeds

try:
    import sqlite3
except ImportError:
    raise SystemExit("sqlite3 not available")

app = Flask(__name__)
DB_PATH = os.environ.get("DB_PATH", "users.db")


# ── 数据库 ──────────────────────────────────────

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            nickname TEXT UNIQUE NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token   TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS user_feeds (
            user_id    INTEGER PRIMARY KEY,
            feeds_json TEXT NOT NULL,
            updated_at TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS podcast_cache (
            user_id    INTEGER PRIMARY KEY,
            data_json  TEXT NOT NULL,
            updated_at TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
    """)
    conn.commit()
    conn.close()


def current_user():
    token = request.cookies.get("session")
    if not token:
        return None
    conn = get_db()
    row = conn.execute(
        "SELECT u.id, u.nickname FROM sessions s "
        "JOIN users u ON s.user_id = u.id WHERE s.token = ?",
        (token,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


# ── 路由 ────────────────────────────────────────

@app.route("/")
def index():
    return send_file("index.html")


@app.route("/api/login", methods=["POST"])
def login():
    nickname = (request.json.get("nickname") or "").strip()
    if not nickname or len(nickname) > 20:
        return jsonify({"error": "昵称需在 1-20 个字符之间"}), 400

    conn = get_db()
    user = conn.execute("SELECT id FROM users WHERE nickname = ?", (nickname,)).fetchone()
    if not user:
        conn.execute("INSERT INTO users (nickname) VALUES (?)", (nickname,))
        conn.commit()
        user = conn.execute("SELECT id FROM users WHERE nickname = ?", (nickname,)).fetchone()

    has_feeds = conn.execute(
        "SELECT 1 FROM user_feeds WHERE user_id = ?", (user["id"],)
    ).fetchone() is not None

    token = str(uuid.uuid4())
    conn.execute("INSERT INTO sessions (token, user_id) VALUES (?, ?)", (token, user["id"]))
    conn.commit()
    conn.close()

    resp = make_response(jsonify({"nickname": nickname, "has_feeds": has_feeds}))
    resp.set_cookie("session", token, max_age=90 * 24 * 3600, httponly=True, samesite="Lax")
    return resp


@app.route("/api/me")
def me():
    user = current_user()
    if not user:
        return jsonify({"logged_in": False})
    conn = get_db()
    has_feeds = conn.execute(
        "SELECT 1 FROM user_feeds WHERE user_id = ?", (user["id"],)
    ).fetchone() is not None
    cache = conn.execute(
        "SELECT updated_at FROM podcast_cache WHERE user_id = ?", (user["id"],)
    ).fetchone()
    conn.close()
    return jsonify({
        "logged_in": True,
        "nickname": user["nickname"],
        "has_feeds": has_feeds,
        "has_data": cache is not None,
        "updated_at": cache["updated_at"] if cache else None,
    })


@app.route("/api/upload-opml", methods=["POST"])
def upload_opml():
    user = current_user()
    if not user:
        return jsonify({"error": "未登录"}), 401
    if "file" not in request.files:
        return jsonify({"error": "未找到文件"}), 400

    content = request.files["file"].read().decode("utf-8", errors="ignore")
    feeds = parse_opml_content(content)
    if not feeds:
        return jsonify({"error": "未在 OPML 中找到播客订阅"}), 400

    conn = get_db()
    conn.execute(
        "INSERT OR REPLACE INTO user_feeds (user_id, feeds_json, updated_at) "
        "VALUES (?, ?, datetime('now'))",
        (user["id"], json.dumps(feeds, ensure_ascii=False)),
    )
    conn.commit()
    conn.close()
    return jsonify({"count": len(feeds), "feeds": feeds})


@app.route("/api/refresh", methods=["POST"])
def refresh():
    user = current_user()
    if not user:
        return jsonify({"error": "未登录"}), 401

    conn = get_db()
    feeds_row = conn.execute(
        "SELECT feeds_json FROM user_feeds WHERE user_id = ?", (user["id"],)
    ).fetchone()
    conn.close()
    if not feeds_row:
        return jsonify({"error": "请先上传 OPML"}), 400

    feeds = json.loads(feeds_row["feeds_json"])
    data = run_for_feeds(
        feeds,
        days=int(os.environ.get("DAYS", 7)),
        claude_api_key=os.environ.get("CLAUDE_API_KEY"),
        claude_model=os.environ.get("CLAUDE_MODEL", "claude-haiku-4-5-20251001"),
    )

    conn = get_db()
    conn.execute(
        "INSERT OR REPLACE INTO podcast_cache (user_id, data_json, updated_at) "
        "VALUES (?, ?, datetime('now'))",
        (user["id"], json.dumps(data, ensure_ascii=False)),
    )
    conn.commit()
    conn.close()
    return jsonify(data)


@app.route("/api/data")
def get_data():
    user = current_user()
    if not user:
        return jsonify({"error": "未登录"}), 401
    conn = get_db()
    cache = conn.execute(
        "SELECT data_json FROM podcast_cache WHERE user_id = ?", (user["id"],)
    ).fetchone()
    conn.close()
    if not cache:
        return jsonify({"podcasts": [], "updated_at": None, "days": 7, "empty": True})
    return jsonify(json.loads(cache["data_json"]))


@app.route("/api/logout", methods=["POST"])
def logout():
    token = request.cookies.get("session")
    if token:
        conn = get_db()
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        conn.commit()
        conn.close()
    resp = make_response(jsonify({"ok": True}))
    resp.delete_cookie("session")
    return resp


if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
