package main

import "sort"

func validRoomIDs(ids []int) []int {
	out := make([]int, 0, len(ids))
	seen := make(map[int]bool, len(ids))
	for _, id := range ids {
		if id <= 0 || seen[id] {
			continue
		}
		seen[id] = true
		out = append(out, id)
	}
	return out
}

func (p *Panel) allRoomIDs() []int {
	m, _ := p.getLatestMap()
	if m == nil {
		return nil
	}
	seen := map[int]bool{}
	var ids []int
	for _, r := range m.Rooms {
		if r.ID > 0 && !seen[r.ID] {
			seen[r.ID] = true
			ids = append(ids, r.ID)
		}
	}
	if len(ids) == 0 {
		// fallback: room cells are encoded as 4*room_id+1
		for _, v := range m.gridBytes {
			switch v {
			case 5, 9, 13:
				id := int(v-1) / 4
				if id > 0 && !seen[id] {
					seen[id] = true
					ids = append(ids, id)
				}
			}
		}
	}
	sort.Ints(ids)
	return ids
}
