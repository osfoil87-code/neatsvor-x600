package main

import (
	"bytes"
	"compress/gzip"
	"encoding/base64"
	"encoding/binary"
	"fmt"
	"io"
	"math"
	"strconv"
)

// ---------- gzip ----------
func gzipBytes(b []byte) []byte {
	var buf bytes.Buffer
	w := gzip.NewWriter(&buf)
	_, _ = w.Write(b)
	_ = w.Close()
	return buf.Bytes()
}

func gunzipIf(b []byte) []byte {
	if len(b) >= 3 && b[0] == 0x1f && b[1] == 0x8b && b[2] == 0x08 {
		r, err := gzip.NewReader(bytes.NewReader(b))
		if err == nil {
			defer r.Close()
			if out, err := io.ReadAll(r); err == nil {
				return out
			}
		}
	}
	return b
}

// ---------- protobuf wire helpers ----------
func pbAppendVarint(dst []byte, v uint64) []byte {
	for {
		b := byte(v & 0x7f)
		v >>= 7
		if v != 0 {
			dst = append(dst, b|0x80)
		} else {
			dst = append(dst, b)
			return dst
		}
	}
}

func pbFieldVarint(num int, v uint64) []byte {
	out := pbAppendVarint(nil, uint64(num<<3))
	return pbAppendVarint(out, v)
}

func pbFieldBytes(num int, b []byte) []byte {
	out := pbAppendVarint(nil, uint64(num<<3|2))
	out = pbAppendVarint(out, uint64(len(b)))
	return append(out, b...)
}

type pbKV struct {
	Num   int
	Wire  int
	Var   uint64
	Bytes []byte
}

func pbReadVarint(b []byte, pos int) (uint64, int, bool) {
	var v uint64
	var shift uint
	for i := 0; i < 10; i++ {
		if pos >= len(b) {
			return 0, pos, false
		}
		c := b[pos]
		pos++
		v |= uint64(c&0x7f) << shift
		if c&0x80 == 0 {
			return v, pos, true
		}
		shift += 7
	}
	return 0, pos, false
}

func pbParse(b []byte) []pbKV {
	var out []pbKV
	pos := 0
	for pos < len(b) {
		tag, np, ok := pbReadVarint(b, pos)
		if !ok {
			break
		}
		pos = np
		num := int(tag >> 3)
		wire := int(tag & 7)
		kv := pbKV{Num: num, Wire: wire}
		switch wire {
		case 0:
			v, np, ok := pbReadVarint(b, pos)
			if !ok {
				return out
			}
			kv.Var = v
			pos = np
		case 1:
			if pos+8 > len(b) {
				return out
			}
			kv.Var = binary.LittleEndian.Uint64(b[pos : pos+8])
			pos += 8
		case 2:
			l, np, ok := pbReadVarint(b, pos)
			if !ok || np+int(l) > len(b) {
				return out
			}
			pos = np
			kv.Bytes = b[pos : pos+int(l)]
			pos += int(l)
		case 5:
			if pos+4 > len(b) {
				return out
			}
			kv.Var = uint64(binary.LittleEndian.Uint32(b[pos : pos+4]))
			pos += 4
		default:
			return out
		}
		out = append(out, kv)
	}
	return out
}

func pbGetBytes(fields []pbKV, num int) []byte {
	var out []byte
	for _, f := range fields {
		if f.Num == num && f.Wire == 2 {
			out = f.Bytes
		}
	}
	return out
}

func pbGetAllBytes(fields []pbKV, num int) [][]byte {
	var out [][]byte
	for _, f := range fields {
		if f.Num == num && f.Wire == 2 {
			out = append(out, f.Bytes)
		}
	}
	return out
}

func pbGetVarint(fields []pbKV, num int) (uint64, bool) {
	for i := len(fields) - 1; i >= 0; i-- {
		if fields[i].Num == num && fields[i].Wire == 0 {
			return fields[i].Var, true
		}
	}
	return 0, false
}

