package embed

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
)

const (
	cacheSchemaVersion = 1
	maxCacheFileBytes  = 64 << 20 // 64 MiB safety ceiling
	maxCachedVectors   = 10000
)

type diskCacheFile struct {
	SchemaVersion int                  `json:"schema_version"`
	EmbeddingID   string               `json:"embedding_id"`
	Dim           int                  `json:"dim,omitempty"`
	Vectors       map[string][]float64 `json:"vectors"`
}

// DiskCache persists embedding vectors keyed by (embedding_id, content_sha256)
// inside a cross-platform user-only cache directory using atomic writes.
type DiskCache struct {
	mu  sync.Mutex
	dir string
}

// DefaultCacheDir returns the cross-platform cache directory for SkillRouter:
// SKILLROUTER_CACHE_DIR if set, otherwise os.UserCacheDir()/skillrouter
// (macOS ~/Library/Caches/skillrouter, Linux $XDG_CACHE_HOME/skillrouter or
// ~/.cache/skillrouter, Windows %LocalAppData%\skillrouter).
func DefaultCacheDir() (string, error) {
	if raw := strings.TrimSpace(os.Getenv("SKILLROUTER_CACHE_DIR")); raw != "" {
		expanded, err := expandHomePath(raw)
		if err != nil {
			return "", err
		}
		return filepath.Clean(expanded), nil
	}
	if base, err := os.UserCacheDir(); err == nil && strings.TrimSpace(base) != "" {
		return filepath.Join(base, "skillrouter"), nil
	}
	if home, err := os.UserHomeDir(); err == nil && strings.TrimSpace(home) != "" {
		return filepath.Join(home, ".cache", "skillrouter"), nil
	}
	return "", errors.New("unable to determine user cache directory")
}

