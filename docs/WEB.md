# WEB.md — веб-пульт пылесоса (Neatsvor X600 Pro / локальный брокер)

Десктоп-страница управления через локальный MQTT-брокер (`ROBOT_BROKER:8011`).
Статус: **Фаза 1 ✅ управление, Фаза 2 ✅ режимы, Фаза 3 ✅ карта, Фаза 4 ✅ комнаты + запретные зоны.**
Протокол команд Фазы 4 снят статическим реверсом `bvclient`; запретные зоны проверены живьём
(запись в устройство без потерь и без движения робота).

## Архитектура

```
браузер ──HTTP /cmd──▶ panel_server.py (Flask, ПК)
       ◀──WS /ws──── (постоянный MQTT-клиент: paho) ──▶ брокер :8011 ──▶ пылесос
```

- Вся protobuf/gzip-логика — в Python (`panel_server.py` + переиспользуемый `../robot_control.py`).
  Браузер с брокером напрямую НЕ общается.
- Постоянный MQTT-клиент подписан на `STATE_<MAC>`, `ALIVE_<MAC>`, `DP_DEV_<MAC>`, `MAP_<MAC>`;
  декодирует `STATE` (`MqttMsgDevState`) и пушит `{state,battery,online,ts}` всем WS-клиентам.
- Команды: `POST /cmd {action,...}` → `gzip(MqttMsg)` → публикация в `DP_APP_<MAC>`.
- Запуск: `python stage3/web/panel_server.py` → **http://127.0.0.1:8080** (слушает `0.0.0.0`, доступен в LAN).

## Эндпоинты

| Метод | Путь | Назначение |
|---|---|---|
| GET | `/` | страница пульта |
| GET | `/state` | текущий статус (JSON) |
| WS | `/ws` | живой пуш `{type:'state',state,battery,online,ts}` и `{type:'map',...}` |
| POST | `/cmd` | команда (см. ниже) |
| POST | `/shutdown` | остановить сервер и MQTT-клиент |

`POST /cmd` body (JSON):

- `{"action":"start|pause|stop|dock"}`
- `{"action":"fan","level":"quiet|normal|strong"}` (есть также `max` = 4)
- `{"action":"tank","level":"low|mid|high"}`
- `{"action":"manual","dir":"fwd|back|left|right|stop|enter|exit"}`
- `{"action":"room_clean","rooms":[1,3]}` — комнатная уборка (Фаза 4)
- `{"action":"forbidden_set","walls":[[x0,y0,x1,y1]],"zones":[[[x,y]…]]}` — полная замена зон/стен
  (координаты в КЛЕТКАХ карты)
- `{"action":"forbidden_clear"}` — удалить все зоны/стены (откат)
- `{"action":"zone_clean","zones":[[[x,y]…]],"times":1}` — уборка произвольной зоны
- `{"action":"raw","cmd_id":N,"int":V,"bool":false}` (отладка; ОПАСНО — см. `cmd_id=13`)

## Фаза 1 — управление (ПРОВЕРЕНО)

| Кнопка | cmd_id | int | Результат |
|---|---|---|---|
| Старт уборки | 1 | 2 | Relocation→Working (едет) |
| Пауза | 1 | 1 | Standby/Pause |
| Стоп | 1 | 0 | Stop |
| На базу | 2 | 2 | BackCharging (возврат на док) |

Живой статус (Ожидание/Зарядка/Уборка/… + заряд %) приходит по WS из `STATE_<MAC>`.

## Фаза 2 — режимы (ПОДТВЕРЖДЕНО ЖИВЬЁМ)

**Всасывание — `cmd_id=9`, int = FanLevel:**

| Уровень | int | Подтверждение в логе |
|---|---|---|
| Тихий | 1 | `FanStatus: "Quiet"` ✅ |
| Стандарт | 2 | (FanLevel kFanNormal) |
| Турбо | 3 | `FanStatus: "Strong"` ✅ |
| Max | 4 | FanLevel kFanMax |

**Мойка (подача воды) — `cmd_id=10`, int = TankLevel:**

| Уровень | int | Подтверждение |
|---|---|---|
| Low | 1 | TankLevel kTankLow |
| Middle | 2 | `WaterTankShift: "Middle"` ✅ |
| High | 3 | TankLevel kTankHigh |

