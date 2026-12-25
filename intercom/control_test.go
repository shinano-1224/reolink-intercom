package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const testToken = "abcdefghijklmnopqrstuvwxyz0123456789"

const (
	idleTalkStream    = `{"producers":[{"url":"rtsp://example.invalid/Preview_01_sub"}],"consumers":null}`
	drainedTalkStream = `{"producers":[{"url":"rtsp://example.invalid/Preview_01_sub"}],"consumers":[]}`
	activeTalkStream  = `{"producers":[{"type":"RTSP source"}],"consumers":[{"type":"WebRTC passive consumer","protocol":"ws"}]}`
)

func controlFixture(t *testing.T, respond func(context.Context) (int, string)) *http.Client {
	t.Helper()
	client := newSnapshotClient()
	client.Transport = snapshotTransport(func(r *http.Request) (*http.Response, error) {
		if r.Method != "GET" || r.URL.String() != "http://127.0.0.1:1984/api/streams?src=gate-talk" || len(r.Header) != 0 {
			t.Errorf("unexpected upstream request: %s %s %v", r.Method, r.URL, r.Header)
		}
		status, body := respond(r.Context())
		return &http.Response{
			StatusCode: status,
			Header:     http.Header{"Location": {"http://example.invalid/"}},
			Body:       io.NopCloser(strings.NewReader(body)),
		}, nil
	})
	return client
}

func TestControlTokenValidation(t *testing.T) {
	for _, token := range []string{"short", strings.Repeat("a", 32) + "\n", strings.Repeat("a", 32) + "é", strings.Repeat("a", 32) + " "} {
		if validate(options{IceIP: "192.0.2.20", ControlToken: token}) == nil {
			t.Errorf("accepted invalid token %q", token)
		}
	}
	for _, token := range []string{"", testToken[:32], testToken} {
		if err := validate(options{IceIP: "192.0.2.20", ControlToken: token}); err != nil {
			t.Errorf("rejected valid token: %v", err)
		}
	}
}

