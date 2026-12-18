package embed

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return f(req)
}

func TestOpenAICompatibleEmbeddings(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if got := r.Header.Get("Authorization"); got != "Bearer secret" {
			t.Fatalf("authorization=%q", got)
		}
		var req request
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Fatal(err)
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"data": []map[string]any{
			{"index": 1, "embedding": []float64{0, 1}},
			{"index": 0, "embedding": []float64{1, 0}},
		}})
	}))
	defer server.Close()
	e := &OpenAICompatible{URL: server.URL, Model: "test", APIKey: "secret"}
	vectors, err := e.Embed([]string{"a", "b"})
	if err != nil {
		t.Fatal(err)
	}
	if vectors[0][0] != 1 || vectors[1][1] != 1 {
		t.Fatalf("vectors=%v", vectors)
	}
}

func TestOpenAICompatibleRejectsHTTPAPIKeyOnNonLocalHost(t *testing.T) {
	failTransport := roundTripFunc(func(r *http.Request) (*http.Response, error) {
		t.Fatalf("unexpected HTTP request sent to %s", r.URL.String())
		return nil, nil
	})
	failClient := &http.Client{Transport: failTransport}

	rejectedURLs := []string{
		"http://api.example.com/v1/embeddings",
		"http://10.0.0.5:11434/v1/embeddings",
		"http://192.168.1.20/v1/embeddings",
		"file:///etc/passwd",
		"ftp://example.com/v1/embeddings",
	}
	for _, rawURL := range rejectedURLs {
		e := &OpenAICompatible{
			URL:    rawURL,
			Model:  "text-embedding-3-small",
			APIKey: "sk-secret",
			Client: failClient,
		}
		if _, err := e.Embed([]string{"hello"}); err == nil {
			t.Fatalf("expected error for URL %q with APIKey, got nil", rawURL)
		}
	}

	okTransport := roundTripFunc(func(r *http.Request) (*http.Response, error) {
		body := `{"data":[{"index":0,"embedding":[0.5,0.5]}]}`
		return &http.Response{
			StatusCode: http.StatusOK,
			Status:     "200 OK",
			Header:     make(http.Header),
			Body:       io.NopCloser(bytes.NewBufferString(body)),
		}, nil
	})
	okClient := &http.Client{Transport: okTransport}

	allowedCases := []struct {
		url    string
		apiKey string
	}{
		{"https://api.openai.com/v1/embeddings", "sk-secret"},
		{"http://localhost:11434/v1/embeddings", "sk-local"},
		{"http://127.0.0.1:11434/v1/embeddings", "sk-local"},
		{"http://[::1]:11434/v1/embeddings", "sk-local"},
		{"http://internal-ollama.local:11434/v1/embeddings", ""},
	}
	for _, tc := range allowedCases {
		e := &OpenAICompatible{
			URL:    tc.url,
			Model:  "nomic-embed-text",
			APIKey: tc.apiKey,
			Client: okClient,
		}
		vecs, err := e.Embed([]string{"hello"})
		if err != nil {
			t.Fatalf("expected URL %q (apiKey set=%v) to succeed, got err=%v", tc.url, strings.TrimSpace(tc.apiKey) != "", err)
		}
		if len(vecs) != 1 || len(vecs[0]) != 2 {
			t.Fatalf("unexpected vectors for %q: %v", tc.url, vecs)
		}
	}
}
