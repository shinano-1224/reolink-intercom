package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/gorilla/websocket"
	"github.com/pion/sdp/v3"
)

const (
	icePort       = "28555"
	maxSignalSize = 64 * 1024
	answerTimeout = 10 * time.Second
	writeTimeout  = time.Second
)

var errInvalidMessage = errors.New("invalid signaling message")

func readSignal(ws *websocket.Conn) (message, error) {
	typ, reader, err := ws.NextReader()
	if err != nil {
		return message{}, err
	}
	if typ != websocket.TextMessage {
		return message{}, errInvalidMessage
	}
	data, err := io.ReadAll(io.LimitReader(reader, maxSignalSize+1))
	if err != nil {
		return message{}, err
	}
	if len(data) > maxSignalSize || !utf8.Valid(data) {
		return message{}, errInvalidMessage
	}

	var msg message
	decoder := json.NewDecoder(bytes.NewReader(data))
	if token, err := decoder.Token(); err != nil || token != json.Delim('{') {
		return msg, errInvalidMessage
	}
	var seenType, seenValue bool
	for decoder.More() {
		key, err := decoder.Token()
		if err != nil {
			return msg, errInvalidMessage
		}
		var value *string
		if err := decoder.Decode(&value); err != nil || value == nil {
			return msg, errInvalidMessage
		}
		switch {
		case key == "type" && !seenType:
			msg.Type, seenType = *value, true
		case key == "value" && !seenValue:
			msg.Value, seenValue = *value, true
		default:
			return msg, errInvalidMessage
		}
	}
	if _, err := decoder.Token(); err != nil || !seenType || !seenValue {
		return msg, errInvalidMessage
	}
	if _, err := decoder.Token(); err != io.EOF {
		return msg, errInvalidMessage
	}
	return msg, nil
}

func signalSDP(raw, mode string, offer *sdp.SessionDescription) (*sdp.SessionDescription, error) {
	var sd sdp.SessionDescription
	if !strings.HasPrefix(raw, "v=0") || sd.Unmarshal([]byte(raw)) != nil || sd.Version != 0 {
		return nil, errInvalidMessage
	}
	mds := sd.MediaDescriptions
	switch mode {
	case "talk":
		if len(mds) != 1 || mds[0].MediaName.Media != "audio" {
			return nil, errInvalidMessage
		}
	case "view":
		if len(mds) != 2 {
			return nil, errInvalidMessage
		}
		first, second := mds[0].MediaName.Media, mds[1].MediaName.Media
		if !((first == "video" && second == "audio") || (first == "audio" && second == "video")) {
			return nil, errInvalidMessage
		}
	default:
		return nil, errInvalidMessage
	}

	var bundle []string
	for _, attr := range sd.Attributes {
		if attr.Key != "group" {
			continue
		}
		group := strings.Fields(attr.Value)
		if len(group) > 0 && group[0] == "BUNDLE" {
			if bundle != nil {
				return nil, errInvalidMessage
			}
			bundle = group[1:]
		}
	}
	if len(bundle) != len(mds) {
		return nil, errInvalidMessage
	}

	want := "recvonly"
	if (mode == "talk") != (offer != nil) {
		want = "sendonly"
	}
	sessionDirection := direction(sd.Attributes, "sendrecv")
	var mids []string
	for i, md := range mds {
		mid, _ := md.Attribute("mid")
		if mid == "" || slices.Contains(mids, mid) || !slices.Contains(bundle, mid) ||
			md.MediaName.Port.Value <= 0 || md.MediaName.Port.Value > 65535 ||
			direction(md.Attributes, sessionDirection) != want {
			return nil, errInvalidMessage
		}
		mids = append(mids, mid)
		if offer != nil {
			offered := offer.MediaDescriptions[i]
			offeredMID, _ := offered.Attribute("mid")
			if md.MediaName.Media != offered.MediaName.Media || mid != offeredMID {
				return nil, errInvalidMessage
			}
		}
	}
	return &sd, nil
}

func direction(attrs []sdp.Attribute, fallback string) string {
	d := ""
	for _, a := range attrs {
		switch a.Key {
		case "sendrecv", "sendonly", "recvonly", "inactive":
			if d != "" || a.Value != "" {
				return ""
			}
			d = a.Key
		}
	}
	if d == "" {
		return fallback
	}
	return d
}

