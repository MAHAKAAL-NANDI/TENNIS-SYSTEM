"""Read-only SX Bet public trade-tape adapter.

This reports native USDC stake by binary outcome. It is deliberately separate
from Betfair BACK/LAY matched volume and is used by the tennis alert worker.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

BASE_URL = "https://api.sx.bet/trades-v3/public"
USDC_SCALE = Decimal("1000000")
COINBASE_RATES_URL = "https://api.coinbase.com/v2/exchange-rates?currency=USDC"


def _fetch_usdc_eur_rate(timeout: float = 10.0) -> Decimal:
    """Fetch the current public Coinbase USDC-to-EUR conversion rate."""
    request = urllib.request.Request(
        COINBASE_RATES_URL,
        headers={"Accept": "application/json", "User-Agent": "market-volume-monitor/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
        rate = Decimal(str(payload["data"]["rates"]["EUR"]))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise SXBetError(f"Unable to obtain live USDC/EUR conversion rate: {exc}") from exc
    if not rate.is_finite() or rate <= 0:
        raise SXBetError("Coinbase returned an invalid USDC/EUR conversion rate.")
    return rate


class SXBetError(RuntimeError):
    pass


@dataclass(frozen=True)
class SXBetVolume:
    market_hash: str
    outcome_one_name: str
    outcome_two_name: str
    outcome_one_usdc: Decimal
    outcome_two_usdc: Decimal
    total_usdc: Decimal
    trade_count: int
    pages: int


def _request(params: dict[str, str], timeout: float = 15.0) -> dict[str, Any]:
    url = BASE_URL + "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "market-volume-monitor/1.0"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise SXBetError(f"SX Bet public trade request failed: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise SXBetError("SX Bet returned an unsuccessful or malformed trade response.")
    return payload


def fetch_market_volume(
    market_hash: str,
    outcome_one_name: str,
    outcome_two_name: str,
    *,
    per_page: int = 100,
    max_pages: int = 100,
    request_fn=_request,
) -> SXBetVolume:
    """Fetch and aggregate every available page for one exact binary market."""
    market_hash = str(market_hash).strip().lower()
    if len(market_hash) != 66 or not market_hash.startswith("0x"):
        raise ValueError("market_hash must be a 32-byte 0x-prefixed hex string")
    if not outcome_one_name.strip() or not outcome_two_name.strip():
        raise ValueError("Both outcome names are required")
    if outcome_one_name.strip().casefold() == outcome_two_name.strip().casefold():
        raise ValueError("Outcome names must be distinct")
    if not 1 <= per_page <= 100 or max_pages < 1:
        raise ValueError("Invalid pagination limits")

    totals = {True: Decimal("0"), False: Decimal("0")}
    seen: set[str] = set()
    cursor = ""
    pages = 0
    trade_count = 0

    for _ in range(max_pages):
        params = {"marketHash": market_hash, "perPage": str(per_page)}
        if cursor:
            params["nextKey"] = cursor
        payload = request_fn(params)
        data = payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("trades"), list):
            raise SXBetError("SX Bet response is missing data.trades.")
        pages += 1
        for trade in data["trades"]:
            if not isinstance(trade, dict):
                raise SXBetError("Malformed trade row.")
            if str(trade.get("marketHash", "")).lower() != market_hash:
                raise SXBetError("Trade row marketHash mismatch; refusing to aggregate.")
            if trade.get("isParlay") is True:
                continue
            trade_id = str(trade.get("tradeId", "")).strip()
            if not trade_id:
                raise SXBetError("Trade row has no tradeId; cannot deduplicate safely.")
            if trade_id in seen:
                continue
            side = trade.get("isBettingOutcomeOne")
            if not isinstance(side, bool):
                raise SXBetError("Trade row has no boolean isBettingOutcomeOne.")
            raw_stake = trade.get("totalStake")
            try:
                stake = Decimal(str(raw_stake))
            except Exception as exc:
                raise SXBetError("Trade row has invalid totalStake.") from exc
            if not stake.is_finite() or stake < 0:
                raise SXBetError("Trade row has invalid totalStake.")
            seen.add(trade_id)
            totals[side] += stake / USDC_SCALE
            trade_count += 1

        next_cursor = data.get("nextKey") or payload.get("nextKey")
        if not next_cursor:
            break
        next_cursor = str(next_cursor)
        if next_cursor == cursor:
            raise SXBetError("SX Bet pagination cursor repeated; stopping to avoid double counting.")
        cursor = next_cursor
    else:
        raise SXBetError("SX Bet pagination exceeded max_pages; totals are incomplete.")

    a = totals[True]
    b = totals[False]
    return SXBetVolume(
        market_hash=market_hash,
        outcome_one_name=outcome_one_name.strip(),
        outcome_two_name=outcome_two_name.strip(),
        outcome_one_usdc=a,
        outcome_two_usdc=b,
        total_usdc=a + b,
        trade_count=trade_count,
        pages=pages,
    )


def _name_tokens(value: str) -> list[str]:
    """Normalize a participant name into conservative alphanumeric tokens."""
    import re
    import unicodedata
    normalized = unicodedata.normalize("NFKD", str(value or ""))
    normalized = "".join(ch for ch in normalized if not unicodedata.combining(ch)).casefold()
    return [token for token in re.findall(r"[a-z0-9]+", normalized) if token]


def _participant_name_matches(source_name: str, market_name: str) -> bool:
    """Allow omitted middle names and truncated final surname tokens, not fuzzy swaps."""
    source = _name_tokens(source_name)
    market = _name_tokens(market_name)
    if len(source) < 2 or len(market) < 2 or source[0] != market[0]:
        return False
    pos = 0
    for index, token in enumerate(source):
        found = False
        while pos < len(market):
            candidate = market[pos]
            pos += 1
            if candidate == token:
                found = True
                break
            if index == len(source) - 1 and len(token) >= 3 and candidate.startswith(token):
                found = True
                break
        if not found:
            return False
    return True


class SXBetTennisVolumeMonitor:
    """Resolve an exact live tennis match-winner market and read its public trade tape."""

    def __init__(self, *, market_request_fn=None, trade_request_fn=None, fx_request_fn=None, max_market_pages=20):
        self.market_request_fn = market_request_fn or _request_markets
        self.trade_request_fn = trade_request_fn or _request
        self.fx_request_fn = fx_request_fn or _fetch_usdc_eur_rate
        self.max_market_pages = max_market_pages
        self._last_error = ""
        self._last_meta: dict[str, Any] = {}

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def last_meta(self) -> dict[str, Any]:
        return dict(self._last_meta)

    def snapshot_for_match(self, player_a: str, player_b: str, tournament: str = "") -> dict[str, Any] | None:
        """Return outcome stake totals only for one exact, live, two-way match-winner market."""
        wanted = {" ".join(player_a.casefold().split()), " ".join(player_b.casefold().split())}
        if not player_a.strip() or not player_b.strip() or len(wanted) != 2:
            self._last_error = "Both distinct player names are required."
            return None

        try:
            sports_payload = self.market_request_fn({"_endpoint": "/sports"})
            if not isinstance(sports_payload, dict) or sports_payload.get("status") != "success":
                raise SXBetError("SX Bet returned an unsuccessful sports-catalog response.")
            sports = sports_payload.get("data")
            if not isinstance(sports, list):
                raise SXBetError("SX Bet sports catalog is missing data array.")
            tennis_ids = []
            for sport in sports:
                if not isinstance(sport, dict):
                    continue
                label = " ".join(str(sport.get("label") or sport.get("name") or "").casefold().split())
                if label == "tennis" and sport.get("sportId") is not None:
                    tennis_ids.append(str(sport["sportId"]))
            if len(tennis_ids) != 1:
                raise SXBetError(f"Could not resolve one exact Tennis sport ID from SX catalog; matches={tennis_ids!r}")
            tennis_id = tennis_ids[0]

            cursor = ""
            candidates: list[dict[str, Any]] = []
            pages = rows_seen = 0
            samples: list[dict[str, Any]] = []
            for _ in range(self.max_market_pages):
                params: dict[str, str] = {"sportIds": tennis_id, "liveOnly": "true", "pageSize": "100"}
                if cursor:
                    params["paginationKey"] = cursor
                payload = self.market_request_fn(params)
                if not isinstance(payload, dict) or payload.get("status") != "success":
                    raise SXBetError("SX Bet returned an unsuccessful live-market response.")
                data = payload.get("data")
                if not isinstance(data, dict) or not isinstance(data.get("markets"), list):
                    raise SXBetError("SX Bet live-market response is missing data.markets.")
                pages += 1
                for market in data["markets"]:
                    if not isinstance(market, dict):
                        continue
                    rows_seen += 1
                    if len(samples) < 8:
                        samples.append({
                            "status": market.get("status"),
                            "type": market.get("type"),
                            "teamOneName": market.get("teamOneName"),
                            "teamTwoName": market.get("teamTwoName"),
                            "outcomeOneName": market.get("outcomeOneName"),
                            "outcomeTwoName": market.get("outcomeTwoName"),
                            "liveEnabled": market.get("liveEnabled"),
                            "hasVolume": market.get("hasVolume"),
                        })
                    if market.get("status") not in {"ACTIVE", "LIVE"}:
                        continue
                    team_one_raw = str(market.get("teamOneName") or "").strip()
                    team_two_raw = str(market.get("teamTwoName") or "").strip()
                    outcome_one_raw = str(market.get("outcomeOneName") or "").strip()
                    outcome_two_raw = str(market.get("outcomeTwoName") or "").strip()
                    team_one = " ".join(team_one_raw.casefold().split())
                    team_two = " ".join(team_two_raw.casefold().split())
                    outcome_one = " ".join(outcome_one_raw.casefold().split())
                    outcome_two = " ".join(outcome_two_raw.casefold().split())
                    if not team_one_raw or not team_two_raw:
                        continue
                    source_pair_matches = (
                        _participant_name_matches(player_a, team_one_raw)
                        and _participant_name_matches(player_b, team_two_raw)
                    ) or (
                        _participant_name_matches(player_a, team_two_raw)
                        and _participant_name_matches(player_b, team_one_raw)
                    )
                    if not source_pair_matches:
                        continue
                    # Outcomes must still be the same two named participants, in either order.
                    if {outcome_one, outcome_two} != {team_one, team_two}:
                        continue
                    market_type = market.get("type")
                    if isinstance(market_type, str) and market_type.strip().upper() not in {
                        "MONEY_LINE", "MONEYLINE", "MONEY LINE", "ML", "52"
                    }:
                        continue
                    if isinstance(market_type, (int, float)) and int(market_type) == 201:
                        continue
                    if not market.get("marketHash"):
                        continue
                    candidates.append(market)
                cursor = str(data.get("nextKey") or payload.get("nextKey") or "")
                if not cursor:
                    break
            else:
                raise SXBetError("SX Bet live-market pagination exceeded its safety limit.")
            print("SX_BET_TENNIS_DISCOVERY", json.dumps({
                "sport_id": tennis_id, "pages": pages, "rows": rows_seen,
                "samples": samples, "exact_candidates": len(candidates)
            }, ensure_ascii=False))

            if len(candidates) != 1:
                self._last_error = (
                    "No exact live SX Bet match-winner market with traded volume was found."
                    if not candidates else
                    "Multiple exact live SX Bet match-winner markets matched; refusing ambiguous volume."
                )
                print("SX_BET_TENNIS_MARKET_MATCH", len(candidates), self._last_error)
                return None

            market = candidates[0]
            volume = fetch_market_volume(
                str(market["marketHash"]),
                str(market["outcomeOneName"]),
                str(market["outcomeTwoName"]),
                request_fn=self.trade_request_fn,
            )
            if volume.trade_count <= 0:
                self._last_error = "The exact SX Bet market returned no non-parlay trade records."
                return None

            outcome_one_is_a = _participant_name_matches(
                player_a, str(market["outcomeOneName"])
            )
            amount_a_usdc = volume.outcome_one_usdc if outcome_one_is_a else volume.outcome_two_usdc
            amount_b_usdc = volume.outcome_two_usdc if outcome_one_is_a else volume.outcome_one_usdc
            # Convert only after exact market/trade aggregation. If FX is unavailable,
            # fail closed rather than presenting USDC figures with a EUR symbol.
            usdc_eur_rate = self.fx_request_fn()
            amount_a = (amount_a_usdc * usdc_eur_rate).quantize(Decimal("0.01"))
            amount_b = (amount_b_usdc * usdc_eur_rate).quantize(Decimal("0.01"))
            total_eur = ((amount_a_usdc + amount_b_usdc) * usdc_eur_rate).quantize(Decimal("0.01"))
            result = {
                "player_a": player_a,
                "player_b": player_b,
                "player_a_volume": float(amount_a),
                "player_b_volume": float(amount_b),
                "total_match_volume": float(total_eur),
                "currency": "EUR",
                "source_currency": "USDC",
                "usdc_eur_rate": str(usdc_eur_rate),
                "market_id": volume.market_hash,
                "tournament": market.get("leagueLabel") or tournament,
                "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "provider": "SX Bet public trade tape",
                "trade_count": volume.trade_count,
            }
            self._last_error = ""
            self._last_meta = {
                "provider": "SX Bet",
                "market_hash": volume.market_hash,
                "market_type": market.get("type"),
                "trade_count": volume.trade_count,
            }
            print("SX_BET_TENNIS_VOLUME_AVAILABLE", json.dumps(result, sort_keys=True))
            return result
        except Exception as exc:
            self._last_error = str(exc)
            print("SX_BET_TENNIS_VOLUME_LOOKUP_FAILED", type(exc).__name__, str(exc)[:220])
            return None


def _request_markets(params: dict[str, str], timeout: float = 15.0) -> dict[str, Any]:
    params = dict(params)
    endpoint = params.pop("_endpoint", "/markets/active")
    if endpoint not in {"/sports", "/markets/active"}:
        raise SXBetError("Unsupported SX Bet discovery endpoint.")
    url = "https://api.sx.bet" + endpoint + ("?" + urllib.parse.urlencode(params) if params else "")
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "market-volume-monitor/1.0"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise SXBetError(f"SX Bet live-market request failed: {exc}") from exc
    if not isinstance(payload, dict):
        raise SXBetError("SX Bet returned a malformed live-market response.")
    return payload


def format_volume_snapshot(snapshot: dict[str, Any] | None, *, reason: str = "") -> str:
    """Format exact SX Bet outcome stakes; do not imply Betfair BACK/LAY semantics."""
    if snapshot is None:
        return f"PLAYER VOLUMES: UNAVAILABLE ({reason or 'no exact live SX Bet match-winner market with trade records'})"
    currency = str(snapshot.get("currency") or "").upper()
    if currency != "EUR":
        return "PLAYER VOLUMES: UNAVAILABLE (EUR conversion was not verified)"
    symbol = "€"
    amount_a = float(snapshot["player_a_volume"])
    amount_b = float(snapshot["player_b_volume"])
    total = float(snapshot["total_match_volume"])
    return (
        f"{snapshot.get('player_a') or 'Player A'}\n{symbol}{amount_a:,.2f}\n"
        f"{snapshot.get('player_b') or 'Player B'}\n{symbol}{amount_b:,.2f}\n"
        f"TOTAL MATCH VOLUME: {symbol}{total:,.2f}"
    )
