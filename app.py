import json
import os
import socket
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse
from flask import Flask, g, request, jsonify
import psycopg2
import redis

app = Flask(__name__)


def require_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


APP_ENV = os.getenv("APP_ENV", "dev")
PORT = int(os.getenv("PORT", "8000"))
SECRET_KEY = require_env("SECRET_KEY")
ADMIN_API_KEY = require_env("ADMIN_API_KEY")
DATABASE_URL = require_env("DATABASE_URL")
REDIS_URL = require_env("REDIS_URL")
INSTANCE_ID = socket.gethostname()

app.config["SECRET_KEY"] = SECRET_KEY
cache = redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=2)


def log_json(level: str, event: str, **fields):
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "service": "web",
        "env": APP_ENV,
        "instance": INSTANCE_ID,
        "request_id": getattr(g, "request_id", None),
        "event": event,
        **fields,
    }
    print(json.dumps(payload), flush=True)


def get_db_conn():
    return psycopg2.connect(DATABASE_URL)


@app.before_request
def start_request_context():
    g.request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    g.start_time = time.perf_counter()


@app.after_request
def finish_request_context(response):
    duration_ms = round((time.perf_counter() - g.start_time) * 1000, 2)
    response.headers["X-Served-By"] = INSTANCE_ID
    response.headers["X-Request-ID"] = g.request_id
    log_json(
        "WARNING" if response.status_code >= 500 else "INFO",
        "http_request",
        method=request.method,
        path=request.path,
        status=response.status_code,
        duration_ms=duration_ms,
    )
    return response


@app.route("/health", methods=["GET"])
def health():
    conn = get_db_conn()
    conn.close()
    cache.ping()
    return jsonify(
        {
            "status": "ok",
            "env": APP_ENV,
            "instance": INSTANCE_ID,
            "db_host": urlparse(DATABASE_URL).hostname,
            "cache_host": urlparse(REDIS_URL).hostname,
        }
    )


@app.route("/products", methods=["GET"])
def list_products():
    # Allows tracing one single HTTP request failing over from web1 -> web2 via Nginx
    if request.args.get("simulate_failover") == "1" and INSTANCE_ID == "web1":
        log_json("WARNING", "transient_upstream_error", reason="simulated_503_for_failover")
        return jsonify({"error": "Transient overload on web1"}), 503

    try:
        cached = cache.get("products:all")
        if cached:
            return jsonify({"instance": INSTANCE_ID, "source": "cache", "items": json.loads(cached)})
    except redis.RedisError as exc:
        log_json("WARNING", "cache_read_failed_fallback_db", error=str(exc))

    conn = get_db_conn()
    cur = conn.cursor()
    cur.execute("SELECT id, name, price FROM products ORDER BY id")
    rows = [{"id": r[0], "name": r[1], "price": r[2]} for r in cur.fetchall()]
    cur.close()
    conn.close()

    try:
        cache.setex("products:all", 30, json.dumps(rows))
    except redis.RedisError as exc:
        log_json("WARNING", "cache_write_failed", error=str(exc))

    return jsonify({"instance": INSTANCE_ID, "source": "database", "items": rows})


@app.route("/cart/<username>", methods=["GET", "POST"])
def manage_cart(username):
    key = f"cart:{username}"
    try:
        raw = cache.get(key)
        cart = json.loads(raw) if raw else []
        if request.method == "POST":
            data = request.get_json(force=True)
            item = {"product_id": int(data["product_id"]), "qty": int(data.get("qty", 1))}
            cart.append(item)
            cache.setex(key, 3600, json.dumps(cart))
            log_json("INFO", "cart_item_added", product_id=item["product_id"], qty=item["qty"])
            return jsonify({"instance": INSTANCE_ID, "user": username, "cart": cart}), 201
        return jsonify({"instance": INSTANCE_ID, "user": username, "cart": cart})
    except redis.RedisError as exc:
        log_json("ERROR", "cart_redis_unavailable", error=str(exc))
        return jsonify({"error": "Cart service (Redis) unavailable"}), 503


@app.route("/checkout/<username>", methods=["POST"])
def checkout(username):
    key = f"cart:{username}"
    try:
        raw = cache.get(key)
        cart = json.loads(raw) if raw else []
    except redis.RedisError as exc:
        log_json("ERROR", "checkout_redis_unavailable", error=str(exc))
        return jsonify({"error": "Cart service (Redis) unavailable"}), 503

    if not cart:
        return jsonify({"error": "Cart is empty"}), 400

    conn = get_db_conn()
    cur = conn.cursor()
    total = 0.0
    for item in cart:
        cur.execute("SELECT price FROM products WHERE id = %s", (item["product_id"],))
        row = cur.fetchone()
        if row:
            total += row[0] * item["qty"]

    cur.execute(
        "INSERT INTO orders (username, total, created_at) VALUES (%s, %s, %s) RETURNING id",
        (username, total, datetime.now(timezone.utc).isoformat()),
    )
    order_id = cur.fetchone()[0]
    conn.commit()
    cur.close()
    conn.close()

    # Propagate request_id into the background worker job
    job = json.dumps(
        {
            "request_id": g.request_id,
            "order_id": order_id,
            "username": username,
            "total": total,
        }
    )
    cache.rpush("email_queue", job)
    cache.delete(key)
    log_json("INFO", "order_created_email_queued", order_id=order_id, total=total)

    return jsonify(
        {
            "instance": INSTANCE_ID,
            "request_id": g.request_id,
            "order_id": order_id,
            "user": username,
            "total": total,
            "email_status": "queued",
        }
    ), 201


@app.route("/orders", methods=["GET"])
def list_orders():
    if request.headers.get("X-Admin-Key") != ADMIN_API_KEY:
        log_json("WARNING", "unauthorized_admin_access")
        return jsonify({"error": "Unauthorized"}), 401
    conn = get_db_conn()
    cur = conn.cursor()
    cur.execute("SELECT id, username, total, email_sent, created_at FROM orders ORDER BY id")
    rows = [
        {
            "id": r[0],
            "username": r[1],
            "total": r[2],
            "email_sent": r[3],
            "created_at": r[4],
        }
        for r in cur.fetchall()
    ]
    cur.close()
    conn.close()
    return jsonify(rows)


@app.route("/slow", methods=["GET"])
def slow_endpoint():
    delay = float(request.args.get("seconds", "5"))
    time.sleep(delay)
    return jsonify({"instance": INSTANCE_ID, "status": "completed", "slept_seconds": delay})

def get_db_conn():
    return psycopg2.connect(DATABASE_URL, connect_timeout=2)


@app.errorhandler(psycopg2.Error)
def handle_db_error(exc):
    log_json("ERROR", "database_unavailable", error=str(exc).strip())
    return jsonify({"error": "Database service temporarily unavailable", "request_id": getattr(g, "request_id", None)}), 503