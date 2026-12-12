import json
import sqlite3
import unittest
from unittest.mock import MagicMock, patch

import backend


def make_memory_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE telemetry (
            event_id TEXT PRIMARY KEY,
            device_id TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            received_at TEXT NOT NULL,
            metric TEXT NOT NULL,
            value REAL NOT NULL,
            unit TEXT NOT NULL,
            source TEXT NOT NULL
        );
        CREATE TABLE commands (
            command_id TEXT PRIMARY KEY,
            device_id TEXT NOT NULL,
            action TEXT NOT NULL,
            issued_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            status TEXT NOT NULL,
            ack_at TEXT,
            reason TEXT
        );
    """)
    return conn


def make_event(event_id="ev-1", value=31.5, unit="%", device_id="room-19"):
    return {
        "schema_version": 1,
        "event_id": event_id,
        "device_id": device_id,
        "observed_at": "2026-12-12T12:00:00Z",
        "metric": "humidity",
        "value": value,
        "unit": unit,
        "source": "simulated",
    }


class TestHumidityPolicy(unittest.TestCase):
    def setUp(self):
        self.conn = make_memory_db()
        self.engine = backend.HumidityRuleEngine(self.conn)
        self.client = MagicMock()

    def tearDown(self):
        self.conn.close()

    @patch("backend.RULE_DURATION_SEC", 600)
    @patch("backend.time.monotonic")
    def test_t1_low_humidity_triggers_humidify_on(self, mock_time):
        """T1: Вологість < 35% протягом 10 хв (600с) -> команда humidify_on."""
        mock_time.return_value = 1000.0
        self.engine.evaluate(32.0, self.client)
        self.client.publish.assert_not_called()

        mock_time.return_value = 1600.0
        self.engine.evaluate(31.5, self.client)
        self.client.publish.assert_called_once()

        topic, payload_str = self.client.publish.call_args[0]
        payload = json.loads(payload_str)
        self.assertEqual(topic, backend.TOPIC_COMMAND)
        self.assertEqual(payload["action"], "humidify_on")

    @patch("backend.RULE_DURATION_SEC", 600)
    @patch("backend.time.monotonic")
    def test_t2_boundary_35_does_not_trigger(self, mock_time):
        """T2: Граничне значення рівно 35.0% не запускає таймер і не шле команду."""
        mock_time.return_value = 1000.0
        self.engine.evaluate(35.0, self.client)
        mock_time.return_value = 2000.0
        self.engine.evaluate(35.0, self.client)
        self.client.publish.assert_not_called()
        self.assertIsNone(self.engine.low_since)

    @patch("backend.RULE_DURATION_SEC", 600)
    @patch("backend.time.monotonic")
    def test_t3_recovery_triggers_humidify_off(self, mock_time):
        """T3: Повернення вологості >= 35% після увімкнення -> команда humidify_off."""
        mock_time.return_value = 1000.0
        self.engine.evaluate(30.0, self.client)
        mock_time.return_value = 1605.0
        self.engine.evaluate(30.0, self.client)

        cmd_id = self.engine.pending_cmd_id
        self.engine.handle_ack({"command_id": cmd_id, "status": "applied"})
        self.assertTrue(self.engine.humidifier_active)

        mock_time.return_value = 1620.0
        self.engine.evaluate(42.0, self.client)
        self.assertEqual(self.client.publish.call_count, 2)
        last_payload = json.loads(self.client.publish.call_args[0][1])
        self.assertEqual(last_payload["action"], "humidify_off")

    def test_t4_duplicate_event_id_ignored(self):
        """T4: Дублікат event_id ігнорується (ідемпотентність БД)."""
        ev = make_event(event_id="dup-100", value=31.0)
        self.assertTrue(self.engine.save_telemetry(ev))
        self.assertFalse(self.engine.save_telemetry(ev))

        count = self.conn.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0]
        self.assertEqual(count, 1)

    def test_t5_invalid_payload_rejected(self):
        """T5: Текст замість числа, вихід за 0..100% або чужа одиниця -> відхилено."""
        self.assertFalse(self.engine.save_telemetry(make_event("bad-1", value="thirty")))
        self.assertFalse(self.engine.save_telemetry(make_event("bad-2", value=120.5)))
        self.assertFalse(self.engine.save_telemetry(make_event("bad-3", value=-5.0)))
        self.assertFalse(self.engine.save_telemetry(make_event("bad-4", value=30.0, unit="C")))

        count = self.conn.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0]
        self.assertEqual(count, 0)

    def test_t6_wrong_device_id_rejected(self):
        """T6: Невідповідний device_id у payload відхиляється."""
        self.assertFalse(self.engine.save_telemetry(make_event("ev-wrong", device_id="room-99")))
        count = self.conn.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0]
        self.assertEqual(count, 0)

    @patch("backend.RULE_DURATION_SEC", 15)
    @patch("backend.time.monotonic")
    def test_t7_ack_timeout_sets_unknown(self, mock_time):
        """T7: Відсутність ACK довше дедлайну переводить команду в статус 'unknown'."""
        mock_time.return_value = 100.0
        self.engine.evaluate(28.0, self.client)
        mock_time.return_value = 120.0
        self.engine.evaluate(28.0, self.client)

        cmd_id = self.engine.pending_cmd_id
        self.assertIsNotNone(cmd_id)

        mock_time.return_value = 140.0  # > ACK_TIMEOUT_SEC (15с)
        self.engine.check_timeouts()

        row = self.conn.execute("SELECT status, reason FROM commands WHERE command_id = ?", (cmd_id,)).fetchone()
        self.assertEqual(row, ("unknown", "ack_timeout"))
        self.assertIsNone(self.engine.pending_cmd_id)
        self.assertFalse(self.engine.humidifier_active)

    @patch("backend.RULE_DURATION_SEC", 15)
    @patch("backend.time.monotonic")
    def test_t8_no_command_spam_while_active(self, mock_time):
        """T8: Поки зволожувач уже увімкнений, повторні команди humidify_on не надсилаються."""
        mock_time.return_value = 100.0
        self.engine.evaluate(30.0, self.client)
        mock_time.return_value = 120.0
        self.engine.evaluate(30.0, self.client)

        self.engine.handle_ack({"command_id": self.engine.pending_cmd_id, "status": "applied"})

        mock_time.return_value = 150.0
        self.engine.evaluate(29.0, self.client)
        self.assertEqual(self.client.publish.call_count, 1)

    @patch("backend.RULE_DURATION_SEC", 600)
    @patch("backend.time.monotonic")
    def test_t9_brief_recovery_resets_timer(self, mock_time):
        """T9: Короткочасне повернення в норму скидає 10-хвилинний таймер."""
        mock_time.return_value = 1000.0
        self.engine.evaluate(30.0, self.client)
        mock_time.return_value = 1400.0  # 400с < 600с
        self.engine.evaluate(40.0, self.client)  # скидання
        mock_time.return_value = 1410.0
        self.engine.evaluate(30.0, self.client)  # новий старт
        mock_time.return_value = 1700.0  # минуло лише 290с
        self.engine.evaluate(30.0, self.client)

        self.client.publish.assert_not_called()

    @patch("backend.RULE_DURATION_SEC", 15)
    @patch("backend.time.monotonic")
    def test_t10_ack_applied_updates_db(self, mock_time):
        """T10: Коректний ACK оновлює статус команди в БД на 'applied'."""
        mock_time.return_value = 100.0
        self.engine.evaluate(30.0, self.client)
        mock_time.return_value = 120.0
        self.engine.evaluate(30.0, self.client)

        cmd_id = self.engine.pending_cmd_id
        self.engine.handle_ack({
            "command_id": cmd_id,
            "status": "applied",
            "ack_at": "2026-12-12T12:00:25Z",
        })

        row = self.conn.execute("SELECT status, ack_at FROM commands WHERE command_id = ?", (cmd_id,)).fetchone()
        self.assertEqual(row, ("applied", "2026-12-12T12:00:25Z"))


if __name__ == "__main__":
    unittest.main()