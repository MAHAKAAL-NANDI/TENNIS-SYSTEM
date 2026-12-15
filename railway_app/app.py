"""Mahakaal Tennis: Skyfair247 monitor + authenticated volume bridge."""
from __future__ import annotations

import hmac
import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from sportbex_source import fetch_live_volumes, SportBexError

from skyfair247_source import (
    fetch_live_board,
    is_deciding_set_started,
    SkyfairFetchError,
)

STATE_PATH = Path(os.environ.get("STATE_PATH", "/data/alerted_events.json"))
POLL_SECONDS = max(2, int(os.environ.get("POLL_INTERVAL_SECONDS", "5")))
IST = ZoneInfo("Asia/Kolkata")
PORT = int(os.environ.get("PORT", "8080"))


def now_ist():
    return datetime.now(IST).isoformat(timespec="seconds")


def load_state():
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not STATE_PATH.exists():
        return {
            "schema_version": 2,
            "alerted_event_ids": [],
            "events": {},
            "pending_volumes": {},
        }
    data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    if isinstance(data, list):
        data = {"alerted_event_ids": data}
    if not isinstance(data, dict):
        raise RuntimeError("Persistent state is malformed; refusing to continue.")
    ids = data.get("alerted_event_ids", [])
    if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
        raise RuntimeError("Persistent alert IDs are malformed; refusing duplicate-risk alerts.")
    events = data.get("events", {})
    pending = data.get("pending_volumes", {})
    if not isinstance(events, dict) or not isinstance(pending, dict):
        raise RuntimeError("Persistent volume state is malformed.")
    data["schema_version"] = 2
    data["alerted_event_ids"] = ids
    data["events"] = events
    data["pending_volumes"] = pending
    return data


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp = STATE_PATH.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, STATE_PATH)


def telegram_call(method, payload):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Railway variable TELEGRAM_BOT_TOKEN is required.")
    url = f"https://api.telegram.org/bot{token}/{method}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        result = json.load(response)
    if not result.get("ok"):
        raise RuntimeError(f"Telegram {method} rejected request: {result.get('description', 'unknown error')}")
    return result.get("result", {})


def send_telegram(message):
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not chat_id:
        raise RuntimeError("Railway variable TELEGRAM_CHAT_ID is required.")
    result = telegram_call("sendMessage", {
        "chat_id": chat_id,
        "text": message,
        "disable_web_page_preview": True,
    })
    return result.get("message_id")


def edit_telegram(message_id, message):
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not chat_id:
        raise RuntimeError("Railway variable TELEGRAM_CHAT_ID is required.")
    return telegram_call("editMessageText", {
        "chat_id": chat_id,
        "message_id": int(message_id),
        "text": message,
        "disable_web_page_preview": True,
    })


def format_message(record):
    score = record.get("score") or "not supplied"
    lines = [
        "🎾 DECIDING SET STARTED",
        "Sets: 1-1",
        f"Live score: {score}",
        "",
        record.get("player1", "Player 1"),
    ]
    volume = record.get("volume")
    if volume:
        currency = str(volume.get("currency", "UNKNOWN")).upper()
        if currency == "GBP":
            lines.append(f"£{volume['player1_total']:.2f}")
            lines.append(record.get("player2", "Player 2"))
            lines.append(f"£{volume['player2_total']:.2f}")
            lines.append(f"TOTAL MATCH VOLUME: £{volume['total']:.2f}")
        else:
            lines.append(f"Matched: {volume['player1_total']:.2f} (currency unconfirmed)")
            lines.append(record.get("player2", "Player 2"))
            lines.append(f"Matched: {volume['player2_total']:.2f} (currency unconfirmed)")
            lines.append(f"TOTAL MATCHED: {volume['total']:.2f} (currency unconfirmed)")
        lines.append(f"Last update: {volume.get('updated_at_ist', 'not supplied')} IST")
    else:
        lines.extend([
            record.get("player2", "Player 2"),
            "Matched volume: waiting for verified SportBex data",
        ])
    lines.extend(["", f"Tournament: {record.get('tournament', 'not supplied')}"])
    if record.get("finished"):
        lines.append("Match status: FINISHED — final known volume retained")
    return "\\n".join(lines)


