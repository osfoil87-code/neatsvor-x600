package main

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"strings"
	"sync"
	"time"
)

// Minimal MQTT 3.1/3.1.1 broker for localhost use.
// Supports CONNECT, SUBSCRIBE, UNSUBSCRIBE, PUBLISH (QoS 0/1; QoS 2 basic), PING, DISCONNECT.
// Topics are plain strings with + and # wildcards.

type internalMsg struct {
	topic   string
	payload []byte
}

type Broker struct {
	addr   string
	ln     net.Listener
	logger *log.Logger

	mu      sync.RWMutex
	clients map[string]*mqttClient

	ch      chan internalMsg
	handler func(topic string, payload []byte)
	hmu     sync.RWMutex
}

type mqttClient struct {
	broker *Broker
	id     string
	level  byte // 3/4 = MQTT 3.1/3.1.1, 5 = MQTT 5
	conn   net.Conn
	bw     *bufio.Writer

	wmu sync.Mutex

	smu  sync.RWMutex
	subs map[string]byte
}

func NewBroker(addr string, logger *log.Logger) *Broker {
	b := &Broker{
		addr:    addr,
		logger:  logger,
		clients: make(map[string]*mqttClient),
		ch:      make(chan internalMsg, 1024),
	}
	go b.internalLoop()
	return b
}

func (b *Broker) SetInternalHandler(fn func(topic string, payload []byte)) {
	b.hmu.Lock()
	b.handler = fn
	b.hmu.Unlock()
}

func (b *Broker) internalLoop() {
	for m := range b.ch {
		b.hmu.RLock()
		h := b.handler
		b.hmu.RUnlock()
		if h != nil {
			h(m.topic, m.payload)
		}
	}
}

func (b *Broker) emit(topic string, payload []byte) {
	p := make([]byte, len(payload))
	copy(p, payload)
	m := internalMsg{topic: topic, payload: p}
	select {
	case b.ch <- m:
	default:
		// Drop oldest to keep panel responsive if overwhelmed, log once.
		select {
		case <-b.ch:
		default:
		}
		select {
		case b.ch <- m:
		default:
		}
	}
}

func (b *Broker) Start() error {
	ln, err := net.Listen("tcp", b.addr)
	if err != nil {
		return err
	}
	b.ln = ln
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go b.handleConn(c)
		}
	}()
	return nil
}

func (b *Broker) Close() {
	if b.ln != nil {
		_ = b.ln.Close()
	}
}

// Publish from panel to MQTT clients (robot).
func (b *Broker) Publish(topic string, payload []byte) {
	b.mu.RLock()
	cs := make([]*mqttClient, 0, len(b.clients))
	for _, c := range b.clients {
		cs = append(cs, c)
	}
	b.mu.RUnlock()
	for _, c := range cs {
		if c.matches(topic) {
			c.sendPublish(topic, payload)
		}
	}
}

func (b *Broker) removeClient(c *mqttClient) {
	b.mu.Lock()
	if cur, ok := b.clients[c.id]; ok && cur == c {
		delete(b.clients, c.id)
	}
	b.mu.Unlock()
}

func mqttRemLen(n int) []byte {
	var out []byte
	for {
		d := byte(n % 128)
		n /= 128
		if n > 0 {
			d |= 0x80
		}
		out = append(out, d)
		if n == 0 {
			return out
		}
	}
}

func mqttReadRemLen(br *bufio.Reader) (int, error) {
	mult := 1
	val := 0
	for i := 0; i < 4; i++ {
		c, err := br.ReadByte()
		if err != nil {
			return 0, err
		}
		val += int(c&0x7f) * mult
		if c&0x80 == 0 {
			return val, nil
		}
		mult *= 128
	}
	return 0, errors.New("bad remaining length")
}

