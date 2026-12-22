"""Skyfair247 live tennis feed adapter plus strict snapshot parser."""
from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime, date
from zoneinfo import ZoneInfo
import hashlib
import json
import re
import urllib.request
import urllib.error
import time
from pathlib import Path
from match_identity import normalize_tournament, pair_key

SKYFAIR_FEED = Path("skyfair_board.txt")
SKYFAIR_LIVE_URL = "https://sky.api247.live/api8/getskyfairallevents/2"
VALID_STATUSES = {
    "active": "active", "scheduled": "active", "upcoming": "active",
    "live": "live", "in_play": "live", "in-play": "live",
    "deciding": "deciding_set", "deciding_set": "deciding_set",
    "finished": "finished", "settled": "finished", "completed": "finished",
    "ended": "finished", "ft": "finished",
}
SET_PAIR_RE = re.compile(r"^(\d+)\s*-\s*(\d+)$")
LIVE_SCORE_RE = re.compile(r"^\s*\((\d+)\)\s*(\d+)\s*-\s*(\d+)\s*\((\d+)\)\s*$")

@dataclass(frozen=True)
class SkyfairMatch:
    player1: str
    player2: str
    status: str
    sets: tuple[int, int] | None
    set_scores: tuple[str, ...]
    tournament_name: str
    event_key: str
    raw_score: str = ""
    source_event_id: str = ""
    raw_payload: dict = field(default_factory=dict)

def _parse_sets_tuple(raw_sets):
    raw = str(raw_sets or "").strip()
    if not raw:
        return None
    match = SET_PAIR_RE.fullmatch(raw)
    if not match:
        raise ValueError(f"Invalid sets value {raw!r}; expected '1-1'.")
    values = tuple(map(int, match.groups()))
    if max(values) > 2:
        raise ValueError(f"Invalid best-of-three set count {raw!r}.")
    return values

def _parse_set_scores(raw_scores):
    raw = str(raw_scores or "").strip()
    if not raw:
        return ()
    items = [part.strip() for part in raw.replace("|", ",").split(",")]
    if any(not item for item in items):
        raise ValueError(f"Invalid empty set score in {raw!r}.")
    normalized = []
    for item in items:
        match = SET_PAIR_RE.fullmatch(item)
        if not match:
            raise ValueError(f"Invalid set score {item!r}; expected '6-4'.")
        normalized.append(f"{int(match.group(1))}-{int(match.group(2))}")
    if len(normalized) > 3:
        raise ValueError("Best-of-three snapshot cannot contain more than three set scores.")
    return tuple(normalized)

def _stable_event_key(tournament, p1, p2):
    pair = pair_key(p1, p2)
    if pair is None:
        raise ValueError("Invalid or identical player names.")
    identity = "|".join(("skyfair247", normalize_tournament(tournament), *pair))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()

def parse_skyfair_lines(lines):
    """Parse local fallback rows: P1 | P2 | status | sets | set scores | tournament."""
    matches, seen = [], set()
    for line_number, raw in enumerate(lines, start=1):
        line = str(raw).strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) not in (2, 3, 4, 5, 6) or not parts[0] or not parts[1]:
            raise ValueError(f"Invalid skyfair_board.txt row {line_number}: expected six-column snapshot format.")
        p1, p2 = parts[:2]
        if pair_key(p1, p2) is None:
            raise ValueError(f"Invalid player pair on skyfair_board.txt row {line_number}.")
        raw_status = parts[2].lower() if len(parts) >= 3 else ""
        status = VALID_STATUSES.get(raw_status or "active")
        if status is None:
            raise ValueError(f"Unknown status {raw_status!r} on skyfair_board.txt row {line_number}.")
        sets = _parse_sets_tuple(parts[3]) if len(parts) >= 4 else None
        set_scores = _parse_set_scores(parts[4]) if len(parts) >= 5 else ()
        tournament = parts[5].strip() if len(parts) >= 6 else ""
        if not tournament:
            raise ValueError(f"Missing tournament on skyfair_board.txt row {line_number}.")
        if sets is not None and set_scores and len(set_scores) < sum(sets):
            raise ValueError(f"Set-score count conflicts with sets value on row {line_number}.")
        key = _stable_event_key(tournament, p1, p2)
        if key in seen:
            raise ValueError(f"Duplicate tournament/player pair on skyfair_board.txt row {line_number}.")
        seen.add(key)
        matches.append(SkyfairMatch(p1, p2, status, sets, set_scores, tournament, key))
    return matches

