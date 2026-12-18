package embed

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"sort"
	"strings"
	"time"
)

type OpenAICompatible struct {
	URL    string
	Model  string
	APIKey string
	Client *http.Client
}

type request struct {
	Model string   `json:"model"`
	Input []string `json:"input"`
}

type response struct {
	Data []struct {
		Index     int       `json:"index"`
		Embedding []float64 `json:"embedding"`
	} `json:"data"`
}

func (o *OpenAICompatible) ID() string { return "openai-compatible:" + o.Model }

func isLoopbackEmbeddingHost(host string) bool {
	h := strings.ToLower(strings.TrimSuffix(strings.TrimSpace(host), "."))
	return h == "localhost" || h == "127.0.0.1" || h == "::1"
}

func (o *OpenAICompatible) validateEndpoint() error {
	rawURL := strings.TrimSpace(o.URL)
	if rawURL == "" || strings.TrimSpace(o.Model) == "" {
		return fmt.Errorf("embedding URL and model are required")
	}
	parsed, err := url.Parse(rawURL)
	if err != nil {
		return fmt.Errorf("invalid embedding URL: %w", err)
	}
	scheme := strings.ToLower(parsed.Scheme)
	if scheme != "https" && scheme != "http" {
		return fmt.Errorf("unsupported embedding URL scheme %q: must be https or http", parsed.Scheme)
	}
	host := parsed.Hostname()
	if host == "" {
		return fmt.Errorf("embedding URL must include a host")
	}
	if scheme == "http" && strings.TrimSpace(o.APIKey) != "" && !isLoopbackEmbeddingHost(host) {
		return fmt.Errorf("refusing to send SKILLROUTER_EMBEDDING_API_KEY over unencrypted http:// to non-local host %q (use https://, or http:// only with localhost, 127.0.0.1, or [::1])", host)
	}
	return nil
}

func (o *OpenAICompatible) Embed(texts []string) ([][]float64, error) {
	if err := o.validateEndpoint(); err != nil {
		return nil, err
	}
	const batchSize = 32
	out := make([][]float64, 0, len(texts))
	for start := 0; start < len(texts); start += batchSize {
		end := start + batchSize
		if end > len(texts) {
			end = len(texts)
		}
		chunk, err := o.embedChunk(texts[start:end])
		if err != nil {
			return nil, err
		}
		out = append(out, chunk...)
	}
	return out, nil
}

func (o *OpenAICompatible) embedChunk(texts []string) ([][]float64, error) {
	body, err := json.Marshal(request{Model: o.Model, Input: texts})
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, o.URL, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	if o.APIKey != "" {
		req.Header.Set("Authorization", "Bearer "+o.APIKey)
	}
	client := o.Client
	if client == nil {
		client = http.DefaultClient
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("embedding endpoint returned %s", resp.Status)
	}
	var decoded response
	if err := json.NewDecoder(io.LimitReader(resp.Body, 32<<20)).Decode(&decoded); err != nil {
		return nil, err
	}
	if len(decoded.Data) != len(texts) {
		return nil, fmt.Errorf("embedding endpoint returned %d vectors for %d inputs", len(decoded.Data), len(texts))
	}
	sort.Slice(decoded.Data, func(i, j int) bool { return decoded.Data[i].Index < decoded.Data[j].Index })
	vectors := make([][]float64, len(decoded.Data))
	for idx, item := range decoded.Data {
		if item.Index != idx {
			return nil, fmt.Errorf("embedding index mismatch: got %d at position %d", item.Index, idx)
		}
		if len(item.Embedding) == 0 {
			return nil, fmt.Errorf("embedding %d is empty", idx)
		}
		vectors[idx] = item.Embedding
	}
	return vectors, nil
}