def _valid_amount(value, field):
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a non-negative number.")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a non-negative number.")
    if number < 0 or number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"{field} must be a finite non-negative number.")
    return number


def _normalize_name(value):
    return " ".join(str(value or "").split()).casefold()


def apply_volume(record, payload):
    if _normalize_name(payload.get("player1")) != _normalize_name(record.get("player1")):
        raise ValueError("Player 1 name does not exactly match the Skyfair event.")
    if _normalize_name(payload.get("player2")) != _normalize_name(record.get("player2")):
        raise ValueError("Player 2 name does not exactly match the Skyfair event.")
    currency = str(payload.get("currency", "UNKNOWN")).upper()
    if currency not in {"GBP", "UNKNOWN"}:
        raise ValueError("Unsupported provider currency; refusing to relabel volume.")
    # SportBex matched amounts are accepted as-is. Never derive player
    # volumes by combining BACK/LAY figures or calculate a substitute total.
    player1_total = _valid_amount(payload.get("player1_total"), "player1_total")
    player2_total = _valid_amount(payload.get("player2_total"), "player2_total")
    total = _valid_amount(payload.get("total"), "total")
    record["volume"] = {
        "player1_total": round(player1_total, 2),
        "player2_total": round(player2_total, 2),
        "total": round(total, 2),
        "updated_at_ist": now_ist(),
        "currency": currency,
        "provider": payload.get("provider", "BETFAIR"),
        "market_id": payload.get("market_id"),
    }
    if str(payload.get("status", "")).lower() == "finished":
        record["finished"] = True


def event_key_for_id(event_id):
    return f"skyfair247:event:{event_id}"


def accept_volume(payload):
    event_id = str(payload.get("event_id") or "").strip()
    if not event_id:
        raise ValueError("event_id is required.")
    key = event_key_for_id(event_id)
    state = load_state()
    record = state["events"].get(key)
    if not record:
        state["pending_volumes"][event_id] = payload
        save_state(state)
        return {"accepted": True, "cached_until_skyfair_event_seen": True}
    apply_volume(record, payload)
    save_state(state)
    if record.get("message_id"):
        edit_telegram(record["message_id"], format_message(record))
        return {"accepted": True, "telegram_message_updated": True}
    return {"accepted": True, "cached_until_alert_message_exists": True}


_last_sportbex_poll = 0.0
SPORTBEX_POLL_SECONDS = max(30, int(os.environ.get("SPORTBEX_POLL_INTERVAL_SECONDS", "60")))