def _current_board_date():
    """Skyfair's displayed market times are aligned to the India board date."""
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def parse_live_rows(rows):
    """Convert Skyfair's public tennisData rows. Unknown score formats fail closed."""
    if not isinstance(rows, list):
        raise ValueError("Skyfair live tennis payload must be a list.")
    matches, seen = [], set()
    pair_counts = {}
    for candidate in rows:
        if isinstance(candidate, dict):
            candidate_pair = pair_key(str(candidate.get("runnerName1") or "").strip(), str(candidate.get("runnerName2") or "").strip())
            if candidate_pair:
                pair_counts[candidate_pair] = pair_counts.get(candidate_pair, 0) + 1
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            print("SKYFAIR_RAW_ROW_DIAG", json.dumps({
                "row_index": index, "outcome": "SKIPPED_NON_OBJECT",
                "row_type": type(row).__name__,
            }, sort_keys=True))
            continue
        p1 = str(row.get("runnerName1") or "").strip()
        p2 = str(row.get("runnerName2") or "").strip()
        tournament = str(row.get("CompetionName") or "").strip()
        exact_pair = pair_key(p1, p2)
        source_event_id = str(row.get("eventId") or "").strip()
        source_is_live = str(row.get("isInPlay") or "").strip().lower() in {"1", "true", "yes"}
        explicit_status_values = (
            row.get("status"), row.get("matchStatus"), row.get("eventStatus"),
            row.get("marketStatus"), row.get("state")
        )
        explicit_status_labels = {
            str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
            for value in explicit_status_values if str(value or "").strip()
        }
        confirmed_live_status = bool(explicit_status_labels & {
            "LIVE", "IN_PLAY", "INPLAY", "SET_1", "SET_2", "SET_3",
            "DECIDING", "DECIDING_SET"
        })
        # eventId + a unique, valid player pair is sufficient to retain a
        # feed row even when Skyfair omits CompetionName. This is event
        # identity only; it does NOT establish tournament format or live state.
        missing_tournament_is_safe = bool(
            not tournament and source_event_id and exact_pair
            and pair_counts.get(exact_pair) == 1
        )
        identity_problem = (
            "MISSING_PLAYER_1" if not p1 else
            "MISSING_PLAYER_2" if not p2 else
            "INVALID_PLAYER_PAIR" if exact_pair is None else
            "MISSING_TOURNAMENT" if not tournament and not missing_tournament_is_safe else None
        )
        market_flag_names = (
            "hasSportsBookMarkets", "hasBookMakerMarkets", "hasFancyBetMarkets",
            "hasInPlayBookMakerMarkets", "hasInPlayFancyBetMarkets",
        )
        market_flags_present = [name for name in market_flag_names if name in row]
        market_flags_true = [
            name for name in market_flags_present
            if str(row.get(name)).strip().lower() in ("1", "true", "yes")
        ]
        diag = {
            "row_index": index,
            "event_id": str(row.get("eventId") or ""),
            "player1": p1, "player2": p2, "tournament": tournament,
            "is_in_play": row.get("isInPlay"),
            "status": row.get("status"), "match_status": row.get("matchStatus"),
            "event_status": row.get("eventStatus"),
            "market_status": row.get("marketStatus"), "state": row.get("state"),
            "score": str(row.get("score") or ""),
            "market_flags_present": market_flags_present,
            "market_flags_true": market_flags_true,
            # Capture score-related scalar fields to verify the feed schema before
            # introducing any alternate score-field mapping.
            "score_related_fields": {
                str(key): value for key, value in row.items()
                if re.search(r"(score|set|game|point)", str(key), re.IGNORECASE)
                and isinstance(value, (str, int, float, bool))
            },
            "raw_keys": sorted(str(key) for key in row.keys()),
            "outcome": "SKIPPED_IDENTITY" if identity_problem else "IDENTITY_ACCEPTED",
            "reason": identity_problem,
            "identity_fallback": "EXACT_UNIQUE_PLAYER_PAIR_AND_EVENT_ID" if missing_tournament_is_safe else None,
        }
        print("SKYFAIR_RAW_ROW_DIAG", json.dumps(diag, ensure_ascii=False, sort_keys=True, default=str))
        if identity_problem:
            continue
        # Market visibility is diagnostic only. The all-events endpoint can
        # contain valid current-board tennis fixtures before markets are exposed.
        # Do not drop a valid match solely because all market flags are false;
        # this count tracks tennis events, not only currently marketable events.
        raw_score = str(row.get("score") or "").strip()
        score_match = LIVE_SCORE_RE.fullmatch(raw_score)
        sets = None
        if score_match:
            sets = (int(score_match.group(1)), int(score_match.group(4)))
            if max(sets) > 2:
                sets = None
        in_play_value = row.get("isInPlay")
        in_play = str(in_play_value).strip().lower() in ("1", "true", "yes")
        status_values = (row.get("status"), row.get("matchStatus"), row.get("eventStatus"),
                         row.get("marketStatus"), row.get("state"))
        status_labels = {
            str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
            for value in status_values if str(value or "").strip()
        }
        live_labels = status_labels & {
            "LIVE", "IN_PLAY", "INPLAY", "SET_1", "SET_2",
            "SET_3", "DECIDING", "DECIDING_SET", "INPLAY"
        }
        explicit_set_three = bool(status_labels & {"SET_3", "DECIDING", "DECIDING_SET"})
        # A non-zero current-game score is live evidence even when Skyfair's
        # isInPlay flag briefly lags behind the displayed scoreboard.
        score_progress = bool(score_match and (
            int(score_match.group(2)) > 0 or int(score_match.group(3)) > 0
        ))
        # Skyfair also sets isInPlay for markets that are merely about to start.
        # Keep a blank-score "Starting in..." fixture active, not live.
        live_signal = bool(live_labels) or (in_play and bool(score_match)) or score_progress
        terminal_score = bool(score_match and sets in ((2, 0), (0, 2), (2, 1), (1, 2)))

        # The all-events endpoint also contains next-day fixtures that are not
        # on the current Live & Upcoming board. Keep current India-board-day
        # fixtures, plus genuinely live/finished score rows across date rollover.
        raw_start = str(row.get("marketStartTime") or "").strip()
        try:
            start_date = datetime.strptime(raw_start, "%Y-%m-%d %H:%M").date() if raw_start else None
        except ValueError:
            start_date = None
        if start_date is not None and start_date != _current_board_date() and not live_signal:
            print("SKYFAIR_RAW_ROW_DIAG", json.dumps({
                **diag, "outcome": "SKIPPED_OUTSIDE_CURRENT_BOARD_DAY",
                "reason": "market_start_date_not_current_board_day",
                "market_start_time": raw_start,
            }, ensure_ascii=False, sort_keys=True, default=str))
            continue

        status = ("finished" if terminal_score and not in_play and not live_labels
                  else "deciding_set" if explicit_set_three and sets == (1, 1)
                  else "live" if live_signal
                  else "finished" if terminal_score
                  else "active")
        # Prefer the provider's event ID for alert identity. Player/tournament
        # labels can be reformatted during a live event; using those labels as
        # the primary key could otherwise cause a second Telegram alert.
        key = (f"skyfair247:event:{source_event_id}" if source_event_id
               else _stable_event_key(tournament, p1, p2))
        if key in seen:
            raise ValueError(f"Duplicate Skyfair live event identity at row {index}.")
        seen.add(key)
        matches.append(SkyfairMatch(
            p1, p2, status, sets, (), tournament, key,
            raw_score=raw_score, source_event_id=source_event_id, raw_payload=dict(row)
        ))
    return matches

