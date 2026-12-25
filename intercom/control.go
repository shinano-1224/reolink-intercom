package main

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
)

const hangupTimeout = 1500 * time.Millisecond

func validControlToken(token string) bool {
	if token == "" {
		return true
	}
	if len(token) < 32 {
		return false
	}
	for i := range len(token) {
		if token[i] < '!' || token[i] > '~' {
			return false
		}
	}
	return true
}

type talkSession struct {
	id     string
	cancel context.CancelFunc
	done   chan struct{}
	ready  bool
}

type hangupState struct {
	running bool
	calling bool
}

type talkSessions struct {
	mu       sync.Mutex
	byCamera map[string]map[*talkSession]struct{}
	hangups  map[string]*hangupState
}

func (t *talkSessions) add(parent context.Context, id string) (context.Context, *talkSession) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if state := t.hangups[id]; state != nil && state.running {
		return parent, nil
	}
	ctx, cancel := context.WithCancel(parent)
	session := &talkSession{id: id, cancel: cancel, done: make(chan struct{})}
	if t.byCamera == nil {
		t.byCamera = make(map[string]map[*talkSession]struct{})
	}
	if t.byCamera[id] == nil {
		t.byCamera[id] = make(map[*talkSession]struct{})
	}
	t.byCamera[id][session] = struct{}{}
	return ctx, session
}

func (t *talkSessions) markReady(session *talkSession) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if _, active := t.byCamera[session.id][session]; active {
		session.ready = true
	}
}

func (t *talkSessions) remove(session *talkSession) {
	session.cancel()
	t.mu.Lock()
	defer t.mu.Unlock()
	delete(t.byCamera[session.id], session)
	if len(t.byCamera[session.id]) == 0 {
		delete(t.byCamera, session.id)
	}
	close(session.done)
}

func hasReadyTalk(sessions map[*talkSession]struct{}) bool {
	for session := range sessions {
		if session.ready {
			return true
		}
	}
	return false
}

func (t *talkSessions) calling(ctx context.Context, id string, upstream *http.Client) bool {
	t.mu.Lock()
	state := t.hangups[id]
	ready := hasReadyTalk(t.byCamera[id])
	if ready || state == nil || state.running {
		calling := ready || (state != nil && state.calling)
		t.mu.Unlock()
		return calling
	}
	t.mu.Unlock()

	// A failed hangup leaves the last known state in place until go2rtc can be checked again.
	active, verified := talkConsumers(ctx, id, upstream)
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.hangups[id] == state && verified {
		if active {
			state.calling = true
		} else {
			delete(t.hangups, id)
		}
	}
	current := t.hangups[id]
	return (current != nil && current.calling) || hasReadyTalk(t.byCamera[id])
}

func (t *talkSessions) hangup(ctx context.Context, id string, upstream *http.Client) (verified bool) {
	t.mu.Lock()
	previous := t.hangups[id]
	if previous != nil && previous.running {
		t.mu.Unlock()
		return false
	}
	if t.hangups == nil {
		t.hangups = make(map[string]*hangupState)
	}
	state := &hangupState{running: true, calling: hasReadyTalk(t.byCamera[id]) || (previous != nil && previous.calling)}
	t.hangups[id] = state
	relays := make([]<-chan struct{}, 0, len(t.byCamera[id]))
	for session := range t.byCamera[id] {
		relays = append(relays, session.done)
		session.cancel()
	}
	t.mu.Unlock()
	defer func() {
		t.mu.Lock()
		defer t.mu.Unlock()
		if verified {
			delete(t.hangups, id)
		} else {
			state.running = false
		}
	}()

	// Wait for canceled relays to close their sockets before checking media.
	for _, done := range relays {
		select {
		case <-done:
		case <-ctx.Done():
			return false
		}
	}
	for ctx.Err() == nil {
		active, ok := talkConsumers(ctx, id, upstream)
		if !ok || !active {
			return ok && ctx.Err() == nil
		}
		t.mu.Lock()
		state.calling = true
		t.mu.Unlock()
		select {
		case <-time.After(50 * time.Millisecond):
		case <-ctx.Done():
			return false
		}
	}
	return false
}

func talkConsumers(ctx context.Context, id string, upstream *http.Client) (active, verified bool) {
	r, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://"+go2rtcAddress+"/api/streams?src="+url.QueryEscape(id+"-talk"), nil)
	if err != nil {
		return false, false
	}
	response, err := upstream.Do(r)
	if err != nil {
		return false, false
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return false, false
	}
	const maxStreamSize = 1 << 20
	body, err := io.ReadAll(io.LimitReader(response.Body, maxStreamSize+1))
	if err != nil || len(body) > maxStreamSize {
		return false, false
	}
	// v1.11.0 serializes the consumer slice as null when nil and [] after draining it.
	var stream map[string]json.RawMessage
	var consumers []json.RawMessage
	if json.Unmarshal(body, &stream) != nil || json.Unmarshal(stream["consumers"], &consumers) != nil {
		return false, false
	}
	return len(consumers) > 0, true
}

func newControlHandler(o options, talks *talkSessions, upstream *http.Client) http.Handler {
	if o.ControlToken == "" {
		return http.NotFoundHandler()
	}
	expected := sha256.Sum256([]byte(o.ControlToken))
	known := make(map[string]struct{}, len(o.Cameras))
	for _, c := range o.Cameras {
		known[c.ID] = struct{}{}
	}
	type cameraState struct {
		ID      string `json:"id"`
		Label   string `json:"label"`
		Calling bool   `json:"calling"`
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		auth := r.Header.Values("Authorization")
		scheme, token, _ := strings.Cut(r.Header.Get("Authorization"), " ")
		provided := sha256.Sum256([]byte(token))
		if len(auth) != 1 || !strings.EqualFold(scheme, "Bearer") || subtle.ConstantTimeCompare(provided[:], expected[:]) != 1 {
			w.Header().Set("WWW-Authenticate", "Bearer")
			jsonError(w, http.StatusUnauthorized, "unauthorized")
			return
		}
		if r.URL.Path == "/v1/cameras" {
			if r.Method != http.MethodGet {
				w.Header().Set("Allow", http.MethodGet)
				jsonError(w, http.StatusMethodNotAllowed, "method_not_allowed")
				return
			}
			ctx, cancel := context.WithTimeout(r.Context(), 300*time.Millisecond)
			defer cancel()
			states := make([]cameraState, 0, len(o.Cameras))
			for _, c := range o.Cameras {
				states = append(states, cameraState{c.ID, c.Label, talks.calling(ctx, c.ID, upstream)})
			}
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"cameras": states})
			return
		}
		path, hasPrefix := strings.CutPrefix(r.URL.Path, "/v1/cameras/")
		id, hasSuffix := strings.CutSuffix(path, "/hangup")
		if !hasPrefix || !hasSuffix || !idPattern.MatchString(id) {
			http.NotFound(w, r)
			return
		}
		if r.Method != http.MethodPost {
			w.Header().Set("Allow", http.MethodPost)
			jsonError(w, http.StatusMethodNotAllowed, "method_not_allowed")
			return
		}
		if _, ok := known[id]; !ok {
			jsonError(w, http.StatusNotFound, "camera_not_found")
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), hangupTimeout)
		defer cancel()
		if !talks.hangup(ctx, id, upstream) {
			jsonError(w, http.StatusBadGateway, "hangup_failed")
			return
		}
		w.WriteHeader(http.StatusNoContent)
	})
}