**Ручное управление (крестовина) — cmd_id=12, действие в `int_value`:**

| int | Действие |
|---|---|
| 5 | ВХОД в режим пульта |
| 6 | ВЫХОД |
| 1 | вперёд |
| 3 | влево |
| 4 | вправо |
| 2 | назад |
| 0 | СТОП (на отпускание кнопки) |

Порядок как в приложении: `enter(5)` → направление(1/3/4) на нажатие → `stop(0)` на отпускание → `exit(6)`.
Вход в режим работает даже с базы. Задержка брокера заметна — это не геймпад, но управляемо.

> `cmd_id=31` — комнатная уборка (`sweeper.Rooms`, двигает робота), `cmd_id=13` — ClearMap (стирает карту).
> Слепой перебор `cmd_id` опасен.

## Справочник DP cmd_id (DP_APP) — из enum `kDP*` и диспетчера bvclient

Ключевые:

| cmd_id | enum | handler / тело Any | Примечание |
|---|---|---|---|
| 1 | kDPSwitchClean | proc_int_command / MqttMsgBody | int 0=Stop, 1=Pause, 2=Start |
| 2 | kDPSwitchCharge | proc_int_command | int 2=Dock |
| 9 | kDPFanLevel | proc_int_command | FanLevel 1..4 |
| 10 | kDPTankLevel | proc_int_command | TankLevel 1..3 |
| 12 | kDPManual | proc_int_command | режим пульта |
| 13 | **kDPMapClear** ⚠ | proc_bool_command | **СТИРАЕТ КАРТУ** |
| 14 | kDPMapSave | — | сохранение карты |
| 15 | kDPCleanMode | proc_int_command | режим уборки |
| 30 | kDPMapUse | proc_use_map_command / UseMap | выбор карты |
| 31 | **kDPRoomClean** | proc_room_clean_command / sweeper.Rooms | комнатная уборка |
| 32 | **kDPZoneClean** | proc_zone_clean_command / sweeper.ZoneClean | уборка зоны |
| 39 | kDPChildLock | proc_bool_command | детский замок |
| 41/42/43/45 | kDPMapEdit* | proc_room_management_command | редактирование комнат |
| 46 | **kDPForbiddenZone** | proc_forbidden_info_command / sweeper.ForbiddenInfo | запретные зоны + стены (полная замена) |

## Фаза 4 — комнаты и зоны (РАБОТАЕТ ✅)

Сообщения (`sdk_sweeper`), оборачиваются в `Any{type.googleapis.com/<msg>, value}`:

```
sweeper.Rooms          { repeated int32 room_ids=1; int32 fan_level=2; water_level=3; mode=4 }
sweeper.ZoneClean      { int32 times=1; repeated bvsdk.Polygon zones=2 }
sweeper.ForbiddenInfo  { repeated bvsdk.Line virtual_walls=1; repeated bvsdk.Polygon forbidden_zones=2; mop_forbidden_zones=3 }
bvsdk.Line  { x0=1,y0=2,x1=3,y1=4 }
bvsdk.Polygon { number=1; repeated bvsdk.Point points=2 }
bvsdk.Point { x=1,y=2 }
```

Энкодеры — `robot_control.py`: `build_room_clean`, `build_forbidden`, `build_zone_clean`.

**Комнаты.** `RoomInfo` (`MapData` поле 8): `room_names` = id→имя, `room_attrs` = fan/water/mode.
Значение ячейки occupancy-grid = id комнаты → клик по карте = выбор комнаты.
`build_room_clean([ids])` шлёт только id (fan/water/mode опциональны: если не слать — робот берёт
сохранённые атрибуты комнаты).

**Две системы координат:**

- **Кадр карты (MQTT-стрим `MAP_`)**: единицы 0.5 см от угла сетки; `decode_map` отдаёт их в клетках (`unit/10`).
- **Кадр мира (файлы `/mnt/UDISK/data/*.txt`)**: метры, другой origin. Файлы пишет сам робот.

Команды `cmd_id=46/32` используют кадр карты (0.5 см). Панель работает в клетках → бэкенд умножает на 10.
Масштаб проверен живьём: **10 клеток = 50 см = 0.5 м**.

