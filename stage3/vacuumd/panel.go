package main

import (
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

func jsonMarshal(v any) ([]byte, error) { return json.Marshal(v) }

type Panel struct {
	cfg    Config
	logger *log.Logger
	broker *Broker
	mac    string

	stateMu sync.RWMutex
	state   string
	battery *int
	online  bool
	ts      int64
	fan     string
	tank    string

	mapMu         sync.RWMutex
	latestMap     *DecodedMap
	latestMapJSON []byte
	mapTS         int64

	wsMu sync.RWMutex
	ws   map[*wsClient]bool

	points   *PointStore
	contours RoomContours

	motionMu     sync.Mutex
	motionCancel chan struct{}
	motionJob    *MotionJob

	squareMu  sync.Mutex
	squareJob *SquareJob
}

func NewPanel(cfg Config, broker *Broker, logger *log.Logger) *Panel {
	p := &Panel{
		cfg:      cfg,
		logger:   logger,
		broker:   broker,
		mac:      cfg.Mac,
		ws:       make(map[*wsClient]bool),
		points:   LoadPointStore(cfg.PointsFile),
		contours: loadRoomContours(cfg.RoomContours),
	}
	logger.Printf("[map] room contours loaded: %d", len(p.contours))
	broker.SetInternalHandler(p.onMQTTMessage)
	if cfg.SeedMap != "" {
		if b, err := os.ReadFile(cfg.SeedMap); err == nil {
			if dm, err := decodeMap(b); err == nil {
				p.setLatestMap(dm, 0)
				logger.Printf("[map] seeded from %s: %dx%d res=%d rooms=%d", filepath.Base(cfg.SeedMap), dm.W, dm.H, dm.Res, len(dm.Rooms))
			} else {
				logger.Printf("[map] seed decode err: %v", err)
			}
		}
	}
	return p
}

func (p *Panel) stateTopic() string     { return "STATE_" + p.mac }
func (p *Panel) aliveTopic() string     { return "ALIVE_" + p.mac }
func (p *Panel) dpDevTopic() string     { return "DP_DEV_" + p.mac }
func (p *Panel) cmdTopic() string       { return "DP_APP_" + p.mac }
func (p *Panel) mapTopic() string       { return "MAP_" + p.mac }
func (p *Panel) appOnlineTopic() string { return "APP_ON_LINE_" + p.mac }

func (p *Panel) onMQTTMessage(topic string, payload []byte) {
	now := time.Now().Unix()
	switch topic {
	case p.stateTopic():
		st, bat, _ := decodeState(payload)
		p.stateMu.Lock()
		if st != "" {
			p.state = st
		}
		if bat != nil {
			b := *bat
			p.battery = &b
		}
		p.online = true
		p.ts = now
		p.stateMu.Unlock()
		p.broadcastState()
	case p.aliveTopic(), p.dpDevTopic():
		p.stateMu.Lock()
		p.online = true
		p.ts = now
		p.stateMu.Unlock()
		p.broadcastState()
	case p.mapTopic():
		dm, err := decodeMap(payload)
		if err != nil {
			p.logger.Printf("[map] decode err: %v", err)
			return
		}
		p.setLatestMap(dm, time.Now().UnixMilli())
		p.stateMu.Lock()
		p.online = true
		p.ts = now
		p.stateMu.Unlock()
		p.broadcastMap()
		p.broadcastState()
	}
}

func (p *Panel) setLatestMap(dm *DecodedMap, ts int64) {
	js, err := json.Marshal(dm)
	if err != nil {
		return
	}
	p.mapMu.Lock()
	p.latestMap = dm
	p.latestMapJSON = js
	if ts > 0 {
		p.mapTS = ts
	}
	p.mapMu.Unlock()
}

func (p *Panel) latestMapJSONBytes() []byte {
	p.mapMu.RLock()
	defer p.mapMu.RUnlock()
	if p.latestMapJSON == nil {
		return nil
	}
	out := make([]byte, len(p.latestMapJSON))
	copy(out, p.latestMapJSON)
	return out
}

func (p *Panel) getLatestMap() (*DecodedMap, int64) {
	p.mapMu.RLock()
	defer p.mapMu.RUnlock()
	return p.latestMap, p.mapTS
}

func (p *Panel) stateSnapshot() (string, *int, bool, int64) {
	p.stateMu.RLock()
	defer p.stateMu.RUnlock()
	var bat *int
	if p.battery != nil {
		b := *p.battery
		bat = &b
	}
	return p.state, bat, p.online, p.ts
}

func (p *Panel) stateMap() map[string]any {
	st, bat, on, ts := p.stateSnapshot()
	var stVal any
	if st != "" {
		stVal = st
	}
	var batVal any
	if bat != nil {
		batVal = *bat
	}
	return map[string]any{"state": stVal, "battery": batVal, "online": on, "ts": ts}
}

func (p *Panel) stateEventJSON() []byte {
	m := p.stateMap()
	m["type"] = "state"
	b, _ := json.Marshal(m)
	return b
}

func (p *Panel) isFresh() bool {
	_, _, on, ts := p.stateSnapshot()
	return on && ts > 0 && time.Now().Unix()-ts < 120
}

// ---------- publishing commands ----------
func (p *Panel) publishBase(cmdID, intVal int, boolVal bool) map[string]any {
	payload := buildBaseControl(p.mac, cmdID, intVal, boolVal)
	p.broker.Publish(p.cmdTopic(), payload)
	return map[string]any{"topic": p.cmdTopic(), "cmd_id": cmdID, "int": intVal, "bytes": len(payload)}
}

func (p *Panel) publishRaw(payload []byte, cmdID int, extra map[string]any) map[string]any {
	p.broker.Publish(p.cmdTopic(), payload)
	out := map[string]any{"topic": p.cmdTopic(), "cmd_id": cmdID, "bytes": len(payload)}
	for k, v := range extra {
		out[k] = v
	}
	return out
}

func (p *Panel) setFanLevel(level string) (map[string]any, error) {
	levels := map[string]int{"quiet": 1, "normal": 2, "strong": 3, "max": 4}
	lv, ok := levels[level]
	if !ok {
		return nil, fmt.Errorf("bad fan level")
	}
	sent := p.publishBase(9, lv, false)
	p.stateMu.Lock()
	p.fan = level
	p.stateMu.Unlock()
	return sent, nil
}

func (p *Panel) setTankLevel(level string) (map[string]any, error) {
	levels := map[string]int{"low": 1, "mid": 2, "high": 3}
	lv, ok := levels[level]
	if !ok {
		return nil, fmt.Errorf("bad tank level")
	}
	sent := p.publishBase(10, lv, false)
	p.stateMu.Lock()
	p.tank = level
	p.stateMu.Unlock()
	return sent, nil
}

// ---------- HTTP helpers ----------
func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func writeOK(w http.ResponseWriter, sent any) {
	writeJSON(w, 200, map[string]any{"ok": true, "sent": sent})
}

func writeErr(w http.ResponseWriter, status int, msg string) {
	writeJSON(w, status, map[string]any{"ok": false, "error": msg})
}

func (p *Panel) handleIndex(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/" {
		http.NotFound(w, r)
		return
	}
	b, err := os.ReadFile(filepath.Join(p.cfg.WebDir, "index.html"))
	if err != nil {
		http.Error(w, "index.html not found", 500)
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write(b)
}

func (p *Panel) handleAsset(w http.ResponseWriter, r *http.Request, prefix string) {
	name := strings.TrimPrefix(r.URL.Path, prefix)
	if name == "" || strings.Contains(name, "..") {
		http.NotFound(w, r)
		return
	}
	full := filepath.Join(p.cfg.WebDir, filepath.FromSlash(name))
	w.Header().Set("Cache-Control", "no-store")
	http.ServeFile(w, r, full)
}

func (p *Panel) handleVendor(w http.ResponseWriter, r *http.Request) {
	name := strings.TrimPrefix(r.URL.Path, "/vendor/")
	if name == "" || strings.Contains(name, "..") {
		http.NotFound(w, r)
		return
	}
	full := filepath.Join(p.cfg.WebDir, "vendor", filepath.FromSlash(name))
	w.Header().Set("Cache-Control", "public, max-age=86400")
	http.ServeFile(w, r, full)
}

func (p *Panel) handleState(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, 200, p.stateMap())
}

