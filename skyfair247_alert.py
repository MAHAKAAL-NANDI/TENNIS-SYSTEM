"""Resource A: one Telegram alert when any Skyfair247 feed match enters set three."""
from __future__ import annotations
import json, os, sys, time, urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from match_identity import pair_key, pairs_compatible, pairs_exact, same_tournament, same_tournament_exact, names_compatible, normalize_name, normalize_tournament
from skyfair247_source import (SkyfairFetchError, fetch_live_board, is_deciding_set_started, is_deciding_set_in_progress, is_best_of_five_tournament)
from odds_api_tennis_volume import OddsApiTennisVolumeMonitor, format_volume_snapshot

STATE_PATH = Path(os.environ.get("STATE_PATH", "resource_a/alerted_events.json"))
RUN_STARTED_MONOTONIC = None


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def log_run_timing(stage, started_at=None):
    global RUN_STARTED_MONOTONIC
    created = os.environ.get("GITHUB_RUN_CREATED_AT", "")
    github_started = os.environ.get("GITHUB_RUN_STARTED_AT", "")
    scheduled_estimate = ""
    if created:
        try:
            stamp = datetime.fromisoformat(created.replace("Z", "+00:00"))
            minute = (stamp.minute // 5) * 5
            scheduled_estimate = stamp.replace(minute=minute, second=0, microsecond=0).isoformat().replace("+00:00", "Z")
        except ValueError:
            pass
    print("RUN_TIMING", json.dumps({
        "stage": stage,
        "event_name": os.environ.get("GITHUB_EVENT_NAME", ""),
        "cron": os.environ.get("GITHUB_EVENT_SCHEDULE", ""),
        "github_run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "github_run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
        "github_event_created_at_utc": created,
        "scheduled_at_estimate_utc": scheduled_estimate,
        "github_run_started_at_utc": github_started,
        "script_started_at_utc": started_at or "",
        "script_ended_at_utc": utc_now() if stage == "ENDED" else "",
        "start_delay_sec": ((datetime.fromisoformat(github_started.replace("Z", "+00:00")) - datetime.fromisoformat(scheduled_estimate.replace("Z", "+00:00"))).total_seconds() if github_started and scheduled_estimate else None),
        "duration_sec": (round(time.monotonic() - RUN_STARTED_MONOTONIC, 3) if stage == "ENDED" and RUN_STARTED_MONOTONIC is not None else None),
    }, ensure_ascii=False, sort_keys=True))


def load_state():
    if not STATE_PATH.exists():
        return {"schema_version": 3, "sent_event_ids": [], "final_alerted_event_ids": [], "deciding_set_alerted_event_ids": [], "active_alerts": {}}
    raw_state = STATE_PATH.read_text(encoding="utf-8")
    # A prior state-branch write appended the two literal characters backslash+n
    # instead of a real newline. Strip only that exact terminal artifact.
    if raw_state.endswith("\\n"):
        raw_state = raw_state[:-2]
        print("RESOURCE_A_STATE_ESCAPED_NEWLINE_REPAIRED")
    data = json.loads(raw_state)
    if data.get("schema_version") not in (1, 2, 3):
        raise RuntimeError("Resource A alert state is invalid; refusing duplicate-risk notifications.")
    for key in ("sent_event_ids", "final_alerted_event_ids", "deciding_set_alerted_event_ids"):
        if not isinstance(data.get(key, []), list):
            raise RuntimeError(f"Invalid alert state field: {key}")
        data.setdefault(key, [])
    active_alerts = data.setdefault("active_alerts", {})
    if not isinstance(active_alerts, dict):
        raise RuntimeError("Invalid alert state field: active_alerts")
    data["schema_version"] = 3
    return data


class TelegramDeliveryUnknown(RuntimeError):
    """The request may have reached Telegram; never resend it automatically."""


def telegram_send(message, retries=3, base_delay=1):
    """Send once; only retry Telegram's explicit 429 rejection (known not accepted)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID GitHub secret.")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps({
        "chat_id": chat_id,
        "text": message,
        "disable_web_page_preview": True
    }).encode("utf-8")
    for attempt in range(retries + 1):
        request = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                result = json.load(response)
            if not result.get("ok"):
                raise RuntimeError(
                    "Telegram rejected the alert: "
                    + str(result.get("description", "unknown API error"))
                )
            message_id = result.get("result", {}).get("message_id")
            print("TELEGRAM_API_ACCEPTED", message_id if message_id is not None else "unknown")
            return message_id if isinstance(message_id, int) else None
        except urllib.error.HTTPError as exc:
            try:
                error_data = json.loads(exc.read().decode("utf-8"))
                detail = error_data.get("description", f"HTTP {exc.code}")
                retry_after = error_data.get("parameters", {}).get("retry_after")
            except Exception:
                detail, retry_after = f"HTTP {exc.code}", None
            if exc.code == 429 and attempt < retries:
                delay = min(max(int(retry_after or base_delay), 1), 60)
                print("TELEGRAM_RATE_LIMIT_RETRY", attempt + 1, "after", delay, "seconds")
                time.sleep(delay)
                continue
            if exc.code >= 500 or exc.code in (408, 425):
                raise TelegramDeliveryUnknown(
                    f"Telegram response HTTP {exc.code}; delivery outcome is uncertain. "
                    "Marked locally to prevent a duplicate resend."
                ) from exc
            raise RuntimeError(f"Telegram rejected the alert: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise TelegramDeliveryUnknown(
                f"Telegram connection/response failed ({exc}); delivery outcome is uncertain. "
                "Marked locally to prevent a duplicate resend."
            ) from exc


def telegram_edit(message_id, message):
    """Edit the original deciding-set Telegram message with the latest volume."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id or not isinstance(message_id, int):
        print("TELEGRAM_EDIT_SKIPPED missing credentials or message id")
        return False
    url = f"https://api.telegram.org/bot{token}/editMessageText"
    body = json.dumps({
        "chat_id": chat_id,
        "message_id": message_id,
        "text": message,
        "disable_web_page_preview": True,
    }).encode("utf-8")
    for attempt in range(4):
        request = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                result = json.load(response)
            if not result.get("ok"):
                detail = str(result.get("description", "unknown"))
                if "message is not modified" in detail.lower():
                    print("TELEGRAM_MESSAGE_UNCHANGED", message_id)
                    return True
                print("TELEGRAM_EDIT_REJECTED", detail[:200])
                return False
            print("TELEGRAM_MESSAGE_EDITED", message_id)
            return True
        except urllib.error.HTTPError as exc:
            try:
                data = json.loads(exc.read().decode("utf-8"))
                detail = data.get("description", f"HTTP {exc.code}")
                retry_after = (data.get("parameters") or {}).get("retry_after")
            except Exception:
                detail, retry_after = f"HTTP {exc.code}", None
            if "message is not modified" in str(detail).lower():
                print("TELEGRAM_MESSAGE_UNCHANGED", message_id)
                return True
            retryable = exc.code == 429 or exc.code in (408, 425) or exc.code >= 500
            if retryable and attempt < 3:
                try:
                    delay = min(max(int(retry_after or (2 ** attempt)), 1), 20) if exc.code == 429 else min(2 ** attempt, 8)
                except (TypeError, ValueError):
                    delay = min(2 ** attempt, 8)
                print("TELEGRAM_EDIT_HTTP_RETRY", exc.code, attempt + 1, "after", delay)
                time.sleep(delay)
                continue
            print("TELEGRAM_EDIT_HTTP_ERROR", exc.code, str(detail)[:200])
            return False
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            if attempt < 3:
                delay = min(2 ** attempt, 8)
                print("TELEGRAM_EDIT_CONNECTION_RETRY", type(exc).__name__, attempt + 1, "after", delay)
                time.sleep(delay)
                continue
            print("TELEGRAM_EDIT_CONNECTION_ERROR", type(exc).__name__)
            return False
    return False


def find_watchlist_match(source, watchlist):
    # A one-letter first-name initial is not enough to bind a live source row
    # to a watchlist event, even if a general-purpose alias exists elsewhere.
    # Keep aliases available for non-trigger workflows, but fail closed here.
    source_names = (str(source.player1 or ""), str(source.player2 or ""))
    if any(
        len(token.strip().rstrip(".,")) == 1
        for name in source_names for token in name.split()
    ):
        return None
    pair = pair_key(source.player1, source.player2)
    candidates = [item for item in watchlist
                  if pairs_exact(item["player1"], item["player2"], source.player1, source.player2)
                  and same_tournament_exact(item.get("tournament_name", ""), source.tournament_name)]
    return candidates[0] if len(candidates) == 1 else None


def _surname(value):
    tokens = normalize_name(value).split()
    return tokens[-1] if tokens else ""


def _candidate_rows(item, board):
    surnames = {_surname(item["player1"]), _surname(item["player2"])} - {""}
    found = []
    for source in board:
        feed_names = (normalize_name(source.player1), normalize_name(source.player2))
        if any(any(surname == token for token in name.split()) for surname in surnames for name in feed_names):
            found.append(source)
    return found


def _raw_status_filter(row, parsed_status=""):
    """Recognize Skyfair's in-play flag and common explicit live status labels."""
    raw_values = [
        row.get("status"), row.get("matchStatus"), row.get("eventStatus"),
        row.get("marketStatus"), row.get("state")
    ]
    labels = [str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
              for value in raw_values if str(value or "").strip()]
    in_play = str(row.get("isInPlay") or "").strip().lower() in {"1", "true", "yes"}
    accepted_labels = {"LIVE", "IN_PLAY", "INPLAY", "SET_1", "SET_2", "SET_3", "DECIDING", "DECIDING_SET"}
    if in_play and parsed_status in {"live", "deciding_set"}:
        return True, "accepted:isInPlay_with_score"
    if in_play:
        return False, "inPlay_without_valid_score"
    for label in labels:
        if label in accepted_labels:
            return True, f"accepted:{label}"
    if parsed_status in {"live", "deciding_set"}:
        return True, f"accepted:parsed_{parsed_status}"
    # A blank-score row with a valid market start time is an upcoming fixture,
    # not a malformed/unknown status. It remains eligible for matching and
    # must not be reported as a status-gate failure in coverage diagnostics.
    market_start = str(row.get("marketStartTime") or "").strip()
    if parsed_status == "active" and market_start:
        return True, "accepted:scheduled_market"
    return False, f"unexpected_status:{'|'.join(labels) or 'EMPTY'}"


def _diagnostic_record(record):
    line = json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)
    print("WATCHLIST_DIAG", line)
    path = Path("logs/watchlist_diag.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def same_tournament_single_player_collisions(item, board):
    """Find same-tournament feed rows sharing exactly one watched player.

    This is a review signal only: it must never replace a match identity,
    trigger an alert, or authorize deletion of the original watchlist row.
    """
    wanted = (item["player1"], item["player2"])
    found = []
    for source in board:
        if not same_tournament_exact(item.get("tournament_name", ""), source.tournament_name):
            continue
        direct = (names_compatible(wanted[0], source.player1),
                  names_compatible(wanted[1], source.player2))
        reverse = (names_compatible(wanted[0], source.player2),
                   names_compatible(wanted[1], source.player1))
        shared = max(sum(direct), sum(reverse))
        if shared == 1:
            found.append({
                "event_id": source.source_event_id,
                "feed_player1": source.player1,
                "feed_player2": source.player2,
                "feed_status": source.status,
                "raw_score": source.raw_score,
                "event_name": (source.raw_payload or {}).get("eventName", ""),
                "market_start_time": (source.raw_payload or {}).get("marketStartTime", ""),
                "is_in_play": (source.raw_payload or {}).get("isInPlay"),
                "shared_watched_players": 1,
            })
    return found


def diagnose_watchlist(watchlist, board):
    """Trace every watchlist match; diagnostic only, no alert eligibility changes."""
    path = Path("logs/watchlist_diag.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    # Append-only: retain every poll snapshot for the full workflow run.
    start_iso = utc_now()
    created = os.environ.get("GITHUB_RUN_CREATED_AT", "")
    scheduled = ""
    if created:
        try:
            dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            scheduled = dt.replace(minute=(dt.minute // 5) * 5, second=0, microsecond=0).isoformat().replace("+00:00", "Z")
        except ValueError:
            pass
    actual = os.environ.get("GITHUB_RUN_STARTED_AT", "") or start_iso
    try:
        delay = (datetime.fromisoformat(actual.replace("Z", "+00:00")) -
                 datetime.fromisoformat(scheduled.replace("Z", "+00:00"))).total_seconds() if scheduled else None
    except ValueError:
        delay = None
    _diagnostic_record({"event":"RUN_START","run_id":os.environ.get("GITHUB_RUN_ID", ""),
                        "run_attempt":os.environ.get("GITHUB_RUN_ATTEMPT", ""),
                        "scheduled_at_estimate":scheduled,
                        "actual_started_at":actual,"script_started_at":start_iso,
                        "start_delay_sec":delay,"watchlist_count":len(watchlist),
                        "feed_count":len(board)})
    matched_total = 0
    for item in watchlist:
        p1, p2 = item["player1"], item["player2"]
        tournament = item.get("tournament_name", "")
        candidates = _candidate_rows(item, board)
        _diagnostic_record({"event":"FEED_FOUND","match":f"{p1} vs {p2}",
                            "pass":bool(candidates),"candidate_count":len(candidates)})
        candidate_details = []
        for source in candidates:
            raw = source.raw_payload or {}
            name_ok = pairs_exact(p1, p2, source.player1, source.player2)
            tournament_ok = same_tournament_exact(tournament, source.tournament_name)
            status_ok, status_reason = _raw_status_filter(raw, source.status)
            fail_reasons = []
            if not name_ok:
                fail_reasons.append("name_mismatch")
            if not status_ok:
                fail_reasons.append("status_rejected")
            if not tournament_ok:
                fail_reasons.append("filter_rejected")
            gates_pass = name_ok and tournament_ok and status_ok
            rule_evaluated = bool(gates_pass)
            rule_pass = is_deciding_set_started(source) if rule_evaluated else False
            _diagnostic_record({"event":"NAME_NORMALIZED","match":f"{p1} vs {p2}",
                                "event_id":source.source_event_id,"pass":name_ok,
                                "feed_players":[source.player1,source.player2]})
            _diagnostic_record({"event":"STATUS_ACCEPTED","match":f"{p1} vs {p2}",
                                "event_id":source.source_event_id,"pass":status_ok,
                                "reason":status_reason})
            _diagnostic_record({"event":"RULE_EVALUATED","match":f"{p1} vs {p2}",
                                "event_id":source.source_event_id,"evaluated":rule_evaluated,
                                "pass":rule_pass,"sets":source.sets,"raw_score":source.raw_score})
            candidate_details.append({
                "feed_player1":source.player1,"feed_player2":source.player2,
                "feed_tournament":source.tournament_name,
                "feed_status_internal":source.status,
                "raw_status_fields":{key:raw.get(key) for key in
                    ("isInPlay","status","matchStatus","eventStatus","marketStatus","state","score")
                    if key in raw},
                "status_filter_result":status_reason,
                "event_id":source.source_event_id,
                "name_normalized_pass":name_ok,
                "tournament_filter_pass":tournament_ok,
                "status_accepted_pass":status_ok,
                "rule_evaluated":rule_evaluated,"rule_pass":rule_pass,
                "sets":source.sets,"raw_score":source.raw_score,
                "fail_reasons":fail_reasons,"raw_row":raw
            })
        if not candidates:
            outcome = "FAIL_NOT_IN_FEED"
        elif any(not row["fail_reasons"] for row in candidate_details):
            outcome = "MATCHED"
            matched_total += 1
        else:
            outcome = "FAIL_GATES_REJECTED"
        exact_pair_present = any(
            same_tournament_exact(tournament, source.tournament_name)
            and pairs_exact(p1, p2, source.player1, source.player2)
            for source in board
        )
        if not exact_pair_present:
            collisions = same_tournament_single_player_collisions(item, board)
            _diagnostic_record({
                "event":"SOURCE_COVERAGE_GAP",
                "match":f"{p1} vs {p2}",
                "tournament":tournament,
                "exact_pair_present":False,
                "action":"KEEP_WATCHLIST_ROW_AND_WAIT_FOR_EXACT_PAIR",
                "same_tournament_single_player_collisions":collisions
            })
        _diagnostic_record({
            "event":"WATCHLIST_ITEM_RESULT","match":f"{p1} vs {p2}",
            "tournament":tournament,"outcome":outcome,
            "candidates":candidate_details,
            "fail_reasons":sorted({reason for candidate in candidate_details
                                   for reason in candidate["fail_reasons"]})
        })
    _diagnostic_record({"event":"DIAGNOSTIC_PASS_COMPLETE",
                        "matched_count":matched_total,"script_ended_at":utc_now()})


def diagnose_live_feed(board):
    """Record coverage and exact rule decisions for every match in the provider feed."""
    _diagnostic_record({
        "event": "FULL_FEED_SCAN",
        "feed_count": len(board),
        "watchlist_required": False,
        "timestamp_utc": utc_now(),
    })
    for source in board:
        eligible = is_deciding_set_started(source)
        late_recovery = is_deciding_set_in_progress(source) and not eligible
        _diagnostic_record({
            "event": "LIVE_FEED_MATCH",
            "event_id": source.source_event_id,
            "match": f"{source.player1} vs {source.player2}",
            "tournament": source.tournament_name,
            "status": source.status,
            "sets": source.sets,
            "raw_score": source.raw_score,
            "deciding_set_start": eligible,
            "late_recovery_eligible": late_recovery,
        })


def scan_once(dry_run=False, volume_monitor=None):
    # Skyfair247 is the sole deciding-set trigger; Odds-API.net supplies Betfair runner volume.
    board, state = fetch_live_board(), load_state()
    diagnose_live_feed(board)
    alerted = set(str(value) for value in state["deciding_set_alerted_event_ids"])
    active_alerts = state.setdefault("active_alerts", {})
    board_by_id = {source.event_key: source for source in board}
    eligible = [
        source for source in board
        if (is_deciding_set_started(source) or is_deciding_set_in_progress(source))
        and source.event_key not in alerted
    ]
    late_recovery_keys = {
        source.event_key for source in eligible
        if is_deciding_set_in_progress(source) and not is_deciding_set_started(source)
    }
    print("RESOURCE_A_LATE_DECIDING_SET_RECOVERY_PENDING", len(late_recovery_keys))
    print("RESOURCE_A_TRIGGER_RULE BO3_LIVE_SET_SCORE_1_1_AND_THIRD_SET_STARTED")
    print("RESOURCE_A_MONITORING_MODE FULL_SKYFAIR247_FEED")
    print("RESOURCE_A_LIVE_FEED_MATCHES", len(board))
    print("RESOURCE_A_DECIDING_SET_ALERTS_PENDING", len(eligible))

    delivery_failures = []

    def latest_message(source, finished=False, late_detection=False, include_volume=True):
        sets_text = f"{source.sets[0]}-{source.sets[1]}" if source.sets else "not supplied"
        score_text = source.raw_score or (", ".join(source.set_scores) if source.set_scores else "not supplied")
        volume_snapshot = None
        volume_reason = ""
        if not include_volume:
            volume_text = "PLAYER VOLUMES: CHECKING LIVE SNAPSHOT"
        else:
            if volume_monitor is not None:
                try:
                    volume_snapshot = volume_monitor.snapshot_for_match(
                        source.player1, source.player2, source.tournament_name
                    )
                    if volume_snapshot is None:
                        volume_reason = volume_monitor.last_error or (
                            "no unique fresh Odds-API.net Betfair Match Odds runner-volume market"
                        )
                        print("ODDS_API_NET_MATCH_VOLUME_UNAVAILABLE", source.event_key, volume_reason[:220])
                    else:
                        print("ODDS_API_NET_MATCH_VOLUME_AVAILABLE", source.event_key,
                              source.player1, volume_snapshot["player_a_volume"],
                              source.player2, volume_snapshot["player_b_volume"],
                              "TOTAL", volume_snapshot["total_match_volume"],
                              "CURRENCY", volume_snapshot.get("currency", "GBP"))
                except Exception as exc:
                    volume_reason = f"volume lookup failed: {type(exc).__name__}"
                    print("ODDS_API_NET_TENNIS_VOLUME_LOOKUP_FAILED", source.event_key, repr(exc))
            else:
                volume_reason = "Odds-API.net key unavailable or Betfair volume market not found"
            record = active_alerts.get(source.event_key, {})
            if volume_snapshot is not None:
                # Persist the last complete, provider-published runner totals before
                # the exchange closes the market. They remain the final record.
                record["last_volume_snapshot"] = {
                    "player_a": volume_snapshot.get("player_a") or source.player1,
                    "player_b": volume_snapshot.get("player_b") or source.player2,
                    "player_a_volume": float(volume_snapshot["player_a_volume"]),
                    "player_b_volume": float(volume_snapshot["player_b_volume"]),
                    "total_match_volume": float(volume_snapshot["total_match_volume"]),
                    "currency": str(volume_snapshot.get("currency") or "GBP").upper(),
                    "captured_at": volume_snapshot.get("captured_at", ""),
                    "provider": volume_snapshot.get("provider", "Odds-API.net Betfair runner traded volume"),
                }
                active_alerts[source.event_key] = record
            elif finished and isinstance(record.get("last_volume_snapshot"), dict):
                # A closed market may no longer return a fresh book. Do not replace
                # the last verified player names/volumes with UNAVAILABLE.
                volume_snapshot = record["last_volume_snapshot"]
                volume_text = (
                    "FINAL RECORDED PLAYER VOLUMES (last successful in-play snapshot)\n"
                    + format_volume_snapshot(volume_snapshot)
                )
            if not (finished and isinstance(record.get("last_volume_snapshot"), dict) and volume_reason):
                volume_text = format_volume_snapshot(volume_snapshot, reason=volume_reason)
        if finished:
            heading = "🎾 DECIDING SET COMPLETED"
        elif late_detection:
            heading = "🎾 DECIDING SET IN PROGRESS (LATE DETECTION)"
        else:
            heading = "🎾 DECIDING SET STARTED"
        return (f"{heading}\n"
                
                f"Sets: {sets_text}\nLive score: {score_text}\n\n"
                f"{volume_text}\n\nTournament: {source.tournament_name}\n"
                f"Last update: {datetime.now(ZoneInfo('Asia/Kolkata')).strftime('%d %b %Y, %I:%M:%S %p IST')}")

    # First deciding-set notification: send once and persist its Telegram message id.
    for source in eligible:
        is_late_detection = source.event_key in late_recovery_keys
        # Deliver the Skyfair trigger immediately; volume lookup must never delay the deciding-set alert.
        message = latest_message(source, late_detection=is_late_detection, include_volume=False)
        if dry_run:
            print("DRY_RUN_DECIDING_SET_ALERT", message.replace("\n", " | "))
            continue
        try:
            message_id = telegram_send(message)
        except TelegramDeliveryUnknown as exc:
            alerted.add(source.event_key)
            state["deciding_set_alerted_event_ids"] = sorted(alerted)
            active_alerts[source.event_key] = {
                "message_id": None, "last_update_epoch": time.time(),
                "finished": False, "delivery_unknown": True,
                "late_detection": is_late_detection,
            }
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            STATE_PATH.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            print("TELEGRAM_DELIVERY_UNKNOWN_SUPPRESSED_FROM_RESEND", source.event_key, repr(exc))
            delivery_failures.append(f"{source.event_key}: delivery outcome uncertain ({type(exc).__name__})")
            continue
        except Exception as exc:
            print("TELEGRAM_SEND_REJECTED", source.event_key, repr(exc))
            delivery_failures.append(f"{source.event_key}: Telegram rejected send ({type(exc).__name__}: {exc})")
            continue
        alerted.add(source.event_key)
        state["deciding_set_alerted_event_ids"] = sorted(alerted)
        active_alerts[source.event_key] = {
            "message_id": message_id if isinstance(message_id, int) else None,
            "last_update_epoch": time.time(),
            "finished": False,
            "delivery_unknown": False,
            "late_detection": is_late_detection,
        }
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        print("TELEGRAM_SENT_DECIDING_SET", source.event_key,
              "message_id_saved", isinstance(message_id, int))
        # Fetch the first volume snapshot only after Telegram accepted the alert.
        # This keeps slow provider discovery/403 responses from delaying the trigger.
        if isinstance(message_id, int):
            volume_message = latest_message(source, late_detection=is_late_detection, include_volume=True)
            if telegram_edit(message_id, volume_message):
                active_alerts[source.event_key]["last_update_epoch"] = time.time()
                active_alerts[source.event_key]["last_attempt_epoch"] = active_alerts[source.event_key]["last_update_epoch"]
                STATE_PATH.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
                print("TELEGRAM_INITIAL_VOLUME_SNAPSHOT_EDITED", source.event_key)
            else:
                print("TELEGRAM_INITIAL_VOLUME_SNAPSHOT_EDIT_FAILED", source.event_key)
                delivery_failures.append(f"{source.event_key}: initial volume snapshot edit failed")

    # Refresh the same Telegram message every configured interval, then make a
    # final edit only when Skyfair explicitly marks the match finished.
    try:
        update_seconds = max(30, int(os.environ.get("VOLUME_UPDATE_SECONDS", "120")))
    except ValueError:
        update_seconds = 120
    now = time.time()
    for event_key, record in list(active_alerts.items()):
        if not isinstance(record, dict) or record.get("finished"):
            continue
        message_id = record.get("message_id")
        source = board_by_id.get(event_key)
        if source is None:
            # Absence from one Skyfair snapshot is not proof of completion.
            # Preserve the active record and expose its age for later reconciliation.
            first_missing = record.setdefault("source_missing_since_epoch", now)
            record["source_missing_observations"] = int(record.get("source_missing_observations", 0)) + 1
            print("RESOURCE_A_ACTIVE_ALERT_SOURCE_MISSING", event_key,
                  "observations", record["source_missing_observations"],
                  "missing_seconds", int(max(0, now - float(first_missing))))
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            STATE_PATH.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            continue
        if "source_missing_since_epoch" in record:
            record.pop("source_missing_since_epoch", None)
            record.pop("source_missing_observations", None)
            print("RESOURCE_A_ACTIVE_ALERT_SOURCE_RETURNED", event_key)
        if is_best_of_five_tournament(source.tournament_name):
            correction = (
                "⛔ ALERT CORRECTION — NOT A BO3 DECIDING SET\\n"
                "This tournament uses best-of-five sets. The third set is not the deciding set.\\n"
                "BO3 deciding-set tracking has been stopped.\\n\\n"
                f"Tournament: {source.tournament_name}"
            )
            if dry_run:
                print("DRY_RUN_INVALID_FORMAT_ALERT_SUPPRESSED", event_key, correction.replace("\\n", " | "))
                continue
            if isinstance(message_id, int):
                record["last_attempt_epoch"] = now
                if telegram_edit(message_id, correction):
                    record["finished"] = True
                    record["invalid_format"] = True
                    record["last_update_epoch"] = now
                    print("TELEGRAM_INVALID_FORMAT_ALERT_CORRECTED_AND_STOPPED", event_key)
                else:
                    print("TELEGRAM_INVALID_FORMAT_ALERT_CORRECTION_RETRY", event_key)
                    delivery_failures.append(f"{event_key}: could not correct existing best-of-five alert")
            else:
                record["finished"] = True
                record["invalid_format"] = True
                print("INVALID_FORMAT_ALERT_TRACKING_STOPPED_NO_MESSAGE_ID", event_key)
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            STATE_PATH.write_text(json.dumps(state, indent=2) + "\\n", encoding="utf-8")
            continue
        if not isinstance(message_id, int):
            continue
        finished = source.status == "finished"
        last_update = float(record.get("last_update_epoch") or now)
        last_attempt_raw = record.get("last_attempt_epoch")
        if last_attempt_raw is not None:
            if now - float(last_attempt_raw) < update_seconds:
                continue
        elif not finished and now - last_update < update_seconds:
            continue
        message = latest_message(
            source, finished=finished,
            late_detection=bool(record.get("late_detection", False)),
        )
        if dry_run:
            print("DRY_RUN_TELEGRAM_MESSAGE_EDIT", event_key, message.replace("\n", " | "))
            continue
        record["last_attempt_epoch"] = now
        if telegram_edit(message_id, message):
            record["last_update_epoch"] = now
            record["finished"] = finished
            record["last_status"] = source.status
            if finished:
                print("TELEGRAM_FINAL_MATCH_UPDATE_SENT", event_key)
            else:
                print("TELEGRAM_LIVE_SCORE_AND_VOLUME_UPDATE_SENT", event_key, "score", source.raw_score or "not supplied")
        else:
            print("TELEGRAM_MESSAGE_EDIT_RETRY_SCHEDULED", event_key)
            delivery_failures.append(f"{event_key}: Telegram message edit failed")
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    if delivery_failures:
        print("TELEGRAM_DELIVERY_FAILURE_SUMMARY", json.dumps(delivery_failures, ensure_ascii=False))
        raise RuntimeError(
            f"{len(delivery_failures)} Telegram delivery/edit operation(s) failed or had uncertain outcomes; "
            "see TELEGRAM_DELIVERY_FAILURE_SUMMARY above."
        )
    # Count both opening alerts and explicitly labelled late-recovery alerts.
    return len(eligible)


def main():
    global RUN_STARTED_MONOTONIC
    RUN_STARTED_MONOTONIC = time.monotonic()
    script_started = utc_now()
    log_run_timing("STARTED", script_started)
    dry_run = "--dry-run" in sys.argv
    once = "--once" in sys.argv or dry_run
    poll_seconds = int(os.environ.get("POLL_SECONDS", "280" if not once else "0"))
    if once:
        poll_seconds = 0
    interval = max(5, int(os.environ.get("POLL_INTERVAL_SECONDS", "5")))
    deadline = time.monotonic() + poll_seconds
    total = 0
    # Odds-API.net supplies Betfair runner-level traded volume; Skyfair247 remains the trigger.
    odds_api_key = os.environ.get("ODDS_API_KEY", "").strip()
    volume_monitor = OddsApiTennisVolumeMonitor(odds_api_key) if odds_api_key else None
    if volume_monitor is None:
        print("ODDS_API_NET_TENNIS_VOLUME_DISABLED missing_ODDS_API_KEY; Skyfair alerts remain enabled")
    else:
        print("ODDS_API_NET_TENNIS_VOLUME_MODE BETFAIR_RUNNER_TRADED_VOLUME")
    try:
        while True:
            try:
                total += scan_once(dry_run=dry_run, volume_monitor=volume_monitor)
            except SkyfairFetchError as exc:
                print("RESOURCE_A_FEED_FETCH_FAILED_THIS_POLL", str(exc))
            if time.monotonic() >= deadline:
                break
            time.sleep(min(interval, max(0, deadline - time.monotonic())))
        print("RESOURCE_A_MONITOR_COMPLETE", total)
    finally:

        ended_at = utc_now()
        if Path("logs/watchlist_diag.jsonl").exists():
            _diagnostic_record({"event":"RUN_END","script_ended_at":ended_at,
                                "duration_sec":round(time.monotonic() - RUN_STARTED_MONOTONIC, 3)})
        log_run_timing("ENDED", script_started)


if __name__ == "__main__":
    main()
