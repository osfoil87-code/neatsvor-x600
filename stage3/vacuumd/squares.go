package main

import (
	"errors"
	"fmt"
	"net/http"
	"sort"
	"time"
)

type ZonePoly [][2]float64

type SquareJob struct {
	Rooms     []int   `json:"rooms"`
	Status    string  `json:"status"` // running / done / error / cancelled
	Message   string  `json:"message,omitempty"`
	Total     int     `json:"total"`
	Done      int     `json:"done"`
	Current   int     `json:"current"`
	SizeM     float64 `json:"size_m"`
	OverlapM  float64 `json:"overlap_m"`
	StartedAt int64   `json:"started_at"`
	UpdatedAt int64   `json:"updated_at"`
	cancel    chan struct{}
}

func roundFloat(x float64) float64 {
	if x >= 0 {
		return float64(int(x + 0.5))
	}
	return float64(int(x - 0.5))
}

func cleanPoly(poly [][2]float64) [][2]float64 {
	if len(poly) == 0 {
		return nil
	}
	var out [][2]float64
	for _, p := range poly {
		if len(out) > 0 {
			last := out[len(out)-1]
			if absf(last[0]-p[0]) < 1e-6 && absf(last[1]-p[1]) < 1e-6 {
				continue
			}
		}
		out = append(out, p)
	}
	if len(out) > 1 {
		first, last := out[0], out[len(out)-1]
		if absf(first[0]-last[0]) < 1e-6 && absf(first[1]-last[1]) < 1e-6 {
			out = out[:len(out)-1]
		}
	}
	return out
}

func absf(x float64) float64 {
	if x < 0 {
		return -x
	}
	return x
}

// planSquares splits room cells into ~sizeM tiles with overlap. If room contours are available
// (robot room_contours.txt), tiles are clipped to the true room polygon so zones stay inside walls.
func planSquares(m *DecodedMap, contours RoomContours, roomIDs []int, sizeM, overlapM float64) ([]ZonePoly, error) {
	if m == nil {
		return nil, errors.New("no map")
	}
	cellM := float64(m.Res) / 100.0
	if cellM <= 0 {
		cellM = 0.05
	}
	if sizeM <= 0 {
		sizeM = 2.0
	}
	if overlapM < 0 {
		overlapM = 0
	}
	if overlapM >= sizeM*0.8 {
		overlapM = sizeM * 0.25
	}
	sizeCells := int(roundFloat(sizeM / cellM))
	overlapCells := int(roundFloat(overlapM / cellM))
	if sizeCells < 2 {
		sizeCells = 2
	}
	if overlapCells >= sizeCells {
		overlapCells = sizeCells / 4
	}
	step := sizeCells - overlapCells
	if step < 1 {
		step = 1
	}
	var out []ZonePoly
	for _, rid := range roomIDs {
		target := byte(4*rid + 1)
		minX, minY := m.W, m.H
		maxX, maxY := -1, -1
		for gy := 0; gy < m.H; gy++ {
			row := gy * m.W
			for gx := 0; gx < m.W; gx++ {
				if row+gx < len(m.gridBytes) && m.gridBytes[row+gx] == target {
					if gx < minX {
						minX = gx
					}
					if gx > maxX {
						maxX = gx
					}
					if gy < minY {
						minY = gy
					}
					if gy > maxY {
						maxY = gy
					}
				}
			}
		}
		if maxX < 0 {
			continue
		}
		starts := func(lo, hi int) []int {
			end := hi + 1
			var out []int
			for x := lo; x+sizeCells <= end; x += step {
				out = append(out, x)
			}
			if len(out) == 0 {
				out = append(out, lo)
			} else if out[len(out)-1]+sizeCells < end {
				last := end - sizeCells
				if last < lo {
					last = lo
				}
				if last != out[len(out)-1] {
					out = append(out, last)
				}
			}
			return out
		}
		// Robot ZoneClean/RectClean takes exactly 4 corner points per zone
		// (bvclient flattens each zone to 4 points). Keep plain rectangles;
		// instead of clipping them to the room contour, only skip tiles that
		// contain no cells of this room. The robot clips the rectangle to the
		// real map itself (like native Target square clean).
		inRoom := func(x0, y0, x1, y1 int) int {
			if x0 < 0 {
				x0 = 0
			}
			if y0 < 0 {
				y0 = 0
			}
			if x1 > m.W {
				x1 = m.W
			}
			if y1 > m.H {
				y1 = m.H
			}
			n := 0
			for gy := y0; gy < y1; gy++ {
				row := gy * m.W
				for gx := x0; gx < x1; gx++ {
					if row+gx < len(m.gridBytes) && m.gridBytes[row+gx] == target {
						n++
					}
				}
			}
			return n
		}
		ys := starts(minY, maxY)
		xs := starts(minX, maxX)
		for yi, y0 := range ys {
			y1 := y0 + sizeCells
			if y1 > maxY+1 {
				y1 = maxY + 1
			}
			if y1 <= y0 {
				continue
			}
			row := append([]int(nil), xs...)
			if yi%2 == 1 { // snake order
				for i, j := 0, len(row)-1; i < j; i, j = i+1, j-1 {
					row[i], row[j] = row[j], row[i]
				}
			}
			for _, x0 := range row {
				x1 := x0 + sizeCells
				if x1 > maxX+1 {
					x1 = maxX + 1
				}
				if x1 <= x0 {
					continue
				}
				if inRoom(x0, y0, x1, y1) > 0 {
					out = append(out, ZonePoly{
						{float64(x0), float64(y0)},
						{float64(x1), float64(y0)},
						{float64(x1), float64(y1)},
						{float64(x0), float64(y1)},
					})
				}
			}
		}
	}
	if len(out) == 0 {
		return nil, errors.New("no room cells for selected rooms")
	}
	return out, nil
}