// ---------- JSON body helpers ----------
func numVal(v any) (float64, bool) {
	switch t := v.(type) {
	case float64:
		return t, true
	case int:
		return float64(t), true
	case json.Number:
		f, err := t.Float64()
		return f, err == nil
	case string:
		f, err := strconv.ParseFloat(t, 64)
		return f, err == nil
	default:
		return 0, false
	}
}

func intList(v any) []int {
	arr, ok := v.([]any)
	if !ok {
		return nil
	}
	var out []int
	for _, x := range arr {
		if f, ok := numVal(x); ok {
			out = append(out, int(f))
		}
	}
	return out
}

func floatList(v any) []float64 {
	arr, ok := v.([]any)
	if !ok {
		return nil
	}
	var out []float64
	for _, x := range arr {
		if f, ok := numVal(x); ok {
			out = append(out, f)
		}
	}
	return out
}

// parse points list [][]float64 or [][][]float64
func parsePolyList(v any) [][][2]float64 {
	arr, ok := v.([]any)
	if !ok {
		return nil
	}
	var out [][][2]float64
	for _, item := range arr {
		pa, ok := item.([]any)
		if !ok {
			continue
		}
		var poly [][2]float64
		for _, pt := range pa {
			pp, ok := pt.([]any)
			if !ok || len(pp) < 2 {
				continue
			}
			x, ok1 := numVal(pp[0])
			y, ok2 := numVal(pp[1])
			if ok1 && ok2 {
				poly = append(poly, [2]float64{x, y})
			}
		}
		if len(poly) > 0 {
			out = append(out, poly)
		}
	}
	return out
}

