package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"sort"
	"sync"
	"time"
)

type Point struct {
	ID int     `json:"id"`
	X  float64 `json:"x"`
	Y  float64 `json:"y"`
}

type pointDisk struct {
	Points []Point `json:"points"`
	MapW   int     `json:"map_w,omitempty"`
	MapH   int     `json:"map_h,omitempty"`
}

type PointStore struct {
	mu   sync.Mutex
	file string
	pts  map[int]Point
}

func LoadPointStore(file string) *PointStore {
	ps := &PointStore{file: file, pts: make(map[int]Point)}
	if file == "" {
		return ps
	}
	if b, err := os.ReadFile(file); err == nil {
		var d pointDisk
		if json.Unmarshal(b, &d) == nil {
			for _, p := range d.Points {
				if p.ID >= 1 && p.ID <= 3 {
					ps.pts[p.ID] = p
				}
			}
		}
	}
	return ps
}

func (ps *PointStore) saveLocked() error {
	if ps.file == "" {
		return nil
	}
	list := make([]Point, 0, len(ps.pts))
	for _, p := range ps.pts {
		list = append(list, p)
	}
	sort.Slice(list, func(i, j int) bool { return list[i].ID < list[j].ID })
	b, _ := json.MarshalIndent(pointDisk{Points: list}, "", "  ")
	if err := os.MkdirAll(filepath.Dir(ps.file), 0o755); err != nil {
		return err
	}
	tmp := ps.file + ".tmp"
	if err := os.WriteFile(tmp, b, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, ps.file)
}

func (ps *PointStore) Set(id int, x, y float64) error {
	if id < 1 || id > 3 {
		return errors.New("bad point id")
	}
	ps.mu.Lock()
	defer ps.mu.Unlock()
	ps.pts[id] = Point{ID: id, X: x, Y: y}
	return ps.saveLocked()
}

func (ps *PointStore) Clear(id int) error {
	ps.mu.Lock()
	defer ps.mu.Unlock()
	delete(ps.pts, id)
	return ps.saveLocked()
}

func (ps *PointStore) ClearAll() error {
	ps.mu.Lock()
	defer ps.mu.Unlock()
	ps.pts = make(map[int]Point)
	return ps.saveLocked()
}

func (ps *PointStore) Get(id int) (Point, bool) {
	ps.mu.Lock()
	defer ps.mu.Unlock()
	p, ok := ps.pts[id]
	return p, ok
}

