"""Mahakaal Tennis: continuous Skyfair247 deciding-set Telegram monitor."""
from __future__ import annotations
import json, os, time, urllib.request, urllib.error
from pathlib import Path
from skyfair247_source import fetch_live_board, is_deciding_set_started, SkyfairFetchError

STATE_PATH = Path(os.environ.get("STATE_PATH", "/data/alerted_events.json"))
POLL_SECONDS = max(2, int(os.environ.get("POLL_INTERVAL_SECONDS", "5")))

def load_state():
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not STATE_PATH.exists():
        return set()
    data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    ids = data.get("alerted_event_ids", [])
    if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
        raise RuntimeError("Persistent alert state is malformed; refusing to send duplicate-risk alerts.")
    return set(ids)

def save_state(ids):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp = STATE_PATH.with_suffix(".tmp")
    temp.write_text(json.dumps({"schema_version": 1, "alerted_event_ids": sorted(ids)}, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, STATE_PATH)

def send_telegram(message):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("Railway variables TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required.")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps({"chat_id": chat_id, "text": message, "disable_web_page_preview": True}).encode()
    for attempt in range(4):
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                result = json.load(response)
            if not result.get("ok"):
                raise RuntimeError("Telegram rejected sendMessage: " + str(result.get("description", "unknown error")))
            return result.get("result", {}).get("message_id")
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 3:
                try:
                    payload = json.loads(exc.read().decode())
                    delay = int((payload.get("parameters") or {}).get("retry_after", 2))
                except Exception:
                    delay = 2
                time.sleep(min(max(delay, 1), 30))
                continue
            raise
    raise RuntimeError("Telegram rate-limit retries exhausted.")

def format_alert(match):
    score = match.raw_score or "not supplied"
    return (
        "🎾 MAHAKAAL — DECIDING SET STARTED\n"
        f"{match.player1} vs {match.player2}\n"
        "Sets: 1–1\n"
        f"Third-set score: {score}\n"
        f"Tournament: {match.tournament_name}\n"
        "Source: Skyfair247"
    )

def scan_once(alerted):
    board = fetch_live_board()
    print("SKYFAIR247_LIVE_FEED_MATCHES", len(board), flush=True)
    for match in board:
        if match.event_key in alerted:
            continue
        if not is_deciding_set_started(match):
            continue
        message = format_alert(match)
        try:
            message_id = send_telegram(message)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            # Delivery may have reached Telegram. Consume the event to avoid duplicates.
            alerted.add(match.event_key)
            save_state(alerted)
            print("TELEGRAM_DELIVERY_UNKNOWN_SUPPRESSED", match.event_key, type(exc).__name__, flush=True)
            continue
        alerted.add(match.event_key)
        save_state(alerted)
        print("TELEGRAM_ALERT_ACCEPTED", match.event_key, "message_id", message_id, flush=True)

def main():
    alerted = load_state()
    # One-time delivery check, guarded by persistent volume state.
    if os.environ.get("MAHAKAAL_DEMO_TEST", "").strip() == "1":
        demo_marker = STATE_PATH.parent / "telegram_demo_test_sent"
        if not demo_marker.exists():
            message_id = send_telegram(
                "🧪 MAHAKAAL TELEGRAM DEMO TEST\n"
                "Telegram delivery check: SUCCESS\n"
                "Source monitor: Skyfair247\n"
                "This is a test message, not a live-match alert."
            )
            demo_marker.write_text(str(message_id or "accepted"), encoding="utf-8")
            print("TELEGRAM_DEMO_TEST_ACCEPTED", "message_id", message_id, flush=True)
        else:
            print("TELEGRAM_DEMO_TEST_ALREADY_SENT", flush=True)
    print("MAHAKAAL_TENNIS_STARTED", "source=Skyfair247", "poll_seconds", POLL_SECONDS, flush=True)
    while True:
        try:
            scan_once(alerted)
        except SkyfairFetchError as exc:
            print("SKYFAIR247_FETCH_RETRY_NEXT_POLL", str(exc), flush=True)
        except Exception as exc:
            print("MONITOR_ERROR", type(exc).__name__, str(exc), flush=True)
        time.sleep(POLL_SECONDS)

if __name__ == "__main__":
    main()