func parseWalls(v any) [][4]float64 {
	arr, ok := v.([]any)
	if !ok {
		return nil
	}
	var out [][4]float64
	for _, item := range arr {
		fl := floatList(item)
		if len(fl) >= 4 {
			out = append(out, [4]float64{fl[0], fl[1], fl[2], fl[3]})
		}
	}
	return out
}

// ---------- /cmd ----------
func (p *Panel) handleCmd(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, http.StatusMethodNotAllowed, "POST required")
		return
	}
	var d map[string]any
	if err := json.NewDecoder(r.Body).Decode(&d); err != nil {
		writeErr(w, 400, "bad json")
		return
	}
	action, _ := d["action"].(string)
	baseActions := map[string][2]int{
		"start": {1, 2},
		"pause": {1, 1},
		"stop":  {1, 0},
		"dock":  {2, 2},
	}
	if action == "stop" {
		p.StopPointGo()
		p.StopSquareJob()
		writeOK(w, map[string]any{"stopped": true, "cmd_id": 1, "int": 0})
		return
	}
	if ab, ok := baseActions[action]; ok {
		sent := p.publishBase(ab[0], ab[1], false)
		writeOK(w, sent)
		return
	}
	switch action {
	case "fan":
		level, _ := d["level"].(string)
		sent, err := p.setFanLevel(level)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		writeOK(w, sent)
	case "tank":
		level, _ := d["level"].(string)
		sent, err := p.setTankLevel(level)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		writeOK(w, sent)
	case "manual":
		codes := map[string]int{"enter": 5, "exit": 6, "stop": 0, "fwd": 1, "back": 2, "left": 3, "right": 4}
		dir, _ := d["dir"].(string)
		code, ok := codes[dir]
		if !ok {
			writeErr(w, 400, "bad manual action")
			return
		}
		sent := p.publishBase(12, code, false)
		if code == 6 { // exit manual mode -> robot returns to standby idle
			p.markRobotStandby()
		}
		writeOK(w, sent)
	case "house_clean":
		mode, _ := d["mode"].(string)
		if mode == "squares" {
			p.handleStartSquares(w, nil, d)
			return
		}
		writeOK(w, p.publishBase(1, 2, false))
	case "room_clean":
		rooms := intList(d["rooms"])
		if len(rooms) == 0 {
			writeErr(w, 400, "no rooms selected")
			return
		}
		modeSq := false
		if m, ok := d["mode"].(string); ok && m == "squares" {
			modeSq = true
		}
		if modeSq {
			p.handleStartSquares(w, rooms, d)
			return
		}
		payload := buildRoomClean(p.mac, rooms, nil, nil, nil)
		writeOK(w, p.publishRaw(payload, 31, map[string]any{"rooms": rooms}))
	case "forbidden_set":
		walls := make([][4]float64, 0)
		for _, l := range parseWalls(d["walls"]) {
			walls = append(walls, cellsToUnitsLine(l))
		}
		zones := make([][][2]float64, 0)
		for _, z := range parsePolyList(d["zones"]) {
			zones = append(zones, cellsToUnitsPoly(z))
		}
		mopz := make([][][2]float64, 0)
		for _, z := range parsePolyList(d["mop_zones"]) {
			mopz = append(mopz, cellsToUnitsPoly(z))
		}
		payload := buildForbidden(p.mac, walls, zones, mopz)
		writeOK(w, p.publishRaw(payload, 46, map[string]any{"walls": len(walls), "zones": len(zones)}))
	case "forbidden_clear":
		payload := buildForbidden(p.mac, nil, nil, nil)
		writeOK(w, p.publishRaw(payload, 46, map[string]any{"cleared": true}))
	case "zone_clean":
		zones := make([][][2]float64, 0)
		for _, z := range parsePolyList(d["zones"]) {
			zones = append(zones, cellsToUnitsPoly(z))
		}
		if len(zones) == 0 {
			writeErr(w, 400, "no zones")
			return
		}
		times := 1
		if f, ok := numVal(d["times"]); ok && int(f) > 0 {
			times = int(f)
		}
		payload := buildZoneClean(p.mac, times, zones)
		writeOK(w, p.publishRaw(payload, 32, map[string]any{"zones": len(zones)}))
	case "points_set":
		id, _ := numVal(d["id"])
		x, okx := numVal(d["x"])
		y, oky := numVal(d["y"])
		if id < 1 || id > 3 || !okx || !oky {
			writeErr(w, 400, "bad point")
			return
		}
		if err := p.points.Set(int(id), x, y); err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeOK(w, p.points.List())
	case "point_clear":
		id, _ := numVal(d["id"])
		if id >= 1 && id <= 3 {
			_ = p.points.Clear(int(id))
		} else {
			_ = p.points.ClearAll()
		}
		writeOK(w, p.points.List())
	case "point_go":
		id, _ := numVal(d["id"])
		if id < 1 || id > 3 {
			writeErr(w, 400, "bad point id")
			return
		}
		if err := p.StartPointGo(int(id)); err != nil {
			writeErr(w, 409, err.Error())
			return
		}
		writeOK(w, map[string]any{"point_id": int(id), "started": true, "native": true})
	case "point_stop":
		p.StopPointGo()
		writeOK(w, map[string]any{"stopped": true})
	case "square_stop":
		p.StopSquareJob()
		writeOK(w, map[string]any{"stopped": true})
	default:
		writeErr(w, 400, "unknown action")
	}
}