func (b *Broker) handleConn(conn net.Conn) {
	defer conn.Close()
	br := bufio.NewReaderSize(conn, 32*1024)
	bw := bufio.NewWriterSize(conn, 32*1024)
	if b.logger != nil {
		b.logger.Printf("[mqtt] tcp from %s", conn.RemoteAddr())
	}

	// First packet must be CONNECT.
	_ = conn.SetReadDeadline(time.Now().Add(15 * time.Second))
	hdr, err := br.ReadByte()
	if err != nil {
		if b.logger != nil {
			b.logger.Printf("[mqtt] read first byte err: %v", err)
		}
		return
	}
	rem, err := mqttReadRemLen(br)
	if err != nil || rem < 2 || rem > 8192 {
		if b.logger != nil {
			b.logger.Printf("[mqtt] bad first packet type=%d rem=%d err=%v", hdr>>4, rem, err)
		}
		return
	}
	body := make([]byte, rem)
	if _, err := io.ReadFull(br, body); err != nil {
		if b.logger != nil {
			b.logger.Printf("[mqtt] read body err: %v", err)
		}
		return
	}
	if hdr>>4 != 1 { // CONNECT
		if b.logger != nil {
			b.logger.Printf("[mqtt] first packet not CONNECT type=%d", hdr>>4)
		}
		return
	}
	clientID, keepalive, level, ok := parseConnect(b, body)
	if !ok {
		if b.logger != nil {
			b.logger.Printf("[mqtt] parse CONNECT failed rem=%d head=%x", rem, body[:minInt(len(body), 24)])
		}
		return
	}
	c := &mqttClient{
		broker: b,
		id:     clientID,
		level:  level,
		conn:   conn,
		bw:     bw,
		subs:   make(map[string]byte),
	}
	if keepalive <= 0 {
		keepalive = 120
	}
	// Replace existing client with same id.
	b.mu.Lock()
	if old, exists := b.clients[clientID]; exists {
		_ = old.conn.Close()
	}
	b.clients[clientID] = c
	b.mu.Unlock()
	defer func() {
		b.removeClient(c)
		if b.logger != nil {
			b.logger.Printf("[mqtt] disconnect %s", clientID)
		}
	}()
	if b.logger != nil {
		b.logger.Printf("[mqtt] connect %s level=%d keepalive=%ds", clientID, level, keepalive)
	}
	if level == 5 {
		// MQTT 5 CONNACK: flags=0, reason=0, properties len=0
		if err := c.writeRaw([]byte{0x20, 0x03, 0x00, 0x00, 0x00}); err != nil {
			return
		}
	} else {
		// MQTT 3.1.1 CONNACK: session present=0, return code 0
		if err := c.writeRaw([]byte{0x20, 0x02, 0x00, 0x00}); err != nil {
			return
		}
	}
	timeout := time.Duration(keepalive) * 3 / 2 * time.Second
	if timeout < 20*time.Second {
		timeout = 20 * time.Second
	}
	for {
		_ = conn.SetReadDeadline(time.Now().Add(timeout))
		first, err := br.ReadByte()
		if err != nil {
			return
		}
		pktType := first >> 4
		flags := first & 0x0f
		rem, err := mqttReadRemLen(br)
		if err != nil || rem < 0 || rem > 4*1024*1024 {
			return
		}
		payload := make([]byte, rem)
		if rem > 0 {
			if _, err := io.ReadFull(br, payload); err != nil {
				return
			}
		}
		switch pktType {
		case 3: // PUBLISH
			b.handlePublish(c, flags, payload)
		case 4: // PUBACK - ignore
		case 5: // PUBREC - ignore
		case 6: // PUBREL
			if len(payload) >= 2 {
				_ = c.writeRaw([]byte{0x70, 0x02, payload[0], payload[1]})
			}
		case 7: // PUBCOMP - ignore
		case 8: // SUBSCRIBE
			b.handleSubscribe(c, payload)
		case 10: // UNSUBSCRIBE
			b.handleUnsubscribe(c, payload)
		case 12: // PINGREQ
			if err := c.writeRaw([]byte{0xd0, 0x00}); err != nil {
				return
			}
		case 13: // PINGRESP - ignore
		case 14: // DISCONNECT
			return
		default:
			// ignore unknown
		}
	}
}

