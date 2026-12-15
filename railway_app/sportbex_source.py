"""SportBex Betfair tennis matched-volume adapter."""
from __future__ import annotations

import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = os.environ.get("SPORTBEX_BASE_URL", "https://trial-api.sportbex.com/api").rstrip("/")
SPORT_ID = "2"
TIMEOUT = max(5, int(os.environ.get("SPORTBEX_TIMEOUT_SECONDS", "20")))


class SportBexError(RuntimeError):
    pass


def _request(path):
    key = os.environ.get("SPORTBEX_API_KEY", "").strip()
    if not key:
        raise SportBexError("SPORTBEX_API_KEY is missing.")
    url = BASE_URL + path
    req = urllib.request.Request(
        url,
        headers={
            "sportbex-api-key": key,
            "Accept": "application/json",
            "User-Agent": "Mahakaal-Tennis/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
            payload = json.load(response)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise SportBexError(f"SportBex request failed for {path}: {exc}") from exc
    if isinstance(payload, dict):
        if payload.get("status") is False:
            raise SportBexError(f"SportBex rejected {path}: {payload}")
        return payload.get("data", payload)
    return payload


def _items(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            return data
    return []


def _norm(name):
    value = unicodedata.normalize("NFKD", str(name or ""))
    value = "".join(c for c in value if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def _event_pair(name):
    parts = re.split(r"\s+(?:v|vs\.?|versus)\s+", str(name or ""), maxsplit=1, flags=re.I)
    if len(parts) != 2:
        return None
    a, b = _norm(parts[0]), _norm(parts[1])
    return tuple(sorted((a, b))) if a and b else None


def _match_pair(match):
    a, b = _norm(match.player1), _norm(match.player2)
    return tuple(sorted((a, b))) if a and b else None


def fetch_live_volumes(skyfair_matches):
    """Return verified direct runner/market matched totals keyed by Skyfair event ID.

    Matching is exact after harmless punctuation/whitespace normalization. No fuzzy
    player matching and no BACK/LAY arithmetic are used.
    """
    wanted = {}
    wanted_by_id = {}
    for match in skyfair_matches:
        if match.status not in {"live", "deciding_set"}:
            continue
        pair = _match_pair(match)
        if pair:
            wanted.setdefault(pair, []).append(match)
        event_id = str(match.source_event_id or "").strip()
        if event_id:
            wanted_by_id.setdefault(event_id, []).append(match)

    if not wanted and not wanted_by_id:
        return {}

    competitions = _items(_request(f"/betfair/competition-list/{SPORT_ID}"))
    results = {}
    seen_events = set()

    for comp_row in competitions:
        comp = comp_row.get("competition") if isinstance(comp_row, dict) else None
        competition_id = str((comp or {}).get("id") or "").strip()
        if not competition_id:
            continue
        events = _items(_request(
            f"/betfair/event-list/{SPORT_ID}/{urllib.parse.quote(competition_id, safe='')}"
        ))
        for event_row in events:
            event = event_row.get("event") if isinstance(event_row, dict) else None
            if not isinstance(event, dict):
                continue
            event_id = str(event.get("id") or "").strip()
            pair = _event_pair(event.get("name"))
            id_targets = wanted_by_id.get(event_id, [])
            pair_targets = wanted.get(pair, []) if pair else []
            target_matches = id_targets or pair_targets
            if not event_id or not target_matches or event_id in seen_events:
                continue
            seen_events.add(event_id)

            market_rows = _items(_request(
                f"/betfair/market-all-list/{urllib.parse.quote(event_id, safe='')}"
            ))
            for market in market_rows:
                if not isinstance(market, dict):
                    continue
                if _norm(market.get("marketName")) != "match odds":
                    continue
                market_id = str(market.get("marketId") or "").strip()
                runners = market.get("runners") or []
                if not market_id or len(runners) != 2:
                    continue
                runner_by_name = {}
                for runner in runners:
                    if isinstance(runner, dict):
                        runner_by_name[_norm(runner.get("runnerName"))] = runner
                # Prefer exact full-name matches. If both providers expose the
                # same immutable event ID, allow an exact unique surname match
                # for abbreviated display names (e.g. "Hiroki Moriya" / "Moriya").
                # Never use edit distance, initials, or ambiguous surname matches.
                runner_by_player = {}
                mapping_ok = True
                for target in target_matches:
                    for player_name in (target.player1, target.player2):
                        normalized = _norm(player_name)
                        runner = runner_by_name.get(normalized)
                        if runner is None and id_targets:
                            surname = normalized.split()[-1] if normalized else ""
                            candidates = [r for r in runners if isinstance(r, dict)
                                          and _norm(r.get("runnerName")).split()[-1:] == [surname]
                                          and surname]
                            if len(candidates) == 1:
                                runner = candidates[0]
                        if runner is None:
                            mapping_ok = False
                            break
                        runner_by_player[normalized] = runner
                    if not mapping_ok:
                        break
                if not mapping_ok:
                    continue
                if len({str(r.get("selectionId")) for r in runner_by_player.values()}) < 2:
                    continue

                odds_payload = _request(
                    f"/betfair/market-odds/{urllib.parse.quote(event_id, safe='')}/"
                    f"{urllib.parse.quote(market_id, safe='')}"
                )
                odds = odds_payload.get("data", odds_payload) if isinstance(odds_payload, dict) else {}
                if not isinstance(odds, dict) or str(odds.get("status", "")).upper() != "OPEN" or not bool(odds.get("inplay")):
                    continue
                odds_runners = odds.get("runners") or []
                matched_by_selection = {}
                for runner in odds_runners:
                    if isinstance(runner, dict):
                        matched_by_selection[str(runner.get("selectionId"))] = runner.get("totalMatched")
                direct = {}
                valid = True
                for normalized_name, market_runner in runner_by_player.items():
                    selection_id = str(market_runner.get("selectionId"))
                    amount = matched_by_selection.get(selection_id)
                    if amount is None:
                        valid = False
                        break
                    try:
                        value = float(amount)
                    except (TypeError, ValueError):
                        valid = False
                        break
                    if value < 0 or value != value or value in (float("inf"), float("-inf")):
                        valid = False
                        break
                    direct[normalized_name] = value
                total = odds.get("totalMatched")
                try:
                    total_value = float(total)
                except (TypeError, ValueError):
                    valid = False
                    total_value = None
                if not valid or total_value is None or total_value < 0:
                    continue

                for skyfair_match in target_matches:
                    p1 = _norm(skyfair_match.player1)
                    p2 = _norm(skyfair_match.player2)
                    results[skyfair_match.source_event_id] = {
                        "event_id": skyfair_match.source_event_id,
                        "player1": skyfair_match.player1,
                        "player2": skyfair_match.player2,
                        "player1_total": direct[p1],
                        "player2_total": direct[p2],
                        "total": total_value,
                        "currency": os.environ.get("SPORTBEX_CURRENCY", "UNKNOWN").strip().upper(),
                        "provider": "BETFAIR",
                        "market_id": market_id,
                        "market_status": odds.get("status"),
                        "inplay": bool(odds.get("inplay")),
                    }
                break

    return results
