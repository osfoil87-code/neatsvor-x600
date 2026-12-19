# AUDIO.md — аудиоканал Neatsvor X600 Pro

## Железо (ALSA)

`/proc/asound/cards` + `/proc/asound/pcm`:

| Карта | Устройство | Playback | Capture |
|---|---|---|---|
| card 0 `audiocodec` | SUNXI-CODEC `sun8iw18codec-0` | ✅ | ✅ (устройство есть) |
| card 1 `snddaudio2` | SUNXI-AUDIO (dummy dai) | ✅ | ✅ |

- **Динамик есть** (playback на card0, встроенный кодек R328 `sun8iw18codec`).
- **Микрофона фактически нет.** ALSA-устройство capture на card0 присутствует, но запись
  даёт только шумовое дно (RMS 36–59, пик ~300) даже рядом с громким источником — см.
  [`AUDIO_TEST.md`](AUDIO_TEST.md). Вывод: микрофон физически не распаян.
- card1 (`snd-soc-dummy-dai`) — служебный/маршрутизирующий DAI.

## Голосовые подсказки

- Каталог: **`/usr/default/*.wav`** (конфиг `config.yml`: `VoiceDir=/usr/default/`,
  оригиналы `OriginVoiceDir=/rom/usr/default/`). Формат — **WAV** (PCM стерео 11025 Гц 16 бит).
- Десятки файлов, например: `auto_clean.wav`, `charging.wav`, `charge_done.wav`,
  `clean_done.wav`, `relocaling.wav`, `in_working.wav`, `am_here.wav`, `child_lock*.wav`,
  `battery_failure.wav`, `camera_*`, `bump_stuck.wav`, `cliff_trigger.wav`, `low_power_to_clean.wav`,
  `go_sleeping.wav`, `mop_clean.wav`, `shutdown.wav`, `updating.wav` и др. Полная опись — [`VOICE.md`](VOICE.md).
- Голосовые пакеты (языки) скачиваются в `/mnt/UDISK/` и переключаются:
  `sweeper_any.proto` → `VoicePacketCmdInfo{audio_id,url,md5}`, `UseMap`/voice packet handlers.

## Чем проигрывается

- Компонент **`Speaker`** в `bvrobot` (исходник `.../bvrobot/code/speaker/src/BvSpeaker.cpp`):
  - `Speaker::voice_play(std::string)` — проиграть файл,
  - `Speaker::voice_type_to_file(PLAYERTYPE)`, глобальная `bv_play_voice(PLAYERTYPE)`,
  - громкость: `get/set_volume_size`, вкл/выкл: `get/set_voice_switch`,
  - режим «не беспокоить»: `get/set_dnd_mode`.
- Ошибка динамика отражается в статусе: `MsgFromRobot.StatusMsg.ErrorCode.kAbnormalSpeaker`.

## Память / ресурсы

`free`: ОЗУ ~119 МБ всего, ~41 МБ занято (без кэша), ~14–78 МБ свободно.
`/mnt/UDISK` (ext4, ~93 МБ) — свободного места достаточно для буферизации.
Воспроизведение идёт через ALSA card0 (`aplay`), параллельное открытие с `bvrobot` работает.

## Итог

- Динамик — да; микрофон — нет (только шумовое дно).
- Подсказки — WAV в `/usr/default/`, играет класс `Speaker` (`bvrobot`), громкость/вкл регулируются.
- Практическое применение — **TTS-узел** для домашнего ассистента (озвучка через `aplay -D hw:0,0`).
- Запись с микрофона как источник звука использовать нельзя.
