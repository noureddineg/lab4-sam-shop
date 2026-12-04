import json
import os
import signal
import socket
import time
from datetime import datetime, timezone
from urllib.parse import urlparse
import psycopg2
import redis

DATABASE_URL = os.environ["DATABASE_URL"]
REDIS_URL = os.environ["REDIS_URL"]
SMTP_URL = os.environ["SMTP_URL"]
INSTANCE_ID = socket.gethostname()

running = True


def log_json(level: str, event: str, **fields):
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "service": "worker",
        "instance": INSTANCE_ID,
        "event": event,
        **fields,
    }
    print(json.dumps(payload), flush=True)


def handle_shutdown(signum, _frame):
    global running
    log_json("INFO", "shutdown_signal_received", signal=signum)
    running = False


signal.signal(signal.SIGTERM, handle_shutdown)
signal.signal(signal.SIGINT, handle_shutdown)


def process_job(job: dict):
    order_id = job["order_id"]
    total = job["total"]
    request_id = job.get("request_id")

    conn = psycopg2.connect(DATABASE_URL)
    cur = conn.cursor()
    cur.execute(
        "UPDATE orders SET email_sent = TRUE WHERE id = %s AND email_sent = FALSE RETURNING id",
        (order_id,),
    )
    claimed = cur.fetchone()
    conn.commit()
    cur.close()
    conn.close()

    if not claimed:
        log_json("INFO", "email_idempotent_skip", request_id=request_id, order_id=order_id)
        return

    parsed = urlparse(SMTP_URL)
    # Never log SMTP password or sensitive credentials
    log_json(
        "INFO",
        "email_sending",
        request_id=request_id,
        order_id=order_id,
        smtp_host=parsed.hostname,
        smtp_port=parsed.port,
    )
    time.sleep(3)
    log_json("INFO", "email_sent", request_id=request_id, order_id=order_id, total=total)


def main():
    r = redis.from_url(REDIS_URL, decode_responses=True)
    log_json("INFO", "worker_started", queue="email_queue")
    while running:
        item = r.blpop("email_queue", timeout=2)
        if not item:
            continue
        _, payload = item
        try:
            job = json.loads(payload)
            process_job(job)
        except Exception as exc:
            log_json("ERROR", "job_failed", error=str(exc))
    log_json("INFO", "worker_stopped_cleanly")


if __name__ == "__main__":
    main()