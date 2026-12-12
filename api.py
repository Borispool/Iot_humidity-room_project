import json
import os
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB_PATH = os.getenv("DB_PATH", "iot_room19.db")
API_HOST = os.getenv("API_HOST", "127.0.0.1")
API_PORT = int(os.getenv("API_PORT", "8000"))
KNOWN_DEVICES = {"room-19"}

DEVICE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")

HTML_PAGE = """<!DOCTYPE html>
<html lang="uk">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Моніторинг IoT — Кімната 19</title>
  <style>
    body { font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 24px; }
    .container { max-width: 960px; margin: 0 auto; }
    h1 { margin-top: 0; font-size: 1.5rem; }
    .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 16px; margin-bottom: 24px; }
    .card { background: #1e293b; border-radius: 10px; padding: 16px; border: 1px solid #334155; }
    .label { font-size: 0.85rem; color: #94a3b8; margin-bottom: 6px; }
    .value { font-size: 1.8rem; font-weight: 700; }
    .meta { font-size: 0.8rem; color: #94a3b8; margin-top: 8px; line-height: 1.4; }
    .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 0.75rem; font-weight: 600; }
    .badge-ok { background: #14532d; color: #86efac; }
    .badge-warn { background: #713f12; color: #fde047; }
    .badge-err { background: #7f1d1d; color: #fca5a5; }
    .badge-info { background: #1e3a8a; color: #93c5fd; }
    table { width: 100%; border-collapse: collapse; background: #1e293b; border-radius: 10px; overflow: hidden; margin-bottom: 24px; }
    th, td { padding: 10px 12px; text-align: left; border-bottom: 1px solid #334155; font-size: 0.85rem; }
    th { background: #0f172a; color: #94a3b8; }
    h2 { font-size: 1.1rem; margin: 20px 0 10px; }
  </style>
</head>
<body>
  <div class="container">
    <h1>Моніторинг вологості — пристрій <code>room-19</code></h1>
    <div class="cards">
      <div class="card">
        <div class="label">Поточна вологість</div>
        <div class="value" id="humidity">—</div>
        <div class="meta" id="humidity-meta">Очікування даних...</div>
      </div>
      <div class="card">
        <div class="label">Стан зволожувача</div>
        <div class="value" id="state">—</div>
        <div class="meta" id="cmd-meta">Команд ще не було</div>
      </div>
    </div>

    <h2>Останні команди та ACK</h2>
    <table>
      <thead>
        <tr><th>command_id</th><th>Дія</th><th>Статус</th><th>Видано (UTC)</th><th>ACK (UTC)</th></tr>
      </thead>
      <tbody id="commands-body"></tbody>
    </table>

    <h2>Історія телеметрії (останні 30 подій)</h2>
    <table>
      <thead>
        <tr><th>event_id</th><th>Значення</th><th>Джерело</th><th>observed_at</th><th>received_at</th></tr>
      </thead>
      <tbody id="events-body"></tbody>
    </table>
  </div>

  <script>
    function statusBadge(status) {
      if (status === 'applied') return '<span class="badge badge-ok">applied</span>';
      if (status === 'pending') return '<span class="badge badge-warn">pending</span>';
      if (status === 'unknown' || status === 'rejected') return '<span class="badge badge-err">' + status + '</span>';
      return '<span class="badge badge-info">' + (status || '—') + '</span>';
    }

    async function refresh() {
      const [latestRes, eventsRes, cmdsRes] = await Promise.all([
        fetch('/api/devices/room-19/latest'),
        fetch('/api/devices/room-19/events?limit=30'),
        fetch('/api/devices/room-19/commands?limit=10')
      ]);

      const latest = await latestRes.json();
      const events = await eventsRes.json();
      const cmds = await cmdsRes.json();

      if (latest.latest_event) {
        const e = latest.latest_event;
        document.getElementById('humidity').textContent = e.value + ' ' + e.unit;
        document.getElementById('humidity-meta').innerHTML =
          'Джерело: <span class="badge badge-info">' + e.source + '</span><br>' +
          'observed_at: ' + e.observed_at + '<br>' +
          'received_at: ' + e.received_at;
      }

      document.getElementById('state').textContent = latest.humidifier_state;
      if (latest.last_command) {
        const c = latest.last_command;
        document.getElementById('cmd-meta').innerHTML =
          'Остання команда: <code>' + c.action + '</code> ' + statusBadge(c.status) + '<br>' +
          'ID: ' + c.command_id + (c.ack_at ? '<br>ACK: ' + c.ack_at : '');
      }

      document.getElementById('commands-body').innerHTML = cmds.commands.map(c =>
        `<tr>
          <td><code>${c.command_id}</code></td>
          <td>${c.action}</td>
          <td>${statusBadge(c.status)}</td>
          <td>${c.issued_at}</td>
          <td>${c.ack_at || '—'}</td>
        </tr>`
      ).join('') || '<tr><td colspan="5">Немає записів</td></tr>';

      document.getElementById('events-body').innerHTML = events.events.slice().reverse().map(e =>
        `<tr>
          <td><code>${e.event_id}</code></td>
          <td>${e.value} ${e.unit}</td>
          <td><span class="badge badge-info">${e.source}</span></td>
          <td>${e.observed_at}</td>
          <td>${e.received_at}</td>
        </tr>`
      ).join('') || '<tr><td colspan="5">Немає записів</td></tr>';
    }

    refresh();
    setInterval(refresh, 3000);
  </script>
</body>
</html>
"""


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def derive_state(last_cmd: dict | None) -> str:
    if not last_cmd:
        return "Вимкнено (початковий стан)"
    if last_cmd["status"] == "unknown":
        return "Невідомо (тайм-аут ACK)"
    if last_cmd["status"] == "pending":
        return "Очікування ACK..."
    if last_cmd["status"] == "applied":
        return "Увімкнено" if last_cmd["action"] == "humidify_on" else "Вимкнено"
    return f"Невідомо ({last_cmd['status']})"


