import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from skyfair247_alert import scan_once


class FullFeedMonitoringTests(unittest.TestCase):
    def match(self, event_key, score, sets=(1, 1)):
        return SimpleNamespace(
            player1="Player One",
            player2="Player Two",
            tournament_name="ATP Test",
            event_key=event_key,
            source_event_id=event_key,
            status="live",
            sets=sets,
            set_scores=(),
            raw_score=score,
            raw_payload={},
        )

    def test_scan_alerts_at_deciding_set_opening_and_recovers_late_detection(self):
        qualifying = self.match("event-qualifies", "(1) 0 - 0 (1)")
        progressed = self.match("event-progressed", "(1) 2 - 0 (1)")
        with tempfile.TemporaryDirectory() as folder:
            state_path = Path(folder) / "alerted_events.json"
            with (
                patch("skyfair247_alert.STATE_PATH", state_path),
                patch("skyfair247_alert.fetch_live_board", return_value=[qualifying, progressed]),
                patch("skyfair247_alert.diagnose_live_feed"),
                patch("skyfair247_alert.telegram_send") as send,
            ):
                self.assertEqual(scan_once(), 2)
                self.assertEqual(send.call_count, 2)
                messages = [call.args[0] for call in send.call_args_list]
                self.assertIn("🎾 DECIDING SET STARTED", messages[0])
                self.assertIn("🎾 DECIDING SET IN PROGRESS (LATE DETECTION)", messages[1])
                self.assertIn("Sets: 1-1\\nLive score:", messages[0])
                state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(
                    set(state["deciding_set_alerted_event_ids"]),
                    {"event-qualifies", "event-progressed"},
                )

    def test_same_feed_event_is_not_sent_twice(self):
        qualifying = self.match("event-once-only", "(1) 0 - 0 (1)")
        with tempfile.TemporaryDirectory() as folder:
            state_path = Path(folder) / "alerted_events.json"
            with (
                patch("skyfair247_alert.STATE_PATH", state_path),
                patch("skyfair247_alert.fetch_live_board", return_value=[qualifying]),
                patch("skyfair247_alert.diagnose_live_feed"),
                patch("skyfair247_alert.telegram_send") as send,
            ):
                self.assertEqual(scan_once(), 1)
                self.assertEqual(scan_once(), 0)
                send.assert_called_once()

    def test_deciding_set_alert_displays_native_runner_matched_volumes(self):
        qualifying = self.match("event-with-volume", "(1) 0 - 0 (1)")

        class VolumeStub:
            last_error = ""

            def snapshot_for_match(self, player_a, player_b, tournament):
                return {
                    "player_a": player_a, "player_b": player_b,
                    "player_a_volume": 125.50, "player_b_volume": 98.25,
                    "total_match_volume": 223.75, "currency": "GBP",
                    "captured_at": "2026-12-09T00:00:00+00:00",
                }

        with tempfile.TemporaryDirectory() as folder:
            state_path = Path(folder) / "alerted_events.json"
            with (
                patch("skyfair247_alert.STATE_PATH", state_path),
                patch("skyfair247_alert.fetch_live_board", return_value=[qualifying]),
                patch("skyfair247_alert.diagnose_live_feed"),
                patch("skyfair247_alert.telegram_send", return_value=777) as send,
                patch("skyfair247_alert.telegram_edit", return_value=True) as edit,
            ):
                scan_once(volume_monitor=VolumeStub())
                initial_message = send.call_args.args[0]
                self.assertIn("PLAYER VOLUMES: CHECKING LIVE SNAPSHOT", initial_message)
                edit.assert_called_once()
                self.assertEqual(edit.call_args.args[0], 777)
                volume_message = edit.call_args.args[1]
                self.assertIn("Player One\n£125.50", volume_message)
                self.assertIn("Player Two\n£98.25", volume_message)
                self.assertIn("TOTAL MATCH VOLUME: £223.75", volume_message)
                self.assertNotIn("PLAYER VOLUMES: UNAVAILABLE", volume_message)


    def test_existing_alert_is_edited_with_latest_volume_after_two_minutes(self):  # GBP snapshot regression
        active = self.match("event-live-update", "(1) 3 - 2 (1)")
        state = {
            "schema_version": 3,
            "sent_event_ids": [],
            "final_alerted_event_ids": [],
            "deciding_set_alerted_event_ids": ["event-live-update"],
            "active_alerts": {
                "event-live-update": {
                    "message_id": 777,
                    "last_update_epoch": 1,
                    "finished": False,
                    "late_detection": True,
                }
            },
        }

        class VolumeStub:
            last_error = ""

            def snapshot_for_match(self, player_a, player_b, tournament):
                return {
                    "player_a": player_a, "player_b": player_b,
                    "player_a_volume": 135.50, "player_b_volume": 102.25,
                    "total_match_volume": 237.75, "currency": "GBP",
                    "captured_at": "2026-12-09T00:02:00+00:00",
                }

        with tempfile.TemporaryDirectory() as folder:
            state_path = Path(folder) / "alerted_events.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            with (
                patch("skyfair247_alert.STATE_PATH", state_path),
                patch("skyfair247_alert.fetch_live_board", return_value=[active]),
                patch("skyfair247_alert.diagnose_live_feed"),
                patch("skyfair247_alert.telegram_edit", return_value=True) as edit,
            ):
                scan_once(volume_monitor=VolumeStub())
                edit.assert_called_once()
                self.assertEqual(edit.call_args.args[0], 777)
                self.assertIn("Player One\n£135.50", edit.call_args.args[1])
                self.assertIn("Player Two\n£102.25", edit.call_args.args[1])
                self.assertIn("TOTAL MATCH VOLUME: £237.75", edit.call_args.args[1])
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertGreater(saved["active_alerts"]["event-live-update"]["last_update_epoch"], 1)

    def test_missing_source_is_preserved_and_marked_not_assumed_finished(self):
        state = {
            "schema_version": 3,
            "sent_event_ids": [],
            "final_alerted_event_ids": [],
            "deciding_set_alerted_event_ids": ["event-temporarily-absent"],
            "active_alerts": {
                "event-temporarily-absent": {
                    "message_id": 779,
                    "last_update_epoch": 100,
                    "finished": False,
                }
            },
        }
        with tempfile.TemporaryDirectory() as folder:
            state_path = Path(folder) / "alerted_events.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            with (
                patch("skyfair247_alert.STATE_PATH", state_path),
                patch("skyfair247_alert.fetch_live_board", return_value=[]),
                patch("skyfair247_alert.diagnose_live_feed"),
                patch("skyfair247_alert.telegram_edit") as edit,
            ):
                self.assertEqual(scan_once(), 0)
                edit.assert_not_called()
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                record = saved["active_alerts"]["event-temporarily-absent"]
                self.assertFalse(record["finished"])
                self.assertEqual(record["source_missing_observations"], 1)
                self.assertIn("source_missing_since_epoch", record)

    def test_finished_match_gets_final_edit_even_before_two_minutes(self):
        finished = self.match("event-finished-update", "(2) 0 - 0 (1)", sets=(2, 1))
        finished.status = "finished"
        state = {
            "schema_version": 3,
            "sent_event_ids": [],
            "final_alerted_event_ids": [],
            "deciding_set_alerted_event_ids": ["event-finished-update"],
            "active_alerts": {
                "event-finished-update": {
                    "message_id": 778,
                    "last_update_epoch": 9999999999,
                    "finished": False,
                }
            },
        }
        with tempfile.TemporaryDirectory() as folder:
            state_path = Path(folder) / "alerted_events.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            with (
                patch("skyfair247_alert.STATE_PATH", state_path),
                patch("skyfair247_alert.fetch_live_board", return_value=[finished]),
                patch("skyfair247_alert.diagnose_live_feed"),
                patch("skyfair247_alert.telegram_edit", return_value=True) as edit,
            ):
                scan_once()
                edit.assert_called_once()
                self.assertIn("DECIDING SET COMPLETED", edit.call_args.args[1])
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertTrue(saved["active_alerts"]["event-finished-update"]["finished"])


    def test_telegram_send_rejection_fails_the_monitor_cycle(self):
        qualifying = self.match("event-telegram-rejected", "(1) 0 - 0 (1)")
        with tempfile.TemporaryDirectory() as folder:
            state_path = Path(folder) / "alerted_events.json"
            with (
                patch("skyfair247_alert.STATE_PATH", state_path),
                patch("skyfair247_alert.fetch_live_board", return_value=[qualifying]),
                patch("skyfair247_alert.diagnose_live_feed"),
                patch("skyfair247_alert.telegram_send", side_effect=RuntimeError("chat not found")),
            ):
                with self.assertRaisesRegex(RuntimeError, "Telegram delivery/edit operation"):
                    scan_once()
            if state_path.exists():
                state = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertNotIn("event-telegram-rejected", state["deciding_set_alerted_event_ids"])

if __name__ == "__main__":
    unittest.main()