def scan_once(state):
    global _last_sportbex_poll
    board = fetch_live_board()
    print("SKYFAIR247_LIVE_FEED_MATCHES", len(board), flush=True)

    volume_updates = {}
    if time.monotonic() - _last_sportbex_poll >= SPORTBEX_POLL_SECONDS:
        try:
            volume_updates = fetch_live_volumes(board)
            print("SPORTBEX_VOLUME_POLL_OK", "matched_events", len(volume_updates), flush=True)
        except SportBexError as exc:
            print("SPORTBEX_VOLUME_POLL_ERROR", str(exc), flush=True)
        except Exception as exc:
            print("SPORTBEX_VOLUME_POLL_ERROR", type(exc).__name__, str(exc), flush=True)
        _last_sportbex_poll = time.monotonic()

    alerted = set(state["alerted_event_ids"])
    for match in board:
        key = match.event_key
        record = state["events"].setdefault(key, {
            "event_id": match.source_event_id,
            "player1": match.player1,
            "player2": match.player2,
            "tournament": match.tournament_name,
            "score": match.raw_score,
            "message_id": None,
            "volume": None,
            "finished": False,
        })
        record.update({
            "event_id": match.source_event_id or record.get("event_id"),
            "player1": match.player1,
            "player2": match.player2,
            "tournament": match.tournament_name,
            "score": match.raw_score or record.get("score"),
        })
        was_finished = bool(record.get("finished"))
        if match.status == "finished":
            record["finished"] = True
        changed = was_finished != bool(record.get("finished"))

        pending = state["pending_volumes"].get(str(match.source_event_id or ""))
        if pending:
            try:
                apply_volume(record, pending)
                state["pending_volumes"].pop(str(match.source_event_id), None)
                changed = True
            except ValueError as exc:
                print("PENDING_VOLUME_REJECTED", match.source_event_id, str(exc), flush=True)

        update = volume_updates.get(str(match.source_event_id or ""))
        if update:
            try:
                apply_volume(record, update)
                changed = True
                print("SPORTBEX_MATCHED_VOLUME_ACCEPTED", match.source_event_id,
                      "market_id", update.get("market_id"), flush=True)
            except ValueError as exc:
                print("SPORTBEX_VOLUME_REJECTED", match.source_event_id, str(exc), flush=True)

        if key in alerted:
            if record.get("message_id") and changed:
                try:
                    edit_telegram(record["message_id"], format_message(record))
                except Exception as exc:
                    print("TELEGRAM_EDIT_RETRY_NEXT_UPDATE", key, type(exc).__name__, str(exc), flush=True)
            continue
        if not is_deciding_set_started(match):
            continue
        message_id = send_telegram(format_message(record))
        record["message_id"] = message_id
        alerted.add(key)
        state["alerted_event_ids"] = sorted(alerted)
        save_state(state)
        print("TELEGRAM_ALERT_ACCEPTED", key, "message_id", message_id, flush=True)
    save_state(state)


class Handler(BaseHTTPRequestHandler):
    def _json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") == "/health":
            self._json(200, {"ok": True, "service": "mahakaal-tennis", "source": "Skyfair247"})
        else:
            self._json(404, {"ok": False, "error": "not_found"})

    def do_POST(self):
        if self.path.rstrip("/") != "/volume-update":
            self._json(404, {"ok": False, "error": "not_found"})
            return
        expected = os.environ.get("VOLUME_PUSH_SECRET", "").strip()
        supplied = self.headers.get("X-Mahakaal-Secret", "").strip()
        if not expected or not supplied or not hmac.compare_digest(expected, supplied):
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 32768:
                raise ValueError("Request body size is invalid.")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("JSON body must be an object.")
            result = accept_volume(payload)
            self._json(200, {"ok": True, **result})
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            print("VOLUME_UPDATE_ERROR", type(exc).__name__, str(exc), flush=True)
            self._json(502, {"ok": False, "error": "update_failed"})

    def log_message(self, fmt, *args):
        print("HTTP", self.address_string(), fmt % args, flush=True)


def run_http_server():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("MAHAKAAL_HTTP_READY", PORT, flush=True)
    server.serve_forever()


def main():
    state = load_state()
    if os.environ.get("MAHAKAAL_DEMO_TEST", "").strip() == "1":
        marker = STATE_PATH.parent / "telegram_demo_test_sent"
        if not marker.exists():
            message_id = send_telegram(
                "🧪 MAHAKAAL TELEGRAM DEMO TEST\n"
                "Telegram delivery check: SUCCESS\n"
                "Source monitor: Skyfair247\n"
                "This is a test message, not a live-match alert."
            )
            marker.write_text(str(message_id or "accepted"), encoding="utf-8")
            print("TELEGRAM_DEMO_TEST_ACCEPTED", "message_id", message_id, flush=True)
        else:
            print("TELEGRAM_DEMO_TEST_ALREADY_SENT", flush=True)
    threading.Thread(target=run_http_server, daemon=True).start()
    print("MAHAKAAL_TENNIS_STARTED", "source=Skyfair247", "poll_seconds", POLL_SECONDS, flush=True)
    while True:
        try:
            scan_once(state)
        except SkyfairFetchError as exc:
            print("SKYFAIR247_FETCH_RETRY_NEXT_POLL", str(exc), flush=True)
        except Exception as exc:
            print("MONITOR_ERROR", type(exc).__name__, str(exc), flush=True)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
