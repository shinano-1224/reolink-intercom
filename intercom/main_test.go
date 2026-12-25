package main

import (
	"encoding/json"
	"net/http/httptest"
	"os"
	"regexp"
	"slices"
	"strings"
	"testing"
)

func TestIngressAssetVersions(t *testing.T) {
	config, err := os.ReadFile("config.yaml")
	if err != nil {
		t.Fatal(err)
	}
	version := regexp.MustCompile(`(?m)^version: "([^"]+)"$`).FindSubmatch(config)
	if version == nil {
		t.Fatal("missing add-on version in config.yaml")
	}
	index, err := assets.ReadFile("web/index.html")
	if err != nil {
		t.Fatal(err)
	}
	for _, attr := range []string{`src="./app.js`, `href="./style.css`} {
		want := attr + "?v=" + string(version[1]) + `"`
		if !strings.Contains(string(index), want) {
			t.Errorf("index.html missing %s", want)
		}
	}
}

func TestIngressCacheControl(t *testing.T) {
	h := newIngressHandler(options{}, &talkSessions{}, newSnapshotClient())
	for _, tc := range []struct {
		name, method, path, peer, byteRange string
		status                              int
	}{
		{"HTML", "GET", "/", "172.30.32.2", "", 200},
		{"JS", "GET", "/app.js?v=test", "172.30.32.2", "", 200},
		{"CSS", "GET", "/style.css?v=test", "172.30.32.2", "", 200},
		{"invalid range", "GET", "/app.js", "172.30.32.2", "bytes=invalid", 416},
		{"camera list", "GET", "/api/cameras", "172.30.32.2", "", 200},
		{"unknown route", "GET", "/missing", "172.30.32.2", "", 404},
		{"untrusted peer", "GET", "/", "127.0.0.1", "", 403},
		{"wrong method", "POST", "/", "172.30.32.2", "", 404},
		{"invalid signaling request", "GET", "/api/cameras/front/webrtc", "172.30.32.2", "", 400},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := httptest.NewRequest(tc.method, tc.path, nil)
			r.RemoteAddr = tc.peer + ":1234"
			if tc.byteRange != "" {
				r.Header.Set("Range", tc.byteRange)
			}
			w := httptest.NewRecorder()
			h.ServeHTTP(w, r)
			if w.Code != tc.status {
				t.Errorf("status = %d, want %d", w.Code, tc.status)
			}
			if got := w.Result().Header.Values("Cache-Control"); !slices.Equal(got, []string{"private, no-store"}) {
				t.Errorf("Cache-Control = %q, want private, no-store", got)
			}
		})
	}
}

func TestConfigSecretsAndStreams(t *testing.T) {
	o := options{IceIP: "192.0.2.2", ControlToken: testToken, Cameras: []camera{{ID: "front-door", Label: "Front", Host: "camera.local", Username: "a@b", Password: "p/#"}}}
	if e := validate(o); e != nil {
		t.Fatal(e)
	}
	b, e := config(o)
	if e != nil {
		t.Fatal(e)
	}
	if strings.Contains(string(b), testToken) {
		t.Fatal("go2rtc configuration contains the control token")
	}
	var v map[string]any
	if e = json.Unmarshal(b, &v); e != nil {
		t.Fatal(e)
	}
	s := v["streams"].(map[string]any)
	view := s["front-door-view"].([]any)
	talk := s["front-door-talk"].([]any)
	if !strings.Contains(view[0].(string), "a%40b:p%2F%23@") || !strings.HasSuffix(view[0].(string), "#backchannel=0") || len(talk) != 1 || strings.Contains(talk[0].(string), "backchannel=0") {
		t.Fatal("incorrect stream configuration")
	}
	var upstream struct {
		API    struct{ Listen string }
		RTSP   struct{ Listen string }
		WebRTC struct {
			Listen     string
			Candidates []string
			IceServers []any `json:"ice_servers"`
			Filters    struct{ Candidates []string }
		}
	}
	if err := json.Unmarshal(b, &upstream); err != nil {
		t.Fatal(err)
	}
	rtc := upstream.WebRTC
	if upstream.API.Listen != "127.0.0.1:1984" || upstream.RTSP.Listen != "" ||
		rtc.Listen != ":28555" || !slices.Equal(rtc.Candidates, []string{"192.0.2.2:28555"}) ||
		rtc.IceServers == nil || len(rtc.IceServers) != 0 ||
		rtc.Filters.Candidates == nil || len(rtc.Filters.Candidates) != 0 {
		t.Fatal("incorrect go2rtc listener or candidate configuration")
	}
}
func TestPeerAndCameraList(t *testing.T) {
	h := newIngressHandler(options{Cameras: []camera{{ID: "front", Label: "Front", Password: "secret", Host: "secret-host"}}}, &talkSessions{}, newSnapshotClient())
	for _, tc := range []struct {
		remote string
		status int
	}{{"172.30.32.2:123", 200}, {"127.0.0.1:123", 403}} {
		r := httptest.NewRequest("GET", "http://example/api/cameras", nil)
		r.RemoteAddr = tc.remote
		r.Header.Set("X-Forwarded-For", "172.30.32.2")
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != tc.status || strings.Contains(w.Body.String(), "secret") {
			t.Fatalf("status %d body %s", w.Code, w.Body.String())
		}
	}
}
func TestOriginRejected(t *testing.T) {
	h := newIngressHandler(options{Cameras: []camera{{ID: "front"}}}, &talkSessions{}, newSnapshotClient())
	for _, o := range []string{"", "http://ha.test", "https://evil.test", "https://ha.test, https://evil.test"} {
		r := httptest.NewRequest("GET", "http://ha.test/api/cameras/front/webrtc?mode=talk", nil)
		r.RemoteAddr = "172.30.32.2:123"
		r.Header.Set("Origin", o)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != 403 {
			t.Fatalf("origin %q: %d", o, w.Code)
		}
	}
}

func TestMalformedUpgradeRejectedBeforeDialing(t *testing.T) {
	h := newIngressHandler(options{Cameras: []camera{{ID: "front"}}}, &talkSessions{}, newSnapshotClient())
	r := httptest.NewRequest("GET", "http://ha.test/api/cameras/front/webrtc?mode=talk", nil)
	r.RemoteAddr = "172.30.32.2:123"
	r.Header.Set("Origin", "https://ha.test")
	r.Header.Set("Connection", "upgrade")
	r.Header.Set("Upgrade", "websocket")
	r.Header.Set("Sec-WebSocket-Version", "13")
	r.Header.Set("Sec-WebSocket-Key", "invalid")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 400 || w.Body.String() != "{\"code\":\"bad_request\"}\n" {
		t.Fatalf("status %d body %s", w.Code, w.Body.String())
	}
}

func TestConfiguredOriginMustBeAnHTTPSOrigin(t *testing.T) {
	for _, origin := range []string{"https://ha.test?", "https://ha.test?query", "https://ha.test#", "https://ha.test:65536"} {
		if validate(options{IceIP: "192.0.2.20", HAOrigin: origin}) == nil {
			t.Fatalf("accepted invalid origin %q", origin)
		}
	}
	if err := validate(options{IceIP: "192.0.2.20", HAOrigin: "https://ha.test:8123"}); err != nil {
		t.Fatal(err)
	}
}