func (ps *PointStore) List() []Point {
	ps.mu.Lock()
	defer ps.mu.Unlock()
	out := make([]Point, 0, len(ps.pts))
	for _, p := range ps.pts {
		out = append(out, p)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	return out
}

// ---------- point-go motion (native robot GotoPoint) ----------
type MotionJob struct {
	ID        int     `json:"id"`
	TargetX   float64 `json:"target_x"`
	TargetY   float64 `json:"target_y"`
	Status    string  `json:"status"` // running / done / cancelled / error (native goto + auto-stop)
	Message   string  `json:"message,omitempty"`
	DistM     float64 `json:"dist_m,omitempty"`
	Native    bool    `json:"native,omitempty"`
	StartedAt int64   `json:"started_at"`
	UpdatedAt int64   `json:"updated_at"`
}

func (p *Panel) motionSnapshot() *MotionJob {
	p.motionMu.Lock()
	defer p.motionMu.Unlock()
	if p.motionJob == nil {
		return nil
	}
	cp := *p.motionJob
	return &cp
}

// StartPointGo sends the native GotoPoint command to bvrobot through its
// planning message queue (same SysV queue bvclient writes to). bvrobot turns
// GotoPoint into TargetClean (it would clean a 2x2 square around the point and
// return to dock), so vacuumd watches the robot pose and sends Stop as soon as
// the robot reaches the point. The robot then stays there until the next
// command, without cleaning the square.
func (p *Panel) StartPointGo(id int) error {
	pt, ok := p.points.Get(id)
	if !ok {
		return fmt.Errorf("point %d not set", id)
	}
	if !p.isFresh() {
		return errors.New("robot offline")
	}
	st, _, _, _ := p.stateSnapshot()
	if st == "Working" {
		return errors.New("robot is cleaning; pause or stop first")
	}
	// If we already know a real (non-seed) robot pose and it is at the target,
	// do not send GotoPoint/TargetClean at all: the robot is already there.
	if m, ts := p.getLatestMap(); m != nil && m.Robot != nil && ts > 0 {
		cellM := float64(m.Res) / 100.0
		if cellM <= 0 {
			cellM = 0.05
		}
		if dist := math.Hypot(pt.X-m.Robot.X, pt.Y-m.Robot.Y) * cellM; dist <= 0.12 {
			now := time.Now().Unix()
			msg := fmt.Sprintf("already at point (%.2f m)", dist)
			p.motionMu.Lock()
			p.motionJob = &MotionJob{
				ID: id, TargetX: pt.X, TargetY: pt.Y,
				Status: "done", Message: msg, DistM: dist, Native: true,
				StartedAt: now, UpdatedAt: now,
			}
			p.motionMu.Unlock()
			p.logger.Printf("[point-go] T%d %s", id, msg)
			return nil
		}
	}
	cellX := int(math.Round(pt.X))
	cellY := int(math.Round(pt.Y))
	if cellX < 0 || cellY < 0 {
		return errors.New("bad point coordinates")
	}
	p.motionMu.Lock()
	if p.motionCancel != nil {
		p.motionMu.Unlock()
		return errors.New("motion already active")
	}
	cancel := make(chan struct{})
	p.motionCancel = cancel
	now := time.Now().Unix()
	msg := fmt.Sprintf("native GotoPoint [%d,%d] sent", cellX, cellY)
	p.motionJob = &MotionJob{
		ID: id, TargetX: pt.X, TargetY: pt.Y,
		Status: "running", Message: msg, Native: true,
		StartedAt: now, UpdatedAt: now,
	}
	p.motionMu.Unlock()
	if err := sendNativeGoto(cellX, cellY); err != nil {
		p.motionMu.Lock()
		if p.motionCancel == cancel {
			p.motionCancel = nil
		}
		if p.motionJob != nil {
			p.motionJob.Status = "error"
			p.motionJob.Message = err.Error()
			p.motionJob.UpdatedAt = time.Now().Unix()
		}
		p.motionMu.Unlock()
		p.logger.Printf("[point-go] native goto error: %v", err)
		return fmt.Errorf("native goto: %w", err)
	}
	p.logger.Printf("[point-go] T%d %s", id, msg)
	go p.runNativePointGo(pt, cancel)
	return nil
}

// markRobotStandby updates the cached state right after we send Stop: bvclient
// may keep reporting the last "Working" state topic for a while after standby.
func (p *Panel) markRobotStandby() {
	p.stateMu.Lock()
	changed := false
	if p.state == "Working" || p.state == "" {
		p.state = "Standby"
		changed = true
	}
	p.stateMu.Unlock()
	if changed {
		p.broadcastState()
	}
}

func (p *Panel) finishPointGo(cancel chan struct{}, status, msg string, dist float64, sendStop bool) {
	if sendStop {
		p.publishBase(1, 0, false) // stop TargetClean/navigation; robot stays at current pose
		p.publishBase(9, 0, false) // fan off
		p.markRobotStandby()
	}
	p.motionMu.Lock()
	if p.motionCancel == cancel {
		p.motionCancel = nil
	}
	if p.motionJob != nil && p.motionJob.Status == "running" {
		p.motionJob.Status = status
		p.motionJob.Message = msg
		if dist >= 0 {
			p.motionJob.DistM = dist
		}
		p.motionJob.UpdatedAt = time.Now().Unix()
	}
	p.motionMu.Unlock()
	p.logger.Printf("[point-go] %s: %s", status, msg)
}

// runNativePointGo watches the robot pose while TargetClean travels to the
// point. Immediately on arrival it sends Stop (and turns the fan off), so the
// 2x2 TargetClean square is never cleaned and the robot stays at the point.
func (p *Panel) runNativePointGo(pt Point, cancel chan struct{}) {
	start := time.Now()
	deadline := start.Add(180 * time.Second)
	lastFanOff := time.Time{}
	var lastDist float64 = -1
	nearStable := 0
	startedWorking := false
	startPoseSet := false
	var startX, startY, startDist float64
	var moved float64
	for {
		select {
		case <-cancel:
			return
		default:
		}
		now := time.Now()
		if now.After(deadline) {
			msg := "arrival timeout"
			if lastDist >= 0 {
				msg = fmt.Sprintf("arrival timeout (%.2f m left)", lastDist)
			}
			p.finishPointGo(cancel, "error", msg, lastDist, true)
			return
		}
		st, _, _, _ := p.stateSnapshot()
		if st == "Malfunction" {
			p.finishPointGo(cancel, "error", "robot malfunction", lastDist, true)
			return
		}
		if st == "Working" {
			startedWorking = true
		} else if startedWorking && (st == "Charging" || st == "Standby") && lastDist > 0.12 {
			p.finishPointGo(cancel, "error", "robot returned to dock before arrival", lastDist, false)
			return
		}
		m, ts := p.getLatestMap()
		if m != nil && m.Robot != nil && ts > 0 && now.UnixMilli()-ts < 5000 {
			cellM := float64(m.Res) / 100.0
			if cellM <= 0 {
				cellM = 0.05
			}
			dist := math.Hypot(pt.X-m.Robot.X, pt.Y-m.Robot.Y) * cellM
			if !startPoseSet {
				startPoseSet = true
				startX, startY, startDist = m.Robot.X, m.Robot.Y, dist
				// Robot is already at the point when the first real pose arrives:
				// stop the freshly started TargetClean before it drives away.
				if dist <= 0.12 {
					p.finishPointGo(cancel, "done", fmt.Sprintf("already at point (%.2f m)", dist), dist, true)
					return
				}
			}
			md := math.Hypot(m.Robot.X-startX, m.Robot.Y-startY) * cellM
			if md > moved {
				moved = md
			}
			p.motionMu.Lock()
			if p.motionJob != nil && p.motionJob.Status == "running" {
				p.motionJob.DistM = dist
				p.motionJob.UpdatedAt = now.Unix()
			}
			p.motionMu.Unlock()
			// TargetClean turns the fan on when navigation starts; keep stopping it
			// while travelling so the turbine stays off as much as possible.
			if dist > 0.12 && now.Sub(lastFanOff) >= 700*time.Millisecond {
				p.publishBase(9, 0, false)
				lastFanOff = now
			}
			if dist <= 0.12 {
				p.finishPointGo(cancel, "done", fmt.Sprintf("arrived and stopped at point (%.2f m)", dist), dist, true)
				return
			}
			// Near-target stable fallback only after the robot actually approached
			// the point (startDist-dist) or moved away from its start pose; this
			// prevents an immediate false stop on the initial/pre-move pose.
			approached := startDist-dist >= 0.05 || moved >= 0.15
			if dist <= 0.30 && approached {
				if lastDist >= 0 && math.Abs(dist-lastDist) < 0.015 {
					nearStable++
				} else if dist > lastDist+0.02 {
					nearStable = 0
				}
				if nearStable >= 2 {
					p.finishPointGo(cancel, "done", fmt.Sprintf("arrived and stopped near point (%.2f m)", dist), dist, true)
					return
				}
			}
			lastDist = dist
		}
		if !sleepCancel(150, cancel) {
			return
		}
	}
}

func (p *Panel) StopPointGo() {
	p.motionMu.Lock()
	var cancel chan struct{}
	if p.motionCancel != nil {
		cancel = p.motionCancel
		p.motionCancel = nil
	}
	if p.motionJob != nil && (p.motionJob.Status == "sent" || p.motionJob.Status == "running") {
		p.motionJob.Status = "cancelled"
		p.motionJob.Message = "stopped by user"
		p.motionJob.UpdatedAt = time.Now().Unix()
	}
	p.motionMu.Unlock()
	if cancel != nil {
		select {
		case <-cancel:
		default:
			close(cancel)
		}
	}
	// Stop native navigation/cleaning; safe if the robot is already idle.
	p.publishBase(1, 0, false)
	p.publishBase(9, 0, false)
	p.markRobotStandby()
}

func sleepCancel(ms int, cancel chan struct{}) bool {
	t := time.NewTimer(time.Duration(ms) * time.Millisecond)
	defer t.Stop()
	select {
	case <-cancel:
		return false
	case <-t.C:
		return true
	}
}
