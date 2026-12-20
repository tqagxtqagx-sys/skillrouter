package embed

import (
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestDefaultCacheDirUsesUserCacheDirAndEnvOverride(t *testing.T) {
	// Explicit env override takes precedence
	custom := filepath.Join(t.TempDir(), "custom-cache")
	t.Setenv("SKILLROUTER_CACHE_DIR", custom)
	got, err := DefaultCacheDir()
	if err != nil {
		t.Fatal(err)
	}
	if got != filepath.Clean(custom) {
		t.Fatalf("DefaultCacheDir()=%q want %q", got, custom)
	}

	// Without env override, resolves under os.UserCacheDir()/skillrouter (never ~/.local/state)
	t.Setenv("SKILLROUTER_CACHE_DIR", "")
	wantBase, err := os.UserCacheDir()
	if err != nil {
		t.Skipf("os.UserCacheDir unavailable: %v", err)
	}
	gotDefault, err := DefaultCacheDir()
	if err != nil {
		t.Fatal(err)
	}
	wantDefault := filepath.Join(wantBase, "skillrouter")
	if gotDefault != wantDefault {
		t.Fatalf("DefaultCacheDir()=%q want %q", gotDefault, wantDefault)
	}
	if strings.Contains(filepath.ToSlash(gotDefault), ".local/state") {
		t.Fatalf("DefaultCacheDir() must not hardcode ~/.local/state, got %q", gotDefault)
	}
}

func TestDiskCacheAtomicSaveLoadMergeAndCorruptRecovery(t *testing.T) {
	cacheDir := filepath.Join(t.TempDir(), "emb-cache")
	cache, err := NewDiskCache(cacheDir)
	if err != nil {
		t.Fatal(err)
	}
	embID := "openai-compatible:nomic-embed-text"

	// Missing cache file returns empty map without error.
	empty, err := cache.Load(embID)
	if err != nil || len(empty) != 0 {
		t.Fatalf("expected empty load on missing cache, got %v err=%v", empty, err)
	}

	// Save initial vectors atomically (filtering out invalid NaN/empty vectors).
	if err := cache.Save(embID, map[string][]float64{
		"sha-a": {1, 0, 0},
		"sha-b": {0, 1, 0},
		"bad-1": {},
		"bad-2": {math.NaN(), 1, 0},
	}); err != nil {
		t.Fatalf("Save failed: %v", err)
	}
	loaded, err := cache.Load(embID)
	if err != nil || len(loaded) != 2 {
		t.Fatalf("expected 2 valid cached vectors, got %v err=%v", loaded, err)
	}
	if loaded["sha-a"][0] != 1 || loaded["sha-b"][1] != 1 {
		t.Fatalf("unexpected vectors: %v", loaded)
	}

	// Saving a new vector merges with existing valid entries for the same embedding_id.
	if err := cache.Save(embID, map[string][]float64{"sha-c": {0, 0, 1}}); err != nil {
		t.Fatal(err)
	}
	merged, err := cache.Load(embID)
	if err != nil || len(merged) != 3 {
		t.Fatalf("expected 3 merged vectors, got %v err=%v", merged, err)
	}

	// Distinct embedding_id is isolated in its own cache file.
	other, err := cache.Load("openai-compatible:other-model")
	if err != nil || len(other) != 0 {
		t.Fatalf("expected isolated empty cache for other model, got %v err=%v", other, err)
	}

	// Corrupt/truncated JSON returns empty map safely and recovers cleanly on next Save.
	cachePath := cache.CacheFilePath(embID)
	if err := os.WriteFile(cachePath, []byte(`{"schema_version":1,"embedding_id":`), 0o600); err != nil {
		t.Fatal(err)
	}
	corruptRes, err := cache.Load(embID)
	if err != nil || len(corruptRes) != 0 {
		t.Fatalf("expected safe empty fallback on corrupt JSON, got %v err=%v", corruptRes, err)
	}

	// Incomplete/mixed cache file skips wrong-dimension & empty entries while preserving valid ones.
	mixed, _ := json.Marshal(diskCacheFile{
		SchemaVersion: cacheSchemaVersion,
		EmbeddingID:   embID,
		Dim:           3,
		Vectors: map[string][]float64{
			"valid":    {0.25, 0.5, 0.75},
			"wrongdim": {1, 2},
			"empty":    {},
		},
	})
	if err := os.WriteFile(cachePath, mixed, 0o600); err != nil {
		t.Fatal(err)
	}
	partial, err := cache.Load(embID)
	if err != nil || len(partial) != 1 || partial["valid"][1] != 0.5 {
		t.Fatalf("expected only 1 valid vector from partial cache, got %v err=%v", partial, err)
	}

	// Wrong schema version or mismatched embedding_id returns empty map safely.
	wrongVer, _ := json.Marshal(diskCacheFile{
		SchemaVersion: 999,
		EmbeddingID:   embID,
		Dim:           3,
		Vectors:       map[string][]float64{"x": {1, 2, 3}},
	})
	if err := os.WriteFile(cachePath, wrongVer, 0o600); err != nil {
		t.Fatal(err)
	}
	if res, err := cache.Load(embID); err != nil || len(res) != 0 {
		t.Fatalf("expected empty load on wrong schema version, got %v err=%v", res, err)
	}

	// Atomic Save rebuilds cleanly over corrupt file with no leftover temp files.
	if err := cache.Save(embID, map[string][]float64{"rebuilt": {0.5, 0.5, 0.5}}); err != nil {
		t.Fatal(err)
	}
	rebuilt, err := cache.Load(embID)
	if err != nil || len(rebuilt) != 1 || rebuilt["rebuilt"][0] != 0.5 {
		t.Fatalf("expected cleanly rebuilt cache, got %v err=%v", rebuilt, err)
	}
	entries, err := os.ReadDir(cacheDir)
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range entries {
		if strings.HasSuffix(e.Name(), ".tmp") {
			t.Fatalf("unexpected leftover temp file %q", e.Name())
		}
	}
}