class ApiHandler(BaseHTTPRequestHandler):
    def send_json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, status: int, html: str):
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/":
            self.send_html(200, HTML_PAGE)
            return

        parts = [p for p in path.split("/") if p]
        if len(parts) != 4 or parts[0] != "api" or parts[1] != "devices":
            self.send_json(404, {"error": "route_not_found"})
            return

        device_id, resource = parts[2], parts[3]
        if not DEVICE_ID_RE.match(device_id) or device_id not in KNOWN_DEVICES:
            self.send_json(404, {"error": "unknown_device", "device_id": device_id})
            return

        with get_db() as conn:
            if resource == "latest":
                ev = conn.execute(
                    """
                    SELECT event_id, device_id, observed_at, received_at, metric, value, unit, source
                    FROM telemetry
                    WHERE device_id = ?
                    ORDER BY rowid DESC
                    LIMIT 1
                    """,
                    (device_id,),
                ).fetchone()

                cmd = conn.execute(
                    """
                    SELECT command_id, device_id, action, issued_at, expires_at, status, ack_at, reason
                    FROM commands
                    WHERE device_id = ?
                    ORDER BY rowid DESC
                    LIMIT 1
                    """,
                    (device_id,),
                ).fetchone()

                last_cmd = dict(cmd) if cmd else None
                self.send_json(200, {
                    "device_id": device_id,
                    "latest_event": dict(ev) if ev else None,
                    "last_command": last_cmd,
                    "humidifier_state": derive_state(last_cmd),
                })
                return

            if resource in ("events", "commands"):
                raw_limit = query.get("limit", ["30"])[0]
                try:
                    limit = int(raw_limit)
                    if not (1 <= limit <= 100):
                        raise ValueError
                except ValueError:
                    self.send_json(400, {"error": "invalid_limit", "allowed": "1..100"})
                    return

                if resource == "events":
                    rows = conn.execute(
                        """
                        SELECT event_id, device_id, observed_at, received_at, metric, value, unit, source
                        FROM (
                            SELECT rowid AS rid, * FROM telemetry WHERE device_id = ? ORDER BY rowid DESC LIMIT ?
                        )
                        ORDER BY rid ASC
                        """,
                        (device_id, limit),
                    ).fetchall()
                    self.send_json(200, {"device_id": device_id, "count": len(rows), "events": [dict(r) for r in rows]})
                else:
                    rows = conn.execute(
                        """
                        SELECT command_id, device_id, action, issued_at, expires_at, status, ack_at, reason
                        FROM commands
                        WHERE device_id = ?
                        ORDER BY rowid DESC
                        LIMIT ?
                        """,
                        (device_id, limit),
                    ).fetchall()
                    self.send_json(200, {"device_id": device_id, "count": len(rows), "commands": [dict(r) for r in rows]})
                return

        self.send_json(404, {"error": "route_not_found"})


def main():
    server = ThreadingHTTPServer((API_HOST, API_PORT), ApiHandler)
    print(f"[API] Сервер запущено: http://{API_HOST}:{API_PORT}")
    print(f"[API] Маршрути: / , /api/devices/room-19/latest , /api/devices/room-19/events?limit=30")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[API] Зупинка сервера...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()