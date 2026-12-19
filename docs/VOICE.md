# Озвучка Neatsvor X600 Pro — опись голосовых подсказок

Выгружено с устройства (`<DEVICE_IP>`) по SSH.

- **`active/`** — 129 файлов, активная озвучка из **`/usr/default/`** (то, что робот говорит сейчас).
- **`rom/`** — 145 файлов, заводские оригиналы из **`/rom/usr/default/`** (для отката/сравнения).
- Формат всех файлов: **WAV, PCM, стерео (2 ch), 11025 Гц, 16 бит**, ~2–7 с.

## Как заменить озвучку

1. Запиши новые файлы **в том же формате** (WAV stereo 11025 Hz 16‑bit) и **с теми же именами**, что в `active/`.
   - Пережать можно так: `ffmpeg -i new.mp3 -ac 2 -ar 11025 -sample_fmt s16 am_here.wav`
2. Залей на устройство в `/usr/default/` (файлы там с правами 0777, перезапись свободная):
   `scp -O ваш_файл.wav root@<DEVICE_IP>:/usr/default/`
3. Перезапуск не обязателен — `Speaker` (bvrobot) читает файл при каждом воспроизведении.
4. Откат: соответствующий файл из `rom/` (заводской) обратно в `/usr/default/`.

> Менять только `/usr/default/`. `/rom/...` — read-only squashfs, не трогать.

## Таблица: имя → когда проигрывается

### Включение / сон / базовое
| файл | назначение |
|---|---|
| welcome.wav | приветствие при включении |
| wake_up.wav | пробуждение |
| go_sleeping.wav | уход в сон |
| standby.wav | режим ожидания |
| shutdown.wav | выключение |
| reset_robot.wav | сброс робота |
| am_here.wav | «я здесь» (поиск робота) |
| ding.wav *(только rom)* | короткий сигнал |

### Режимы уборки
| файл | назначение |
|---|---|
| auto_clean.wav | автоматическая уборка |
| room_clean.wav | уборка по комнатам |
| spot_clean.wav | точечная уборка |
| rect_clean.wav | уборка зоны (прямоугольник) |
| edge_clean.wav | уборка вдоль стен |
| sweep_only.wav | только подметание |
| mop_only.wav | только влажная уборка |
| sweep_and_mop.wav | подметание + мойка |
| in_working.wav | идёт уборка |
| continue_clean.wav | продолжение уборки |
| continue_task.wav | продолжение задания |
| breakpoint_clean.wav | уборка с места остановки |
| clean_done.wav | уборка завершена |
| destination.wav | движение к точке назначения |
| destination_arrived.wav | прибыл в точку назначения |
| destination_unreachable.wav | точка недостижима |
| move_to_somewhere.wav | перемещение в указанное место |
| go_home_please.wav | просьба отправить на базу |

### Зарядка / питание
| файл | назначение |
|---|---|
| charging.wav | идёт зарядка |
| charge_done.wav | зарядка завершена |
| recharge.wav | возврат на дозарядку |
| continue_recharge.wav | продолжить зарядку |
| not_found_charger.wav | база не найдена |
| low_power.wav | низкий заряд |
| low_power_off.wav | выключение из‑за низкого заряда |
| low_power_to_clean.wav | мало заряда для уборки |
| battery_failure.wav | неисправность аккумулятора |

### Ручное управление / карта / навигация
| файл | назначение |
|---|---|
| into_mannual.wav | **вход в ручной режим («дистанционное управление включено»)** |
| out_mannual.wav | **выход из ручного режима («…выключено»)** |
| relocaling.wav | идёт релокализация |
| in_relocation.wav | в процессе перемещения/релокализации |
| relocalization_succeed.wav | релокализация успешна |
| relocalization_failed.wav | релокализация не удалась |
| clear_map.wav | **карта очищена** |
| rapid_mapping.wav | быстрое построение карты |
| rapid_mapping_stop.wav | остановка построения карты |
| rapid_mapping_succeed.wav | карта построена |
| check_new_surrounding.wav | проверка нового окружения |

### Бак / вода / мойка
| файл | назначение |
|---|---|
| tank_install.wav | бак установлен |
| tank_remove.wav | бак снят |
| tank_not_installed.wav | бак не установлен |
| tank_failure.wav | неисправность бака |
| clean_water_tank_installed.wav | бак чистой воды установлен |
| clean_tank_not_installed.wav | бак чистой воды не установлен |
| clean_tank_lack_of_water.wav | мало чистой воды |
| sewage_tank_full.wav | бак грязной воды полон |
| sewage_tank_not_installed.wav | бак грязной воды не установлен |
| wage_tank_installed.wav | бак стоков установлен |
| water_full.wav | вода полна |
| water_shortage.wav | нехватка воды |
| water_fill_start.wav | начало набора воды |
| water_filling.wav | набор воды |
| cleaning_fluid_empty.wav | моющая жидкость закончилась |
| cleaning_fluid_tank_installed.wav | бак моющей жидкости установлен |
| cleaning_fluid_tank_not_installed.wav | бак моющей жидкости не установлен |