**Запретные зоны (`cmd_id=46`) — запись в устройство, проверена живьём ✅:**

- `proc_forbidden_info_command` → робот сам пишет `forbidden.txt`/`virtual_wall.txt`.
- **Полная замена**: команда несёт ВЕСЬ набор. Панель берёт текущие стены+зоны из карты и добавляет новые.
- Проверено: отправка → робот переписывает файлы (round-trip без потерь); движение робота команда НЕ вызывает.
- Откат: `forbidden_clear` (пустой ForbiddenInfo) или восстановление файлов из заранее сделанного бэкапа.

**UI:** слева — список комнат (чекбоксы + клик по карте) и «Убрать выбранные»; справа — «Зона»/«Стена»
(рисование мышью по карте), «Отмена», «Применить» (полный набор), «Очистить все зоны».

## Конфиг (верх `panel_server.py`)

`COMMANDS`, `FAN_CMD_ID/FAN_LEVELS`, `TANK_CMD_ID/TANK_LEVELS`, `MANUAL_CMD_ID/MANUAL_CODES`.
Брокер, порт, логин/пароль и MAC берутся из окружения через `robot_control.py`
(`ROBOT_BROKER`, `ROBOT_PORT`, `ROBOT_USER`, `ROBOT_PW`, `ROBOT_MAC`).

## Фаза 3 — карта (РАБОТАЕТ ✅)

- **Топик `MAP_<MAC>`**, payload = `gzip(sweeper.MqttMsgMap{ header, body: MapData })`.
- **Триггер стрима:** робот шлёт карту блоками (~1.6 КБ, ~0.5 Гц) **только когда (а) думает, что
  приложение онлайн и (б) движется (уборка)**. «Онлайн» включается сообщением в `APP_ON_LINE_<MAC>`:
  `gzip(MqttMsgOnline{ header{mac,cmd_type=1,cmd_id=[0]}, body: OnlineInfo{type=1 kAppOnline, online_flag=true} })`.
  Бэкенд пульта шлёт это каждые 5 с (keepalive), поэтому во время уборки карта приходит в реальном времени.
- **Формат MapData** (номера полей): `width=2`, `height=3`, `resolution=4` (см/ячейка, =5),
  `MapInfo=5{ origin=1, data=2 (bytes, 1 байт/ячейку), charger_position=5 }`,
  `TraceInfo=6{ robot_position=2 Point3D(x,y,angle) }`, `RoomInfo=8`,
  `ForbiddenInfo=9{ virtual_walls=1 Line, forbidden=2 Polygon }`.
- **Координаты Point — в единицах 0.5 см: ячейка = coord/10**, мир (м) = coord·0.005.
- **Рендер (canvas):** сетка `width×height`, цвет по значению ячейки (0=неизвестно → прозрачно,
  прочие = комнаты/стены по палитре), поверх — робот, база (`charger_position`), зоны и стены.
  Y инвертируется при выводе.
- Бэкенд: подписка `MAP_<MAC>` → `decode_map()` → JSON (grid в base64 + робот/база/зоны) → в браузер по WS;
  последняя карта кэшируется и отдаётся новым клиентам сразу.
  Если в `stage3/map_capture/` есть сохранённые блоки `MAP_<MAC>__*.bin`, пульт стартует с последнего из них.

## Доступ по SSH к устройству (для бэкапов/диагностики)

На устройстве dropbear :22 с legacy-алгоритмами — нужны опции:

```
ssh -o HostKeyAlgorithms=+ssh-rsa -o PubkeyAcceptedAlgorithms=+ssh-rsa -o MACs=+hmac-sha1 \
    -o KexAlgorithms=+diffie-hellman-group14-sha1,diffie-hellman-group1-sha1 root@<DEVICE_IP>
```

Файлы копировать только с `scp -O` (устройство не понимает новый протокол). На устройстве нет
`base64/od/strings`; анализ бинарников удобнее делать на ПК.

## Границы

Только своё устройство и свой ПК-сервер. Облако вендора и чужие MAC не трогаются.
`bvrobot` не убивать. Запись на устройство — только зоны/комнаты/карта, всегда с бэкапом.
Приватные данные (пароли, MAC, карта квартиры) локально и в репозиторий не попадают.
