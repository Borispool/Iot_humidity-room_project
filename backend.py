import json
import os
import sqlite3
import time
import uuid
from datetime import datetime, timezone, timedelta
from xmlrpc import client
import paho.mqtt.client as mqtt


AIO_SERVER = "io.adafruit.com"
AIO_PORT = 1883
AIO_USER = os.getenv("AIO_USER", "borispool")
AIO_KEY = os.getenv("AIO_KEY", "")

DEVICE_ID = "room-19"
TOPIC_TELEMETRY = f"{AIO_USER}/feeds/room-telemetry"
TOPIC_COMMAND = f"{AIO_USER}/feeds/room-comand"
TOPIC_ACK = f"{AIO_USER}/feeds/room-ack"

HUMIDITY_THRESHOLD = 35.0
RULE_DURATION_SEC = int(os.getenv("RULE_DURATION_SEC", "600"))  # 600с = 10 хв
ACK_TIMEOUT_SEC = 15
DB_PATH = "iot_room19.db"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS telemetry (
            event_id TEXT PRIMARY KEY,
            device_id TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            received_at TEXT NOT NULL,
            metric TEXT NOT NULL,
            value REAL NOT NULL,
            unit TEXT NOT NULL,
            source TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS commands (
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
    conn.commit()
    return conn


class HumidityRuleEngine:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.low_since: float | None = None
        self.humidifier_active: bool = False
        self.pending_cmd_id: str | None = None
        self.pending_deadline: float = 0.0

    def save_telemetry(self, data: dict) -> bool:
        required = ("event_id", "device_id", "observed_at", "metric", "value", "unit", "source")
        if not all(k in data for k in required):
            print("[WARN] Невалідна телеметрія (бракує полів):", data)
            return False

        if str(data["device_id"]) != DEVICE_ID:
            print(f"[WARN] Чужий device_id: {data['device_id']}")
            return False

        if str(data["unit"]) != "%":
            print(f"[WARN] Невалідна одиниця виміру: {data['unit']}")
            return False

        try:
            val = float(data["value"])
        except (ValueError, TypeError):
            print(f"[WARN] Нечислове значення value: {data['value']}")
            return False

        if not (0.0 <= val <= 100.0):
            print(f"[WARN] Значення поза межами 0..100%: {val}")
            return False

        try:
            self.conn.execute(
                """
                INSERT INTO telemetry (event_id, device_id, observed_at, received_at, metric, value, unit, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(data["event_id"]),
                    str(data["device_id"]),
                    str(data["observed_at"]),
                    iso_now(),
                    str(data["metric"]),
                    val,
                    str(data["unit"]),
                    str(data["source"]),
                ),
            )
            self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            print(f"[INFO] Дублікат телеметрії проігноровано: {data['event_id']}")
            return False

    def evaluate(self, humidity: float, client: mqtt.Client):
        now = time.monotonic()

        if humidity < HUMIDITY_THRESHOLD:
            if self.low_since is None:
                self.low_since = now
                print(f"[RULE] Вологість {humidity}% < {HUMIDITY_THRESHOLD}%. Старт таймера ({RULE_DURATION_SEC}с).")
            else:
                elapsed = now - self.low_since
                print(f"[RULE] Низька вологість {humidity}% триває {elapsed:.1f}с / {RULE_DURATION_SEC}с")
                if elapsed >= RULE_DURATION_SEC and not self.humidifier_active and self.pending_cmd_id is None:
                    self.send_command(client, "humidify_on")
        else:
            if self.low_since is not None:
                print(f"[RULE] Вологість {humidity}% повернулась у норму. Скидання таймера.")
                self.low_since = None
            if self.humidifier_active and self.pending_cmd_id is None:
                self.send_command(client, "humidify_off")

    def send_command(self, client: mqtt.Client, action: str):
        cmd_id = f"cmd-{uuid.uuid4().hex[:8]}"
        issued = utc_now()
        expires = issued + timedelta(seconds=ACK_TIMEOUT_SEC)

        payload = {
            "command_id": cmd_id,
            "device_id": DEVICE_ID,
            "action": action,
            "issued_at": issued.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

        self.conn.execute(
            """
            INSERT INTO commands (command_id, device_id, action, issued_at, expires_at, status)
            VALUES (?, ?, ?, ?, ?, 'pending')
            """,
            (cmd_id, DEVICE_ID, action, payload["issued_at"], payload["expires_at"]),
        )
        self.conn.commit()

        client.publish(TOPIC_COMMAND, json.dumps(payload), qos=1)
        self.pending_cmd_id = cmd_id
        self.pending_deadline = time.monotonic() + ACK_TIMEOUT_SEC
        print(f"[CMD ->] Надіслано {action} ({cmd_id})")

    def handle_ack(self, data: dict):
        cmd_id = data.get("command_id")
        status = data.get("status")
        ack_at = data.get("ack_at", iso_now())
        reason = data.get("reason")

        if not cmd_id or not status:
            print("[WARN] Невалідний ACK:", data)
            return

        row = self.conn.execute(
            "SELECT action FROM commands WHERE command_id = ?", (cmd_id,)
        ).fetchone()

        if not row:
            print(f"[INFO] ACK для сторонньої/ручної команди {cmd_id}: {status}")
            return

        action = row[0]
        self.conn.execute(
            "UPDATE commands SET status = ?, ack_at = ?, reason = ? WHERE command_id = ?",
            (status, ack_at, reason, cmd_id),
        )
        self.conn.commit()

        if cmd_id == self.pending_cmd_id:
            self.pending_cmd_id = None
            if status == "applied":
                self.humidifier_active = (action == "humidify_on")

        print(f"[ACK <-] {cmd_id} ({action}) -> {status}")

    def check_timeouts(self):
        if self.pending_cmd_id and time.monotonic() > self.pending_deadline:
            print(f"[TIMEOUT] Немає ACK для {self.pending_cmd_id} -> статус 'unknown'")
            self.conn.execute(
                "UPDATE commands SET status = 'unknown', reason = 'ack_timeout' WHERE command_id = ?",
                (self.pending_cmd_id,),
            )
            self.conn.commit()
            self.pending_cmd_id = None


def main():
    if not AIO_KEY:
        raise SystemExit("Помилка: задай змінну середовища AIO_KEY перед запуском.")

    conn = init_db()
    engine = HumidityRuleEngine(conn)

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code == 0:
            print(f"[MQTT] Підключено до {AIO_SERVER}")
            client.subscribe([(TOPIC_TELEMETRY, 1), (TOPIC_ACK, 1)])
            print(f"[MQTT] Підписка на {TOPIC_TELEMETRY} та {TOPIC_ACK}")
        else:
            print(f"[MQTT] Помилка підключення: {reason_code}")

    def on_message(client, userdata, msg):
        raw = msg.payload.decode("utf-8", errors="replace").strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            print(f"[WARN] Не JSON у {msg.topic}: {raw}")
            return

        if msg.topic == TOPIC_TELEMETRY:
            if isinstance(data, (int, float)):
                data = {
                    "event_id": f"{DEVICE_ID}-{uuid.uuid4().hex[:8]}",
                    "device_id": DEVICE_ID,
                    "observed_at": iso_now(),
                    "metric": "humidity",
                    "value": float(data),
                    "unit": "%",
                    "source": "simulated",
                }
            if isinstance(data, dict) and engine.save_telemetry(data) and data.get("metric") == "humidity":
                print(f"[TELEMETRY <-] {data['value']}%")
                engine.evaluate(float(data["value"]), client)
        elif msg.topic == TOPIC_ACK:
            if isinstance(data, dict):
                engine.handle_ack(data)

    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"backend-room19-{uuid.uuid4().hex[:6]}",
    )
    client.username_pw_set(AIO_USER, AIO_KEY)
    client.on_connect = on_connect
    client.on_message = on_message

    client.connect(AIO_SERVER, AIO_PORT, keepalive=30)
    client.loop_start()

    print(f"[START] Бекенд запущено. Поріг: <{HUMIDITY_THRESHOLD}% протягом {RULE_DURATION_SEC}с.")
    try:
        while True:
            engine.check_timeouts()
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[STOP] Зупинка бекенду...")
    finally:
        client.loop_stop()
        client.disconnect()
        conn.close()


if __name__ == "__main__":
    main()