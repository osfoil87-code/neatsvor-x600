package main

import (
	"encoding/json"
	"testing"
)

func TestEncodeGotoPointJSON(t *testing.T) {
	raw := encodeGotoPointJSON(182, 160)
	var m planningGotoMsg
	if err := json.Unmarshal(raw, &m); err != nil {
		t.Fatalf("unmarshal: %v (%s)", err, raw)
	}
	if m.ProtocolVersion != "2.0" {
		t.Fatalf("protocol version = %q", m.ProtocolVersion)
	}
	if len(m.GotoPoint) != 2 || m.GotoPoint[0] != 182 || m.GotoPoint[1] != 160 {
		t.Fatalf("goto point = %v", m.GotoPoint)
	}
	want := `{"ProtocolVersion":"2.0","GotoPoint":[182,160]}`
	if string(raw) != want {
		t.Fatalf("json = %s, want %s", raw, want)
	}
}
