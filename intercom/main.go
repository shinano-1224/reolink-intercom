package main

import (
	"context"
	"embed"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"log"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/gorilla/websocket"
)

//go:embed web/index.html web/app.js web/style.css
var assets embed.FS

type camera struct {
	ID       string `json:"id"`
	Label    string `json:"label"`
	Host     string `json:"host"`
	Username string `json:"username"`
	Password string `json:"password"`
}
type options struct {
	Cameras      []camera `json:"cameras"`
	IceIP        string   `json:"ice_ip"`
	HAOrigin     string   `json:"ha_origin"`
	ControlToken string   `json:"control_token"`
}
type message struct {
	Type  string `json:"type"`
	Value string `json:"value"`
}

var idPattern = regexp.MustCompile(`^[a-z0-9]+(-[a-z0-9]+)*$`)
var hostPattern = regexp.MustCompile(`^[a-zA-Z0-9]([a-zA-Z0-9.-]*[a-zA-Z0-9])?$`)

const go2rtcAddress = "127.0.0.1:1984"

func origin(s string) bool {
	u, e := url.Parse(s)
	return e == nil && u.Scheme == "https" && u.Hostname() != "" && u.User == nil &&
		u.Path == "" && u.RawQuery == "" && !u.ForceQuery && !strings.ContainsAny(s, ",#") &&
		!strings.HasSuffix(u.Host, ":") && validOriginPort(u.Port())
}
func validOriginPort(port string) bool {
	if port == "" {
		return true
	}
	n, err := strconv.ParseUint(port, 10, 16)
	return err == nil && n != 0
}
func validate(o options) error {
	ip, err := netip.ParseAddr(o.IceIP)
	if err != nil || !ip.Is4() || (o.HAOrigin != "" && !origin(o.HAOrigin)) || !validControlToken(o.ControlToken) {
		return errors.New("options")
	}
	seen := map[string]bool{}
	for _, c := range o.Cameras {
		if !idPattern.MatchString(c.ID) || seen[c.ID] || strings.TrimSpace(c.Label) == "" || !hostPattern.MatchString(c.Host) || c.Username == "" || c.Password == "" {
			return errors.New("camera")
		}
		seen[c.ID] = true
	}
	return nil
}
func config(o options) ([]byte, error) {
	streams := map[string]any{}
	for _, c := range o.Cameras {
		u := url.URL{Scheme: "rtsp", User: url.UserPassword(c.Username, c.Password), Host: net.JoinHostPort(c.Host, "554"), Path: "/Preview_01_sub"}
		s := u.String()
		streams[c.ID+"-view"] = []string{s + "#backchannel=0", "ffmpeg:" + c.ID + "-view#audio=opus"}
		streams[c.ID+"-talk"] = []string{s}
	}
	return json.Marshal(map[string]any{
		"api":  map[string]any{"listen": go2rtcAddress},
		"rtsp": map[string]any{"listen": ""},
		"webrtc": map[string]any{
			"listen":      ":" + icePort,
			"candidates":  []string{net.JoinHostPort(o.IceIP, icePort)},
			"ice_servers": []any{},
			"filters":     map[string]any{"candidates": []string{}},
		},
		"streams": streams,
	})
}
func main() {
	if err := run(); err != nil {
		log.Print("startup_failed")
		os.Exit(1)
	}
}
func run() error {
	b, e := os.ReadFile("/data/options.json")
	if e != nil {
		return e
	}
	var o options
	if json.Unmarshal(b, &o) != nil {
		return errors.New("options")
	}
	if e = validate(o); e != nil {
		return e
	}
	b, e = config(o)
	if e != nil {
		return e
	}
	f, e := os.CreateTemp("", "intercom-*.json")
	if e != nil {
		return e
	}
	defer os.Remove(f.Name())
	if _, e = f.Write(b); e != nil {
		f.Close()
		return e
	}
	if e = f.Close(); e != nil {
		return e
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	cmd := exec.CommandContext(ctx, "go2rtc", "-config", f.Name())
	cmd.Stdout = io.Discard
	cmd.Stderr = io.Discard
	if e = cmd.Start(); e != nil {
		return e
	}
	childDone := make(chan error, 1)
	go func() { childDone <- cmd.Wait() }()
	defer func() { _ = cmd.Process.Kill() }()
	talks := &talkSessions{}
	snapshots := newSnapshotClient()
	defer snapshots.CloseIdleConnections()
	servers := []*http.Server{{Addr: ":8099", Handler: newIngressHandler(o, talks, snapshots), ReadHeaderTimeout: 5 * time.Second}}
	if o.ControlToken != "" {
		servers = append(servers, &http.Server{Addr: ":8100", Handler: newControlHandler(o, talks, snapshots), ReadHeaderTimeout: 5 * time.Second, MaxHeaderBytes: 16 << 10})
	}
	done := make(chan error, len(servers))
	for _, server := range servers {
		defer server.Close()
		go func() { done <- server.ListenAndServe() }()
	}
	select {
	case <-ctx.Done():
		c, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		var err error
		for _, server := range servers {
			err = errors.Join(err, server.Shutdown(c))
		}
		return err
	case e = <-done:
		return e
	case <-childDone:
		return errors.New("upstream_stopped")
	}
}
func jsonError(w http.ResponseWriter, status int, code string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]string{"code": code})
}

