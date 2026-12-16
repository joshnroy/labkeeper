package main

import (
	"bytes"
	"fmt"
	"net"
	"syscall"
)

// magicPacket is 6 bytes of 0xFF followed by the MAC 16 times.
func magicPacket(mac string) ([]byte, error) {
	hw, err := net.ParseMAC(mac)
	if err != nil || len(hw) != 6 {
		return nil, fmt.Errorf("bad mac %q", mac)
	}
	var b bytes.Buffer
	b.Write(bytes.Repeat([]byte{0xff}, 6))
	for i := 0; i < 16; i++ {
		b.Write(hw)
	}
	return b.Bytes(), nil
}

// sendWake broadcasts a magic packet on the target's subnet.
// It sends three copies, since UDP can drop one.
func sendWake(m *Machine, port int) error {
	pkt, err := magicPacket(m.MAC)
	if err != nil {
		return err
	}
	dst := &net.UDPAddr{IP: net.ParseIP(m.Broadcast), Port: port}
	conn, err := net.ListenUDP("udp4", nil)
	if err != nil {
		return err
	}
	defer conn.Close()
	if rc, err := conn.SyscallConn(); err == nil {
		rc.Control(func(fd uintptr) {
			syscall.SetsockoptInt(int(fd), syscall.SOL_SOCKET, syscall.SO_BROADCAST, 1)
		})
	}
	for i := 0; i < 3; i++ {
		if _, err := conn.WriteToUDP(pkt, dst); err != nil {
			return fmt.Errorf("sending to %s: %w", dst, err)
		}
	}
	return nil
}
