# Neatsvor X600 Pro — локализация и свой сервер на пылесосе (BlackVision)

Опыт отвязки робота-пылесоса **Neatsvor X600 Pro** (платформа **BlackVision**, внутренняя модель `x580s`) от китайского облака и управления из своей локальной сети: **свой MQTT-брокер, веб-пульт и REST API работают прямо на пылесосе** (`vacuumd`), без ПК и без внешнего сервера. Протокол устройства восстановлен реверс-инжинирингом (MQTT + gzip + protobuf).

> Всё сделано на своём устройстве, в образовательных и совместимостных целях. Приватные данные (пароли, ключи, MAC, Wi-Fi, образы прошивки, карта квартиры) в репозиторий не включены. Повторение — на свой страх и риск; перед изменениями делайте бэкап данных устройства.

![Веб-пульт Neatsvor X600 Pro: кабина звездолёта, режим 2D-карты](docs/screenshot.png)

*Финальный веб-пульт: кабина звездолёта с 3D-диорамой и 2D-картой, комнаты и режим уборки «Обычная / Квадратами 2×2», точки Т1–Т3 под джойстиком ручного управления, тяга и журнал.*

![3D-диорама карты, космос и синхронный 2D-монитор](docs/screenshot_3d.png)

## English TL;DR

Local, cloud-free control for a **Neatsvor X600 Pro / BlackVision x580s** robot vacuum. Everything runs **on the robot itself**: a self-contained Go daemon (`stage3/vacuumd`) provides an embedded MQTT broker (robot's `bvclient` connects to `127.0.0.1:8011`), an HTTP/WebSocket web cockpit, and a REST API (`/api/v1/*`). Features: live map and 3D diorama, room cleaning, native 2×2 m grid cleaning with overlap sent as one `ZoneClean` packet, forbidden zones, manual joystick, saved points with native `GotoPoint` + auto-stop on arrival, and a Star Trek LCARS-style UI. Protocol details and extracted protobuf schemas are in `docs/` and `stage3/schemas/`.

> Tested on a single retail device with its stock firmware; use at your own risk and keep backups.

## Что умеет

- **Отвязка от облака без перепрошивки** — меняется одна запись в SQLite-БД `/etc/bv/bvsdk.db` на устройстве; бинарники вендора не трогаются.
- **Сервер на пылесосе (`vacuumd`)** — один статический Go-бинарник для `linux/arm` (без Python/Mosquitto на устройстве):
  - встроенный MQTT-брокер на `127.0.0.1:8011` (MQTT 3.1.1 + MQTT 5 — `bvclient` требует MQTT 5);
  - HTTP/WebSocket/статика + REST API `/api/v1/*` с ключом `X-Api-Key`;
  - хранение точек (`points.json`) и seed-карты (`map_seed.bin`) на `/mnt/UDISK/vacuumd/`.
- **Веб-пульт** (кабина звездолёта, полностью офлайн, без CDN):
  - старт / пауза / стоп / на базу, статус и заряд, журнал;
  - 3D-диорама (Three.js локально) и синхронный 2D-монитор;
  - комнаты из карты робота, режим **«Обычная» / «Квадратами 2×2»** для выбранных комнат и полного цикла;
  - уборка квадратами 2×2 м с перекрытием 15 см: сетка строится из карты и отправляется **одним пакетом `ZoneClean`** (робот проходит все зоны одной задачей и возвращается на базу один раз в конце);
  - запретные зоны и виртуальные стены (`ForbiddenInfo`, полная замена набора);
  - ручной режим: аналоговый LCARS-джойстик + кнопки направлений / стрелки / WASD;
  - точки Т1–Т3: постановка кликом по 2D-карте, отправка на точку через нативный `GotoPoint` с **авто-остановкой по прибытии** (робот остаётся в точке, вентилятор глушится) или удаление;
  - тяга: всасывание (тихий/стандарт/турбо) и мойка (1/2/3);
  - `Прозрачность карты` (0–100%, по умолчанию 75%) для всей 3D-диорамы, кроме робота.
- **REST API для агентов и автоматизации** (`/api/v1/status`, `/rooms`, `/clean`, `/squares`, `/pause`, `/stop`, `/dock`, `/fan`, `/tank`, `/points`, `/points/{id}`, `/points/{id}/go`, `/points/stop`, OpenAPI `/api/openapi.json`).
- **Протокол**: `gzip(protobuf)` в топиках `DP_APP_<MAC>`, `STATE_<MAC>`, `ALIVE_<MAC>`, `DP_DEV_<MAC>`, `MAP_<MAC>`, `APP_ON_LINE_<MAC>`.
- **Голосовые подсказки**: WAV-файлы в `/usr/default/*.wav` (формат stereo, 11025 Гц, 16 бит); опись и правила замены — в [`docs/VOICE.md`](docs/VOICE.md) и `voice/` (приватно; файлы вендора/сгенерированные пакеты в публичный репозиторий не входят).

## Железо и платформа

| Узел | Что внутри |
|---|---|
| SoC | Allwinner **R328-S3** (`sun8iw18p1`), 2×Cortex-A7, ~58 МБ ОЗУ |
| ОС | **Tina Linux** «Neptune» (OpenWrt-подобная), ядро 4.9.118, squashfs + overlay + ext4 |
| Wi-Fi/BT | Broadcom **CYW43438** |
| MCU шасси | GigaDevice **GD32F330**, UART `/dev/ttyS2` 115200 8N1 |
| Доступ | сервисный USB Type-C → ADB (`adbd` под root) + dropbear SSH :22 (legacy-алгоритмы, `scp -O`) |
| Карта | occupancy grid, разрешение 5 см, координаты в клетках карты (например 264×311) |

## Как работает локализация

1. В `/etc/bv/bvsdk.db` на устройстве в таблице `mqtt_info` меняется адрес MQTT-брокера на `127.0.0.1` (порт и учётка остаются локальными). `http_info` можно не трогать; после смены MQTT-хоста `bvclient` перестаёт ходить в облако за командами.
2. `vacuumd` поднимает локальный MQTT-брокер на `127.0.0.1:8011`, веб-пульт и API на `0.0.0.0:8080`.
3. `bvclient` перезапускается (сторож `bv_daemon` поднимает его сам) и подключается к локальному брокеру. Важно: при старте `bvclient` может несколько минут ждать таймаута облачного `http_info` — это нормально.
4. `bvrobot` (навигация/SLAM) убивать нельзя — сторож `bv_daemon` при частых падениях откатывает бинарники из `/rom`. Меняются только данные и наш собственный сервис.

## Сборка и запуск `vacuumd`

```bash
cd stage3/vacuumd
GOOS=linux GOARCH=arm GOARM=7 CGO_ENABLED=0 \
  go build -trimpath -ldflags "-s -w" -o vacuumd .
```

На устройстве:
```bash
mkdir -p /mnt/UDISK/vacuumd/web
# скопировать vacuumd, web/ (index.html, app.css, app.js, vendor/), map_seed.bin, config.json
```
Пример `config.json` (создаётся на устройстве, **не коммитить ключ**):
```json
{
  "mac": "AA-BB-CC-DD-EE-FF",
  "broker_listen": "127.0.0.1:8011",
  "http_listen": "0.0.0.0:8080",
  "web_dir": "web",
  "seed_map": "map_seed.bin",
  "points_file": "points.json",
  "room_contours": "/mnt/UDISK/data/room_contours.txt",
  "api_key": "CHANGE_ME"
}
```
Автозапуск: `/etc/init.d/vacuumd start` (procd/start-stop-daemon) + вызов в `/etc/rc.local`. После запуска веб-пульт доступен по `http://<IP_ПЫЛЕСОСА>:8080/`.

Подробнее о `vacuumd` — [`stage3/vacuumd/README.md`](stage3/vacuumd/README.md).

## REST API (кратко)

Все `/api/v1/*` требуют заголовок `X-Api-Key` (значение из `config.json`). Ответы: `{"ok":true,...}` или `{"ok":false,"error":"..."}`.

| Метод и путь | Назначение |
|---|---|
| `GET /api/v1/status` | состояние, заряд, online/fresh/ready, последние fan/tank, `motion`, `square_job` |
| `GET /api/v1/rooms` | комнаты из карты: `[{id, name}, ...]` |
| `POST /api/v1/clean` | `{}` — полный цикл обычный; `{"mode":"squares"}` — весь дом квадратами; `{"rooms":[1],"mode":"normal"|"squares"}` — выбранные комнаты |
| `POST /api/v1/squares` | то же для квадратов: `{"rooms":[1]}` или `{}` — все комнаты; `size_m`, `overlap_m`, `times` опционально |
| `POST /api/v1/pause` / `stop` / `dock` | пауза / стоп / на базу (`stop` также отменяет активные point-go/square-job) |
| `POST /api/v1/fan` / `tank` | `{"level":"quiet"|"normal"|"strong"}` / `{"level":"low"|"mid"|"high"}` |
| `GET /api/v1/points` | список точек Т1–Т3: `[{id,x,y}, ...]` в клетках карты |
| `PUT /api/v1/points/{id}` | поставить/переставить точку: `{"x":171,"y":144}` (то же `POST`) |
| `DELETE /api/v1/points/{id}` / `DELETE /api/v1/points` | удалить точку / все точки |
| `POST /api/v1/points/{id}/go` | нативный `GotoPoint` с авто-остановкой по прибытии (робот остаётся в точке, вентилятор глушится) |
| `POST /api/v1/points/stop` | отменить поход к точке |
| `GET /api/openapi.json` | краткая OpenAPI-схема |

## Команды DP-протокола (проверено на живом роботе)

Топик `DP_APP_<MAC>`, заголовок `cmd_type=1`, тело — `bvsdk.MqttMsgBody` или типизированные сообщения `sweeper.*` в `google.protobuf.Any`.

| Действие | `cmd_id` | Значение |
|---|---|---|
| Старт уборки / пауза / стоп | `1` | int `2` / `1` / `0` |
| На базу (док) | `2` | int `2` |
| Уровень всасывания | `9` | `1` тихий, `2` стандарт, `3` турбо, `4` макс |
| Подача воды | `10` | `1` низкая, `2` средняя, `3` высокая |
| Ручной пульт | `12` | `5` вход, `6` выход, `0` стоп, `1` вперёд, `2` назад, `3` влево, `4` вправо |
| Детский замок | `39` | bool |
| Комнатная уборка | `31` | `sweeper.Rooms{room_ids...}` |
| Уборка зоны / квадратов | `32` | `sweeper.ZoneClean{times, zones...}` (несколько зон одним пакетом) |
| Запретные зоны и стены | `46` | `sweeper.ForbiddenInfo` (полная замена набора) |

⚠️ **Осторожно:** `cmd_id=13` — это `ClearMap` (стирает карту), `cmd_id=31`/`32` двигают робота. Слепой перебор `cmd_id` опасен.

Подробности: [`docs/PROTOCOL.md`](docs/PROTOCOL.md), [`docs/WEB.md`](docs/WEB.md), [`docs/MOTORS.md`](docs/MOTORS.md), [`docs/AUDIO.md`](docs/AUDIO.md), [`docs/VOICE.md`](docs/VOICE.md).

## Legacy Python-инструменты

В `stage3/robot_control.py` остаётся Python-библиотека/CLI для разведки и ручных экспериментов с протоколом (требует MQTT-брокер на ПК):

```bash
ROBOT_MAC=AA-BB-CC-DD-EE-FF ROBOT_BROKER=127.0.0.1 ROBOT_PORT=8011 \
ROBOT_USER=<user> ROBOT_PW=<password> python stage3/robot_control.py watch --secs 20
```

`stage3/web/panel_server.py` — старый Flask-бэкенд (до переноса сервера на пылесос); актуальный веб-интерфейс работает с `vacuumd` и REST API. Историю и детали старого этапа см. в `docs/WEB.md`.

## Структура репозитория

```
.
├─ README.md
├─ requirements.txt
├─ LICENSE (MIT)
├─ docs/
│  ├─ PROTOCOL.md        # транспорт, топики, схемы, cmd_id
│  ├─ WEB.md             # веб-пульт: история, карта, комнаты, зоны, API
│  ├─ MOTORS.md          # канал R328 ↔ GD32, команды шасси, GPIO
│  ├─ AUDIO.md           # аудиотракт, Speaker, WAV /usr/default
│  ├─ AUDIO_TEST.md      # результаты аудиотеста
│  ├─ HISTORY.md         # история этапов и грабли
│  ├─ VOICE.md           # опись голосовых подсказок устройства
│  ├─ screenshot.png     # финальный веб-пульт (2D)
│  └─ screenshot_3d.png  # финальный веб-пульт (3D-диорама)
└─ stage3/
   ├─ vacuumd/           # сервер на пылесосе (Go): MQTT-брокер + HTTP + WS + API
   ├─ web/               # финальный фронтенд (index.html, app.css, app.js, vendor/)
   │  └─ panel_server.py # legacy Flask-бэкенд
   ├─ robot_control.py   # Python-библиотека протокола + CLI
   ├─ audio_test/        # сервис аудиотеста
   └─ schemas/           # восстановленные protobuf-схемы (.proto.txt)
```

## Ограничения и предостережения

- `MAP_`-поток идёт в основном во время движения/уборки и при keepalive `APP_ON_LINE_<MAC>`; в покое веб показывает seed-карту.
- Задержка команд через MQTT заметна — для реального геймпада не подходит.
- Перед любыми изменениями на устройстве (зоны, комнаты, карта, озвучка) делайте бэкап его файлов.
- Никакие команды не отправляйте чужим устройствам и в чужое облако.
- Микрофонный тракт аппаратно присутствует в кодеках R328, но в текущей версии проекта не используется; динамик работает (ALSA `card0`).

## Лицензия

Код и документация в этом репозитории — MIT (см. `LICENSE`). Protobuf-схемы в `stage3/schemas/` восстановлены из прошивки устройства и приведены исключительно в исследовательских/совместимостных целях. Файлы прошивки, карты и голосовые WAV в репозиторий не входят.
