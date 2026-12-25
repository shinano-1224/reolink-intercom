package main

import (
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
)

type snapshotTransport func(*http.Request) (*http.Response, error)

func (f snapshotTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestIngressSnapshot(t *testing.T) {
	const jpeg = "\xff\xd8\xff\xe0image"
	for _, tc := range []struct {
		name, method, path, peer string
		upstreamStatus           int
		upstreamBody             string
		status                   int
	}{
		{"success", "GET", "/api/cameras/front-door/snapshot.jpg", "172.30.32.2", 200, jpeg, 200},
		{"untrusted peer", "GET", "/api/cameras/front-door/snapshot.jpg", "127.0.0.1", 0, "", 403},
		{"wrong method", "POST", "/api/cameras/front-door/snapshot.jpg", "172.30.32.2", 0, "", 404},
		{"unknown camera", "GET", "/api/cameras/other/snapshot.jpg", "172.30.32.2", 0, "", 404},
		{"invalid id", "GET", "/api/cameras/front%2Fdoor/snapshot.jpg", "172.30.32.2", 0, "", 400},
		{"query override", "GET", "/api/cameras/front-door/snapshot.jpg?src=private", "172.30.32.2", 0, "", 400},
		{"upstream failure", "GET", "/api/cameras/front-door/snapshot.jpg", "172.30.32.2", 500, "private", 502},
		{"upstream redirect", "GET", "/api/cameras/front-door/snapshot.jpg", "172.30.32.2", 302, "private", 502},
		{"unexpected type", "GET", "/api/cameras/front-door/snapshot.jpg", "172.30.32.2", 200, "private", 502},
		{"oversized frame", "GET", "/api/cameras/front-door/snapshot.jpg", "172.30.32.2", 200, jpeg + strings.Repeat("x", 4<<20), 502},
	} {
		t.Run(tc.name, func(t *testing.T) {
			called := false
			client := newSnapshotClient()
			client.Transport = snapshotTransport(func(r *http.Request) (*http.Response, error) {
				called = true
				if r.Method != "GET" || r.URL.String() != "http://127.0.0.1:1984/api/frame.jpeg?src=front-door-view" || r.Header.Get("Authorization") != "" || r.Header.Get("Cookie") != "" {
					t.Errorf("unexpected upstream request: %s %s %v", r.Method, r.URL, r.Header)
				}
				return &http.Response{
					StatusCode: tc.upstreamStatus,
					Header:     http.Header{"Location": {"/private"}},
					Body:       io.NopCloser(strings.NewReader(tc.upstreamBody)),
				}, nil
			})
			h := newIngressHandler(options{Cameras: []camera{{ID: "front-door", Password: "private"}}}, &talkSessions{}, client)
			r := httptest.NewRequest(tc.method, tc.path, nil)
			r.RemoteAddr = tc.peer + ":1234"
			r.Header.Set("X-Forwarded-For", "172.30.32.2")
			r.Header.Set("Authorization", "Bearer private")
			r.Header.Set("Cookie", "session=private")
			w := httptest.NewRecorder()
			h.ServeHTTP(w, r)
			if w.Code != tc.status || called != (tc.upstreamStatus != 0) || strings.Contains(w.Body.String(), "private") {
				t.Fatalf("unexpected response: status=%d upstream called=%t", w.Code, called)
			}
			if got := w.Result().Header.Values("Cache-Control"); !slices.Equal(got, []string{"private, no-store"}) {
				t.Errorf("Cache-Control = %q, want private, no-store", got)
			}
			if w.Code == 200 && (w.Body.String() != jpeg || w.Header().Get("Content-Type") != "image/jpeg") {
				t.Fatalf("unexpected JPEG response: %v %q", w.Header(), w.Body.String())
			}
		})
	}
}