func (p *Panel) handleSquareClean(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, 405, "POST required")
		return
	}
	var d map[string]any
	if err := json.NewDecoder(r.Body).Decode(&d); err != nil {
		writeErr(w, 400, "bad json")
		return
	}
	rooms := intList(d["rooms"])
	p.handleStartSquares(w, rooms, d)
}

// ---------- API v1 ----------
func (p *Panel) apiAuthorized(r *http.Request) bool {
	key := p.cfg.APIKey
	if key == "" {
		return true
	}
	if r.Header.Get("X-Api-Key") == key {
		return true
	}
	auth := r.Header.Get("Authorization")
	if strings.HasPrefix(strings.ToLower(auth), "bearer ") && strings.TrimSpace(auth[7:]) == key {
		return true
	}
	return false
}

func (p *Panel) apiWrap(fn http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !p.apiAuthorized(r) {
			writeErr(w, 401, "unauthorized")
			return
		}
		p.logger.Printf("[api] %s %s from %s", r.Method, r.URL.Path, r.RemoteAddr)
		fn(w, r)
	}
}

var stateRU = map[string]string{
	"Standby":     "Ожидание",
	"Charging":    "Зарядка",
	"Working":     "Уборка",
	"Malfunction": "Ошибка",
	"Upgrading":   "Обновление",
}