### Швабра / тряпка / сушка
| файл | назначение |
|---|---|
| mop_clean.wav | мойка пола |
| mop_cleaning.wav | идёт мойка |
| mop_clean_start.wav | начало мойки |
| mop_clean_finished.wav | мойка завершена |
| mop_winded.wav | швабра намотана/поднята |
| mop_not_installed.wav | швабра не установлена |
| no_duster_cloth.wav | нет тряпки |
| trigger_clean_mop.wav | запуск очистки швабры |
| mop_dry_start.wav | начало сушки швабры |
| mop_dry_stop.wav | остановка сушки |
| mop_drying.wav | идёт сушка |
| mop_dry_finished.wav | сушка завершена |
| mop_dry_hot_wind_on.wav | горячий обдув включён |
| mop_dry_hot_wind_off.wav | горячий обдув выключен |

### База самоочистки / пылесборник
| файл | назначение |
|---|---|
| self_clean_start.wav | начало самоочистки базы |
| self_cleaning.wav | идёт самоочистка |
| self_clean_stop.wav | остановка самоочистки |
| self_clean_finished.wav | самоочистка завершена |
| dust_dispose_start.wav | начало выгрузки пыли |
| dust_disposing.wav | идёт выгрузка пыли |
| dust_dispose_finished.wav | выгрузка пыли завершена |
| dust_bag_full.wav | мешок для пыли полон |
| dust_bag_installed.wav | мешок установлен |
| dust_bag_not_installed.wav | мешок не установлен |
| dust_box_install.wav | пылесборник установлен |
| dust_box_remove.wav | пылесборник снят |
| dust_box_not_installed.wav | пылесборник не установлен |
| no_dust_box.wav | нет пылесборника |
| dust_lid_opened.wav | крышка пылесборника открыта |
| pallet_installed.wav | поддон установлен |
| pallet_not_install.wav | поддон не установлен |
| station_robot_connect_succeed.wav | робот состыкован с базой |

### Обеззараживание / спец‑режимы
| файл | назначение |
|---|---|
| degerm_start.wav | запуск обеззараживания |
| degerm_stop.wav | остановка обеззараживания |

### Камера / Wi‑Fi / сервер / OTA
| файл | назначение |
|---|---|
| camera_start.wav | камера включена |
| camera_stop.wav | камера выключена |
| camera_failure.wav | неисправность камеры |
| wifi_set.wav | настройка Wi‑Fi |
| wifi_connect.wav | подключение к Wi‑Fi |
| wifi_failed.wav | ошибка Wi‑Fi |
| wifi_exit.wav | выход из режима Wi‑Fi |
| pwd_error.wav | неверный пароль |
| internet_failed.wav *(RU‑пакет)* | нет интернета |
| server_connected.wav *(RU‑пакет)* | подключено к серверу |
| server_failed.wav *(RU‑пакет)* | ошибка подключения к серверу |
| station_ota_start.wav | начало обновления базы |
| station_ota_succeed.wav | обновление базы успешно |
| station_ota_failed.wav | обновление базы не удалось |
| updating.wav | идёт обновление ПО |
| update_succeed.wav | обновление успешно |
| update_failed.wav | обновление не удалось |

### Расписание / время / замок
| файл | назначение |
|---|---|
| appoint_set.wav | задать расписание |
| appoint_set_succeed.wav | расписание задано |
| appoint_cancel.wav | расписание отменено |
| time_set.wav | время установлено |
| child_lock.wav | детский замок (вкл) |
| child_locking.wav | детский замок активен |
| child_lock_off.wav | детский замок выключен |

### Ошибки / застревание / датчики
| файл | назначение |
|---|---|
| bump_stuck.wav | застрял/удар бампера |
| cliff_trigger.wav | сработал датчик обрыва |
| lidar_failure.wav | неисправность лидара |
| lidar_stuck.wav | лидар заблокирован |
| fan_failure.wav | неисправность вентилятора |
| roller_failure.wav | неисправность турбощётки |
| side_brush_failure.wav | неисправность боковой щётки |
| wheel_failure.wav | неисправность колеса |
| error_resolved.wav | ошибка устранена |

*(RU‑пакет) — файлы, добавленные русской озвучкой (нет в заводском rom). В `rom/` дополнительно есть 16 `factory_*` файлов — заводские тесты сборки, в обычной работе не звучат.*