func readU16String(b []byte, pos *int) (string, bool) {
	if *pos+2 > len(b) {
		return "", false
	}
	l := int(binary.BigEndian.Uint16(b[*pos : *pos+2]))
	*pos += 2
	if l < 0 || *pos+l > len(b) {
		return "", false
	}
	s := string(b[*pos : *pos+l])
	*pos += l
	return s, true
}

func parseConnect(b *Broker, body []byte) (string, int, byte, bool) {
	pos := 0
	proto, ok := readU16String(body, &pos)
	if !ok || pos+4 > len(body) {
		return "", 0, 0, false
	}
	_ = proto
	level := body[pos]
	pos++
	flags := body[pos]
	pos++
	keepalive := int(binary.BigEndian.Uint16(body[pos : pos+2]))
	pos += 2
	if level < 3 || level > 5 {
		return "", 0, 0, false
	}
	if level == 5 { // CONNECT properties
		plen, np, ok := pbReadVarint(body, pos)
		if !ok || np+int(plen) > len(body) {
			return "", 0, 0, false
		}
		pos = np + int(plen)
	}
	clientID, ok := readU16String(body, &pos)
	if !ok {
		return "", 0, 0, false
	}
	if clientID == "" {
		clientID = fmt.Sprintf("anon-%d", time.Now().UnixNano())
	}
	if flags&0x04 != 0 { // will flag
		if level == 5 {
			wlen, np, ok := pbReadVarint(body, pos)
			if !ok || np+int(wlen) > len(body) {
				return "", 0, 0, false
			}
			pos = np + int(wlen)
		}
		if _, ok := readU16String(body, &pos); !ok {
			return "", 0, 0, false
		}
		if _, ok := readU16String(body, &pos); !ok {
			return "", 0, 0, false
		}
	}
	if flags&0x80 != 0 { // username
		if _, ok := readU16String(body, &pos); !ok {
			return "", 0, 0, false
		}
	}
	if flags&0x40 != 0 { // password
		if _, ok := readU16String(body, &pos); !ok {
			return "", 0, 0, false
		}
	}
	return clientID, keepalive, level, true
}

func (c *mqttClient) writeRaw(frame []byte) error {
	c.wmu.Lock()
	defer c.wmu.Unlock()
	_ = c.conn.SetWriteDeadline(time.Now().Add(10 * time.Second))
	if _, err := c.conn.Write(frame); err != nil {
		_ = c.conn.Close()
		return err
	}
	return nil
}

func (c *mqttClient) sendPublish(topic string, payload []byte) {
	var body bytes.Buffer
	// topic
	var lb [2]byte
	binary.BigEndian.PutUint16(lb[:], uint16(len(topic)))
	body.Write(lb[:])
	body.WriteString(topic)
	if c.level == 5 {
		body.WriteByte(0x00) // MQTT 5 properties length = 0
	}
	body.Write(payload)
	frame := make([]byte, 0, 1+4+body.Len())
	frame = append(frame, 0x30) // PUBLISH QoS0
	frame = append(frame, mqttRemLen(body.Len())...)
	frame = append(frame, body.Bytes()...)
	if err := c.writeRaw(frame); err != nil && c.broker.logger != nil {
		c.broker.logger.Printf("[mqtt] write %s failed: %v", c.id, err)
	}
}

func (b *Broker) handlePublish(c *mqttClient, flags byte, payload []byte) {
	qos := (flags >> 1) & 0x03
	if len(payload) < 2 {
		return
	}
	tlen := int(binary.BigEndian.Uint16(payload[0:2]))
	if 2+tlen > len(payload) {
		return
	}
	topic := string(payload[2 : 2+tlen])
	pos := 2 + tlen
	var pktID uint16
	if qos > 0 {
		if pos+2 > len(payload) {
			return
		}
		pktID = binary.BigEndian.Uint16(payload[pos : pos+2])
		pos += 2
	}
	if c.level == 5 { // PUBLISH properties
		plen, np, ok := pbReadVarint(payload, pos)
		if !ok || np+int(plen) > len(payload) {
			return
		}
		pos = np + int(plen)
	}
	data := payload[pos:]
	if qos == 1 {
		_ = c.writeRaw([]byte{0x40, 0x02, byte(pktID >> 8), byte(pktID)})
	} else if qos == 2 {
		_ = c.writeRaw([]byte{0x50, 0x02, byte(pktID >> 8), byte(pktID)})
	}
	b.emit(topic, data)
	// deliver to other MQTT subscribers
	b.mu.RLock()
	cs := make([]*mqttClient, 0, len(b.clients))
	for _, cc := range b.clients {
		if cc != c {
			cs = append(cs, cc)
		}
	}
	b.mu.RUnlock()
	for _, cc := range cs {
		if cc.matches(topic) {
			cc.sendPublish(topic, data)
		}
	}
}