func pbGetAllVarints(fields []pbKV, num int) []uint64 {
	var out []uint64
	for _, f := range fields {
		if f.Num == num && f.Wire == 0 {
			out = append(out, f.Var)
		}
	}
	return out
}

// ---------- commands ----------
func encHeader(mac string, cmdIDs []int, cmdType int) []byte {
	var h []byte
	h = append(h, pbFieldVarint(1, 2)...)
	h = append(h, pbFieldBytes(2, []byte(mac))...)
	for _, c := range cmdIDs {
		h = append(h, pbFieldVarint(4, uint64(c))...)
	}
	h = append(h, pbFieldVarint(5, uint64(cmdType))...)
	return h
}

func encAny(typeName string, value []byte) []byte {
	var a []byte
	a = append(a, pbFieldBytes(1, []byte("type.googleapis.com/"+typeName))...)
	a = append(a, pbFieldBytes(2, value)...)
	return a
}

func buildMqttMsg(mac string, cmdID int, cmdType int, anyMsg []byte) []byte {
	hdr := encHeader(mac, []int{cmdID}, cmdType)
	var msg []byte
	msg = append(msg, pbFieldBytes(1, hdr)...)
	msg = append(msg, pbFieldBytes(2, anyMsg)...)
	return gzipBytes(msg)
}

func buildBaseControl(mac string, cmdID, intVal int, boolVal bool) []byte {
	var body []byte
	body = append(body, pbFieldVarint(1, uint64(intVal))...)
	b := uint64(0)
	if boolVal {
		b = 1
	}
	body = append(body, pbFieldVarint(2, b)...)
	anyMsg := encAny("bvsdk.MqttMsgBody", body)
	return buildMqttMsg(mac, cmdID, 1, anyMsg)
}

func appOnlinePayload(mac string) []byte {
	hdr := encHeader(mac, []int{0}, 1)
	var body []byte
	body = append(body, pbFieldVarint(1, 1)...)
	body = append(body, pbFieldVarint(2, 1)...)
	var msg []byte
	msg = append(msg, pbFieldBytes(1, hdr)...)
	msg = append(msg, pbFieldBytes(2, body)...)
	return gzipBytes(msg)
}

func encRooms(roomIDs []int, fan, water, mode *int) []byte {
	var b []byte
	if len(roomIDs) > 0 {
		var packed []byte
		for _, r := range roomIDs {
			packed = pbAppendVarint(packed, uint64(r))
		}
		b = append(b, pbFieldBytes(1, packed)...)
	}
	if fan != nil {
		b = append(b, pbFieldVarint(2, uint64(*fan))...)
	}
	if water != nil {
		b = append(b, pbFieldVarint(3, uint64(*water))...)
	}
	if mode != nil {
		b = append(b, pbFieldVarint(4, uint64(*mode))...)
	}
	return b
}

func buildRoomClean(mac string, roomIDs []int, fan, water, mode *int) []byte {
	anyMsg := encAny("sweeper.Rooms", encRooms(roomIDs, fan, water, mode))
	return buildMqttMsg(mac, 31, 1, anyMsg)
}

func encPoint(x, y float64) []byte {
	var b []byte
	b = append(b, pbFieldVarint(1, uint64(int64(math.Round(x))))...)
	b = append(b, pbFieldVarint(2, uint64(int64(math.Round(y))))...)
	return b
}

func encLine(w [4]float64) []byte {
	var b []byte
	for i := 0; i < 4; i++ {
		b = append(b, pbFieldVarint(i+1, uint64(int64(math.Round(w[i]))))...)
	}
	return b
}

func encPolygon(points [][2]float64) []byte {
	var b []byte
	b = append(b, pbFieldVarint(1, uint64(len(points)))...)
	for _, p := range points {
		b = append(b, pbFieldBytes(2, encPoint(p[0], p[1]))...)
	}
	return b
}

