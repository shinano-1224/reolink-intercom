package main

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

const (
	testOffer         = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\na=group:BUNDLE mic\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=mid:mic\r\na=sendonly\r\n"
	testAnswer        = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\na=group:BUNDLE mic\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=mid:mic\r\na=recvonly\r\n"
	testOfferView     = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\na=group:BUNDLE video audio\r\nm=video 9 UDP/TLS/RTP/SAVPF 102\r\na=mid:video\r\na=recvonly\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=mid:audio\r\na=recvonly\r\n"
	testAnswerView    = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\na=group:BUNDLE video audio\r\nm=video 9 UDP/TLS/RTP/SAVPF 102\r\na=mid:video\r\na=sendonly\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=mid:audio\r\na=sendonly\r\n"
	testCandidate     = "candidate:1 1 udp 2130706431 192.0.2.20 28555 typ host"
	testAutoCandidate = "candidate:2 1 udp 2130706431 172.30.32.3 28555 typ host"
)

func socketPair(t *testing.T, dialer *websocket.Dialer) (peer, relay *websocket.Conn) {
	t.Helper()
	results := make(chan *websocket.Conn, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		upgrader := websocket.Upgrader{}
		ws, _ := upgrader.Upgrade(w, r, nil)
		results <- ws
	}))
	t.Cleanup(server.Close)
	relay, _, err := dialer.Dial("ws"+strings.TrimPrefix(server.URL, "http"), nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { relay.Close() })
	peer = <-results
	t.Cleanup(func() { peer.Close() })
	peer.SetReadDeadline(time.Now().Add(4 * time.Second))
	peer.SetWriteDeadline(time.Now().Add(4 * time.Second))
	return peer, relay
}

func sendMessage(t *testing.T, ws *websocket.Conn, typ, value string) {
	t.Helper()
	if err := ws.WriteJSON(message{typ, value}); err != nil {
		t.Fatal(err)
	}
}

func readMessage(t *testing.T, ws *websocket.Conn) message {
	t.Helper()
	var msg message
	if err := ws.ReadJSON(&msg); err != nil {
		t.Fatal(err)
	}
	return msg
}

func expectClose(t *testing.T, ws *websocket.Conn, code int) {
	t.Helper()
	_, _, err := ws.ReadMessage()
	var closeErr *websocket.CloseError
	if !errors.As(err, &closeErr) || closeErr.Code != code {
		t.Fatalf("expected close %d, got %v", code, err)
	}
}

func TestRelayCandidates(t *testing.T) {
	for _, tc := range []struct{ mode, offer, answer string }{
		{"talk", testOffer, testAnswer}, {"view", testOfferView, testAnswerView},
	} {
		t.Run(tc.mode, func(t *testing.T) {
			browser, client := socketPair(t, websocket.DefaultDialer)
			go2rtc, upstream := socketPair(t, websocket.DefaultDialer)
			go proxy(t.Context(), client, upstream, tc.mode, "192.0.2.20", nil)

			sendMessage(t, browser, "webrtc/offer", tc.offer)
			if msg := readMessage(t, go2rtc); msg != (message{"webrtc/offer", tc.offer}) {
				t.Fatalf("wrong offer: %+v", msg)
			}
			sendMessage(t, browser, "webrtc/candidate", "")
			answer := strings.Replace(tc.answer, "a=group:", "a="+testAutoCandidate+"\r\na=group:", 1)
			answer += "a=" + testAutoCandidate + "\r\na=end-of-candidates\r\n"
			sendMessage(t, go2rtc, "webrtc/answer", answer)
			msg := readMessage(t, browser)
			if msg.Type != "webrtc/answer" || !strings.Contains(msg.Value, "a=group:BUNDLE ") ||
				strings.Contains(msg.Value, "candidate:") || strings.Contains(msg.Value, "end-of-candidates") {
				t.Fatalf("unexpected answer: %+v", msg)
			}
			tcp := strings.Replace(testCandidate, "udp", "tcp", 1) + " tcptype passive"
			for _, candidate := range []string{"", testAutoCandidate,
				strings.Replace(testCandidate, " 28555 ", " 8555 ", 1),
				strings.Replace(tcp, " 28555 ", " 8555 ", 1),
				strings.Replace(testCandidate, " 28555 ", " 28556 ", 1),
				strings.Replace(tcp, " 28555 ", " 28556 ", 1),
				strings.Replace(testCandidate, "typ host", "typ srflx", 1),
				strings.Replace(testCandidate, "udp", "tls", 1)} {
				sendMessage(t, go2rtc, "webrtc/candidate", candidate)
			}
			for _, candidate := range []string{tcp, testCandidate} {
				sendMessage(t, go2rtc, "webrtc/candidate", candidate)
				if msg := readMessage(t, browser); msg != (message{"webrtc/candidate", candidate}) {
					t.Fatalf("wrong remote candidate: %+v", msg)
				}
			}
			sendMessage(t, browser, "webrtc/candidate", "")
			sendMessage(t, browser, "webrtc/candidate", testAutoCandidate)
			if msg := readMessage(t, go2rtc); msg != (message{"webrtc/candidate", testAutoCandidate}) {
				t.Fatalf("wrong browser candidate: %+v", msg)
			}
		})
	}
}

