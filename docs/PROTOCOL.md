# PROTOCOL.md — MQTT/protobuf протокол Neatsvor X600 Pro (BlackVision)

Всё проверено на **своём** пылесосе через локальный брокер (`127.0.0.1:8011`):
plaintext MQTT, payload — `gzip(protobuf)`. Облако вендора не задействовано.
Учётные данные MQTT берутся из окружения (`ROBOT_USER`, `ROBOT_PW`, `ROBOT_MAC`, `ROBOT_BROKER`, `ROBOT_PORT`).

## 1. Транспорт

- **MQTT plaintext**, порт 8011. Payload каждого сообщения — **gzip( protobuf )** (магия `1f 8b 08`).
- Топики (`<MAC>` — MAC устройства, как он приходит в топиках, например `AA-BB-CC-DD-EE-FF`):

  | Топик | Направление | Содержимое |
  |---|---|---|
  | `DP_APP_<MAC>` | приложение → устройство | **команды** (`MqttMsg`) |
  | `CMD_<MAC>` | приложение → устройство | команды (управляющий канал) |
  | `STATE_<MAC>` | устройство → приложение | `MqttMsgDevState` (режим+заряд) |
  | `ALIVE_<MAC>` | устройство → приложение | heartbeat (gzip одного байта `'a'`) |
  | `DP_DEV_<MAC>` | устройство → приложение | отчёты о точках данных |
  | `MAP_<MAC>` | устройство → приложение | блоки карты (`sweeper.MqttMsgMap`) |
  | `APP_ON_LINE_<MAC>` | приложение → устройство | статус «приложение онлайн» |
  | `OTA_<MAC>` / `SERVER_<MAC>` | обе | OTA / сервис |

## 2. Схемы (извлечены из ELF, 30 файлов в `stage3/schemas/`)

Основной конверт — `sdk_com/sdk_com.proto`:

```proto
message MqttMsgHeader { int32 version=1; string mac_address=2; string login_name=3;
                        repeated int32 cmd_id=4; CmdType cmd_type=5; } // AppRequest0 AppCmd1 DeviceReport2 ServiceRequest3
message MqttMsg       { MqttMsgHeader header=1; repeated google.protobuf.Any body=2; }
message MqttMsgBody   { int32 int_value=1; bool bool_value=2; string string_value=3; }
```

Статус — `sdk_com/sdk_state.proto`:

```proto
message MqttMsgDevState { MqttMsgHeader header=1; DevStateMsgBody body=2; }
message DevStateMsgBody { enum DevState {Standby0 Charging1 Working2 Malfunction3 Upgrading4}
                          DevState state=1; int32 battery_level=2; }
```

Карта — `sdk_sweeper/sweeper_map.proto` (`MapData`: occupancy-grid + trace + rooms + forbidden zones).
Набор сущностей уборки — `sdk_sweeper/sweeper_com.proto`, `sweeper_any.proto`
(`FanLevel`, `TankLevel`, `ZoneClean`, `Rooms`, `RoomAttr`, `AppointInfo`, `BaseStation`…).
Внутренняя шина робота — `MsgToRobot.proto` / `MsgFromRobot.proto` (`GeneralCtrlMsg.CtrlType`, `StatusMsg`).

## 3. STATE — пример (декодирован)

Сырой `STATE_<MAC>` (53 Б) = `gzip(...)`; после распаковки protobuf:

```
header{ mac="AA-BB-CC-DD-EE-FF", cmd_id=[1], cmd_type=2 (DeviceReport) }
body{ state=1 (Charging), battery_level=100 }
```

`robot_control.py watch` печатает это в реальном времени.

## 4. Команды (DP_APP) — ПРОВЕРЕНО на живом роботе

Приём идёт двумя слоями: BVSDK `proc_base_control_cmd` → app `AppMsgParser::proc_int_command`
(jump-table по `header.cmd_id`), значение берётся из `MqttMsgBody.int_value`.
**Лог устройства печатает cmd_id в hex.**