func (p *Panel) apiStatus(w http.ResponseWriter, r *http.Request) {
	st, bat, on, ts := p.stateSnapshot()
	p.stateMu.RLock()
	fan := p.fan
	tank := p.tank
	p.stateMu.RUnlock()
	fresh := on && ts > 0 && time.Now().Unix()-ts < 120
	var batVal any
	if bat != nil {
		batVal = *bat
	}
	resp := map[string]any{
		"ok":         true,
		"online":     on,
		"fresh":      fresh,
		"ready":      fresh,
		"state":      st,
		"state_ru":   stateRU[st],
		"battery":    batVal,
		"fan":        fan,
		"tank":       tank,
		"updated_at": ts,
		"motion":     p.motionSnapshot(),
		"square_job": p.squaresSnapshot(),
	}
	writeJSON(w, 200, resp)
}

func (p *Panel) apiRooms(w http.ResponseWriter, r *http.Request) {
	m, _ := p.getLatestMap()
	if m == nil {
		writeJSON(w, 200, map[string]any{"ok": true, "rooms": []MapRoom{}})
		return
	}
	writeJSON(w, 200, map[string]any{"ok": true, "rooms": m.Rooms})
}

func (p *Panel) requireFresh(w http.ResponseWriter) bool {
	if !p.isFresh() {
		writeErr(w, 503, "robot offline")
		return false
	}
	return true
}

func (p *Panel) apiClean(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, 405, "POST required")
		return
	}
	if !p.requireFresh(w) {
		return
	}
	var d map[string]any
	_ = json.NewDecoder(r.Body).Decode(&d)
	rooms := intList(d["rooms"])
	mode, _ := d["mode"].(string)
	if mode == "squares" {
		if err := p.StartSquareClean(rooms, d); err != nil {
			writeErr(w, 409, err.Error())
			return
		}
		job := p.squaresSnapshot()
		respRooms := rooms
		if job != nil {
			respRooms = job.Rooms
		}
		writeOK(w, map[string]any{"mode": "squares", "rooms": respRooms, "started": true, "job": job})
		return
	}
	if len(rooms) == 0 {
		// full-house ordinary start
		sent := p.publishBase(1, 2, false)
		writeOK(w, sent)
		return
	}
	payload := buildRoomClean(p.mac, rooms, nil, nil, nil)
	writeOK(w, p.publishRaw(payload, 31, map[string]any{"rooms": rooms}))
}

func drainBody(r *http.Request) {
	if r.Body != nil {
		_, _ = io.Copy(io.Discard, io.LimitReader(r.Body, 1<<20))
		_ = r.Body.Close()
	}
}

