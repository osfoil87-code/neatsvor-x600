package main

import (
	"os"
	"strconv"
	"strings"
)

// RoomContours maps room id -> polygon in world meters (from robot's room_contours.txt).
type RoomContours map[int][][2]float64

func loadRoomContours(path string) RoomContours {
	out := make(RoomContours)
	if path == "" {
		return out
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return out
	}
	for _, line := range strings.Split(string(b), "\n") {
		line = strings.TrimSpace(line)
		if !strings.HasPrefix(line, "contour_") {
			continue
		}
		colon := strings.IndexByte(line, ':')
		if colon < 0 {
			continue
		}
		idStr := strings.TrimPrefix(line[:colon], "contour_")
		id, err := strconv.Atoi(idStr)
		if err != nil {
			continue
		}
		fields := strings.Fields(line[colon+1:])
		if len(fields) < 2 {
			continue
		}
		// first token is number of coordinates (2 per point)
		n, err := strconv.Atoi(fields[0])
		if err != nil {
			continue
		}
		if n > len(fields)-1 {
			n = len(fields) - 1
		}
		var pts [][2]float64
		for i := 1; i+1 <= n; i += 2 {
			x, err1 := strconv.ParseFloat(fields[i], 64)
			y, err2 := strconv.ParseFloat(fields[i+1], 64)
			if err1 == nil && err2 == nil {
				pts = append(pts, [2]float64{x, y})
			}
		}
		if len(pts) >= 3 {
			out[id] = pts
		}
	}
	return out
}

func polyArea(poly [][2]float64) float64 {
	n := len(poly)
	if n < 3 {
		return 0
	}
	s := 0.0
	for i := 0; i < n; i++ {
		a := poly[i]
		b := poly[(i+1)%n]
		s += a[0]*b[1] - b[0]*a[1]
	}
	if s < 0 {
		s = -s
	}
	return s / 2
}

func polyCentroid(poly [][2]float64) [2]float64 {
	var sx, sy float64
	for _, p := range poly {
		sx += p[0]
		sy += p[1]
	}
	n := float64(len(poly))
	if n == 0 {
		return [2]float64{}
	}
	return [2]float64{sx / n, sy / n}
}

func polyBBox(poly [][2]float64) (minX, minY, maxX, maxY float64) {
	if len(poly) == 0 {
		return
	}
	minX, maxX = poly[0][0], poly[0][0]
	minY, maxY = poly[0][1], poly[0][1]
	for _, p := range poly[1:] {
		if p[0] < minX {
			minX = p[0]
		}
		if p[0] > maxX {
			maxX = p[0]
		}
		if p[1] < minY {
			minY = p[1]
		}
		if p[1] > maxY {
			maxY = p[1]
		}
	}
	return
}

// clipPolyRect clips a polygon against an axis-aligned rectangle (Sutherland-Hodgman).
func clipPolyRect(poly [][2]float64, x0, y0, x1, y1 float64) [][2]float64 {
	clipEdge := func(in [][2]float64, inside func([2]float64) bool, intersect func(a, b [2]float64) [2]float64) [][2]float64 {
		if len(in) == 0 {
			return nil
		}
		var out [][2]float64
		prev := in[len(in)-1]
		prevIn := inside(prev)
		for _, cur := range in {
			curIn := inside(cur)
			if curIn {
				if !prevIn {
					out = append(out, intersect(prev, cur))
				}
				out = append(out, cur)
			} else if prevIn {
				out = append(out, intersect(prev, cur))
			}
			prev, prevIn = cur, curIn
		}
		return out
	}
	ix := func(a, b [2]float64, x float64) [2]float64 {
		t := (x - a[0]) / (b[0] - a[0])
		return [2]float64{x, a[1] + t*(b[1]-a[1])}
	}
	iy := func(a, b [2]float64, y float64) [2]float64 {
		t := (y - a[1]) / (b[1] - a[1])
		return [2]float64{a[0] + t*(b[0]-a[0]), y}
	}
	p := poly
	p = clipEdge(p, func(q [2]float64) bool { return q[0] >= x0 }, func(a, b [2]float64) [2]float64 { return ix(a, b, x0) })
	p = clipEdge(p, func(q [2]float64) bool { return q[0] <= x1 }, func(a, b [2]float64) [2]float64 { return ix(a, b, x1) })
	p = clipEdge(p, func(q [2]float64) bool { return q[1] >= y0 }, func(a, b [2]float64) [2]float64 { return iy(a, b, y0) })
	p = clipEdge(p, func(q [2]float64) bool { return q[1] <= y1 }, func(a, b [2]float64) [2]float64 { return iy(a, b, y1) })
	return p
}

// roomPolygonCells converts a room's world contour to map-cell coordinates and insets it slightly.
func roomPolygonCells(contour [][2]float64, gridMinX, gridMinY, gridMaxX, gridMaxY int, cellM float64) [][2]float64 {
	// Estimate world<->cell affine from grid bbox and contour bbox:
	// world_x = ox + cell_x*cellM ; world_y = oy - cell_y*cellM
	cMinX, cMinY, cMaxX, cMaxY := polyBBox(contour)
	ox := ((cMinX - float64(gridMinX)*cellM) + (cMaxX - float64(gridMaxX+1)*cellM)) / 2
	oy := ((cMaxY + float64(gridMinY)*cellM) + (cMinY + float64(gridMaxY+1)*cellM)) / 2
	pts := make([][2]float64, 0, len(contour))
	for _, p := range contour {
		pts = append(pts, [2]float64{(p[0] - ox) / cellM, (oy - p[1]) / cellM})
	}
	// Slight inset toward centroid (2%) to keep polygon off wall boundary cells
	c := polyCentroid(pts)
	const k = 0.98
	for i := range pts {
		pts[i][0] = c[0] + (pts[i][0]-c[0])*k
		pts[i][1] = c[1] + (pts[i][1]-c[1])*k
	}
	return pts
}
