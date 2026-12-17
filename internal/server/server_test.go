package server

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/tqagxtqagx-sys/skillrouter/internal/catalog"
)

func TestNewEngineNormalizesDefaultFileLimit(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "review")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "SKILL.md"), []byte("---\nname: review\ndescription: Review code\n---\nbody\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "reference.md"), []byte("reference"), 0o600); err != nil {
		t.Fatal(err)
	}
	engine, err := NewEngine([]string{root}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	if engine.maxBytes != catalog.DefaultMaxFileBytes {
		t.Fatalf("maxBytes=%d", engine.maxBytes)
	}
	if _, err := engine.snapshot.ReadResource("review", "reference.md", engine.maxBytes); err != nil {
		t.Fatal(err)
	}
}

func TestStaleCheckReportsMissingRoot(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "review")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "SKILL.md"), []byte("---\nname: review\ndescription: Review code\n---\nbody\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	engine, err := NewEngine([]string{root}, catalog.DefaultMaxFileBytes, nil)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.RemoveAll(root); err != nil {
		t.Fatal(err)
	}
	if _, err := engine.isStale(); err == nil {
		t.Fatal("expected missing root to surface as drift error")
	}
}

func TestHealthReportsInvalidSkillsAndBrokenSymlinks(t *testing.T) {
	root := t.TempDir()
	goodDir := filepath.Join(root, "good")
	badDir := filepath.Join(root, "bad")
	brokenDir := filepath.Join(root, "broken-link")
	for _, d := range []string{goodDir, badDir, brokenDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(goodDir, "SKILL.md"), []byte("---\nname: good\ndescription: Good skill\n---\nbody\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(badDir, "SKILL.md"), []byte("# missing frontmatter\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(filepath.Join(root, "nonexistent.md"), filepath.Join(brokenDir, "SKILL.md")); err != nil {
		t.Fatal(err)
	}

	engine, err := NewEngine([]string{root}, catalog.DefaultMaxFileBytes, nil)
	if err != nil {
		t.Fatal(err)
	}
	_, out, err := engine.health(nil, nil, struct{}{})
	if err != nil {
		t.Fatal(err)
	}
	if out.Skills != 1 {
		t.Fatalf("expected 1 valid skill, got %d", out.Skills)
	}
	if out.InvalidCount != 2 || out.Status != "degraded" {
		t.Fatalf("expected degraded health with 2 invalid skills, got status=%s invalid=%+v", out.Status, out.InvalidSkills)
	}
}

func TestProgressiveDisclosureWireAndConcurrentRefresh(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "stickman")
	if err := os.MkdirAll(filepath.Join(dir, "references"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(dir, "assets"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "SKILL.md"), []byte("---\nname: stickman\ndescription: Make stickman explainer animations cleanly.\n---\n\nFollow references/guide.md.\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "references", "guide.md"), []byte("line1\nline2\nline3\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "assets", "preset.json"), []byte("{\"ok\":true}\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	engine, err := NewEngine([]string{root}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.statTTL = 0 // exercise live singleflight refresh path under concurrency

	_, skOut, err := engine.readSkill(nil, nil, readSkillInput{Name: "stickman"})
	if err != nil {
		t.Fatal(err)
	}
	if len(skOut.Resources) != 0 || skOut.ResourceCount != 1 || skOut.HiddenAssetsCount != 1 {
		t.Fatalf("expected progressive disclosure read_skill without resource dump, got %+v", skOut)
	}

	_, resOut, err := engine.readResource(nil, nil, readResourceInput{Name: "stickman", Path: "assets/preset.json"})
	if err != nil || resOut.Content != "{\"ok\":true}" {
		t.Fatalf("expected explicit assets read to succeed, got %+v err=%v", resOut, err)
	}
}
