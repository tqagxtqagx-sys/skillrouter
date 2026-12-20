package main

import (
	"bytes"
	"context"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/tqagxtqagx-sys/skillrouter/internal/server"
)

func testSkillctlPath(t *testing.T) []string {
	t.Helper()
	_, thisFile, _, ok := runtime.Caller(0)
	if !ok {
		t.Fatal("cannot resolve caller path")
	}
	script := filepath.Join(filepath.Dir(thisFile), "..", "..", "tools", "skillctl.py")
	names := []string{"python3", "python"}
	if runtime.GOOS == "windows" {
		names = []string{"python", "python3"}
	}
	for _, name := range names {
		if pyBin, err := exec.LookPath(name); err == nil {
			if runtime.GOOS == "windows" && strings.Contains(strings.ToLower(pyBin), `\microsoft\windowsapps\`) {
				continue
			}
			return []string{pyBin, "-B", script}
		}
	}
	t.Skip("python3 unavailable")
	return nil
}

func TestStartAutoIngestDisabledLeavesAgentSkillsUntouched(t *testing.T) {
	cmdPrefix := testSkillctlPath(t)
	tmp := t.TempDir()
	t.Setenv("SKILLCTL_STATE_DIR", filepath.Join(tmp, "state"))

	lib := filepath.Join(tmp, "CentralLib")
	if err := os.MkdirAll(lib, 0o755); err != nil {
		t.Fatal(err)
	}
	agentDir := filepath.Join(tmp, "agent-skills", "new-skill")
	if err := os.MkdirAll(agentDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(agentDir, "SKILL.md"), []byte("---\nname: new-skill\ndescription: Test skill\n---\n# Hi\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	engine, err := server.NewEngine([]string{lib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.SetSkillctlCommand(cmdPrefix)

	var buf bytes.Buffer
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	// enabled=false (default) MUST NOT start watcher or move any files.
	got := startAutoIngestIfEnabled(ctx, engine, false, 20*time.Millisecond, []string{filepath.Dir(agentDir)}, log.New(&buf, "", 0))
	if got != nil {
		t.Fatal("expected nil AutoIngestor when --auto-ingest is false")
	}
	if _, err := os.Stat(filepath.Join(agentDir, "SKILL.md")); err != nil {
		t.Fatal("agent skill should remain untouched when --auto-ingest is disabled")
	}
	if _, err := os.Stat(filepath.Join(lib, "new-skill")); !os.IsNotExist(err) {
		t.Fatal("library should not receive skills when --auto-ingest is disabled")
	}
}

func TestStartAutoIngestEnabledIngestsAgentSkill(t *testing.T) {
	cmdPrefix := testSkillctlPath(t)
	tmp := t.TempDir()
	t.Setenv("SKILLCTL_STATE_DIR", filepath.Join(tmp, "state"))

	lib := filepath.Join(tmp, "CentralLib")
	initCmd := exec.Command(cmdPrefix[0], cmdPrefix[1], cmdPrefix[2], "init", "--library", lib)
	if out, err := initCmd.CombinedOutput(); err != nil {
		t.Fatalf("skillctl init failed: %v\n%s", err, string(out))
	}

	agentRoot := filepath.Join(tmp, "agent-skills")
	agentSkill := filepath.Join(agentRoot, "live-skill")
	if err := os.MkdirAll(agentSkill, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(agentSkill, "SKILL.md"), []byte("---\nname: live-skill\ndescription: Live ingested skill\n---\n# Live\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	engine, err := server.NewEngine([]string{lib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.SetSkillctlCommand(cmdPrefix)

	var buf bytes.Buffer
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	done := startAutoIngestIfEnabled(ctx, engine, true, 50*time.Millisecond, []string{agentRoot}, log.New(&buf, "", 0))
	if done == nil {
		t.Fatal("expected non-nil done channel when --auto-ingest is true")
	}

	deadline := time.Now().Add(5 * time.Second)
	migrated := false
	for time.Now().Before(deadline) {
		_, libErr := os.Stat(filepath.Join(lib, "live-skill", "SKILL.md"))
		_, legacyErr := os.Stat(agentSkill)
		if libErr == nil && os.IsNotExist(legacyErr) {
			migrated = true
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	cancel()
	<-done
	if !migrated {
		t.Fatalf("timed out waiting for auto-ingest to migrate live-skill; logs:\n%s", buf.String())
	}
}