func controlRequest(h http.Handler, method, path string, auth ...string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, nil)
	for _, value := range auth {
		r.Header.Add("Authorization", value)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

func TestControlRoutes(t *testing.T) {
	o := options{ControlToken: testToken, Cameras: []camera{{ID: "gate", Label: "Gate", Host: "private", Username: "private", Password: "private"}}}
	h := newControlHandler(o, &talkSessions{}, controlFixture(t, func(context.Context) (int, string) {
		return 200, idleTalkStream
	}))
	for _, auth := range [][]string{nil, {testToken}, {"Basic " + testToken}, {"Bearer " + testToken + "x"}, {"Bearer " + testToken, "Bearer " + testToken}} {
		if w := controlRequest(h, "GET", "/v1/cameras", auth...); w.Code != 401 {
			t.Errorf("expected unauthorized, got %d", w.Code)
		}
	}
	if w := controlRequest(newControlHandler(options{}, &talkSessions{}, nil), "GET", "/v1/cameras", "Bearer "+testToken); w.Code != 404 {
		t.Errorf("disabled endpoint returned %d", w.Code)
	}
	w := controlRequest(h, "GET", "/v1/cameras", "Bearer "+testToken)
	if w.Code != 200 || w.Body.String() != "{\"cameras\":[{\"id\":\"gate\",\"label\":\"Gate\",\"calling\":false}]}\n" {
		t.Fatalf("unexpected camera list: %d %s", w.Code, w.Body.String())
	}
	for _, route := range []struct {
		method, path string
		status       int
	}{
		{"GET", "/api/cameras", 404},
		{"GET", "/v1/cameras/gate/hangup", 405},
		{"POST", "/v1/cameras/missing/hangup", 404},
		{"POST", "/v1/cameras/gate/hangup", 204},
	} {
		if w := controlRequest(h, route.method, route.path, "Bearer "+testToken); w.Code != route.status {
			t.Errorf("%s %s gave %d, want %d", route.method, route.path, w.Code, route.status)
		}
	}
}

func TestHangupWaitsForTalkConsumers(t *testing.T) {
	talks := &talkSessions{}
	sessionCtx, session := talks.add(t.Context(), "gate")
	talks.markReady(session)
	removed := make(chan struct{})
	go func() {
		<-sessionCtx.Done()
		talks.remove(session)
		close(removed)
	}()
	var polls atomic.Int32
	stillPolling := make(chan struct{})
	drain := make(chan struct{})
	client := controlFixture(t, func(ctx context.Context) (int, string) {
		select {
		case <-removed:
		case <-ctx.Done():
			t.Error("did not cancel local signaling")
		}
		switch polls.Add(1) {
		case 1:
			return 200, activeTalkStream
		case 2:
			close(stillPolling)
		}
		select {
		case <-drain:
			return 200, drainedTalkStream
		case <-ctx.Done():
			return 500, ""
		}
	})
	h := newControlHandler(options{ControlToken: testToken, Cameras: []camera{{ID: "gate"}}}, talks, client)
	post := make(chan *httptest.ResponseRecorder, 1)
	go func() { post <- controlRequest(h, "POST", "/v1/cameras/gate/hangup", "Bearer "+testToken) }()
	select {
	case <-stillPolling:
	case w := <-post:
		t.Fatalf("hangup returned %d before media drained", w.Code)
	case <-time.After(2 * time.Second):
		t.Fatal("hangup did not poll for media teardown")
	}
	checkCalling(t, h, true)
	if _, session := talks.add(t.Context(), "gate"); session != nil {
		talks.remove(session)
		t.Error("accepted a new talk relay during hangup")
	}
	if w := controlRequest(h, "POST", "/v1/cameras/gate/hangup", "Bearer "+testToken); w.Code == 204 {
		t.Error("second hangup reported success while the first was waiting for media")
	}
	close(drain)
	if w := <-post; w.Code != 204 || w.Body.Len() != 0 {
		t.Fatalf("hangup returned %d %s", w.Code, w.Body.String())
	}
	checkCalling(t, h, false)
}

func TestHangupFailsClosed(t *testing.T) {
	for _, fixture := range []struct {
		name   string
		status int
		body   string
	}{
		{"redirect", 302, drainedTalkStream},
		{"missing stream", 404, drainedTalkStream},
		{"upstream failure", 500, "fixture detail"},
		{"malformed", 200, `{"consumers":[`},
		{"missing consumers", 200, `{"producers":[]}`},
		{"wrong shape", 200, `{"gate-talk":{"consumers":[]}}`},
		{"wrong type", 200, `{"consumers":{}}`},
		{"trailing data", 200, drainedTalkStream + "null"},
		{"oversized response", 200, drainedTalkStream + strings.Repeat(" ", 1<<20)},
		{"active until timeout", 200, activeTalkStream},
		{"stalled request", 0, ""},
	} {
		t.Run(fixture.name, func(t *testing.T) {
			t.Parallel()
			talks := &talkSessions{}
			var drained atomic.Bool
			client := controlFixture(t, func(ctx context.Context) (int, string) {
				if drained.Load() {
					return 200, drainedTalkStream
				}
				if fixture.status == 0 {
					<-ctx.Done()
					return 500, ""
				}
				return fixture.status, fixture.body
			})
			h := newControlHandler(options{ControlToken: testToken, Cameras: []camera{{ID: "gate"}}}, talks, client)
			start := time.Now()
			w := controlRequest(h, "POST", "/v1/cameras/gate/hangup", "Bearer "+testToken)
			if elapsed := time.Since(start); elapsed >= 2*time.Second {
				t.Errorf("hangup took %v", elapsed)
			}
			if w.Code != 502 || w.Body.String() != "{\"code\":\"hangup_failed\"}\n" {
				t.Errorf("hangup returned %d %s", w.Code, w.Body.String())
			}
			if fixture.body == activeTalkStream {
				checkCalling(t, h, true)
				drained.Store(true)
				checkCalling(t, h, false)
			}
		})
	}
}

func checkCalling(t *testing.T, h http.Handler, want bool) {
	t.Helper()
	w := controlRequest(h, "GET", "/v1/cameras", "Bearer "+testToken)
	var response struct{ Cameras []struct{ Calling bool } }
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &response) != nil || len(response.Cameras) != 1 || response.Cameras[0].Calling != want {
		t.Fatalf("expected calling %t, got %d %s", want, w.Code, w.Body.String())
	}
}
