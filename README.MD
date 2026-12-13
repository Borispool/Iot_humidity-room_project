# IoT-система контролю вологості кімнати (Варіант №19)

Курсовий проєкт із дисципліни **«Програмне забезпечення інтернету речей» (ПЗІР)**  
Національний університет «Львівська політехніка», кафедра ЕОМ.

## Опис системи та правило керування
Система реалізує повний наскрізний цикл IoT: зчитування відносної вологості в кімнаті, передавання телеметрії через MQTT-брокер **Adafruit IO**, валідацію й збереження даних у **SQLite**, автоматичне прийняття рішення, надсилання зворотної команди на мікроконтролер та отримання підтвердження виконання (**application-level ACK**).

- **Пристрій:** `room-19`
- **Правило варіанта №19:** якщо відносна вологість `< 35.0%` триває безперервно протягом `10 хв` (`600 с`), бекенд надсилає команду `humidify_on` (увімкнення зволожувача / LED). При поверненні вологості до `>= 35.0%` таймер скидається й надсилається `humidify_off`.
- **Тайм-аут керування:** якщо агент не повернув `ACK` за `15 с`, команда переходить у статус `unknown` (інтерфейс не відображає хибний стан «увімкнено/вимкнено»).

## Стек та апаратна конфігурація
- **Мікроконтролер:** ESP32-WROOM-32 (`firmware_esp_idf/main/app_main.c`, C / **ESP-IDF v5.3.1**)
- **Цільове залізо:** датчик вологості **BME280** (I2C: GPIO 21/22), Ethernet-контролер **W5500** (SPI: SCK=18, MISO=19, MOSI=23, CS=5), індикаторний **LED** (GPIO 2)
- **Середовище емуляції:** **QEMU 9.0.0 (`qemu-system-xtensa`)** із віртуальним Ethernet-контролером **OpenCores Ethernet MAC (`open_eth`)** та виходом у мережу через `libslirp` (повноцінний стек `esp_eth` + `lwIP` + DHCP)
- **Транспорт / Cloud:** MQTT через **Adafruit IO** (`io.adafruit.com:1883`)
- **Бекенд і БД:** Python 3.11+, `paho-mqtt` 2.x, SQLite 3 (WAL-режим)
- **API та панель:** вбудований HTTP-сервер (`api.py`) на `http://127.0.0.1:8000`
- **Перевірено на ОС:** Manjaro Linux (ESP-IDF v5.3.1, QEMU 9.0.0, Python 3.11+)

## Структура проєкту
```text
.
├── firmware_esp_idf/
│   ├── main/
│   │   ├── app_main.c        # Прошивка ESP32 (ESP-IDF, open_eth, MQTT, ACK, ручний ввід вологості)
│   │   └── CMakeLists.txt
│   ├── CMakeLists.txt
│   └── sdkconfig             # Конфігурація ESP-IDF (CONFIG_EXAMPLE_USE_OPENETH=y)
├── backend.py                # MQTT-обробник, валідація, правило вологості, SQLite, тайм-аут ACK
├── api.py                    # REST API та HTML-панель моніторингу в реальному часі
├── tests/
│   └── test_policy.py        # 10 модульних тестів (T1–T10) на unittest
├── config.example.env        # Шаблон змінних середовища без секретів
├── requirements.txt          # Залежності Python
└── README.md                 # Документація та інструкція запуску
```

## Контракти повідомлень (MQTT / JSON)

- **Телеметрія** (`<AIO_USER>/feeds/room-telemetry`):
  ```json
  {
    "schema_version": 1,
    "event_id": "room-19-eth-123456-1",
    "device_id": "room-19",
    "observed_at": "2026-12-13T00:50:27Z",
    "metric": "humidity",
    "value": 31.5,
    "unit": "%",
    "source": "simulated_eth"
  }
  ```
- **Команда** (`<AIO_USER>/feeds/room-comand`): `command_id`, `device_id`, `action` (`humidify_on` | `humidify_off`), `issued_at`, `expires_at`.
- **Підтвердження ACK** (`<AIO_USER>/feeds/room-ack`): `command_id`, `device_id`, `status` (`applied` | `duplicate` | `rejected`), `ack_at`.

