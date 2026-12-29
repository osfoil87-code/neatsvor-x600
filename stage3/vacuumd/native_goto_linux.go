//go:build linux

package main

import (
	"encoding/binary"
	"fmt"
	"syscall"
	"unsafe"
)

const (
	sysIPC_CREAT  = 01000
	sysIPC_NOWAIT = 04000
)

// sendNativeGoto writes a kYG_Planning JSON message with GotoPoint:[x,y]
// directly to bvrobot's SysV message queue (the same queue bvclient uses).
func sendNativeGoto(cellX, cellY int) error {
	qid, _, errno := syscall.Syscall(syscall.SYS_MSGGET, uintptr(nativeGotoQueueKey), uintptr(0666|sysIPC_CREAT), 0)
	if errno != 0 {
		return fmt.Errorf("msgget(key=%#x): %v", nativeGotoQueueKey, errno)
	}
	payload := encodeGotoPointJSON(cellX, cellY)
	// struct msgbuf { long mtype; char mtext[]; } on 32-bit little-endian ARM.
	buf := make([]byte, 4+len(payload)+16)
	binary.LittleEndian.PutUint32(buf[0:4], nativePlanningMsgType)
	copy(buf[4:], payload)
	// bvclient sends strlen(json)+8 bytes (NUL + padding); mirror that.
	msgsz := len(payload) + 8
	_, _, errno = syscall.Syscall6(syscall.SYS_MSGSND, qid, uintptr(unsafe.Pointer(&buf[0])), uintptr(msgsz), uintptr(sysIPC_NOWAIT), 0, 0)
	if errno != 0 {
		return fmt.Errorf("msgsnd(qid=%d): %v", qid, errno)
	}
	return nil
}
