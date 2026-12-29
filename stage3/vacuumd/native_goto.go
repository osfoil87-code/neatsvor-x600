package main

import "encoding/json"

const (
	// SysV IPC queue key observed on the robot (bvclient -> bvrobot "MQ1").
	nativeGotoQueueKey uint32 = 0x11006dd
	// bvrobot ReadMsgQ enum: kYG_Planning = 5.
	nativePlanningMsgType = 5
)

// planningGotoMsg is the JSON body understood by bvrobot's
// ReadMsgQ::SetPlanningInfo. GotoPoint is an array of two map cell
// coordinates [x, y] (the same cells as MAP robot coordinates).
type planningGotoMsg struct {
	ProtocolVersion string `json:"ProtocolVersion"`
	GotoPoint       []int  `json:"GotoPoint"`
}

func encodeGotoPointJSON(cellX, cellY int) []byte {
	b, _ := json.Marshal(planningGotoMsg{
		ProtocolVersion: "2.0",
		GotoPoint:       []int{cellX, cellY},
	})
	return b
}
