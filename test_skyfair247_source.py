import tempfile
import unittest
import io
import urllib.error
from unittest.mock import patch
from pathlib import Path
from skyfair247_source import fetch_board, fetch_live_board, SkyfairFetchError, parse_skyfair_lines, parse_live_rows, is_deciding_set_started, is_deciding_set_in_progress, is_confirmed_finished

class SkyfairSnapshotTests(unittest.TestCase):
    def test_stable_key_does_not_depend_on_row_order(self):
        rows = ["A Player | B Player | live | 1-1 | 6-4,3-6,1-0 | ATP Test",
                "C Player | D Player | active | 0-0 | | WTA Test"]
        self.assertEqual({m.event_key for m in parse_skyfair_lines(rows)},
                         {m.event_key for m in parse_skyfair_lines(list(reversed(rows)))})
    def test_deciding_set_accepts_zero_zero_when_third_set_score_is_present(self):
        between = parse_skyfair_lines(["A Player | B Player | live | 1-1 | 6-4,3-6 | ATP Test"])[0]
        zero_zero = parse_skyfair_lines(["A Player | B Player | live | 1-1 | 6-4,3-6,0-0 | ATP Test"])[0]
        started = parse_skyfair_lines(["A Player | B Player | live | 1-1 | 6-4,3-6,1-0 | ATP Test"])[0]
        explicit = parse_skyfair_lines(["A Player | B Player | deciding_set | 1-1 | 6-4,3-6 | ATP Test"])[0]
        self.assertFalse(is_deciding_set_started(between))
        self.assertTrue(is_deciding_set_started(zero_zero))
        self.assertFalse(is_deciding_set_started(started))
        self.assertFalse(is_deciding_set_started(explicit))
    def test_deciding_set_transition_matrix(self):
        first_set_lead = parse_skyfair_lines([
            "A Player | B Player | live | 1-0 | 6-4 | ATP Test"
        ])[0]
        between_sets = parse_skyfair_lines([
            "A Player | B Player | live | 1-1 | 6-4,3-6 | ATP Test"
        ])[0]
        third_set_zero_zero = parse_skyfair_lines([
            "A Player | B Player | live | 1-1 | 6-4,3-6,0-0 | ATP Test"
        ])[0]
        third_set_underway = parse_skyfair_lines([
            "A Player | B Player | live | 1-1 | 6-4,3-6,2-1 | ATP Test"
        ])[0]
        completed = parse_skyfair_lines([
            "A Player | B Player | finished | 2-1 | 6-4,3-6,6-3 | ATP Test"
        ])[0]

        self.assertFalse(is_deciding_set_started(first_set_lead))
        self.assertFalse(is_deciding_set_started(between_sets))
        self.assertTrue(is_deciding_set_started(third_set_zero_zero))
        self.assertFalse(is_deciding_set_started(third_set_underway))
        self.assertFalse(is_deciding_set_started(completed))
        self.assertTrue(is_confirmed_finished(completed))

    def test_live_deciding_set_already_underway_is_eligible_for_late_recovery(self):
        progressed = parse_skyfair_lines([
            "Billy Harris | Ognjen Milic | live | 1-1 | 6-4,3-6,2-2 | ATP Test"
        ])[0]
        between_sets = parse_skyfair_lines([
            "Billy Harris | Ognjen Milic | live | 1-1 | 6-4,3-6 | ATP Test"
        ])[0]
        completed = parse_skyfair_lines([
            "Billy Harris | Ognjen Milic | finished | 2-1 | 6-4,3-6,6-4 | ATP Test"
        ])[0]
        self.assertFalse(is_deciding_set_started(progressed))
        self.assertTrue(is_deciding_set_in_progress(progressed))
        self.assertFalse(is_deciding_set_in_progress(between_sets))
        self.assertFalse(is_deciding_set_in_progress(completed))

    def test_best_of_five_next_gen_finals_never_triggers_bo3_deciding_alert(self):
        between = parse_skyfair_lines([
            "Federico Cina | Darwin Blanch | live | 1-1 | 4-2,2-4,0-0 | ATP Next Gen Finals 2026"
        ])[0]
        progressed = parse_skyfair_lines([
            "Federico Cina | Darwin Blanch | live | 1-1 | 4-2,2-4,2-1 | ATP Next Gen Finals 2026"
        ])[0]
        self.assertFalse(is_deciding_set_started(between))
        self.assertFalse(is_deciding_set_in_progress(between))
        self.assertFalse(is_deciding_set_started(progressed))
        self.assertFalse(is_deciding_set_in_progress(progressed))

    def test_best_of_three_tournament_still_triggers_normally(self):
        match = parse_skyfair_lines([
            "A Player | B Player | live | 1-1 | 6-4,3-6,0-0 | ATP Test"
        ])[0]
        self.assertTrue(is_deciding_set_started(match))

    def test_finished_is_explicit(self):
        live = parse_skyfair_lines(["A Player | B Player | live | 1-1 | 6-4,3-6,2-1 | ATP Test"])[0]
        done = parse_skyfair_lines(["A Player | B Player | finished | 2-1 | 6-4,3-6,6-3 | ATP Test"])[0]
        self.assertFalse(is_confirmed_finished(live))
        self.assertTrue(is_confirmed_finished(done))

    def test_valid_current_board_rows_are_counted_even_without_visible_markets(self):
        rows = [
            {"runnerName1":"A Player","runnerName2":"B Player","CompetionName":"ATP Test",
             "eventId":"market-yes","isInPlay":1,"score":"(1) 0 - 0 (1)",
             "hasSportsBookMarkets":True},
            {"runnerName1":"C Player","runnerName2":"D Player","CompetionName":"ATP Test",
             "eventId":"market-no","isInPlay":0,"score":"",
             "hasSportsBookMarkets":False,"hasBookMakerMarkets":False,
             "hasFancyBetMarkets":False,"hasInPlayBookMakerMarkets":False,
             "hasInPlayFancyBetMarkets":False},
            {"runnerName1":"E Player","runnerName2":"F Player","CompetionName":"ATP Test",
             "eventId":"market-mixed","isInPlay":0,"score":"",
             "hasSportsBookMarkets":False,"hasFancyBetMarkets":True},
        ]
        matches = parse_live_rows(rows)
        self.assertEqual([m.source_event_id for m in matches],
                         ["market-yes", "market-no", "market-mixed"])

    def test_legacy_rows_without_market_flags_remain_parseable(self):
        row = {"runnerName1":"A Player","runnerName2":"B Player","CompetionName":"ATP Test",
               "eventId":"legacy-market-schema","isInPlay":0,"score":""}
        self.assertEqual(len(parse_live_rows([row])), 1)

    def test_in_play_flag_without_score_is_not_treated_as_live(self):
        row = {"runnerName1":"A Player","runnerName2":"B Player","CompetionName":"ATP Test",
               "eventId":"empty-score-inplay","isInPlay":True,"score":""}
        match = parse_live_rows([row])[0]
        self.assertEqual(match.status, "active")
        self.assertIsNone(match.sets)
        self.assertFalse(is_deciding_set_started(match))

    def test_current_board_day_upcoming_rows_are_kept_and_next_day_rows_excluded(self):
        from datetime import date
        rows = [
            {"runnerName1":"Giles Hussey","runnerName2":"Leo Borg","CompetionName":"Soma Bay Challenger 2026",
             "eventId":"same-day-starting","isInPlay":True,"score":"","marketStartTime":"2026-12-03 16:40",
             "hasSportsBookMarkets":True},
            {"runnerName1":"Axel Nefve","runnerName2":"Matias Soto","CompetionName":"Temuco Challenger 2026",
             "eventId":"next-day-fixture","isInPlay":False,"score":"","marketStartTime":"2026-12-04 00:00",
             "hasSportsBookMarkets":True},
        ]
        with patch("skyfair247_source._current_board_date", return_value=date(2026, 12, 3)):
            matches = parse_live_rows(rows)
        self.assertEqual([m.source_event_id for m in matches], ["same-day-starting"])
        self.assertEqual(matches[0].status, "active")

    def test_nonzero_score_is_live_even_when_is_in_play_flag_lags(self):
        row = {"runnerName1":"Tatjana Maria","runnerName2":"Laura Pigossi",
               "CompetionName":"WTA Quito 2026","eventId":"score-with-lagging-flag",
               "isInPlay":False,"score":"(0) 1 - 3 (0)","marketStartTime":"2026-12-03 22:00",
               "hasSportsBookMarkets":True}
        match = parse_live_rows([row])[0]
        self.assertEqual(match.status, "live")

    def test_live_api_zero_zero_third_set_triggers_immediately(self):
        rows = [
            {"runnerName1":"A Player","runnerName2":"B Player","CompetionName":"ATP Test",
             "eventId":"123","isInPlay":1,"score":"(1) 0 - 0 (1)"},
            {"runnerName1":"C Player","runnerName2":"D Player","CompetionName":"WTA Test",
             "eventId":"124","isInPlay":1,"score":"(0) 3 - 6 (0)"},
        ]
        matches = parse_live_rows(rows)
        self.assertEqual(matches[0].sets, (1, 1))
        self.assertTrue(is_deciding_set_started(matches[0]))
        self.assertFalse(is_deciding_set_started(matches[1]))

    def test_explicit_feed_set_three_status_allows_zero_zero_score(self):
        row = {"runnerName1":"A Player","runnerName2":"B Player","CompetionName":"ATP Test",
               "eventId":"set3-123","isInPlay":1,"status":"SET_3","score":"(1) 0 - 0 (1)"}
        match = parse_live_rows([row])[0]
        self.assertEqual(match.status, "deciding_set")
        self.assertTrue(is_deciding_set_started(match))

    def test_provider_event_id_keeps_alert_identity_stable_if_labels_change(self):
        first = {
            "runnerName1":"Player One","runnerName2":"Player Two",
            "CompetionName":"ATP Challenger","eventId":"stable-123",
            "isInPlay":1,"score":"(1) 0 - 0 (1)"
        }
        renamed = {
            "runnerName1":"Player One","runnerName2":"Player Two",
            "CompetionName":"ATP Challenger 2026","eventId":"stable-123",
            "isInPlay":1,"score":"(1) 1 - 0 (1)"
        }
        first_match = parse_live_rows([first])[0]
        renamed_match = parse_live_rows([renamed])[0]
        self.assertEqual(first_match.event_key, renamed_match.event_key)
        self.assertEqual(first_match.source_event_id, "stable-123")

    def test_live_api_nonzero_deciding_game_score_does_not_trigger_late_alert(self):
        row = {"runnerName1":"A Player","runnerName2":"B Player","CompetionName":"ATP Test",
               "eventId":"123","isInPlay":1,"score":"(1) 1 - 0 (1)"}
        match = parse_live_rows([row])[0]
        self.assertFalse(is_deciding_set_started(match))
        self.assertTrue(is_deciding_set_in_progress(match))

    def test_live_api_requires_terminal_set_count_for_cleanup(self):
        rows = [
            {"runnerName1":"A Player","runnerName2":"B Player","CompetionName":"ATP Test",
             "eventId":"123","isInPlay":0,"score":"(2) 6 - 4 (1)"},
            {"runnerName1":"C Player","runnerName2":"D Player","CompetionName":"WTA Test",
             "eventId":"124","isInPlay":0,"score":""},
            {"runnerName1":"E Player","runnerName2":"F Player","CompetionName":"ATP Test 2",
             "eventId":"125","isInPlay":1,"score":"(2) 6 - 4 (1)"},
        ]
        matches = parse_live_rows(rows)
        self.assertTrue(is_confirmed_finished(matches[0]))
        self.assertFalse(is_confirmed_finished(matches[1]))
        self.assertFalse(is_confirmed_finished(matches[2]))

    def test_unknown_live_score_does_not_create_deciding_or_finished(self):
        row = {"runnerName1":"A Player","runnerName2":"B Player","CompetionName":"ATP Test",
               "eventId":"123","isInPlay":0,"score":"score pending"}
        match = parse_live_rows([row])[0]
        self.assertFalse(is_confirmed_finished(match))
        self.assertFalse(is_deciding_set_started(match))


    def test_live_feed_bypasses_intermediary_cache(self):
        with patch("skyfair247_source.urllib.request.urlopen",
                   return_value=io.BytesIO(b'{"2":[]}')) as fetch:
            with patch("skyfair247_source.time.time_ns", return_value=123456789):
                self.assertEqual(fetch_live_board(retries=0), [])
        request = fetch.call_args.args[0]
        self.assertIn("_=123456789", request.full_url)
        self.assertEqual(request.get_header("Cache-control"), "no-cache, no-store, max-age=0")
        self.assertEqual(request.get_header("Pragma"), "no-cache")

    def test_live_feed_retries_transient_network_error(self):
        with patch("skyfair247_source.urllib.request.urlopen",
                   side_effect=[urllib.error.URLError("temporary"), io.BytesIO(b'{"2":[]}')]) as fetch:
            with patch("skyfair247_source.time.sleep"):
                self.assertEqual(fetch_live_board(retries=1), [])
        self.assertEqual(fetch.call_count, 2)

    def test_live_feed_raises_after_bounded_retry_exhaustion(self):
        with patch("skyfair247_source.urllib.request.urlopen",
                   side_effect=urllib.error.URLError("offline")):
            with patch("skyfair247_source.time.sleep"):
                with self.assertRaises(SkyfairFetchError):
                    fetch_live_board(retries=1)

    def test_missing_snapshot_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(FileNotFoundError):
                fetch_board(Path(folder) / "missing.txt")
    def test_unknown_status_and_duplicate_identity_rejected(self):
        with self.assertRaises(ValueError):
            parse_skyfair_lines(["A Player | B Player | maybe | 1-1 | | ATP Test"])
        with self.assertRaises(ValueError):
            parse_skyfair_lines(["A Player | B Player | live | 1-1 | | ATP Test",
                                 "B Player | A Player | finished | 2-0 | | ATP Test"])

    def test_live_status_label_is_live_even_when_is_in_play_flag_is_false(self):
        row = {"runnerName1":"Radu Albot","runnerName2":"Jack Loge","CompetionName":"ATP Test",
               "eventId":"radu-jack","isInPlay":0,"status":"LIVE","score":"(1) 0 - 0 (1)"}
        match = parse_live_rows([row])[0]
        self.assertEqual(match.status, "live")
        self.assertTrue(is_deciding_set_started(match))

    def test_in_play_status_label_is_live_even_when_flag_is_false(self):
        row = {"runnerName1":"Player One","runnerName2":"Player Two","CompetionName":"ATP Test",
               "eventId":"status-live","isInPlay":0,"eventStatus":"IN_PLAY","score":"(1) 0 - 0 (1)"}
        match = parse_live_rows([row])[0]
        self.assertEqual(match.status, "live")
        self.assertTrue(is_deciding_set_started(match))

    def test_inplay_status_label_is_live_even_when_flag_is_false(self):
        row = {"runnerName1":"Player One","runnerName2":"Player Two","CompetionName":"ATP Test",
               "eventId":"status-inplay","isInPlay":0,"eventStatus":"INPLAY","score":"(1) 0 - 0 (1)"}
        match = parse_live_rows([row])[0]
        self.assertEqual(match.status, "live")
        self.assertTrue(is_deciding_set_started(match))



    def test_raw_row_diagnostics_explain_skipped_identity_fields(self):
        output = io.StringIO()
        rows = [
            {"runnerName1":"Nicolas Jarry","runnerName2":"Ignacio Monzon","eventId":"j1",
             "isInPlay":0,"score":"(0) 0 - 0 (0)"},
            {"runnerName1":"A Player","runnerName2":"B Player","CompetionName":"ATP Test",
             "eventId":"ok1","isInPlay":1,"score":"(1) 0 - 0 (1)"},
        ]
        with patch("sys.stdout", output):
            matches = parse_live_rows(rows)
        diagnostics = [line for line in output.getvalue().splitlines()
                       if line.startswith("SKYFAIR_RAW_ROW_DIAG ")]
        import json
        records = [json.loads(line.split(" ", 1)[1]) for line in diagnostics]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["outcome"], "IDENTITY_ACCEPTED")
        self.assertIsNone(records[0]["reason"])
        self.assertEqual(records[0]["identity_fallback"], "EXACT_UNIQUE_PLAYER_PAIR_AND_EVENT_ID")
        self.assertEqual(records[0]["player1"], "Nicolas Jarry")
        self.assertEqual(records[0]["player2"], "Ignacio Monzon")
        self.assertEqual(records[1]["outcome"], "IDENTITY_ACCEPTED")
        self.assertEqual(len(matches), 1)

    def test_missing_tournament_accepted_for_unique_pair_and_event_id_but_not_alerted(self):
        row = {"runnerName1":"Jacopo Berrettini","runnerName2":"Pavel Lagutin",
               "eventId":"lagutin-live","isInPlay":1,"score":"(1) 0 - 1 (1)"}
        output = io.StringIO()
        with patch("sys.stdout", output):
            matches = parse_live_rows([row])
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].tournament_name, "")
        self.assertIn("EXACT_UNIQUE_PLAYER_PAIR_AND_EVENT_ID", output.getvalue())
        self.assertFalse(is_deciding_set_started(matches[0]))
        self.assertFalse(is_deciding_set_in_progress(matches[0]))

    def test_missing_tournament_upcoming_event_is_counted_without_becoming_live(self):
        row = {"runnerName1":"Dmitry Popko","runnerName2":"Cagan Tufekci",
               "eventId":"upcoming-1","CompetionId":"1234","isInPlay":False}
        matches = parse_live_rows([row])
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].status, "active")
        self.assertIsNone(matches[0].sets)
        self.assertFalse(is_deciding_set_started(matches[0]))

    def test_missing_tournament_duplicate_player_pair_remains_rejected(self):
        rows = [
            {"runnerName1":"Player One","runnerName2":"Player Two","eventId":"e1","isInPlay":1,"score":"(1) 0 - 1 (1)"},
            {"runnerName1":"Player Two","runnerName2":"Player One","eventId":"e2","isInPlay":1,"score":"(1) 0 - 2 (1)"},
        ]
        self.assertEqual(parse_live_rows(rows), [])

    def test_raw_row_diagnostics_include_score_related_payload_fields(self):
        row = {"runnerName1":"A Player","runnerName2":"B Player","CompetionName":"ATP Test",
               "eventId":"diag-1","isInPlay":True,"score":"",
               "setScore":"1-1","currentGameScore":"0-0","unrelated":"ignored"}
        output = io.StringIO()
        with patch("sys.stdout", output):
            parse_live_rows([row])
        self.assertIn('"setScore": "1-1"', output.getvalue())
        self.assertIn('"currentGameScore": "0-0"', output.getvalue())
        import json
        diagnostic = json.loads(output.getvalue().split(" ", 1)[1])
        self.assertNotIn("unrelated", diagnostic["score_related_fields"])

    def test_raw_row_diagnostics_report_non_object_rows(self):
        output = io.StringIO()
        with patch("sys.stdout", output):
            self.assertEqual(parse_live_rows([None]), [])
        self.assertIn('"outcome": "SKIPPED_NON_OBJECT"', output.getvalue())

    def test_unknown_api_schema_is_reported_as_recoverable_feed_error(self):
        with patch("skyfair247_source.urllib.request.urlopen",
                   return_value=io.BytesIO(b'{"unexpected":[]}')):
            with self.assertRaises(SkyfairFetchError):
                fetch_live_board(retries=0)

    def test_http_403_is_reported_as_feed_error_not_unhandled_exception(self):
        error = urllib.error.HTTPError("https://example.test", 403, "blocked", {}, None)
        with patch("skyfair247_source.urllib.request.urlopen", side_effect=error):
            with self.assertRaises(SkyfairFetchError):
                fetch_live_board(retries=0)


    def test_missing_tournament_duplicate_pair_remains_rejected_even_with_live_status_labels(self):
        rows = [
            {"runnerName1":"Player One","runnerName2":"Player Two","eventId":"x1",
             "isInPlay":0,"eventStatus":"LIVE","score":"(1) 0 - 1 (1)"},
            {"runnerName1":"Player Two","runnerName2":"Player One","eventId":"x2",
             "isInPlay":0,"eventStatus":"LIVE","score":"(1) 0 - 2 (1)"},
        ]
        self.assertEqual(parse_live_rows(rows), [])

if __name__ == "__main__":
    unittest.main()


    def test_missing_tournament_accepts_unique_pair_with_explicit_live_status(self):
        row = {"runnerName1":"Jacopo Berrettini","runnerName2":"Pavel Lagutin",
               "eventId":"lagutin-live-status","isInPlay":0,"eventStatus":"IN_PLAY",
               "score":"(1) 0 - 1 (1)"}
        output = io.StringIO()
        with patch("sys.stdout", output):
            matches = parse_live_rows([row])
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].source_event_id, "lagutin-live-status")
        self.assertIn("EXACT_UNIQUE_PLAYER_PAIR_EVENT_ID_AND_LIVE_STATUS", output.getvalue())