func (p *Panel) apiSimpleBase(w http.ResponseWriter, r *http.Request, cmdID, intVal int) {
	if r.Method != http.MethodPost {
		writeErr(w, 405, "POST required")
		return
	}
	drainBody(r)
	if !p.requireFresh(w) {
		return
	}
	writeOK(w, p.publishBase(cmdID, intVal, false))
}

func (p *Panel) apiFan(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, 405, "POST required")
		return
	}
	if !p.requireFresh(w) {
		return
	}
	var d map[string]any
	_ = json.NewDecoder(r.Body).Decode(&d)
	lvl, _ := d["level"].(string)
	sent, err := p.setFanLevel(lvl)
	if err != nil {
		writeErr(w, 400, err.Error())
		return
	}
	writeOK(w, sent)
}

func (p *Panel) apiTank(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, 405, "POST required")
		return
	}
	if !p.requireFresh(w) {
		return
	}
	var d map[string]any
	_ = json.NewDecoder(r.Body).Decode(&d)
	lvl, _ := d["level"].(string)
	sent, err := p.setTankLevel(lvl)
	if err != nil {
		writeErr(w, 400, err.Error())
		return
	}
	writeOK(w, sent)
}

func (p *Panel) apiPoints(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case http.MethodGet:
		writeJSON(w, 200, map[string]any{"ok": true, "points": p.points.List()})
	case http.MethodDelete:
		drainBody(r)
		if err := p.points.ClearAll(); err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeOK(w, p.points.List())
	default:
		writeErr(w, 405, "GET or DELETE required")
	}
}

func (p *Panel) apiStop(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, 405, "POST required")
		return
	}
	drainBody(r)
	if !p.requireFresh(w) {
		return
	}
	p.StopPointGo()
	p.StopSquareJob()
	writeOK(w, map[string]any{"stopped": true, "cmd_id": 1, "int": 0})
}

func (p *Panel) apiPointAction(w http.ResponseWriter, r *http.Request) {
	// /api/v1/points/stop
	// /api/v1/points/{id}        GET / PUT|POST / DELETE
	// /api/v1/points/{id}/go     POST
	rest := strings.TrimPrefix(r.URL.Path, "/api/v1/points/")
	rest = strings.Trim(rest, "/")
	if rest == "stop" {
		if r.Method != http.MethodPost {
			writeErr(w, 405, "POST required")
			return
		}
		drainBody(r)
		p.StopPointGo()
		writeOK(w, map[string]any{"stopped": true})
		return
	}
	parts := strings.Split(rest, "/")
	if len(parts) == 0 || parts[0] == "" {
		writeErr(w, 404, "not found")
		return
	}
	id, err := strconv.Atoi(parts[0])
	if err != nil || id < 1 || id > 3 {
		writeErr(w, 400, "bad point id")
		return
	}
	// /api/v1/points/{id}/go
	if len(parts) == 2 && parts[1] == "go" {
		if r.Method != http.MethodPost {
			writeErr(w, 405, "POST required")
			return
		}
		drainBody(r)
		if !p.requireFresh(w) {
			return
		}
		if err := p.StartPointGo(id); err != nil {
			writeErr(w, 409, err.Error())
			return
		}
		writeOK(w, map[string]any{"point_id": id, "started": true, "native": true})
		return
	}
	if len(parts) != 1 {
		writeErr(w, 404, "not found")
		return
	}
	switch r.Method {
	case http.MethodGet:
		pt, ok := p.points.Get(id)
		if !ok {
			writeErr(w, 404, "point not set")
			return
		}
		writeOK(w, pt)
	case http.MethodPut, http.MethodPost:
		var d map[string]any
		if err := json.NewDecoder(r.Body).Decode(&d); err != nil {
			writeErr(w, 400, "bad json")
			return
		}
		x, okx := numVal(d["x"])
		y, oky := numVal(d["y"])
		if !okx || !oky || x < 0 || y < 0 {
			writeErr(w, 400, "x and y map cell coordinates are required")
			return
		}
		if m, _ := p.getLatestMap(); m != nil && (x >= float64(m.W) || y >= float64(m.H)) {
			writeErr(w, 400, "point is outside the map")
			return
		}
		if err := p.points.Set(id, x, y); err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		pt, _ := p.points.Get(id)
		writeOK(w, pt)
	case http.MethodDelete:
		drainBody(r)
		if err := p.points.Clear(id); err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeOK(w, p.points.List())
	default:
		writeErr(w, 405, "GET, PUT, POST or DELETE required")
	}
}

