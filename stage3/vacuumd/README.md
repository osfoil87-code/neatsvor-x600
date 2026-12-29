# vacuumd — локальный сервер на пылесосе (Neatsvor X600 Pro / BlackVision)

Статический Go-демон без внешних зависимостей: встроенный MQTT-брокер (локально `127.0.0.1:8011`) + HTTP/WebSocket/статический веб-интерфейс + REST API `/api/v1/*`.

## Сборка
```bash
GOOS=linux GOARCH=arm GOARM=7 CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o vacuumd .
```

## Запуск
```bash
./vacuumd -config config.json
```
Пример `config.json` (создаётся на устройстве, ключ API не коммитить):
```json
{
  "mac": "XX:XX:XX:XX:XX:XX",
  "broker_listen": "127.0.0.1:8011",
  "http_listen": "0.0.0.0:8080",
  "web_dir": "web",
  "seed_map": "map_seed.bin",
  "points_file": "points.json",
  "room_contours": "/mnt/UDISK/data/room_contours.txt",
  "api_key": "CHANGE_ME"
}
```
`web/` — `index.html`, `app.css`, `app.js` и `vendor/` (three.js + OrbitControls, локально, без CDN).

## Возможности
- Веб-пульт (кабина звездолёта): 3D-диорама и 2D-карта, статус, комнаты, режим уборки «Обычная» / «Квадратами 2×2», запретные зоны и виртуальные стены, джойстик ручного управления, тяга (всасывание/мойка), 3 точки.
- Точки `Т1–Т3`: `GotoPoint` + авто-остановка по прибытии (робот остаётся в точке, вентилятор глушится).
- Уборка комнат квадратами 2×2 одним пакетом `ZoneClean` (сетка строится из карты, шаг 37 клеток = перекрытие 15 см).
- REST API `/api/v1/status|rooms|clean|squares|pause|stop|dock|fan|tank|points|points/{id}/go`, OpenAPI `/api/openapi.json` (заголовок `X-Api-Key`).