func TestRelayRejectsContractViolations(t *testing.T) {
	for _, tc := range []struct {
		name, raw string
		answer    bool
	}{
		{"unbundled offer", strings.ReplaceAll(testOffer, "a=group:BUNDLE mic\r\n", ""), false},
		{"mismatched answer MID", strings.ReplaceAll(testAnswer, "mic", "other"), true},
		{"inactive answer", strings.ReplaceAll(testAnswer, "recvonly", "inactive"), true},
		{"disabled answer", strings.ReplaceAll(testAnswer, "audio 9", "audio 0"), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			browser, client := socketPair(t, websocket.DefaultDialer)
			go2rtc, upstream := socketPair(t, websocket.DefaultDialer)
			go proxy(t.Context(), client, upstream, "talk", "192.0.2.20", nil)
			if tc.answer {
				sendMessage(t, browser, "webrtc/offer", testOffer)
				readMessage(t, go2rtc)
				sendMessage(t, go2rtc, "webrtc/answer", tc.raw)
				if msg := readMessage(t, browser); msg != (message{"error", "signaling_failed"}) {
					t.Fatalf("wrong error: %+v", msg)
				}
				expectClose(t, browser, 1011)
			} else {
				sendMessage(t, browser, "webrtc/offer", tc.raw)
				expectClose(t, browser, 1008)
			}
			if _, _, err := go2rtc.ReadMessage(); err == nil {
				t.Fatal("received a frame after relay rejection")
			}
		})
	}
}

func TestRelayRejectsOversizedClientMessage(t *testing.T) {
	browser, client := socketPair(t, websocket.DefaultDialer)
	_, upstream := socketPair(t, websocket.DefaultDialer)
	go proxy(t.Context(), client, upstream, "talk", "192.0.2.20", nil)
	if err := browser.WriteMessage(websocket.TextMessage, []byte(strings.Repeat("x", 65537))); err != nil {
		t.Fatal(err)
	}
	expectClose(t, browser, 1008)
}