func expandHomePath(path string) (string, error) {
	if path == "~" || strings.HasPrefix(path, "~/") || strings.HasPrefix(path, `~\`) {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", fmt.Errorf("resolve home directory: %w", err)
		}
		if path == "~" {
			return home, nil
		}
		return filepath.Join(home, path[2:]), nil
	}
	return path, nil
}

// NewDiskCache initializes a DiskCache rooted at dir (or DefaultCacheDir when empty).
func NewDiskCache(dir string) (*DiskCache, error) {
	target := strings.TrimSpace(dir)
	if target == "" {
		var err error
		target, err = DefaultCacheDir()
		if err != nil {
			return nil, err
		}
	} else {
		var err error
		target, err = expandHomePath(target)
		if err != nil {
			return nil, err
		}
		target = filepath.Clean(target)
	}
	return &DiskCache{dir: target}, nil
}

// Dir returns the cache directory path.
func (c *DiskCache) Dir() string {
	return c.dir
}

// CacheFilePath returns the deterministic on-disk file path for embeddingID.
func (c *DiskCache) CacheFilePath(embeddingID string) string {
	sum := sha256.Sum256([]byte(embeddingID))
	return filepath.Join(c.dir, "embeddings-"+hex.EncodeToString(sum[:8])+".json")
}

// Load reads valid cached vectors for embeddingID keyed by content_sha256.
// Missing, corrupt, truncated, symlinked, or schema-mismatched files return an
// empty map without error so callers safely rebuild the cache.
func (c *DiskCache) Load(embeddingID string) (map[string][]float64, error) {
	if c == nil || strings.TrimSpace(embeddingID) == "" {
		return map[string][]float64{}, nil
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.loadUnlocked(embeddingID), nil
}

func (c *DiskCache) loadUnlocked(embeddingID string) map[string][]float64 {
	path := c.CacheFilePath(embeddingID)
	linfo, err := os.Lstat(path)
	if err != nil {
		return map[string][]float64{}
	}
	if linfo.Mode()&os.ModeSymlink != 0 || !linfo.Mode().IsRegular() || linfo.Size() <= 0 || linfo.Size() > maxCacheFileBytes {
		return map[string][]float64{}
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return map[string][]float64{}
	}
	var doc diskCacheFile
	if err := json.Unmarshal(raw, &doc); err != nil {
		return map[string][]float64{}
	}
	if doc.SchemaVersion != cacheSchemaVersion || doc.EmbeddingID != embeddingID || len(doc.Vectors) == 0 {
		return map[string][]float64{}
	}

	expectedDim := doc.Dim
	clean := make(map[string][]float64, len(doc.Vectors))
	keys := make([]string, 0, len(doc.Vectors))
	for k := range doc.Vectors {
		keys = append(keys, k)
	}
	sort.Strings(keys)

	for _, hash := range keys {
		if strings.TrimSpace(hash) == "" {
			continue
		}
		vec := doc.Vectors[hash]
		if !isValidVector(vec) {
			continue
		}
		if expectedDim == 0 {
			expectedDim = len(vec)
		}
		if len(vec) != expectedDim {
			continue
		}
		cp := make([]float64, len(vec))
		copy(cp, vec)
		clean[hash] = cp
	}
	return clean
}

// Save merges valid vectors for embeddingID into the on-disk cache using an
// atomic temp-file write + rename with user-only permissions/ACLs.
func (c *DiskCache) Save(embeddingID string, vectors map[string][]float64) error {
	if c == nil || strings.TrimSpace(embeddingID) == "" || len(vectors) == 0 {
		return nil
	}
	c.mu.Lock()
	defer c.mu.Unlock()

	// Determine target dimension from incoming valid vectors.
	dim := 0
	incoming := make(map[string][]float64, len(vectors))
	for hash, vec := range vectors {
		if strings.TrimSpace(hash) == "" || !isValidVector(vec) {
			continue
		}
		if dim == 0 {
			dim = len(vec)
		}
		if len(vec) != dim {
			continue
		}
		cp := make([]float64, len(vec))
		copy(cp, vec)
		incoming[hash] = cp
	}
	if len(incoming) == 0 || dim == 0 {
		return nil
	}

	// Merge with existing valid vectors of matching dimension (always prioritizing incoming entries).
	merged := make(map[string][]float64, len(incoming))
	for k, v := range incoming {
		merged[k] = v
	}
	existing := c.loadUnlocked(embeddingID)
	if len(existing) > 0 && len(merged) < maxCachedVectors {
		extKeys := make([]string, 0, len(existing))
		for k := range existing {
			if _, ok := merged[k]; !ok {
				extKeys = append(extKeys, k)
			}
		}
		sort.Strings(extKeys)
		for _, k := range extKeys {
			if len(merged) >= maxCachedVectors {
				break
			}
			v := existing[k]
			if len(v) == dim && isValidVector(v) {
				merged[k] = v
			}
		}
	}

	if err := ensureUserOnlyDir(c.dir); err != nil {
		return fmt.Errorf("create embedding cache dir %q: %w", c.dir, err)
	}

	payload, err := json.Marshal(diskCacheFile{
		SchemaVersion: cacheSchemaVersion,
		EmbeddingID:   embeddingID,
		Dim:           dim,
		Vectors:       merged,
	})
	if err != nil {
		return fmt.Errorf("marshal embedding cache: %w", err)
	}
	payload = append(payload, '\n')

	tmpFile, err := os.CreateTemp(c.dir, ".embeddings-*.tmp")
	if err != nil {
		return fmt.Errorf("create embedding cache temp file: %w", err)
	}
	tmpPath := tmpFile.Name()
	cleanupTmp := true
	defer func() {
		if cleanupTmp {
			_ = os.Remove(tmpPath)
		}
	}()

	// Apply user-only permissions before writing any vector data.
	if err := ensureUserOnlyFile(tmpPath); err != nil {
		_ = tmpFile.Close()
		return fmt.Errorf("set permissions on embedding cache temp file: %w", err)
	}
	if _, err := tmpFile.Write(payload); err != nil {
		_ = tmpFile.Close()
		return fmt.Errorf("write embedding cache temp file: %w", err)
	}
	if err := tmpFile.Sync(); err != nil {
		_ = tmpFile.Close()
		return fmt.Errorf("sync embedding cache temp file: %w", err)
	}
	if err := tmpFile.Close(); err != nil {
		return fmt.Errorf("close embedding cache temp file: %w", err)
	}
	if err := ensureUserOnlyFile(tmpPath); err != nil {
		return fmt.Errorf("verify permissions on embedding cache temp file: %w", err)
	}

	finalPath := c.CacheFilePath(embeddingID)
	if err := os.Rename(tmpPath, finalPath); err != nil {
		return fmt.Errorf("commit embedding cache %q: %w", finalPath, err)
	}
	cleanupTmp = false
	_ = ensureUserOnlyFile(finalPath)
	return nil
}

func isValidVector(vec []float64) bool {
	if len(vec) == 0 {
		return false
	}
	for _, v := range vec {
		if math.IsNaN(v) || math.IsInf(v, 0) {
			return false
		}
	}
	return true
}