## Запуск із нуля

### 1. Підготовка середовища Python
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Налаштування облікових даних
Створіть у своєму акаунті **Adafruit IO** три фіди: `room-telemetry`, `room-comand`, `room-ack`.  
Експортуйте змінні середовища (приклад у `config.example.env`):

```bash
export AIO_USER="your_adafruit_username"
export AIO_KEY="your_adafruit_io_key"
```

### 3. Запуск бекенду
У штатному режимі (поріг 10 хв = 600 с):
```bash
python -u backend.py
```

У демонстраційному режимі (прискорений таймер 15 с):
```bash
RULE_DURATION_SEC=15 python -u backend.py
```

### 4. Запуск веб-панелі та REST API
У другому терміналі (з активованим `.venv`):
```bash
python api.py
```

- Веб-панель: `http://127.0.0.1:8000/`
- Останній стан і команда: `GET http://127.0.0.1:8000/api/devices/room-19/latest`
- Історія телеметрії: `GET http://127.0.0.1:8000/api/devices/room-19/events?limit=30`
- Історія команд: `GET http://127.0.0.1:8000/api/devices/room-19/commands?limit=10`

### 5. Запуск емуляції ESP32 у QEMU (віртуальний Ethernet `open_eth`)
1. Встановіть ESP-IDF v5.3.1, системний пакет `libslirp` та інструмент `qemu-xtensa` (`python tools/idf_tools.py install qemu-xtensa`).
2. У `firmware_esp_idf/main/app_main.c` локально вкажіть свої `AIO_USER` та `AIO_KEY`.
3. Зберіть і запустіть прошивку в емуляторі:
   ```bash
   source ~/esp/esp-idf/export.sh
   cd firmware_esp_idf
   idf.py build
   idf.py qemu monitor
   ```
4. Після отримання IP-адреси (`10.0.2.15`) та підключення до Adafruit IO вводьте значення вологості прямо в консоль QEMU (наприклад, `30` + `Enter`, потім `42` + `Enter`), щоб перевірити автоматичні переходи `humidify_on` / `humidify_off` та підтвердження `ACK`. *(Вихід із монітора QEMU: `Ctrl + ]`.)*

## Запуск автотестів
Тести працюють ізольовано (SQLite у пам'яті `:memory:`, мок MQTT-клієнта) і не потребують доступу до інтернету:

```bash
python -m unittest discover -s tests -v
```

Покриття: T1 (спрацювання після 600 с), T2 (межа `35.0%`), T3 (відновлення `humidify_off`), T4 (ідемпотентність за `event_id`), T5 (невалідні дані), T6 (чужий `device_id`), T7 (тайм-аут ACK → `unknown`), T8 (захист від повторних команд), T9 (скидання таймера), T10 (оновлення статусу `applied` у БД).

## Обмеження прототипу
- **Емуляція Ethernet та датчика:** замість фізичних модулів W5500 (SPI) та BME280 (I2C) для інтерактивного тестування використано емулятор QEMU з віртуальним контролером OpenCores Ethernet MAC (`open_eth`, `source="simulated_eth"`) та ручним заданням вологості через UART-консоль. Стек TCP/IP (`lwIP`), драйвер `esp_eth` та обмін MQTT працюють нативно.
- **Надійність доставки (QoS 1 + ідемпотентність):** на рівні MQTT використано QoS 1 (*at least once*); можливі мережеві дублікати відфільтровуються за `event_id` у SQLite та `command_id` на ESP32, а фактичне виконання команд підтверджується прикладним `ACK` із тайм-аутом `unknown`.
- **Пам'ять агента:** останній `command_id` зберігається в RAM ESP32 і очищається після перезапуску (для промислової версії потрібне збереження в NVS).
- **Безпека:** у навчальному прототипі використано порт `1883` (без TLS); для реальної експлуатації необхідні MQTTS (`8883`), керування секретами та гістерезис порогу (наприклад, увімкнення `< 35%`, вимкнення `>= 40%`).