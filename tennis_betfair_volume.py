"""Read native Betfair Match Odds runner matched volume for Skyfair alerts.

Skyfair247 remains the sole deciding-set trigger. This adapter reads only the
provider's explicit runner-level `matched` field; it never treats available
BACK/LAY offers as matched volume or derives directional side totals.
"""
from __future__ import annotations

import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

from match_identity import names_compatible, normalize_name, normalize_tournament

LIVEMAP_URL = "https://betfair-odds.com/betfair/v1/livemap"
MAX_CACHED_BOARD_AGE_SECONDS = 15.0


def _norm(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def _zero_handicap(value: Any) -> bool:
    try:
        return float(value if value is not None else 0) == 0.0
    except (TypeError, ValueError):
        return False


def _valid_money(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) >= 0
    )


def _tournament_circuit(value: Any) -> str | None:
    """Identify only explicit ATP/WTA circuit labels; do not infer from city names."""
    tokens = set(normalize_tournament(value).split())
    if "wta" in tokens:
        return "wta"
    if "atp" in tokens or "challenger" in tokens:
        return "atp"
    return None


def _tournament_conflicts(requested: Any, provider: Any) -> bool:
    """Reject a clear men's/women's tour contradiction; unknown labels remain neutral."""
    left = _tournament_circuit(requested)
    right = _tournament_circuit(provider)
    return left is not None and right is not None and left != right


def _provider_name_matches(requested: Any, provider: Any) -> bool:
    """Match full names across vendor ordering and safe initial abbreviations.

    Exact normalized names, explicit aliases, and complete token-order reversals
    are accepted. A single first-name initial is accepted only when every other
    name token matches exactly. Surname-only, prefix, fuzzy, and multi-initial
    matches are rejected. Pair-level mapping below still rejects ambiguity.
    """
    wanted = normalize_name(requested).split()
    source = normalize_name(provider).split()
    if not wanted or not source:
        return False
    if wanted == source or sorted(wanted) == sorted(source):
        return True
    if len(wanted) != len(source):
        return False

    def one_initial_matches(short_tokens: list[str], full_tokens: list[str]) -> bool:
        initial_positions = [i for i, token in enumerate(short_tokens) if len(token) == 1]
        if len(initial_positions) != 1:
            return False
        initial_index = initial_positions[0]
        initial = short_tokens[initial_index]
        remaining_short = short_tokens[:initial_index] + short_tokens[initial_index + 1:]
        for full_index, full_token in enumerate(full_tokens):
            if len(full_token) <= 1 or not full_token.startswith(initial):
                continue
            remaining_full = full_tokens[:full_index] + full_tokens[full_index + 1:]
            if sorted(remaining_short) == sorted(remaining_full):
                return True
        return False

    return one_initial_matches(wanted, source) or one_initial_matches(source, wanted)