class SkyfairFetchError(RuntimeError):
    """The live feed could not be retrieved after bounded transient retries."""


def fetch_live_board(timeout=20, retries=3, base_delay=1):
    """Fetch the live feed with bounded retry/backoff; never use stale snapshots."""
    # The dashboard can advance while an intermediary still serves a cached
    # copy of the all-events response. A unique query string plus no-cache/
    # no-store headers forces a fresh request for every polling pass.
    cache_buster = time.time_ns()
    request_url = f"{SKYFAIR_LIVE_URL}?_={cache_buster}"
    request = urllib.request.Request(
        request_url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://skyfair247.live",
            "Referer": "https://skyfair247.live/in-play",
            "Cache-Control": "no-cache, no-store, max-age=0",
            "Pragma": "no-cache",
        },
    )
    print("SKYFAIR_FEED_REQUEST_CACHE_BUSTER", cache_buster)
    payload = None
    last_error = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.load(response)
            break
        except urllib.error.HTTPError as exc:
            if exc.code not in (408, 425, 429) and exc.code < 500:
                raise SkyfairFetchError(
                    f"Skyfair live feed returned non-retryable HTTP {exc.code}; next poll will retry."
                ) from exc
            last_error = exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            last_error = exc
        if attempt < retries:
            delay = base_delay * (2 ** attempt)
            print("SKYFAIR_FEED_RETRY", attempt + 1, "of", retries, "after", type(last_error).__name__)
            time.sleep(delay)
    else:
        raise SkyfairFetchError(
            f"Skyfair live feed unavailable after {retries + 1} attempts: {last_error}"
        ) from last_error

    if not isinstance(payload, dict) or not isinstance(payload.get("2"), list):
        raise SkyfairFetchError("Skyfair live API returned an unknown payload; refusing stale or guessed data.")
    try:
        return parse_live_rows(payload["2"])
    except (TypeError, ValueError) as exc:
        raise SkyfairFetchError(f"Skyfair live API rows could not be parsed safely: {exc}") from exc