func (b *Broker) handleSubscribe(c *mqttClient, payload []byte) {
	if len(payload) < 2 {
		return
	}
	pid := binary.BigEndian.Uint16(payload[0:2])
	pos := 2
	if c.level == 5 { // subscription properties
		plen, np, ok := pbReadVarint(payload, pos)
		if !ok || np+int(plen) > len(payload) {
			return
		}
		pos = np + int(plen)
	}
	var codes []byte
	var added []string
	for pos < len(payload) {
		filter, ok := readU16String(payload, &pos)
		if !ok || pos >= len(payload) {
			return
		}
		q := payload[pos] & 0x03
		pos++
		if q > 1 {
			q = 1
		}
		c.smu.Lock()
		c.subs[filter] = q
		c.smu.Unlock()
		codes = append(codes, q)
		added = append(added, filter)
	}
	var out bytes.Buffer
	out.WriteByte(0x90)
	vlen := 2 + len(codes)
	if c.level == 5 {
		vlen++ // properties length
	}
	out.Write(mqttRemLen(vlen))
	var pb [2]byte
	binary.BigEndian.PutUint16(pb[:], pid)
	out.Write(pb[:])
	if c.level == 5 {
		out.WriteByte(0x00)
	}
	out.Write(codes)
	_ = c.writeRaw(out.Bytes())
	if b.logger != nil && len(added) > 0 {
		b.logger.Printf("[mqtt] subscribe %s: %s", c.id, strings.Join(added, ", "))
	}
}

func (b *Broker) handleUnsubscribe(c *mqttClient, payload []byte) {
	if len(payload) < 2 {
		return
	}
	pid := binary.BigEndian.Uint16(payload[0:2])
	pos := 2
	if c.level == 5 {
		plen, np, ok := pbReadVarint(payload, pos)
		if !ok || np+int(plen) > len(payload) {
			return
		}
		pos = np + int(plen)
	}
	count := 0
	for pos < len(payload) {
		filter, ok := readU16String(payload, &pos)
		if !ok {
			return
		}
		c.smu.Lock()
		delete(c.subs, filter)
		c.smu.Unlock()
		count++
	}
	if c.level == 5 {
		var out bytes.Buffer
		out.WriteByte(0xb0)
		out.Write(mqttRemLen(2 + 1 + count))
		var pb [2]byte
		binary.BigEndian.PutUint16(pb[:], pid)
		out.Write(pb[:])
		out.WriteByte(0x00) // properties len
		for i := 0; i < count; i++ {
			out.WriteByte(0x00) // success
		}
		_ = c.writeRaw(out.Bytes())
	} else {
		_ = c.writeRaw([]byte{0xb0, 0x02, byte(pid >> 8), byte(pid)})
	}
}

func minInt(a, b int) int {
	if a < b {
		return a
	}
	return b
}

func (c *mqttClient) matches(topic string) bool {
	c.smu.RLock()
	defer c.smu.RUnlock()
	for filter := range c.subs {
		if topicMatch(filter, topic) {
			return true
		}
	}
	return false
}

func topicMatch(filter, topic string) bool {
	f := strings.Split(filter, "/")
	t := strings.Split(topic, "/")
	for i := 0; i < len(f); i++ {
		if f[i] == "#" {
			return true
		}
		if i >= len(t) {
			return false
		}
		if f[i] != "+" && f[i] != t[i] {
			return false
		}
	}
	return len(f) == len(t)
}
