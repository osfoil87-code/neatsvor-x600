//go:build !linux

package main

import "errors"

func sendNativeGoto(cellX, cellY int) error {
	return errors.New("native GotoPoint is only available on the Linux vacuum host")
}
