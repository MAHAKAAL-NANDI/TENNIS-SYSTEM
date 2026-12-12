from decimal import Decimal

import pytest

from sxbet_public_volume import fetch_market_volume, SXBetError

HASH = "0x" + "a" * 64


def row(trade_id, outcome_one, stake="1500000"):
    return {
        "tradeId": trade_id,
        "marketHash": HASH,
        "isBettingOutcomeOne": outcome_one,
        "isParlay": False,
        "totalStake": stake,
        "teamOneName": "Player A",
        "teamTwoName": "Player B",
    }


def test_aggregates_both_binary_outcomes_and_deduplicates():
    pages = [
        {"status": "success", "data": {"trades": [row("t1", True), row("t2", False)], "nextKey": "page-2"}},
        {"status": "success", "data": {"trades": [row("t2", False), row("t3", True, "2000000")]}}
    ]
    calls = []

    def fake(params):
        calls.append(params)
        return pages[len(calls) - 1]

    result = fetch_market_volume(HASH, "Player A", "Player B", request_fn=fake)
    assert result.outcome_one_usdc == Decimal("3.5")
    assert result.outcome_two_usdc == Decimal("1.5")
    assert result.total_usdc == Decimal("5.0")
    assert result.trade_count == 3
    assert result.pages == 2
    assert calls[1]["nextKey"] == "page-2"


def test_rejects_market_mismatch():
    def fake(_):
        return {"status": "success", "data": {"trades": [dict(row("t1", True), marketHash="0x" + "b" * 64)]}}

    with pytest.raises(SXBetError, match="marketHash mismatch"):
        fetch_market_volume(HASH, "Player A", "Player B", request_fn=fake)


def test_rejects_missing_trade_id():
    def fake(_):
        r = row("t1", True)
        r.pop("tradeId")
        return {"status": "success", "data": {"trades": [r]}}

    with pytest.raises(SXBetError, match="no tradeId"):
        fetch_market_volume(HASH, "Player A", "Player B", request_fn=fake)


def test_rejects_incomplete_pagination():
    def fake(_):
        return {"status": "success", "data": {"trades": [], "nextKey": "more"}}

    with pytest.raises(SXBetError, match="exceeded max_pages"):
        fetch_market_volume(HASH, "Player A", "Player B", max_pages=1, request_fn=fake)


def test_live_monitor_uses_exact_moneyline_outcomes_and_maps_requested_player_order():
    from sxbet_public_volume import SXBetTennisVolumeMonitor

    market = {
        "marketHash": HASH,
        "type": 52,
        "status": "ACTIVE",
        "liveEnabled": True,
        "hasVolume": True,
        "teamOneName": "Player B",
        "teamTwoName": "Player A",
        "outcomeOneName": "Player B",
        "outcomeTwoName": "Player A",
    }

    def market_request(params):
        if params.get("_endpoint") == "/sports":
            return {"status": "success", "data": [{"label": "Tennis", "sportId": 6}]}
        return {"status": "success", "data": {"markets": [market]}}

    def trade_request(_params):
        return {
            "status": "success",
            "data": {
                "trades": [
                    {"tradeId": "x1", "marketHash": HASH, "isBettingOutcomeOne": True,
                     "isParlay": False, "totalStake": "2000000"},
                    {"tradeId": "x2", "marketHash": HASH, "isBettingOutcomeOne": False,
                     "isParlay": False, "totalStake": "3000000"},
                ]
            },
        }

    monitor = SXBetTennisVolumeMonitor(
        market_request_fn=market_request,
        trade_request_fn=trade_request,
        fx_request_fn=lambda: Decimal("0.80"),
    )
    result = monitor.snapshot_for_match("Player A", "Player B", "Test Tournament")
    assert result is not None
    assert result["player_a_volume"] == 2.4
    assert result["player_b_volume"] == 1.6
    assert result["total_match_volume"] == 4.0
    assert result["currency"] == "EUR"
    assert result["source_currency"] == "USDC"
    assert result["usdc_eur_rate"] == "0.80"
    assert result["trade_count"] == 2


def test_live_monitor_rejects_spread_outcome_labels():
    from sxbet_public_volume import SXBetTennisVolumeMonitor

    market = {
        "marketHash": HASH,
        "type": 201,
        "status": "ACTIVE",
        "liveEnabled": True,
        "hasVolume": True,
        "teamOneName": "Player A",
        "teamTwoName": "Player B",
        "outcomeOneName": "Player A +3.5",
        "outcomeTwoName": "Player B -3.5",
    }
    monitor = SXBetTennisVolumeMonitor(
        market_request_fn=lambda params: (
            {"status": "success", "data": [{"label": "Tennis", "sportId": 6}]}
            if params.get("_endpoint") == "/sports"
            else {"status": "success", "data": {"markets": [market]}}
        ),
        trade_request_fn=lambda _params: {"status": "success", "data": {"trades": []}},
    )
    assert monitor.snapshot_for_match("Player A", "Player B") is None
    assert "No exact live SX Bet match-winner" in monitor.last_error



def test_live_monitor_matches_skyfair_abbreviated_names_to_sxbet_full_names():
    from sxbet_public_volume import SXBetTennisVolumeMonitor

    market = {
        "marketHash": HASH,
        "type": 52,
        "status": "ACTIVE",
        "teamOneName": "Mateus De Carvalho Cardoso Alves",
        "teamTwoName": "Luis Carlos Alvarez Valdes",
        "outcomeOneName": "Mateus De Carvalho Cardoso Alves",
        "outcomeTwoName": "Luis Carlos Alvarez Valdes",
    }

    def market_request(params):
        if params.get("_endpoint") == "/sports":
            return {"status": "success", "data": [{"label": "Tennis", "sportId": 6}]}
        return {"status": "success", "data": {"markets": [market]}}

    def trade_request(_params):
        return {"status": "success", "data": {"trades": [
            {"tradeId": "ab1", "marketHash": HASH, "isBettingOutcomeOne": True,
             "isParlay": False, "totalStake": "132357498"},
            {"tradeId": "ab2", "marketHash": HASH, "isBettingOutcomeOne": False,
             "isParlay": False, "totalStake": "117680000"},
        ]}}

    monitor = SXBetTennisVolumeMonitor(
        market_request_fn=market_request, trade_request_fn=trade_request,
        fx_request_fn=lambda: Decimal("0.80"),
    )
    result = monitor.snapshot_for_match(
        "Mateus Alves", "Luis Carlos Alvarez Val", "La Paz Challenger 2026"
    )
    assert result is not None
    assert result["player_a_volume"] == 105.89
    assert result["player_b_volume"] == 94.14
    assert result["total_match_volume"] == 200.03
    assert result["currency"] == "EUR"


def test_participant_name_matching_does_not_allow_reversed_or_unrelated_names():
    from sxbet_public_volume import _participant_name_matches

    assert _participant_name_matches("Mateus Alves", "Mateus De Carvalho Cardoso Alves")
    assert _participant_name_matches("Luis Carlos Alvarez Val", "Luis Carlos Alvarez Valdes")
    assert not _participant_name_matches("Mateus Alves", "Alves Mateus")
    assert not _participant_name_matches("Mateus Alves", "Mateus Silva")