func (p *Panel) squaresSnapshot() *SquareJob {
	p.squareMu.Lock()
	defer p.squareMu.Unlock()
	if p.squareJob == nil {
		return nil
	}
	cp := *p.squareJob
	cp.cancel = nil
	return &cp
}

func (p *Panel) StartSquareClean(roomIDs []int, opts map[string]any) error {
	if !p.isFresh() {
		return errors.New("robot offline")
	}
	st, _, _, _ := p.stateSnapshot()
	if st == "Working" {
		return errors.New("robot is already cleaning")
	}
	m, _ := p.getLatestMap()
	if m == nil {
		return errors.New("no map")
	}
	if len(roomIDs) == 0 {
		roomIDs = p.allRoomIDs()
	}
	roomIDs = validRoomIDs(roomIDs)
	if len(roomIDs) == 0 {
		return errors.New("no rooms selected")
	}
	sizeM := 2.0
	overlapM := 0.15
	if opts != nil {
		if v, ok := numVal(opts["size_m"]); ok && v > 0.2 && v < 20 {
			sizeM = v
		}
		if v, ok := numVal(opts["overlap_m"]); ok && v >= 0 && v < sizeM {
			overlapM = v
		}
	}
	polys, err := planSquares(m, p.contours, roomIDs, sizeM, overlapM)
	if err != nil {
		return err
	}
	times := 1
	if opts != nil {
		if v, ok := numVal(opts["times"]); ok && int(v) > 0 {
			times = int(v)
		}
	}
	p.squareMu.Lock()
	if p.squareJob != nil && p.squareJob.Status == "running" {
		p.squareMu.Unlock()
		return errors.New("square cleaning already running")
	}
	cancel := make(chan struct{})
	now := time.Now().Unix()
	job := &SquareJob{
		Rooms: append([]int(nil), roomIDs...), Status: "running", Total: len(polys),
		SizeM: sizeM, OverlapM: overlapM, StartedAt: now, UpdatedAt: now, cancel: cancel,
	}
	p.squareJob = job
	p.squareMu.Unlock()
	go p.runSquareJob(polys, times, cancel)
	return nil
}

func (p *Panel) StopSquareJob() {
	p.squareMu.Lock()
	job := p.squareJob
	var cancel chan struct{}
	if job != nil {
		cancel = job.cancel
	}
	p.squareMu.Unlock()
	if cancel != nil {
		select {
		case <-cancel:
		default:
			close(cancel)
		}
	}
	p.publishBase(1, 0, false)
}