func (p *Panel) apiOpenAPI(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_, _ = w.Write([]byte(openAPISpec))
}

const openAPISpec = `{
  "openapi": "3.0.3",
  "info": {"title": "Neatsvor X600 vacuum API", "version": "1.0"},
  "servers": [{"url": "http://192.168.0.10:8080"}],
  "components": {"securitySchemes": {"ApiKey": {"type": "apiKey", "in": "header", "name": "X-Api-Key"}}},
  "security": [{"ApiKey": []}],
  "paths": {
    "/api/v1/status": {"get": {"summary": "Vacuum status: state, battery, online, last fan/tank", "responses": {"200": {"description": "ok"}}}},
    "/api/v1/rooms": {"get": {"summary": "Rooms from map: id, name", "responses": {"200": {"description": "ok"}}}},
    "/api/v1/clean": {"post": {"summary": "Start cleaning: {} whole house normal; {mode:'squares'} whole house squares (all rooms, one ZoneClean packet); {rooms:[1], mode:'normal'|'squares'} selected rooms", "responses": {"200": {"description": "ok"}}}},
    "/api/v1/squares": {"post": {"summary": "Start room cleaning by 2x2 m squares with overlap in one native ZoneClean packet: {rooms:[1]} or {} for all rooms; size_m, overlap_m, times optional", "responses": {"200": {"description": "ok"}}}},
    "/api/v1/pause": {"post": {"summary": "Pause cleaning", "responses": {"200": {"description": "ok"}}}},
    "/api/v1/stop": {"post": {"summary": "Stop robot and cancel active point-go/square job", "responses": {"200": {"description": "ok"}}}},
    "/api/v1/dock": {"post": {"summary": "Return to dock", "responses": {"200": {"description": "ok"}}}},
    "/api/v1/fan": {"post": {"summary": "Suction power: {level:'quiet'|'normal'|'strong'}", "responses": {"200": {"description": "ok"}}}},
    "/api/v1/tank": {"post": {"summary": "Water flow: {level:'low'|'mid'|'high'}", "responses": {"200": {"description": "ok"}}}},
    "/api/v1/points": {"get": {"summary": "List saved points 1..3 with x,y cells", "responses": {"200": {"description": "ok"}}}, "delete": {"summary": "Clear all saved points", "responses": {"200": {"description": "ok"}}}},
    "/api/v1/points/stop": {"post": {"summary": "Cancel active point-go and stop robot", "responses": {"200": {"description": "ok"}}}},
    "/api/v1/points/{id}": {"get": {"summary": "Get saved point id", "responses": {"200": {"description": "ok"}}}, "put": {"summary": "Set/update point id 1..3 with {x,y} in map cells", "responses": {"200": {"description": "ok"}}}, "post": {"summary": "Same as PUT: set/update point id 1..3 with {x,y} in map cells", "responses": {"200": {"description": "ok"}}}, "delete": {"summary": "Clear saved point id", "responses": {"200": {"description": "ok"}}}},
    "/api/v1/points/{id}/go": {"post": {"summary": "Native GotoPoint to saved point id; vacuumd auto-stops on arrival (fan off) and the robot stays there until the next command, no square cleaning", "responses": {"200": {"description": "ok"}}}}
  }
}`
