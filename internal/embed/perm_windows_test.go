//go:build windows

package embed

import (
	"path/filepath"
	"testing"
	"unsafe"

	"golang.org/x/sys/windows"
)

func TestDiskCacheUserOnlyACLWindows(t *testing.T) {
	cacheDir := filepath.Join(t.TempDir(), "perm-cache")
	cache, err := NewDiskCache(cacheDir)
	if err != nil {
		t.Fatal(err)
	}
	embID := "openai-compatible:perm-test"
	if err := cache.Save(embID, map[string][]float64{"h1": {1, 2, 3}}); err != nil {
		t.Fatalf("Save failed: %v", err)
	}

	tokenUser, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		t.Fatalf("GetTokenUser failed: %v", err)
	}
	wantSID := tokenUser.User.Sid

	for _, target := range []string{cacheDir, cache.CacheFilePath(embID)} {
		sd, err := windows.GetNamedSecurityInfo(
			target,
			windows.SE_FILE_OBJECT,
			windows.DACL_SECURITY_INFORMATION,
		)
		if err != nil {
			t.Fatalf("GetNamedSecurityInfo(%q) failed: %v", target, err)
		}
		ctrl, _, err := sd.Control()
		if err != nil {
			t.Fatalf("Control(%q) failed: %v", target, err)
		}
		if ctrl&windows.SE_DACL_PROTECTED == 0 {
			t.Fatalf("expected SE_DACL_PROTECTED on %q, got control=%#x", target, ctrl)
		}
		dacl, _, err := sd.DACL()
		if err != nil || dacl == nil {
			t.Fatalf("DACL(%q) missing: err=%v", target, err)
		}
		if dacl.AceCount != 1 {
			t.Fatalf("expected exactly 1 current-user ACE on %q, got %d", target, dacl.AceCount)
		}
		var ace *windows.ACCESS_ALLOWED_ACE
		if err := windows.GetAce(dacl, 0, &ace); err != nil {
			t.Fatalf("GetAce(%q) failed: %v", target, err)
		}
		aceSID := (*windows.SID)(unsafe.Pointer(&ace.SidStart))
		if !aceSID.Equals(wantSID) {
			t.Fatalf("ACE SID on %q does not match current user SID", target)
		}
	}
}