func (p *Panel) setSquareStatus(cancel chan struct{}, status, msg string, done, current int) {
	p.squareMu.Lock()
	if p.squareJob != nil {
		if p.squareJob.cancel == cancel {
			p.squareJob.Status = status
			p.squareJob.Message = msg
			if done >= 0 {
				p.squareJob.Done = done
			}
			if current >= 0 {
				p.squareJob.Current = current
			}
			p.squareJob.UpdatedAt = time.Now().Unix()
		}
	}
	p.squareMu.Unlock()
}

func (p *Panel) runSquareJob(polys []ZonePoly, times int, cancel chan struct{}) {
	done := 0
	p.setSquareStatus(cancel, "running", fmt.Sprintf("sending %d zones in one packet", len(polys)), 0, 0)
	zones := make([][][2]float64, 0, len(polys))
	for i, poly := range polys {
		if len(poly) != 4 {
			p.setSquareStatus(cancel, "error", fmt.Sprintf("zone %d is not a 4-point rectangle", i+1), done, i+1)
			return
		}
		zones = append(zones, cellsToUnitsPoly(poly))
	}
	payload := buildZoneClean(p.mac, times, zones)
	p.logger.Printf("[squares] native ZoneClean: %d zones in one packet (times=%d)", len(zones), times)
	p.publishRaw(payload, 32, map[string]any{"zones": len(zones)})

	startRes := p.waitZoneState(cancel, 20*time.Second, "start")
	if startRes != "ok" {
		p.handleZoneFailure(cancel, startRes, 1, len(polys), done)
		return
	}
	// One native job: keep waiting while the robot cleans all zones and
	// returns to the dock only once at the end.
	timeout := time.Duration(len(polys))*8*time.Minute + 10*time.Minute
	if timeout < 15*time.Minute {
		timeout = 15 * time.Minute
	}
	doneRes := p.waitZoneState(cancel, timeout, "done")
	if doneRes != "ok" {
		p.handleZoneFailure(cancel, doneRes, 1, len(polys), done)
		return
	}
	done = len(polys)
	p.setSquareStatus(cancel, "done", fmt.Sprintf("cleaned %d zones in one job", len(polys)), done, done)
}

func (p *Panel) handleZoneFailure(cancel chan struct{}, res string, zone, total, done int) {
	switch res {
	case "cancel":
		p.setSquareStatus(cancel, "cancelled", fmt.Sprintf("cancelled at %d/%d", done, total), done, zone)
	case "malfunction":
		p.setSquareStatus(cancel, "error", fmt.Sprintf("robot malfunction on zone %d/%d (Destination Unreachable?)", zone, total), done, zone)
		p.publishBase(1, 0, false)
	case "timeout":
		p.setSquareStatus(cancel, "error", fmt.Sprintf("zone %d/%d timeout", zone, total), done, zone)
		p.publishBase(1, 0, false)
	default:
		p.setSquareStatus(cancel, "error", fmt.Sprintf("zone %d/%d failed: %s", zone, total, res), done, zone)
		p.publishBase(1, 0, false)
	}
}

// waitZoneState: phase "start" waits for Working; phase "done" waits for non-Working stable 2s.
func (p *Panel) waitZoneState(cancel chan struct{}, timeout time.Duration, phase string) string {
	deadline := time.Now().Add(timeout)
	idleSince := time.Time{}
	for time.Now().Before(deadline) {
		select {
		case <-cancel:
			return "cancel"
		default:
		}
		st, _, _, _ := p.stateSnapshot()
		if st == "Malfunction" {
			return "malfunction"
		}
		if phase == "start" {
			if st == "Working" {
				return "ok"
			}
		} else {
			if st != "Working" && st != "" {
				if idleSince.IsZero() {
					idleSince = time.Now()
				} else if time.Since(idleSince) >= 2*time.Second {
					return "ok"
				}
			} else {
				idleSince = time.Time{}
			}
		}
		time.Sleep(300 * time.Millisecond)
	}
	return "timeout"
}

func (p *Panel) handleStartSquares(w http.ResponseWriter, rooms []int, d map[string]any) {
	if err := p.StartSquareClean(rooms, d); err != nil {
		writeErr(w, 409, err.Error())
		return
	}
	job := p.squaresSnapshot()
	respRooms := rooms
	if job != nil {
		respRooms = job.Rooms
	}
	writeOK(w, map[string]any{"mode": "squares", "rooms": respRooms, "job": job})
}

// keep sort imported for tests/future
var _ = sort.Ints