func TestRelayRejectsClientMessageBeforeAnswer(t *testing.T) {
	for _, tc := range []struct{ name, data string }{
		{"early candidate", `{"type":"webrtc/candidate","value":"` + testCandidate + `"}`},
		{"early ready", `{"type":"intercom/ready","value":"connected"}`},
		{"missing value", `{"type":"webrtc/candidate"}`},
		{"null value", `{"type":"webrtc/candidate","value":null}`},
		{"duplicate key", `{"type":"webrtc/offer","type":"webrtc/candidate","value":""}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			browser, client := socketPair(t, websocket.DefaultDialer)
			go2rtc, upstream := socketPair(t, websocket.DefaultDialer)
			go proxy(t.Context(), client, upstream, "talk", "192.0.2.20", nil)
			sendMessage(t, browser, "webrtc/offer", testOffer)
			readMessage(t, go2rtc)
			if err := browser.WriteMessage(websocket.TextMessage, []byte(tc.data)); err != nil {
				t.Fatal(err)
			}
			expectClose(t, browser, 1008)
		})
	}
}

func TestTalkSessionLifecycle(t *testing.T) {
	talks := &talkSessions{}
	client := controlFixture(t, func(context.Context) (int, string) { return 200, drainedTalkStream })
	h := newControlHandler(options{ControlToken: testToken, Cameras: []camera{{ID: "gate", Label: "Gate"}}}, talks, client)
	start := func(mode, offer, answer string) (*websocket.Conn, *websocket.Conn, <-chan struct{}) {
		browser, client := socketPair(t, websocket.DefaultDialer)
		go2rtc, upstream := socketPair(t, websocket.DefaultDialer)
		done := make(chan struct{})
		ctx := t.Context()
		var onReady func()
		var session *talkSession
		if mode == "talk" {
			ctx, session = talks.add(ctx, "gate")
			onReady = func() { talks.markReady(session) }
		}
		go func() {
			defer close(done)
			if session != nil {
				defer talks.remove(session)
			}
			proxy(ctx, client, upstream, mode, "192.0.2.20", onReady)
		}()
		sendMessage(t, browser, "webrtc/offer", offer)
		readMessage(t, go2rtc)
		sendMessage(t, go2rtc, "webrtc/answer", answer)
		readMessage(t, browser)
		return browser, go2rtc, done
	}
	waitForClose := func(done <-chan struct{}) {
		t.Helper()
		select {
		case <-done:
		case <-time.After(3 * time.Second):
			t.Fatal("relay remained open")
		}
	}
	ready := func(browser, go2rtc *websocket.Conn) {
		t.Helper()
		sendMessage(t, browser, "intercom/ready", "connected")
		sendMessage(t, browser, "webrtc/candidate", testCandidate)
		if msg := readMessage(t, go2rtc); msg != (message{"webrtc/candidate", testCandidate}) {
			t.Fatalf("unexpected upstream message: %+v", msg)
		}
	}

	view, viewUpstream, _ := start("view", testOfferView, testAnswerView)
	first, firstUpstream, firstDone := start("talk", testOffer, testAnswer)
	second, secondUpstream, secondDone := start("talk", testOffer, testAnswer)
	_, _, pendingDone := start("talk", testOffer, testAnswer)
	checkCalling(t, h, false)
	ready(first, firstUpstream)
	ready(second, secondUpstream)
	checkCalling(t, h, true)
	first.Close()
	waitForClose(firstDone)
	checkCalling(t, h, true)
	secondUpstream.Close()
	waitForClose(secondDone)
	checkCalling(t, h, false)

	third, thirdUpstream, thirdDone := start("talk", testOffer, testAnswer)
	ready(third, thirdUpstream)
	checkCalling(t, h, true)
	otherCtx, otherSession := talks.add(t.Context(), "other")
	defer talks.remove(otherSession)
	talks.markReady(otherSession)
	if w := controlRequest(h, "POST", "/v1/cameras/gate/hangup"); w.Code != 401 {
		t.Fatalf("unauthorized hangup returned %d", w.Code)
	}
	checkCalling(t, h, true)
	if w := controlRequest(h, "POST", "/v1/cameras/gate/hangup", "Bearer "+testToken); w.Code != 204 {
		t.Fatalf("hangup returned %d", w.Code)
	}
	checkCalling(t, h, false)
	if otherCtx.Err() != nil || !talks.calling(t.Context(), "other", client) {
		t.Fatal("hangup affected another camera")
	}
	waitForClose(thirdDone)
	waitForClose(pendingDone)
	sendMessage(t, view, "webrtc/candidate", testCandidate)
	readMessage(t, viewUpstream)
	sendMessage(t, view, "intercom/ready", "connected")
	expectClose(t, view, websocket.ClosePolicyViolation)
}

func TestRelayTimesOutWaitingForAnswer(t *testing.T) {
	t.Parallel()
	browser, client := socketPair(t, websocket.DefaultDialer)
	go2rtc, upstream := socketPair(t, websocket.DefaultDialer)
	go proxy(t.Context(), client, upstream, "talk", "192.0.2.20", nil)
	browser.SetReadDeadline(time.Now().Add(answerTimeout + 2*writeTimeout))
	sendMessage(t, browser, "webrtc/offer", testOffer)
	readMessage(t, go2rtc)
	if msg := readMessage(t, browser); msg != (message{"error", "signaling_failed"}) {
		t.Fatalf("wrong error: %+v", msg)
	}
	expectClose(t, browser, 1011)
}

type stallingConn struct {
	net.Conn
	stalled net.Conn
	armed   atomic.Bool
}

func (c *stallingConn) Write(p []byte) (int, error) {
	if c.armed.Load() {
		return c.stalled.Write(p)
	}
	return c.Conn.Write(p)
}

func (c *stallingConn) SetWriteDeadline(deadline time.Time) error {
	if c.armed.Load() {
		return c.stalled.SetWriteDeadline(deadline)
	}
	return c.Conn.SetWriteDeadline(deadline)
}

func TestRelayBoundsStalledWrites(t *testing.T) {
	for _, side := range []string{"upstream", "browser"} {
		t.Run(side, func(t *testing.T) {
			writer, reader := net.Pipe()
			t.Cleanup(func() { writer.Close(); reader.Close() })
			var blocked *stallingConn
			stallingDialer := &websocket.Dialer{NetDial: func(network, address string) (net.Conn, error) {
				conn, err := net.Dial(network, address)
				if err != nil {
					return nil, err
				}
				blocked = &stallingConn{Conn: conn, stalled: writer}
				return blocked, nil
			}}
			browserDialer, upstreamDialer := websocket.DefaultDialer, websocket.DefaultDialer
			if side == "browser" {
				browserDialer = stallingDialer
			} else {
				upstreamDialer = stallingDialer
			}
			browser, client := socketPair(t, browserDialer)
			go2rtc, upstream := socketPair(t, upstreamDialer)
			blocked.armed.Store(true)
			done := make(chan struct{})
			go func() {
				defer close(done)
				proxy(t.Context(), client, upstream, "talk", "192.0.2.20", nil)
			}()

			sendMessage(t, browser, "webrtc/offer", testOffer)
			if side == "browser" {
				readMessage(t, go2rtc)
				sendMessage(t, go2rtc, "webrtc/answer", testAnswer)
			} else {
				if msg := readMessage(t, browser); msg != (message{"error", "signaling_failed"}) {
					t.Fatalf("wrong error: %+v", msg)
				}
				expectClose(t, browser, 1011)
			}
			select {
			case <-done:
			case <-time.After(3 * time.Second):
				t.Fatal("relay remained blocked on a socket write")
			}
		})
	}
}