func stripGatheredCandidates(sd *sdp.SessionDescription) {
	gathered := func(a sdp.Attribute) bool {
		return a.Key == "candidate" || a.Key == "end-of-candidates"
	}
	sd.Attributes = slices.DeleteFunc(sd.Attributes, gathered)
	for _, md := range sd.MediaDescriptions {
		md.Attributes = slices.DeleteFunc(md.Attributes, gathered)
	}
}

func configuredCandidate(candidate, iceIP string) bool {
	fields := strings.Fields(candidate)
	if len(fields) < 8 || fields[1] != "1" || fields[4] != iceIP ||
		fields[5] != icePort || fields[6] != "typ" || fields[7] != "host" {
		return false
	}
	return (fields[2] == "udp" && len(fields) == 8) ||
		(fields[2] == "tcp" && len(fields) == 10 && fields[8] == "tcptype" && fields[9] == "passive")
}

func writeSignal(ws *websocket.Conn, msg message) error {
	_ = ws.SetWriteDeadline(time.Now().Add(writeTimeout))
	return ws.WriteJSON(msg)
}

func closeSignal(ws *websocket.Conn, code int) {
	_ = ws.WriteControl(websocket.CloseMessage, websocket.FormatCloseMessage(code, ""), time.Now().Add(writeTimeout))
}

func proxy(ctx context.Context, client, upstream *websocket.Conn, mode, iceIP string, onReady func()) {
	clientDone := make(chan struct{})
	upstreamDone := make(chan struct{})
	var mu sync.Mutex
	var offer *sdp.SessionDescription
	answered := false

	go func() {
		defer close(clientDone)
		for {
			msg, err := readSignal(client)
			if err != nil {
				if errors.Is(err, errInvalidMessage) {
					closeSignal(client, websocket.ClosePolicyViolation)
				}
				return
			}
			if msg == (message{"webrtc/candidate", ""}) {
				continue
			}

			mu.Lock()
			switch {
			case msg.Type == "webrtc/offer" && offer == nil:
				offer, err = signalSDP(msg.Value, mode, nil)
			case msg.Type == "webrtc/candidate" && answered && strings.HasPrefix(msg.Value, "candidate:"):
			case msg == (message{"intercom/ready", "connected"}) && mode == "talk" && answered:
				mu.Unlock()
				if onReady != nil {
					onReady()
				}
				continue
			default:
				err = errInvalidMessage
			}
			mu.Unlock()
			if err != nil {
				closeSignal(client, websocket.ClosePolicyViolation)
				return
			}
			if writeSignal(upstream, msg) != nil {
				// Wake the upstream reader so it can report the failure to the browser.
				_ = upstream.Close()
				<-upstreamDone
				return
			}
		}
	}()

	go func() {
		defer close(upstreamDone)
		fail := func() {
			_ = writeSignal(client, message{"error", "signaling_failed"})
			closeSignal(client, websocket.CloseInternalServerErr)
		}
		_ = upstream.SetReadDeadline(time.Now().Add(answerTimeout))
		for {
			msg, err := readSignal(upstream)
			if err != nil {
				if websocket.IsCloseError(err, websocket.CloseNormalClosure) && answered {
					closeSignal(client, websocket.CloseNormalClosure)
				} else {
					fail()
				}
				return
			}
			switch {
			case msg.Type == "webrtc/answer" && !answered:
				mu.Lock()
				sentOffer := offer
				mu.Unlock()
				if sentOffer == nil {
					fail()
					return
				}
				sd, err := signalSDP(msg.Value, mode, sentOffer)
				if err != nil {
					fail()
					return
				}
				// LocalDescription can already contain gathered candidates. The
				// pinned upstream sends all configured candidates separately.
				stripGatheredCandidates(sd)
				data, err := sd.Marshal()
				if err != nil {
					fail()
					return
				}
				msg.Value = string(data)
				mu.Lock()
				err = writeSignal(client, msg)
				answered = err == nil
				mu.Unlock()
				if err != nil {
					return
				}
				_ = upstream.SetReadDeadline(time.Time{})
				continue
			case msg.Type == "webrtc/candidate" && answered:
				if msg.Value == "" {
					continue
				}
				if !strings.HasPrefix(msg.Value, "candidate:") {
					fail()
					return
				}
				if !configuredCandidate(msg.Value, iceIP) {
					continue
				}
			default:
				fail()
				return
			}
			if writeSignal(client, msg) != nil {
				return
			}
		}
	}()
	select {
	case <-clientDone:
	case <-upstreamDone:
	case <-ctx.Done():
	}
	_ = client.Close()
	_ = upstream.Close()
	<-clientDone
	<-upstreamDone
}
