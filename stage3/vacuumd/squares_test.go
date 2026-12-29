package main

import (
	"os"
	"testing"
)

func pointInPoly(pt [2]float64, poly ZonePoly) bool {
	in := false
	n := len(poly)
	j := n - 1
	for i := 0; i < n; i++ {
		xi, yi := poly[i][0], poly[i][1]
		xj, yj := poly[j][0], poly[j][1]
		if ((yi > pt[1]) != (yj > pt[1])) && (pt[0] < (xj-xi)*(pt[1]-yi)/(yj-yi)+xi) {
			in = !in
		}
		j = i
	}
	return in
}

func TestPlanSquaresCoverage(t *testing.T) {
	b, err := os.ReadFile(`..\map_capture\MAP_C0-BF-BE-31-7C-55__9.bin`)
	if err != nil {
		t.Skip("map capture not available:", err)
	}
	dm, err := decodeMap(b)
	if err != nil {
		t.Fatal(err)
	}
	contours := loadRoomContours(`..\map_capture\room_contours.txt`)
	if len(contours) == 0 {
		t.Log("no contour file, fallback bbox tiles")
	}
	for _, rid := range []int{1, 2, 3} {
		polys, err := planSquares(dm, contours, []int{rid}, 2.0, 0.15)
		if err != nil {
			t.Fatalf("room %d: %v", rid, err)
		}
		target := byte(4*rid + 1)
		total, covered := 0, 0
		for y := 0; y < dm.H; y++ {
			for x := 0; x < dm.W; x++ {
				if dm.cell(x, y) != target {
					continue
				}
				total++
				center := [2]float64{float64(x) + 0.5, float64(y) + 0.5}
				for _, poly := range polys {
					if pointInPoly(center, poly) {
						covered++
						break
					}
				}
			}
		}
		t.Logf("room %d: cells=%d zones=%d covered=%.1f%%", rid, total, len(polys), 100*float64(covered)/float64(total))
		if len(polys) == 0 || len(polys) > 20 {
			t.Errorf("room %d: unexpected zone count %d", rid, len(polys))
		}
		if float64(covered)/float64(total) < 0.70 {
			t.Errorf("room %d: coverage too low %.1f%%", rid, 100*float64(covered)/float64(total))
		}
		for i, poly := range polys {
			a := polyArea(poly)
			if a < 10 {
				t.Errorf("room %d zone %d too small area %.1f cells^2", rid, i, a)
			}
			if len(poly) != 4 {
				t.Errorf("room %d zone %d has %d points; ZoneClean requires 4-point rectangles", rid, i, len(poly))
			}
		}
	}
}