func buildForbidden(mac string, walls [][4]float64, zones, mopZones [][][2]float64) []byte {
	var b []byte
	for _, w := range walls {
		b = append(b, pbFieldBytes(1, encLine(w))...)
	}
	for _, z := range zones {
		b = append(b, pbFieldBytes(2, encPolygon(z))...)
	}
	for _, z := range mopZones {
		b = append(b, pbFieldBytes(3, encPolygon(z))...)
	}
	anyMsg := encAny("sweeper.ForbiddenInfo", b)
	return buildMqttMsg(mac, 46, 1, anyMsg)
}

func buildZoneClean(mac string, times int, zones [][][2]float64) []byte {
	var b []byte
	b = append(b, pbFieldVarint(1, uint64(times))...)
	for _, z := range zones {
		b = append(b, pbFieldBytes(2, encPolygon(z))...)
	}
	anyMsg := encAny("sweeper.ZoneClean", b)
	return buildMqttMsg(mac, 32, 1, anyMsg)
}

// cells (5 cm cells) -> 0.5 cm units
func cellsToUnitsPoly(z [][2]float64) [][2]float64 {
	out := make([][2]float64, len(z))
	for i, p := range z {
		out[i] = [2]float64{math.Round(p[0] * 10), math.Round(p[1] * 10)}
	}
	return out
}

func cellsToUnitsLine(w [4]float64) [4]float64 {
	return [4]float64{math.Round(w[0] * 10), math.Round(w[1] * 10), math.Round(w[2] * 10), math.Round(w[3] * 10)}
}

// ---------- state decode ----------
var devStateNames = map[uint64]string{
	0: "Standby",
	1: "Charging",
	2: "Working",
	3: "Malfunction",
	4: "Upgrading",
}

func decodeState(payload []byte) (state string, battery *int, mac string) {
	raw := gunzipIf(payload)
	fields := pbParse(raw)
	if hb := pbGetBytes(fields, 1); hb != nil {
		hf := pbParse(hb)
		if m := pbGetBytes(hf, 2); m != nil {
			mac = string(m)
		}
	}
	if bb := pbGetBytes(fields, 2); bb != nil {
		bf := pbParse(bb)
		if v, ok := pbGetVarint(bf, 1); ok {
			if nm, ok := devStateNames[v]; ok {
				state = nm
			} else {
				state = strconv.FormatUint(v, 10)
			}
		}
		if v, ok := pbGetVarint(bf, 2); ok {
			b := int(v)
			battery = &b
		}
	}
	return
}

// ---------- map decode ----------
type MapRobot struct {
	X float64 `json:"x"`
	Y float64 `json:"y"`
	A float64 `json:"a"`
}

type MapPoint struct {
	X float64 `json:"x"`
	Y float64 `json:"y"`
}

type MapRoom struct {
	ID   int    `json:"id"`
	Name string `json:"name"`
}

type DecodedMap struct {
	Type      string         `json:"type"`
	W         int            `json:"w"`
	H         int            `json:"h"`
	Res       int            `json:"res"`
	Grid      string         `json:"grid"`
	Robot     *MapRobot      `json:"robot,omitempty"`
	Charger   *MapPoint      `json:"charger,omitempty"`
	Walls     [][4]float64   `json:"walls,omitempty"`
	Forbidden [][][2]float64 `json:"forbidden,omitempty"`
	Rooms     []MapRoom      `json:"rooms,omitempty"`

	gridBytes []byte
	frameID   int
}

