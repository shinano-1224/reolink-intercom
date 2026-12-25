package main

import (
	"io"
	"net/http"
	"net/url"
	"time"
)

const maxSnapshotSize = 4 << 20

func newSnapshotClient() *http.Client {
	return &http.Client{
		Timeout: 12 * time.Second,
		Transport: &http.Transport{
			MaxResponseHeaderBytes: 16 << 10,
			IdleConnTimeout:        30 * time.Second,
		},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
}

func serveSnapshot(w http.ResponseWriter, r *http.Request, id string, client *http.Client) {
	request, err := http.NewRequestWithContext(r.Context(), http.MethodGet, "http://"+go2rtcAddress+"/api/frame.jpeg?src="+url.QueryEscape(id+"-view"), nil)
	if err != nil {
		jsonError(w, http.StatusBadGateway, "snapshot_unavailable")
		return
	}
	response, err := client.Do(request)
	if err != nil {
		jsonError(w, http.StatusBadGateway, "snapshot_unavailable")
		return
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK || response.ContentLength > maxSnapshotSize {
		jsonError(w, http.StatusBadGateway, "snapshot_unavailable")
		return
	}
	body, err := io.ReadAll(io.LimitReader(response.Body, maxSnapshotSize+1))
	if err != nil || len(body) > maxSnapshotSize || http.DetectContentType(body) != "image/jpeg" {
		jsonError(w, http.StatusBadGateway, "snapshot_unavailable")
		return
	}
	w.Header().Set("Content-Type", "image/jpeg")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	_, _ = w.Write(body)
}
