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
		if dacl.AceCount == 0 {
			t.Fatalf("expected at least 1 current-user ACE on %q, got 0", target)
		}
		for i := uint32(0); i < uint32(dacl.AceCount); i++ {
			var ace *windows.ACCESS_ALLOWED_ACE
			if err := windows.GetAce(dacl, i, &ace); err != nil {
				t.Fatalf("GetAce(%q, %d) failed: %v", target, i, err)
			}
			if ace.Header.AceType != windows.ACCESS_ALLOWED_ACE_TYPE {
				t.Fatalf("unexpected ACE type %d at index %d on %q", ace.Header.AceType, i, target)
			}
			aceSID := (*windows.SID)(unsafe.Pointer(&ace.SidStart))
			if !aceSID.Equals(wantSID) {
				t.Fatalf("ACE %d SID on %q does not match current user SID", i, target)
			}
		}
	}
}