func decodeMap(payload []byte) (*DecodedMap, error) {
	raw := gunzipIf(payload)
	fields := pbParse(raw)
	body := pbGetBytes(fields, 2)
	md := body
	if body != nil {
		// MqttMsgMap.body is google.protobuf.Any{1:type_url,2:value(MapData)}
		bf := pbParse(body)
		if v := pbGetBytes(bf, 2); v != nil && pbGetBytes(bf, 1) != nil {
			md = v
		}
	}
	if md == nil {
		return nil, fmt.Errorf("no MapData")
	}
	mdf := pbParse(md)
	wv, _ := pbGetVarint(mdf, 2)
	hv, _ := pbGetVarint(mdf, 3)
	rv, _ := pbGetVarint(mdf, 4)
	out := &DecodedMap{Type: "map", W: int(wv), H: int(hv), Res: int(rv)}
	if out.W <= 0 || out.H <= 0 {
		return nil, fmt.Errorf("bad map size %dx%d", out.W, out.H)
	}
	if fv, ok := pbGetVarint(mdf, 1); ok {
		out.frameID = int(fv)
	}
	info := pbParse(pbGetBytes(mdf, 5))
	gridParts := pbGetAllBytes(info, 2)
	grid := bytes.Join(gridParts, nil)
	out.gridBytes = grid
	out.Grid = base64.StdEncoding.EncodeToString(grid)

	if trb := pbGetBytes(mdf, 6); trb != nil {
		tr := pbParse(trb)
		if rp := pbParse(pbGetBytes(tr, 2)); len(rp) > 0 {
			x, _ := pbGetVarint(rp, 1)
			y, _ := pbGetVarint(rp, 2)
			a, _ := pbGetVarint(rp, 3)
			// angle is int32 (can be negative -> 10-byte two's complement varint)
			out.Robot = &MapRobot{X: float64(int64(x)) / 10.0, Y: float64(int64(y)) / 10.0, A: float64(int64(a))}
		}
	}
	if chb := pbGetBytes(info, 5); chb != nil {
		ch := pbParse(chb)
		x, _ := pbGetVarint(ch, 1)
		y, _ := pbGetVarint(ch, 2)
		out.Charger = &MapPoint{X: float64(x) / 10.0, Y: float64(y) / 10.0}
	}
	if fib := pbGetBytes(mdf, 9); fib != nil {
		fi := pbParse(fib)
		for _, wb := range pbGetAllBytes(fi, 1) {
			wf := pbParse(wb)
			x0, _ := pbGetVarint(wf, 1)
			y0, _ := pbGetVarint(wf, 2)
			x1, _ := pbGetVarint(wf, 3)
			y1, _ := pbGetVarint(wf, 4)
			out.Walls = append(out.Walls, [4]float64{float64(x0) / 10.0, float64(y0) / 10.0, float64(x1) / 10.0, float64(y1) / 10.0})
		}
		for _, pb := range pbGetAllBytes(fi, 2) {
			pf := pbParse(pb)
			var poly [][2]float64
			for _, ptb := range pbGetAllBytes(pf, 2) {
				pt := pbParse(ptb)
				x, _ := pbGetVarint(pt, 1)
				y, _ := pbGetVarint(pt, 2)
				poly = append(poly, [2]float64{float64(x) / 10.0, float64(y) / 10.0})
			}
			if len(poly) > 0 {
				out.Forbidden = append(out.Forbidden, poly)
			}
		}
	}
	if rib := pbGetBytes(mdf, 8); rib != nil {
		ri := pbParse(rib)
		for _, rnb := range pbGetAllBytes(ri, 1) {
			rn := pbParse(rnb)
			id, _ := pbGetVarint(rn, 1)
			name := string(pbGetBytes(rn, 2))
			out.Rooms = append(out.Rooms, MapRoom{ID: int(id), Name: name})
		}
	}
	return out, nil
}

func (m *DecodedMap) cell(gx, gy int) byte {
	if m == nil || gx < 0 || gy < 0 || gx >= m.W || gy >= m.H || gy*m.W+gx >= len(m.gridBytes) {
		return 0
	}
	return m.gridBytes[gy*m.W+gx]
}

func (m *DecodedMap) cloneGrid() []byte {
	if m == nil {
		return nil
	}
	out := make([]byte, len(m.gridBytes))
	copy(out, m.gridBytes)
	return out
}

// light map copy without grid mutation
func (m *DecodedMap) marshalJSON() []byte {
	b, _ := jsonMarshal(m)
	return b
}
