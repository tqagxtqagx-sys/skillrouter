//go:build !windows

package embed

import (
	"os"
	"path/filepath"
	"testing"
)

func TestDiskCacheUserOnlyPermissionsPOSIX(t *testing.T) {
	cacheDir := filepath.Join(t.TempDir(), "perm-cache")
	cache, err := NewDiskCache(cacheDir)
	if err != nil {
		t.Fatal(err)
	}
	embID := "openai-compatible:perm-test"
	if err := cache.Save(embID, map[string][]float64{"h1": {1, 2, 3}}); err != nil {
		t.Fatalf("Save failed: %v", err)
	}

	dirInfo, err := os.Stat(cacheDir)
	if err != nil {
		t.Fatal(err)
	}
	if got := dirInfo.Mode().Perm(); got != 0o700 {
		t.Fatalf("cache dir permissions=%04o want 0700", got)
	}

	filePath := cache.CacheFilePath(embID)
	fileInfo, err := os.Stat(filePath)
	if err != nil {
		t.Fatal(err)
	}
	if got := fileInfo.Mode().Perm(); got != 0o600 {
		t.Fatalf("cache file permissions=%04o want 0600", got)
	}

	// Symlink at cache path is refused on Load and replaced atomically on Save without modifying target.
	outside := filepath.Join(t.TempDir(), "outside.json")
	if err := os.WriteFile(outside, []byte("keep-intact"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(filePath); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filePath); err != nil {
		t.Skipf("symlinks unavailable: %v", err)
	}
	if loaded, err := cache.Load(embID); err != nil || len(loaded) != 0 {
		t.Fatalf("expected symlink cache file ignored on Load, got %v err=%v", loaded, err)
	}
	if err := cache.Save(embID, map[string][]float64{"h2": {4, 5, 6}}); err != nil {
		t.Fatal(err)
	}
	linfo, err := os.Lstat(filePath)
	if err != nil || linfo.Mode()&os.ModeSymlink != 0 || linfo.Mode().Perm() != 0o600 {
		t.Fatalf("expected regular 0600 file after atomic replace, got mode=%v err=%v", linfo.Mode(), err)
	}
	outsideBytes, err := os.ReadFile(outside)
	if err != nil || string(outsideBytes) != "keep-intact" {
		t.Fatalf("outside symlink target was modified: %q err=%v", string(outsideBytes), err)
	}
}