| Действие | cmd_id | int_value | Результат (проверено) |
|---|---|---|---|
| **СТАРТ уборки** | **1** | **2** | WorkStatus `Relocation`→`Working`, робот съехал с базы, заряд 100→98% ✅ |
| **НА БАЗУ (док)** | **2** | **2** | `BackCharging`→`kReasonReachedGoal`→`PileCharging`→`Charging` ✅ |
| Пауза / Standby | 1 или 2 | 1 | `Ctrl_Standby` |
| Стоп | 1 или 2 | 0 | `Ctrl_Stop` |
| Режим уборки (CleanMod) | 15 | 0..n | настройка режима |
| Уровень вентилятора | 9 | FanLevel | `fan_to_robot()` |
| Подача воды | 10 | TankLevel | `tank_to_robot()` |
| Child lock | 39 | bool | `ChildLock` |

Формат кадра команды (что реально летит в `DP_APP_<MAC>`):

```
gzip( MqttMsg{
   header{ mac_address="AA-BB-CC-DD-EE-FF", cmd_type=1(AppCmd), cmd_id=[N] },
   body=[ Any{ type_url=".../bvsdk.MqttMsgBody", value= MqttMsgBody{int_value=V} } ]
})
```

⚠️ `cmd_id` — не плотный «безопасный» список: `13` = `ClearMap` (стирает карту), `31` = комнатная уборка (двигает робота). Не перебирайте значения вслепую.

## 5. robot_control.py

```bash
# статус в реальном времени (режим, заряд)
python robot_control.py watch --secs 20
# именованные команды
python robot_control.py do start     # поехал убирать
python robot_control.py do dock      # вернулся на базу
python robot_control.py do pause
python robot_control.py do stop
# произвольно
python robot_control.py send <cmd_id> --int <V> [--bool]
```

Модуль сам кодирует protobuf (без .proto), gzip-ует и публикует в `DP_APP_<MAC>`,
а `watch` распаковывает и разбирает `STATE_<MAC>`. Есть готовые сборщики
`sweeper.Rooms`, `sweeper.ZoneClean`, `sweeper.ForbiddenInfo`.

## 6. Карта (формат и выдача)

- На устройстве: `/mnt/UDISK/data/state.pbstream` (Cartographer SLAM-состояние) +
  `map.tar.gz`, текстовые `room_*`, `forbidden.txt`, `virtual_wall.txt`.
- По MQTT карта отдаётся как `sweeper.MapData` (топик `MAP_<MAC>`), поля: `width/height/resolution`,
  `MapInfo` (`origin`, `data` — occupancy-grid, `charger_position`), `TraceInfo` (позиция робота),
  `RoomInfo` (имена комнат, атрибуты), `ForbiddenInfo` (стены и запретные зоны).
- Карта идёт **блоками только во время уборки** и только если устройство считает приложение онлайн:
  в `APP_ON_LINE_<MAC>` шлётся `gzip(MqttMsgOnline{ header{mac,cmd_type=1,cmd_id=[0]}, body: OnlineInfo{type=1, online_flag=true} })` (keepalive каждые 5–10 с).
- Формат `MapData`: `width=2`, `height=3`, `resolution=4` (см/ячейка, =5),
  `MapInfo=5{ origin=1, data=2, charger_position=5 }`, `TraceInfo=6{ robot_position=2 }`,
  `RoomInfo=8`, `ForbiddenInfo=9`.
- **Координаты Point — в единицах 0.5 см**: ячейка = `coord/10`, метры = `coord * 0.005`.
- Две системы координат:
  - кадр карты (`MAP_`): единицы 0.5 см от угла сетки; `decode_map` переводит в клетки (`unit/10`);
  - кадр мира (файлы `/mnt/UDISK/data/*.txt`): метры, другой origin.
  - команды `cmd_id=46/32` используют кадр карты (0.5 см); панель работает в клетках и умножает на 10.
  - Масштаб проверен живьём: **10 клеток = 50 см = 0.5 м**.
- Движок навигации — Cartographer (схемы `cartographer/...proto` в `schemas/`).

## 7. Как это реверсилось

- Схемы: извлечение `FileDescriptorProto` из ELF.
- Полезная нагрузка: gzip → `blackboxprotobuf`.
- Карта команд: дизассемблирование `proc_base_control_cmd` / `proc_int_command`
  (capstone, jump-table по `cmd_id`) + подтверждение на живом устройстве по логам
  `BVSDK/BvClient/sweeper(chassis)`.
- Ручной пульт (`cmd_id=12`) дополнительно снят с реального мобильного приложения по логам устройства.