const ingressCacheControl = "private, no-store"

type ingressStaticResponseWriter struct {
	http.ResponseWriter
}

func (w ingressStaticResponseWriter) WriteHeader(status int) {
	// FileServer can strip Cache-Control before writing an error response.
	w.Header().Set("Cache-Control", ingressCacheControl)
	w.ResponseWriter.WriteHeader(status)
}

func newIngressHandler(o options, talks *talkSessions, snapshots *http.Client) http.Handler {
	files, _ := fs.Sub(assets, "web")
	static := http.FileServer(http.FS(files))
	cams := map[string]bool{}
	list := make([]map[string]string, 0, len(o.Cameras))
	for _, c := range o.Cameras {
		cams[c.ID] = true
		list = append(list, map[string]string{"id": c.ID, "label": c.Label})
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", ingressCacheControl)
		ip, _, e := net.SplitHostPort(r.RemoteAddr)
		if e != nil || ip != "172.30.32.2" {
			jsonError(w, 403, "forbidden")
			return
		}
		if r.Method != "GET" {
			http.NotFound(w, r)
			return
		}
		switch r.URL.Path {
		case "/api/cameras":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"cameras": list})
			return
		case "/", "/app.js", "/style.css":
			static.ServeHTTP(ingressStaticResponseWriter{w}, r)
			return
		}
		path, hasPrefix := strings.CutPrefix(r.URL.Path, "/api/cameras/")
		if !hasPrefix {
			http.NotFound(w, r)
			return
		}
		if id, ok := strings.CutSuffix(path, "/snapshot.jpg"); ok {
			switch {
			case !idPattern.MatchString(id) || r.URL.RawQuery != "" || r.URL.ForceQuery:
				jsonError(w, 400, "bad_request")
			case !cams[id]:
				jsonError(w, 404, "camera_not_found")
			default:
				serveSnapshot(w, r, id, snapshots)
			}
			return
		}
		id, ok := strings.CutSuffix(path, "/webrtc")
		if !ok {
			http.NotFound(w, r)
			return
		}
		if !idPattern.MatchString(id) {
			jsonError(w, 400, "bad_request")
			return
		}
		q, e := url.ParseQuery(r.URL.RawQuery)
		if e != nil || len(q) != 1 || len(q["mode"]) != 1 || (q.Get("mode") != "view" && q.Get("mode") != "talk") {
			jsonError(w, 400, "bad_request")
			return
		}
		if !cams[id] {
			jsonError(w, 404, "camera_not_found")
			return
		}
		origins := r.Header.Values("Origin")
		expected := o.HAOrigin
		if expected == "" {
			expected = "https://" + r.Host
		}
		if len(origins) != 1 || !origin(origins[0]) || !origin(expected) || origins[0] != expected {
			jsonError(w, 403, "forbidden")
			return
		}
		if !websocket.IsWebSocketUpgrade(r) {
			w.Header().Set("Upgrade", "websocket")
			jsonError(w, 426, "upgrade_required")
			return
		}
		key, err := base64.StdEncoding.DecodeString(r.Header.Get("Sec-WebSocket-Key"))
		if err != nil || len(key) != 16 || r.Header.Get("Sec-WebSocket-Version") != "13" {
			jsonError(w, 400, "bad_request")
			return
		}
		mode := q.Get("mode")
		ctx := r.Context()
		var onReady func()
		if mode == "talk" {
			var session *talkSession
			ctx, session = talks.add(ctx, id)
			if session == nil {
				jsonError(w, http.StatusConflict, "hangup_in_progress")
				return
			}
			defer talks.remove(session)
			onReady = func() { talks.markReady(session) }
		}
		dialer := websocket.Dialer{HandshakeTimeout: writeTimeout}
		upstream, _, e := dialer.DialContext(ctx, "ws://"+go2rtcAddress+"/api/ws?src="+url.QueryEscape(id+"-"+mode), nil)
		if e != nil {
			jsonError(w, 502, "upstream_unavailable")
			return
		}
		defer upstream.Close()
		up := websocket.Upgrader{
			HandshakeTimeout: writeTimeout,
			CheckOrigin:      func(*http.Request) bool { return true },
			Error: func(w http.ResponseWriter, _ *http.Request, status int, _ error) {
				jsonError(w, status, "bad_request")
			},
		}
		client, e := up.Upgrade(w, r, http.Header{"Cache-Control": {ingressCacheControl}})
		if e != nil {
			return
		}
		defer client.Close()
		proxy(ctx, client, upstream, mode, o.IceIP, onReady)
	})
}