class BetfairTennisVolumeMonitor:
    """Continuously refresh Betfair's live tennis board over REST."""

    def __init__(self, api_key: str, *, timeout_seconds: float = 15.0):
        if not api_key or not api_key.strip():
            raise ValueError("A Betfair live-data provider API key is required.")
        self.api_key = api_key.strip()
        self.timeout_seconds = timeout_seconds
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._initial_refresh_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_error = ""
        self._last_meta: dict[str, Any] = {}
        self._live_map: dict[str, Any] | None = None
        self._fetched_at_monotonic = 0.0

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    @property
    def last_meta(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._last_meta)

    def _fetch_live_tennis_board(self) -> dict[str, Any]:
        query = urllib.parse.urlencode({"feed": "live", "sports": "tennis"})
        request = urllib.request.Request(
            f"{LIVEMAP_URL}?{query}",
            headers={
                "x-portal-apikey": self.api_key,
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # Never include request headers or the API key in diagnostics.
            raise RuntimeError(f"Betfair live-data REST returned HTTP {exc.code}.") from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"Betfair live-data REST request failed: {type(exc).__name__}."
            ) from exc

        if not isinstance(payload, dict):
            raise RuntimeError("Betfair live-data REST returned an invalid response.")
        meta = payload.get("meta") or {}
        if not isinstance(meta, dict):
            raise RuntimeError("Betfair live-data response has invalid freshness metadata.")

        age_ms = meta.get("age_ms")
        safe_meta = {
            "feed": meta.get("feed"),
            "stale": meta.get("stale"),
            "age_ms": age_ms,
            "event_count": meta.get("event_count"),
            "receivedAt": meta.get("receivedAt"),
        }
        with self._lock:
            self._last_meta = safe_meta

        if meta.get("stale") is True:
            raise RuntimeError("Betfair live tennis feed is marked stale.")
        if not isinstance(age_ms, (int, float)) or isinstance(age_ms, bool) or age_ms < 0:
            raise RuntimeError("Betfair live-data response did not provide valid age_ms freshness.")
        live_map = payload.get("liveMap")
        if not isinstance(live_map, dict):
            raise RuntimeError("Betfair live-data response did not contain a liveMap.")
        return live_map


    def _fetch_fallback_live_board(self, url: str) -> dict[str, Any] | None:
        """Read another Betfair live-board endpoint; None means request/schema failure."""
        request = urllib.request.Request(
            url,
            headers={
                "x-portal-apikey": self.api_key,
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                return None
            meta = payload.get("meta") or {}
            if not isinstance(meta, dict):
                return None
            age_ms = meta.get("age_ms")
            if (
                meta.get("stale") is True
                or not isinstance(age_ms, (int, float))
                or isinstance(age_ms, bool)
                or age_ms < 0
            ):
                return None
            board = payload.get("liveMap")
            if not isinstance(board, dict):
                return None
            with self._lock:
                self._last_meta = {
                    "feed": meta.get("feed"), "stale": meta.get("stale"),
                    "age_ms": age_ms, "event_count": meta.get("event_count"),
                    "receivedAt": meta.get("receivedAt"),
                    "endpoint": urllib.parse.urlparse(url).path,
                }
            return board
        except Exception as exc:
            status = getattr(exc, "code", None)
            print("BETFAIR_TENNIS_FALLBACK_FAILED", status or type(exc).__name__)
            return None

    def _has_exact_match_odds_pair(
        self, live_map: dict[str, Any], player_a: str, player_b: str
    ) -> bool:
        for event in live_map.values():
            if not isinstance(event, dict) or _norm(event.get("sport")) != "tennis":
                continue
            team1, team2 = event.get("team1"), event.get("team2")
            if not (
                (_provider_name_matches(player_a, team1) and _provider_name_matches(player_b, team2))
                or (_provider_name_matches(player_a, team2) and _provider_name_matches(player_b, team1))
            ):
                continue
            for row in event.get("markets") or []:
                if not isinstance(row, dict):
                    continue
                market_type = str(row.get("marketType") or "").strip().upper()
                market_name = _norm(row.get("name"))
                if (
                    (market_type == "MATCH_ODDS" or (not market_type and market_name == "match odds"))
                    and _zero_handicap(row.get("handicap", 0))
                ):
                    return True
        return False

    def refresh(self) -> bool:
        """Refresh and atomically replace the board; discard stale data on failure."""
        try:
            live_map = self._fetch_live_tennis_board()
        except Exception as primary_exc:
            # A 403/404 on the sport-filtered URL must not disable the whole
            # Betfair volume adapter. Retry Betfair's two documented live-board
            # views before marking the source unavailable.
            live_map = None
            fallback_urls = (
                "https://betfair-odds.com/betfair/v1/livemap?feed=live",
                "https://betfair-odds.com/betfair/live/v1/livemap?feed=live",
            )
            for fallback_url in fallback_urls:
                fallback_map = self._fetch_fallback_live_board(fallback_url)
                if fallback_map is not None:
                    live_map = fallback_map
                    print("BETFAIR_TENNIS_PRIMARY_ENDPOINT_FALLBACK_OK",
                          urllib.parse.urlparse(fallback_url).path,
                          "events", len(fallback_map))
                    break
            if live_map is None:
                with self._lock:
                    self._live_map = None
                    self._fetched_at_monotonic = 0.0
                    self._last_error = str(primary_exc)
                print("BETFAIR_TENNIS_VOLUME_REFRESH_FAILED",
                      type(primary_exc).__name__, str(primary_exc)[:180])
                return False

        with self._lock:
            self._live_map = live_map
            self._fetched_at_monotonic = time.monotonic()
            self._last_error = ""
        print("BETFAIR_TENNIS_VOLUME_REFRESH", json.dumps(self.last_meta, sort_keys=True))
        return True

    def start(self, *, interval_seconds: float = 5.0) -> None:
        """Refresh in the background so provider latency never delays Skyfair polling."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._refresh_loop,
            args=(max(1.0, float(interval_seconds)),),
            name="tennis-betfair-rest-refresh",
            daemon=True,
        )
        self._thread.start()

    def _refresh_loop(self, interval_seconds: float) -> None:
        # Fetch immediately on startup, then keep the in-memory live board fresh.
        # This runs in a daemon thread so Skyfair trigger polling is never blocked.
        while not self._stop_event.is_set():
            self.refresh()
            self._initial_refresh_event.set()
            if self._stop_event.wait(interval_seconds):
                break

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def snapshot_for_match(
        self, player_a: str, player_b: str, tournament: str
    ) -> dict[str, Any] | None:
        """Return one exact, fresh Match Odds snapshot with runner matched totals."""
        with self._lock:
            live_map = self._live_map
            fetched_at = self._fetched_at_monotonic
            meta = dict(self._last_meta)

        # The first volume lookup occurs only after Telegram has accepted the
        # deciding-set alert. If the background fetch is still running, wait
        # briefly for that first result instead of immediately publishing a
        # misleading UNAVAILABLE snapshot.
        if live_map is None and self._thread and self._thread.is_alive():
            self._initial_refresh_event.wait(timeout=self.timeout_seconds + 1.0)

        with self._lock:
            live_map = self._live_map
            fetched_at = self._fetched_at_monotonic
            meta = dict(self._last_meta)
            if live_map is None:
                self._last_error = self._last_error or "Betfair live tennis board has not been loaded."
                return None
            cache_age = time.monotonic() - fetched_at
            if cache_age > MAX_CACHED_BOARD_AGE_SECONDS:
                self._last_error = f"Betfair tennis board cache is stale ({cache_age:.1f} seconds old)."
                return None


        # The filtered board can omit an event when the provider's sport tag or
        # board partition is inconsistent. Retry Betfair itself through its
        # unfiltered standard and dedicated live endpoints before declaring a miss.
        live_map = dict(live_map)
        if not self._has_exact_match_odds_pair(live_map, player_a, player_b):
            fallback_urls = (
                "https://betfair-odds.com/betfair/v1/livemap?feed=live",
                "https://betfair-odds.com/betfair/live/v1/livemap?feed=live",
            )
            for fallback_url in fallback_urls:
                extra = self._fetch_fallback_live_board(fallback_url) or {}
                for event_id, event in extra.items():
                    live_map.setdefault(str(event_id), event)
                if self._has_exact_match_odds_pair(live_map, player_a, player_b):
                    print("BETFAIR_TENNIS_FALLBACK_MATCH_FOUND", fallback_url.split("/")[4])
                    break

        matches: list[dict[str, Any]] = []
        missing_runner_volume = False
        for event_id, event in live_map.items():
            if not isinstance(event, dict) or _norm(event.get("sport")) != "tennis":
                continue
            event_tournament = str(event.get("tournament") or "")
            # Tournament labels are not stable across data vendors. Use both
            # player identities as the primary event key, but reject explicit
            # ATP/WTA contradictions and later require one unique live market
            # across the entire tennis board.
            if _tournament_conflicts(tournament, event_tournament):
                continue
            team1, team2 = event.get("team1"), event.get("team2")
            direct = _provider_name_matches(player_a, team1) and _provider_name_matches(player_b, team2)
            reverse = _provider_name_matches(player_a, team2) and _provider_name_matches(player_b, team1)
            if not (direct or reverse):
                continue

            grouped: dict[str, list[dict[str, Any]]] = {}
            for row in event.get("markets") or []:
                if isinstance(row, dict):
                    market_type = str(row.get("marketType") or "").strip().upper()
                    market_name = _norm(row.get("name"))
                    # Some provider rows omit marketType while retaining the
                    # canonical display name. Accept that fallback only when
                    # the structured type is absent; never override a different
                    # explicit marketType such as SET_WINNER or CORRECT_SCORE.
                    is_match_odds = (
                        market_type == "MATCH_ODDS"
                        or (not market_type and market_name == "match odds")
                    )
                    if not is_match_odds or not _zero_handicap(row.get("handicap", 0)):
                        continue
                    market_id = str(row.get("marketId") or "").strip()
                    if market_id:
                        grouped.setdefault(market_id, []).append(row)

            for market_id, rows in grouped.items():
                # A tennis Match Odds book normally has two participant rows.
                # Some provider snapshots can retain an additional structural
                # row (for example a draw/placeholder). Betfair sortPriority is
                # the authoritative participant order: 1 = event team1, 2 =
                # event team2. Select exactly one of each and ignore unrelated
                # priorities; never add a third runner to either player's total.
                participant_rows = rows
                priorities: dict[int, dict[str, Any]] = {}
                for row in rows:
                    priority = row.get("sortPriority")
                    if (
                        isinstance(priority, bool)
                        or not isinstance(priority, (int, float))
                        or int(priority) != priority
                        or int(priority) not in (1, 2)
                        or int(priority) in priorities
                    ):
                        continue
                    priorities[int(priority)] = row
                if set(priorities) == {1, 2}:
                    participant_rows = [priorities[1], priorities[2]]
                elif len(rows) != 2:
                    continue

                mapped: dict[str, dict[str, Any]] = {}
                for row in participant_rows:
                    runner = str(row.get("runner") or "")
                    if _provider_name_matches(player_a, runner):
                        key = "a"
                    elif _provider_name_matches(player_b, runner):
                        key = "b"
                    else:
                        mapped = {}
                        break
                    if key in mapped:
                        mapped = {}
                        break
                    mapped[key] = row

                # sortPriority may isolate the two participant rows from an
                # unrelated structural row, but it is not identity proof.
                # Both runner labels must independently match the requested
                # players by exact canonical name or explicit source alias.
                if set(mapped) != {"a", "b"}:
                    continue

                matched_a = mapped["a"].get("matched")
                matched_b = mapped["b"].get("matched")
                volume_available = _valid_money(matched_a) and _valid_money(matched_b)
                if not volume_available:
                    missing_runner_volume = True
                    amount_a = amount_b = None
                else:
                    amount_a, amount_b = float(matched_a), float(matched_b)

                matches.append({
                    "player_a": player_a,
                    "player_b": player_b,
                    "player_a_volume": amount_a,
                    "player_b_volume": amount_b,
                    "total_match_volume": amount_a + amount_b if volume_available else None,
                    "currency": str(event.get("currency") or "GBP").upper(),
                    "market_id": market_id,
                    "event_id": str(event_id),
                    "tournament": event_tournament,
                    "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "provider": "Betfair live Match Odds runner matched",
                    "source_received_at": meta.get("receivedAt"),
                    "source_age_ms": meta.get("age_ms"),
                    "_volume_available": volume_available,
                })

        # Player-pair identity is the cross-vendor primary key. Accept a
        # provider tournament-label mismatch only when that pair resolves to
        # exactly one live Match Odds market across the full tennis board.
        # Duplicate events/markets remain ambiguous and are rejected.
        candidates = matches
        if len(candidates) != 1:
            if not candidates and missing_runner_volume:
                reason = "Betfair Match Odds was found, but explicit runner-level matched amounts were missing."
            elif not candidates:
                reason = "No exact live Betfair Match Odds market matched both players."
            else:
                reason = "Multiple Betfair Match Odds markets matched; refusing an ambiguous volume snapshot."
            # Safe, compact diagnostics: enough to identify a provider schema or
            # participant-mapping mismatch without logging prices, credentials,
            # or the complete live board.
            diagnostics = []
            for event_id, event in live_map.items():
                if not isinstance(event, dict) or _norm(event.get("sport")) != "tennis":
                    continue
                t1, t2 = event.get("team1"), event.get("team2")
                direct_pair = _provider_name_matches(player_a, t1) and _provider_name_matches(player_b, t2)
                reverse_pair = _provider_name_matches(player_a, t2) and _provider_name_matches(player_b, t1)
                if not (direct_pair or reverse_pair):
                    continue
                market_rows = []
                for row in event.get("markets") or []:
                    if not isinstance(row, dict):
                        continue
                    if str(row.get("marketType") or "").strip().upper() == "MATCH_ODDS" or _norm(row.get("name")) == "match odds":
                        market_rows.append({
                            "market_id": row.get("marketId"),
                            "market_type": row.get("marketType"),
                            "runner": row.get("runner"),
                            "sort_priority": row.get("sortPriority"),
                            "handicap": row.get("handicap"),
                            "matched_present": "matched" in row,
                        })
                diagnostics.append({
                    "event_id": str(event_id),
                    "team1": t1, "team2": t2,
                    "tournament": event.get("tournament"),
                    "pair_order": "direct" if direct_pair else "reverse",
                    "match_odds_rows": market_rows[:8],
                })
            print("BETFAIR_TENNIS_MATCH_DIAGNOSTIC", json.dumps({
                "requested_players": [player_a, player_b],
                "requested_tournament": tournament,
                "candidate_events": diagnostics[:5],
                "reason": reason,
            }, ensure_ascii=False, sort_keys=True, default=str))
            with self._lock:
                self._last_error = reason
            return None

        selected = candidates[0]
        if not selected["_volume_available"]:
            with self._lock:
                self._last_error = "Betfair Match Odds was found, but explicit runner-level matched amounts were missing."
            return None

        selected.pop("_volume_available", None)
        print("BETFAIR_TENNIS_MATCH_VOLUME_MATCHED", json.dumps({
            "event_id": selected.get("event_id"),
            "market_id": selected.get("market_id"),
            "player_a": player_a,
            "player_b": player_b,
            "player_a_volume": selected.get("player_a_volume"),
            "player_b_volume": selected.get("player_b_volume"),
            "currency": selected.get("currency"),
        }, ensure_ascii=False, sort_keys=True))
        with self._lock:
            self._last_error = ""
        return selected


def format_volume_snapshot(snapshot: dict[str, Any] | None, *, reason: str = "") -> str:
    """Display only provider-published runner matched totals."""
    if snapshot is None:
        detail = reason or "no unique, fresh Betfair Match Odds runner-volume market"
        return f"PLAYER VOLUMES: UNAVAILABLE ({detail})"
    player_a = str(snapshot.get("player_a") or "Player A")
    player_b = str(snapshot.get("player_b") or "Player B")
    currency = str(snapshot.get("currency") or "GBP").upper()
    symbol = "£" if currency == "GBP" else f"{currency} "
    amount_a = float(snapshot["player_a_volume"])
    amount_b = float(snapshot["player_b_volume"])
    total = float(snapshot["total_match_volume"])
    captured = str(snapshot.get("captured_at") or "")
    return (
        f"{player_a}\n{symbol}{amount_a:,.2f}\n"
        f"{player_b}\n{symbol}{amount_b:,.2f}\n"
        f"TOTAL MATCH VOLUME: {symbol}{total:,.2f}"
    )