def fetch_board(feed_path=SKYFAIR_FEED, wanted_pairs=None, include_tournament_history=False):
    """Read only the supplied local snapshot. Missing input is a hard error."""
    feed_path = Path(feed_path)
    if not feed_path.is_file():
        raise FileNotFoundError(f"{feed_path} is missing; refusing to treat it as an empty/finished board.")
    matches = parse_skyfair_lines(feed_path.read_text(encoding="utf-8").splitlines())
    if wanted_pairs is None:
        return matches
    return [m for m in matches if pair_key(m.player1, m.player2) in wanted_pairs]

def _score_has_progress(score):
    """True only when at least one game has been recorded in the deciding set."""
    match = SET_PAIR_RE.fullmatch(str(score or "").strip())
    return bool(match and (int(match.group(1)) > 0 or int(match.group(2)) > 0))

def is_best_of_five_tournament(tournament_name):
    """Return True for known best-of-five events that must never trigger BO3 alerts.

    The Skyfair row schema does not publish match format. The 2026 Next Gen ATP
    Finals is explicitly best-of-five, so its third set is not a deciding set.
    Keep this conservative tournament-format gate separate from score parsing.
    """
    normalized = normalize_tournament(str(tournament_name or ""))
    return "next gen" in normalized and "finals" in normalized


def is_deciding_set_started(match):
    """Alert only on the first live snapshot at the opening of set three.

    A 1-1 set count alone is not enough. The current third-set game score
    must be exactly 0-0; later scores such as 1-0 or 4-0 are deliberately
    rejected so a missed opening snapshot cannot create a late alert.
    """
    # Missing tournament identity is acceptable for feed visibility, but
    # never for an alert: without the competition we cannot verify BO3 format.
    if not str(match.tournament_name or "").strip():
        return False
    if is_best_of_five_tournament(match.tournament_name):
        return False
    if match.sets != (1, 1) or match.status not in {"live", "deciding_set"}:
        return False

    live_score = LIVE_SCORE_RE.fullmatch(str(match.raw_score or ""))
    if live_score:
        return int(live_score.group(2)) == 0 and int(live_score.group(3)) == 0

    if len(match.set_scores) >= 3:
        score = SET_PAIR_RE.fullmatch(match.set_scores[2])
        return bool(score and int(score.group(1)) == 0 and int(score.group(2)) == 0)

    return False

def is_deciding_set_in_progress(match):
    """True for a live third set after 0-0, used only for labelled recovery."""
    # Unknown competition identity must never qualify for a BO3 recovery alert.
    if not str(match.tournament_name or "").strip():
        return False
    if is_best_of_five_tournament(match.tournament_name):
        return False
    if match.sets != (1, 1) or match.status not in {"live", "deciding_set"}:
        return False
    live_score = LIVE_SCORE_RE.fullmatch(str(match.raw_score or ""))
    if live_score:
        return _score_has_progress(f"{live_score.group(2)}-{live_score.group(3)}")
    return len(match.set_scores) >= 3 and _score_has_progress(match.set_scores[2])


def is_confirmed_finished(match):
    return match.status == "finished"
