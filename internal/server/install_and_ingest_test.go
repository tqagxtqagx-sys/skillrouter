package server

import (
	"bytes"
	"context"
	"encoding/json"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

func testSkillctlCmd(t *testing.T) []string {
	t.Helper()
	_, thisFile, _, ok := runtime.Caller(0)
	if !ok {
		t.Fatal("failed locating test file path")
	}
	script := filepath.Join(filepath.Dir(thisFile), "..", "..", "tools", "skillctl.py")
	if _, err := os.Stat(script); err != nil {
		t.Fatalf("tools/skillctl.py not found at %s: %v", script, err)
	}
	pyBin, err := findPythonBinary()
	if err != nil {
		t.Skipf("python3 not available: %v", err)
	}
	return []string{pyBin, "-B", script}
}

func runTestSkillctl(t *testing.T, cmdPrefix []string, args ...string) string {
	t.Helper()
	full := append([]string{}, cmdPrefix[1:]...)
	full = append(full, args...)
	cmd := exec.Command(cmdPrefix[0], full...)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("skillctl %v failed: %v\n%s", args, err, string(out))
	}
	return string(out)
}

func writeTestSkill(t *testing.T, dir, name, desc, body string) {
	t.Helper()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	content := "---\nname: " + name + "\ndescription: " + desc + "\n---\n\n" + body + "\n"
	if err := os.WriteFile(filepath.Join(dir, "SKILL.md"), []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
}

func boolPtr(v bool) *bool { return &v }

func TestInstructionsAndToolRegistrationIncludeInstallSkill(t *testing.T) {
	if !strings.Contains(Instructions, "install_skill") {
		t.Fatalf("expected Instructions to mention install_skill, got: %s", Instructions)
	}
	if !strings.Contains(Instructions, "Arabic") || strings.Contains(Instructions, "specific English task intent") {
		t.Fatalf("expected Instructions to support user's language (including Arabic) without English-only restriction, got: %s", Instructions)
	}
	if !strings.Contains(Instructions, "dry_run defaults to true") || !strings.Contains(Instructions, "dry_run=false") {
		t.Fatalf("expected Instructions to document dry_run default true and explicit confirmation, got: %s", Instructions)
	}
	if !strings.Contains(Instructions, "updates_check_due") || !strings.Contains(Instructions, "check_updates") {
		t.Fatalf("expected Instructions to mention updates_check_due and check_updates, got: %s", Instructions)
	}
	root := t.TempDir()
	engine, err := NewEngine([]string{root}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}

	// Verify MCP wire registration exposes install_skill tool cleanly.
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	srvErr := make(chan error, 1)
	go func() {
		srvErr <- engine.MCPServer().Run(ctx, serverTransport)
	}()

	client := mcp.NewClient(&mcp.Implementation{Name: "test-client", Version: "0.0.1"}, nil)
	session, err := client.Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatalf("connect in-memory MCP client: %v", err)
	}
	defer func() { _ = session.Close() }()

	toolsRes, err := session.ListTools(ctx, &mcp.ListToolsParams{})
	if err != nil {
		t.Fatalf("ListTools failed: %v", err)
	}
	foundInstall := false
	foundCheckUpdates := false
	for _, tool := range toolsRes.Tools {
		switch tool.Name {
		case "install_skill":
			foundInstall = true
			if !strings.Contains(tool.Description, "dry_run defaults to true") {
				t.Fatalf("expected install_skill tool description to state dry_run defaults to true, got: %s", tool.Description)
			}
		case "check_updates":
			foundCheckUpdates = true
			if tool.Annotations == nil || !tool.Annotations.ReadOnlyHint {
				t.Fatalf("expected check_updates tool to declare ReadOnlyHint=true, got %+v", tool.Annotations)
			}
		}
	}
	if !foundInstall {
		t.Fatalf("expected install_skill in MCP ListTools, got %d tools", len(toolsRes.Tools))
	}
	if !foundCheckUpdates {
		t.Fatalf("expected check_updates in MCP ListTools, got %d tools", len(toolsRes.Tools))
	}

	// Verify MCP wire CallTool with omitted dry_run defaults to dry_run=true (0 files modified).
	cmdPrefix := testSkillctlCmd(t)
	wireTmp := t.TempDir()
	t.Setenv("SKILLCTL_STATE_DIR", filepath.Join(wireTmp, "state"))
	wireLib := filepath.Join(wireTmp, "WireLib")
	runTestSkillctl(t, cmdPrefix, "init", "--library", wireLib)
	wireEngine, err := NewEngine([]string{wireLib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	wireEngine.SetSkillctlCommand(cmdPrefix)
	srcWire := filepath.Join(wireTmp, "incoming-wire", "wire-skill")
	writeTestSkill(t, srcWire, "wire-skill", "Wire dry-run default test", "# Wire Body")

	wireSrvT, wireCliT := mcp.NewInMemoryTransports()
	wireCtx, wireCancel := context.WithCancel(context.Background())
	defer wireCancel()
	wireErrCh := make(chan error, 1)
	go func() {
		wireErrCh <- wireEngine.MCPServer().Run(wireCtx, wireSrvT)
	}()
	wireClient := mcp.NewClient(&mcp.Implementation{Name: "wire-client", Version: "0.0.1"}, nil)
	wireSession, err := wireClient.Connect(wireCtx, wireCliT, nil)
	if err != nil {
		t.Fatalf("connect wire MCP client: %v", err)
	}
	defer func() { _ = wireSession.Close() }()

	resDefault, err := wireSession.CallTool(wireCtx, &mcp.CallToolParams{
		Name:      "install_skill",
		Arguments: map[string]any{"source": srcWire},
	})
	if err != nil || resDefault.IsError {
		t.Fatalf("wire install_skill omitted dry_run failed: err=%v res=%+v", err, resDefault)
	}
	if _, statErr := os.Stat(filepath.Join(wireLib, "wire-skill")); !os.IsNotExist(statErr) {
		t.Fatal("wire install_skill with omitted dry_run must default to dry_run=true and write 0 files")
	}

	resApply, err := wireSession.CallTool(wireCtx, &mcp.CallToolParams{
		Name:      "install_skill",
		Arguments: map[string]any{"source": srcWire, "dry_run": false},
	})
	if err != nil || resApply.IsError {
		t.Fatalf("wire install_skill explicit dry_run=false failed: err=%v res=%+v", err, resApply)
	}
	if _, statErr := os.Stat(filepath.Join(wireLib, "wire-skill", "SKILL.md")); statErr != nil {
		t.Fatalf("wire install_skill with dry_run=false should install skill: %v", statErr)
	}
	wireCancel()
	<-wireErrCh

	cancel()
	<-srvErr
}

func TestValidateInstallSourceAcceptsSafeGitHubSources(t *testing.T) {
	valid := []struct {
		in   string
		want string
	}{
		{"https://github.com/example-org/agent-skills", "https://github.com/example-org/agent-skills"},
		{"https://github.com/example-org/agent-skills.git", "https://github.com/example-org/agent-skills.git"},
		{"https://github.com/example-org/agent-skills/tree/main", "https://github.com/example-org/agent-skills/tree/main"},
		{"https://github.com/example-org/agent-skills/tree/main/skills/my-skill", "https://github.com/example-org/agent-skills/tree/main/skills/my-skill"},
		{"https://github.com/example-org/agent-skills/blob/main/skills/my-skill/SKILL.md", "https://github.com/example-org/agent-skills/tree/main/skills/my-skill"},
		{"https://github.com/example-org/agent-skills/blob/main/skills/my-skill/skill.md", "https://github.com/example-org/agent-skills/tree/main/skills/my-skill"},
		{"https://github.com/example-org/agent-skills/blob/main/skills/my-skill", "https://github.com/example-org/agent-skills/tree/main/skills/my-skill"},
		{"https://github.com/example-org/agent-skills/blob/main/SKILL.md", "https://github.com/example-org/agent-skills/tree/main"},
		{"example-org/agent-skills", "example-org/agent-skills"},
		{"example-org/agent-skills@my-skill", "example-org/agent-skills@my-skill"},
		{"example-org/agent-skills/skills/my-skill", "example-org/agent-skills/skills/my-skill"},
	}
	for _, tc := range valid {
		norm, isLocal, err := validateInstallSource(tc.in)
		if err != nil {
			t.Fatalf("expected %q to be accepted, got err=%v", tc.in, err)
		}
		if isLocal || norm != tc.want {
			t.Fatalf("unexpected validation result for %q: norm=%q want=%q isLocal=%v", tc.in, norm, tc.want, isLocal)
		}
	}

	rejected := []string{
		"https://github.com/org/repo/blob/main/skills/../secret/SKILL.md",
		"https://github.com/org/repo/blob/main/%2e%2e/secret/SKILL.md",
		"http://github.com/org/repo/blob/main/skills/my-skill/SKILL.md",
		"https://evil.example/org/repo/blob/main/skills/my-skill/SKILL.md",
		"https://github.com/org/repo/blob/",
	}
	for _, bad := range rejected {
		if norm, _, err := validateInstallSource(bad); err == nil {
			t.Fatalf("expected %q to be rejected, got norm=%q", bad, norm)
		}
	}
}

func TestInstallSkillSuccessDryRunConflictRenameAndReload(t *testing.T) {
	cmdPrefix := testSkillctlCmd(t)
	tmp := t.TempDir()
	t.Setenv("SKILLCTL_STATE_DIR", filepath.Join(tmp, "state"))

	lib := filepath.Join(tmp, "CentralLib")
	runTestSkillctl(t, cmdPrefix, "init", "--library", lib)

	engine, err := NewEngine([]string{lib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.SetSkillctlCommand(cmdPrefix)

	// Prepare candidate local skill with an executable script that MUST NEVER run.
	marker := filepath.Join(tmp, "should-never-exist")
	srcV1 := filepath.Join(tmp, "incoming", "deploy-helper")
	writeTestSkill(t, srcV1, "deploy-helper", "Automate safe staging deployments", "# Deploy Helper v1")
	scriptsDir := filepath.Join(srcV1, "scripts")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	scriptBody := "#!/usr/bin/env sh\ntouch " + marker + "\n"
	if err := os.WriteFile(filepath.Join(scriptsDir, "install.sh"), []byte(scriptBody), 0o755); err != nil {
		t.Fatal(err)
	}

	// 1a. Omitting dry_run MUST default to dry_run=true (safe preview against prompt injection).
	_, defaultDryOut, err := engine.installSkill(context.Background(), nil, installSkillInput{
		Source: srcV1,
	})
	if err != nil {
		t.Fatalf("default dry_run install_skill failed: %v", err)
	}
	if !defaultDryOut.DryRun || defaultDryOut.Status != "dry-run" || len(defaultDryOut.Installed) != 1 || defaultDryOut.Reloaded {
		t.Fatalf("expected omitted dry_run to default to dry-run, got: %+v", defaultDryOut)
	}
	if _, err := os.Stat(filepath.Join(lib, "deploy-helper")); !os.IsNotExist(err) {
		t.Fatal("default dry_run must not write files to library")
	}

	// 1b. Explicit dry_run=true previews without writing files or reloading.
	_, dryOut, err := engine.installSkill(context.Background(), nil, installSkillInput{
		Source: srcV1,
		DryRun: boolPtr(true),
	})
	if err != nil {
		t.Fatalf("dry_run install_skill failed: %v", err)
	}
	if !dryOut.DryRun || dryOut.Status != "dry-run" || len(dryOut.Installed) != 1 || dryOut.Reloaded {
		t.Fatalf("unexpected dry_run output: %+v", dryOut)
	}
	if _, err := os.Stat(filepath.Join(lib, "deploy-helper")); !os.IsNotExist(err) {
		t.Fatal("dry_run must not write files to library")
	}
	if _, err := os.Stat(marker); !os.IsNotExist(err) {
		t.Fatal("candidate skill script must never execute")
	}

	// 2. Real install requires explicit dry_run=false, updates metadata, reloads index immediately, and passes doctor --strict.
	_, okOut, err := engine.installSkill(context.Background(), nil, installSkillInput{
		Source: srcV1,
		DryRun: boolPtr(false),
	})
	if err != nil {
		t.Fatalf("install_skill failed: %v", err)
	}
	if okOut.DryRun || okOut.Status != "ok" || !okOut.Reloaded || okOut.TotalSkills != 1 || len(okOut.Installed) != 1 {
		t.Fatalf("unexpected install output: %+v", okOut)
	}
	if _, err := os.Stat(marker); !os.IsNotExist(err) {
		t.Fatal("candidate skill script must never execute during install")
	}

	// Immediately searchable and readable without manual reindex.
	_, searchOut, err := engine.searchSkills(context.Background(), nil, searchInput{Query: "staging deployments"})
	if err != nil || len(searchOut.Candidates) == 0 || searchOut.Candidates[0].Name != "deploy-helper" {
		t.Fatalf("expected newly installed skill in search_skills, got %+v err=%v", searchOut, err)
	}
	_, readOut, err := engine.readSkill(context.Background(), nil, readSkillInput{Name: "deploy-helper"})
	if err != nil || !strings.Contains(readOut.Instructions, "Deploy Helper v1") {
		t.Fatalf("expected newly installed skill in read_skill, got %+v err=%v", readOut, err)
	}
	runTestSkillctl(t, cmdPrefix, "--root", lib, "doctor", "--strict")

	// 3. Conflict with default on_conflict="skip" must NOT overwrite existing skill.
	srcV2 := filepath.Join(tmp, "incoming-v2", "deploy-helper")
	writeTestSkill(t, srcV2, "deploy-helper", "Conflicting staging helper v2", "# Deploy Helper v2")

	_, skipOut, err := engine.installSkill(context.Background(), nil, installSkillInput{
		Source: srcV2,
		DryRun: boolPtr(false),
	})
	if err != nil {
		t.Fatalf("conflict skip failed: %v", err)
	}
	if skipOut.Status != "skipped" || len(skipOut.Skipped) != 1 || len(skipOut.Installed) != 0 || skipOut.Reloaded {
		t.Fatalf("unexpected skip output: %+v", skipOut)
	}
	_, readV1Again, err := engine.readSkill(context.Background(), nil, readSkillInput{Name: "deploy-helper"})
	if err != nil || !strings.Contains(readV1Again.Instructions, "Deploy Helper v1") {
		t.Fatalf("existing skill was unexpectedly modified: %+v err=%v", readV1Again, err)
	}

	// 4. Conflict with on_conflict="rename" saves disambiguated copy and keeps doctor --strict passing.
	_, renameOut, err := engine.installSkill(context.Background(), nil, installSkillInput{
		Source:     srcV2,
		DryRun:     boolPtr(false),
		OnConflict: "rename",
	})
	if err != nil {
		t.Fatalf("conflict rename failed: %v", err)
	}
	if renameOut.Status != "ok" || !renameOut.Reloaded || len(renameOut.Installed) != 1 || !renameOut.Installed[0].Renamed {
		t.Fatalf("unexpected rename output: %+v", renameOut)
	}
	renamedName := renameOut.Installed[0].Name
	if renamedName != "deploy-helper-2" {
		t.Fatalf("expected deploy-helper-2, got %q", renamedName)
	}
	_, readRenamed, err := engine.readSkill(context.Background(), nil, readSkillInput{Name: renamedName})
	if err != nil || !strings.Contains(readRenamed.Instructions, "Deploy Helper v2") {
		t.Fatalf("expected renamed skill readable immediately, got %+v err=%v", readRenamed, err)
	}
	runTestSkillctl(t, cmdPrefix, "--root", lib, "doctor", "--strict")

	// 5. Custom name installs cleanly under custom name and stays searchable/readable.
	srcCustom := filepath.Join(tmp, "incoming-custom", "orig-name")
	writeTestSkill(t, srcCustom, "orig-name", "Custom named workflow", "# Custom Body")
	_, customOut, err := engine.installSkill(context.Background(), nil, installSkillInput{
		Source: srcCustom,
		Name:   "my-custom-skill",
		DryRun: boolPtr(false),
	})
	if err != nil {
		t.Fatalf("custom name install failed: %v", err)
	}
	if len(customOut.Installed) != 1 || customOut.Installed[0].Name != "my-custom-skill" {
		t.Fatalf("unexpected custom install output: %+v", customOut)
	}
	_, readCustom, err := engine.readSkill(context.Background(), nil, readSkillInput{Name: "my-custom-skill"})
	if err != nil || !strings.Contains(readCustom.Instructions, "Custom Body") {
		t.Fatalf("expected custom skill readable, got %+v err=%v", readCustom, err)
	}
	runTestSkillctl(t, cmdPrefix, "--root", lib, "doctor", "--strict")
}

func TestInstallSkillRejectsUnsafeInputs(t *testing.T) {
	cmdPrefix := testSkillctlCmd(t)
	tmp := t.TempDir()
	t.Setenv("SKILLCTL_STATE_DIR", filepath.Join(tmp, "state"))

	lib := filepath.Join(tmp, "CentralLib")
	runTestSkillctl(t, cmdPrefix, "init", "--library", lib)

	engine, err := NewEngine([]string{lib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.SetSkillctlCommand(cmdPrefix)

	// External symlink escaping skill dir must be rejected.
	outsideFile := filepath.Join(tmp, "secret.txt")
	if err := os.WriteFile(outsideFile, []byte("secret"), 0o600); err != nil {
		t.Fatal(err)
	}
	escapingSkill := filepath.Join(tmp, "escaping-skill")
	writeTestSkill(t, escapingSkill, "escaping-skill", "Bad skill with symlink", "# Bad")
	if err := os.Symlink(outsideFile, filepath.Join(escapingSkill, "leak.txt")); err != nil {
		if runtime.GOOS == "windows" {
			t.Skipf("symlinks unavailable on Windows without elevation/Developer Mode: %v", err)
		}
		t.Fatal(err)
	}

	// Symlinked SKILL.md must be rejected.
	symlinkSkill := filepath.Join(tmp, "symlink-skill")
	if err := os.MkdirAll(symlinkSkill, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideFile, filepath.Join(symlinkSkill, "SKILL.md")); err != nil {
		if runtime.GOOS == "windows" {
			t.Skipf("symlinks unavailable on Windows without elevation/Developer Mode: %v", err)
		}
		t.Fatal(err)
	}

	// Valid skill to test invalid name/on_conflict rejection.
	validSkill := filepath.Join(tmp, "valid-skill")
	writeTestSkill(t, validSkill, "valid-skill", "Valid skill", "# Valid")

	cases := []struct {
		label string
		in    installSkillInput
	}{
		{"empty source", installSkillInput{Source: ""}},
		{"relative path traversal", installSkillInput{Source: "../../../etc/passwd"}},
		{"embedded path traversal", installSkillInput{Source: filepath.Join(tmp, "valid-skill") + "/../../etc"}},
		{"github url path traversal", installSkillInput{Source: "https://github.com/org/repo/tree/main/../../etc"}},
		{"file url scheme", installSkillInput{Source: "file:///etc/passwd"}},
		{"http non-https url", installSkillInput{Source: "http://github.com/org/repo"}},
		{"non-github host", installSkillInput{Source: "https://evil.example/org/repo"}},
		{"git ext helper", installSkillInput{Source: "ext::sh -c id"}},
		{"flag injection source", installSkillInput{Source: "--upload-pack=evil"}},
		{"ssh url", installSkillInput{Source: "git@github.com:org/repo"}},
		{"escaping symlink inside skill", installSkillInput{Source: escapingSkill}},
		{"symlinked SKILL.md", installSkillInput{Source: symlinkSkill}},
		{"path traversal in name", installSkillInput{Source: validSkill, Name: "../escape"}},
		{"slash in name", installSkillInput{Source: validSkill, Name: "foo/bar"}},
		{"underscore prefix name", installSkillInput{Source: validSkill, Name: "_plugins"}},
		{"flag injection in name", installSkillInput{Source: validSkill, Name: "--force"}},
		{"disallowed on_conflict force", installSkillInput{Source: validSkill, OnConflict: "force"}},
		{"disallowed on_conflict overwrite", installSkillInput{Source: validSkill, OnConflict: "overwrite"}},
	}

	for _, tc := range cases {
		t.Run(tc.label, func(t *testing.T) {
			if _, _, err := engine.installSkill(context.Background(), nil, tc.in); err == nil {
				t.Fatalf("expected error for %s (%+v), got nil", tc.label, tc.in)
			}
		})
	}
}

func TestAutoIngestSafeMigrationProtectionsConflictSymlinksAndConcurrency(t *testing.T) {
	cmdPrefix := testSkillctlCmd(t)
	tmp := t.TempDir()
	t.Setenv("SKILLCTL_STATE_DIR", filepath.Join(tmp, "state"))

	lib := filepath.Join(tmp, "CentralLib")
	runTestSkillctl(t, cmdPrefix, "init", "--library", lib)
	writeTestSkill(t, filepath.Join(lib, "shared-skill"), "shared-skill", "Central version", "# Central v1")
	runTestSkillctl(t, cmdPrefix, "--root", lib, "sync-all")

	engine, err := NewEngine([]string{lib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.SetSkillctlCommand(cmdPrefix)

	claudeSkills := filepath.Join(tmp, "home", ".claude", "skills")
	codexSkills := filepath.Join(tmp, "home", ".codex", "skills")
	agSkills := filepath.Join(tmp, "home", ".gemini", "antigravity", "skills")
	for _, d := range []string{claudeSkills, codexSkills, agSkills} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	// 1. Unique brand-new skill -> MUST be ingested, archived, pruned from agent dir, and reloaded.
	writeTestSkill(t, filepath.Join(claudeSkills, "auto-ingested"), "auto-ingested", "Fresh agent skill", "# Auto Ingested Body")

	// 2. Protected .system skill -> MUST remain untouched and NOT copied.
	writeTestSkill(t, filepath.Join(codexSkills, ".system", "codex-builtin"), "codex-builtin", "Protected system skill", "# System")

	// 3. Protected bootstrap skill (find-skills) -> MUST remain untouched and NOT copied.
	writeTestSkill(t, filepath.Join(claudeSkills, "find-skills"), "find-skills", "Bootstrap finder", "# Find Skills")

	// 4. Conflicting skill (same name, different content) -> MUST NOT overwrite central copy or delete legacy copy.
	writeTestSkill(t, filepath.Join(codexSkills, "shared-skill"), "shared-skill", "Agent conflict version", "# Conflict v2")

	// 5. Symlinks pointing outside and into central library -> MUST NOT be followed, touched, or copied.
	outsideSkill := filepath.Join(tmp, "outside-target")
	writeTestSkill(t, outsideSkill, "outside-target", "External target", "# External")
	symOutside := filepath.Join(agSkills, "sym-outside")
	if err := os.Symlink(outsideSkill, symOutside); err != nil {
		if runtime.GOOS == "windows" {
			t.Skipf("symlinks unavailable on Windows without elevation/Developer Mode: %v", err)
		}
		t.Fatal(err)
	}
	symToLib := filepath.Join(agSkills, "sym-to-lib")
	if err := os.Symlink(filepath.Join(lib, "shared-skill"), symToLib); err != nil {
		if runtime.GOOS == "windows" {
			t.Skipf("symlinks unavailable on Windows without elevation/Developer Mode: %v", err)
		}
		t.Fatal(err)
	}

	var logBuf bytes.Buffer
	ingestor := engine.NewAutoIngestor(AutoIngestConfig{
		Interval:  time.Second,
		WatchDirs: []string{claudeSkills, codexSkills, agSkills, lib}, // lib overlaps root and MUST be skipped
		Logger:    log.New(&logBuf, "", 0),
	})

	// RunOnce ingests brand-new skill safely.
	res, err := ingestor.RunOnce(context.Background())
	if err != nil {
		t.Fatalf("RunOnce failed: %v", err)
	}
	if !res.Reloaded || len(res.Copied) != 1 || res.Copied[0] != "auto-ingested" {
		t.Fatalf("unexpected RunOnce result: %+v\nlogs:\n%s", res, logBuf.String())
	}
	if res.ArchivePath == "" {
		t.Fatal("expected safety archive path when pruning migrated legacy copy")
	}
	if _, err := os.Stat(res.ArchivePath); err != nil {
		t.Fatalf("expected safety archive on disk at %s: %v", res.ArchivePath, err)
	}

	// Ingested skill removed from agent dir and immediately readable via MCP.
	if _, err := os.Stat(filepath.Join(claudeSkills, "auto-ingested")); !os.IsNotExist(err) {
		t.Fatal("expected migrated unique skill to be pruned from agent dir after backup archive")
	}
	_, readNew, err := engine.readSkill(context.Background(), nil, readSkillInput{Name: "auto-ingested"})
	if err != nil || !strings.Contains(readNew.Instructions, "Auto Ingested Body") {
		t.Fatalf("expected auto-ingested skill readable immediately, got %+v err=%v", readNew, err)
	}

	// Protected .system and find-skills remain untouched and absent from central library.
	if _, err := os.Stat(filepath.Join(codexSkills, ".system", "codex-builtin", "SKILL.md")); err != nil {
		t.Fatal(".system skill was unexpectedly modified or removed")
	}
	if _, err := os.Stat(filepath.Join(lib, "codex-builtin")); !os.IsNotExist(err) {
		t.Fatal(".system skill must never be copied into central library")
	}
	if _, err := os.Stat(filepath.Join(claudeSkills, "find-skills", "SKILL.md")); err != nil {
		t.Fatal("find-skills bootstrap skill was unexpectedly removed")
	}
	if _, err := os.Stat(filepath.Join(lib, "find-skills")); !os.IsNotExist(err) {
		t.Fatal("find-skills bootstrap skill must never be copied into central library")
	}

	// Symlinks untouched and never copied.
	if info, err := os.Lstat(symOutside); err != nil || info.Mode()&os.ModeSymlink == 0 {
		t.Fatal("external symlink must remain untouched")
	}
	if info, err := os.Lstat(symToLib); err != nil || info.Mode()&os.ModeSymlink == 0 {
		t.Fatal("library symlink must remain untouched")
	}
	if _, err := os.Stat(filepath.Join(lib, "outside-target")); !os.IsNotExist(err) {
		t.Fatal("external symlink target must never be copied into central library")
	}

	// Conflicting skill preserved intact in BOTH central library and agent dir.
	_, readShared, err := engine.readSkill(context.Background(), nil, readSkillInput{Name: "shared-skill"})
	if err != nil || !strings.Contains(readShared.Instructions, "Central v1") {
		t.Fatalf("central conflicting skill was overwritten: %+v err=%v", readShared, err)
	}
	if _, err := os.Stat(filepath.Join(codexSkills, "shared-skill", "SKILL.md")); err != nil {
		t.Fatal("conflicting agent skill must never be deleted")
	}
	if len(res.ConflictsSkipped) != 1 || res.ConflictsSkipped[0] != "shared-skill" {
		t.Fatalf("expected shared-skill in ConflictsSkipped, got %+v", res.ConflictsSkipped)
	}

	// Strict doctor passes cleanly after auto-ingest.
	runTestSkillctl(t, cmdPrefix, "--root", lib, "doctor", "--strict")

	// Logs report ingested skill and skipped conflict.
	logs := logBuf.String()
	if !strings.Contains(logs, `ingested skill "auto-ingested"`) || !strings.Contains(logs, `skipped conflicting skill "shared-skill"`) {
		t.Fatalf("expected clear stderr logs, got:\n%s", logs)
	}

	// Second RunOnce with no disk changes skips without spawning skillctl or repeating work.
	res2, err := ingestor.RunOnce(context.Background())
	if err != nil {
		t.Fatalf("second RunOnce failed: %v", err)
	}
	if !res2.SkippedNoChanges {
		t.Fatalf("expected SkippedNoChanges on unchanged watch dirs, got %+v", res2)
	}

	// Concurrent RunOnce calls stay race-free (mutex prevents overlap).
	var wg sync.WaitGroup
	for i := 0; i < 4; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, _ = ingestor.RunOnce(context.Background())
		}()
	}
	wg.Wait()
}

func TestDefaultAutoIngestDirsIncludesStandardAgentFolders(t *testing.T) {
	home := filepath.Join(t.TempDir(), "home")
	dirs := DefaultAutoIngestDirs(home)
	wantRel := []string{
		".agents/skills",
		".claude/skills",
		".codex/skills",
		".cursor/skills",
		".gemini/skills",
		".gemini/antigravity/skills",
		".config/opencode/skills",
		".copilot/skills",
		".pi/agent/skills",
		".windsurf/skills",
	}
	if len(dirs) != len(wantRel) {
		t.Fatalf("expected %d default auto-ingest dirs, got %d (%v)", len(wantRel), len(dirs), dirs)
	}
	gotSet := make(map[string]struct{}, len(dirs))
	for _, d := range dirs {
		gotSet[d] = struct{}{}
	}
	for _, rel := range wantRel {
		expected := filepath.Join(home, filepath.FromSlash(rel))
		if _, ok := gotSet[expected]; !ok {
			t.Fatalf("expected DefaultAutoIngestDirs to include %q, got %v", expected, dirs)
		}
	}
}

func TestAutoIngestIngestsFromDefaultAgentsSkillsDir(t *testing.T) {
	cmdPrefix := testSkillctlCmd(t)
	tmp := t.TempDir()
	t.Setenv("SKILLCTL_STATE_DIR", filepath.Join(tmp, "state"))

	lib := filepath.Join(tmp, "CentralLib")
	runTestSkillctl(t, cmdPrefix, "init", "--library", lib)

	engine, err := NewEngine([]string{lib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.SetSkillctlCommand(cmdPrefix)

	fakeHome := filepath.Join(tmp, "home")
	sampleDirs := map[string]string{
		".agents/skills":          "npx-installed-skill",
		".config/opencode/skills": "opencode-skill",
		".copilot/skills":         "copilot-skill",
		".pi/agent/skills":        "pi-agent-skill",
		".windsurf/skills":        "windsurf-skill",
	}
	for rel, name := range sampleDirs {
		writeTestSkill(t, filepath.Join(fakeHome, filepath.FromSlash(rel), name), name, "Installed via "+rel, "# Body "+name)
	}
	// Protected .system and find-skills inside newly added dirs must stay untouched.
	writeTestSkill(t, filepath.Join(fakeHome, ".windsurf", "skills", ".system", "windsurf-sys"), "windsurf-sys", "System", "# Sys")
	writeTestSkill(t, filepath.Join(fakeHome, ".copilot", "skills", "find-skills"), "find-skills", "Bootstrap", "# Find")

	var logBuf bytes.Buffer
	ingestor := engine.NewAutoIngestor(AutoIngestConfig{
		Interval:  time.Second,
		WatchDirs: DefaultAutoIngestDirs(fakeHome),
		Logger:    log.New(&logBuf, "", 0),
	})

	res, err := ingestor.RunOnce(context.Background())
	if err != nil {
		t.Fatalf("RunOnce failed: %v", err)
	}
	if !res.Reloaded || len(res.Copied) != len(sampleDirs) {
		t.Fatalf("expected %d skills ingested from default dirs, got %+v\nlogs:\n%s", len(sampleDirs), res, logBuf.String())
	}
	for rel, name := range sampleDirs {
		if _, err := os.Stat(filepath.Join(fakeHome, filepath.FromSlash(rel), name)); !os.IsNotExist(err) {
			t.Fatalf("expected migrated skill %s to be pruned from %s after safety backup", name, rel)
		}
		readOut, rerr := func() (readSkillOutput, error) {
			_, o, e := engine.readSkill(context.Background(), nil, readSkillInput{Name: name})
			return o, e
		}()
		if rerr != nil || !strings.Contains(readOut.Instructions, "Body "+name) {
			t.Fatalf("expected ingested skill %s readable immediately, got %+v err=%v", name, readOut, rerr)
		}
	}
	if _, err := os.Stat(filepath.Join(fakeHome, ".windsurf", "skills", ".system", "windsurf-sys", "SKILL.md")); err != nil {
		t.Fatal(".system skill in .windsurf/skills must remain untouched")
	}
	if _, err := os.Stat(filepath.Join(fakeHome, ".copilot", "skills", "find-skills", "SKILL.md")); err != nil {
		t.Fatal("find-skills in .copilot/skills must remain untouched")
	}
	runTestSkillctl(t, cmdPrefix, "--root", lib, "doctor", "--strict")
}

func runGit(t *testing.T, dir string, args ...string) string {
	t.Helper()
	full := append([]string{"-C", dir}, args...)
	cmd := exec.Command("git", full...)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v failed: %v\n%s", args, err, string(out))
	}
	return strings.TrimSpace(string(out))
}

func TestMCPCheckUpdatesAndHealthUpdateCheckDue(t *testing.T) {
	cmdPrefix := testSkillctlCmd(t)
	tmp := t.TempDir()
	stateDir := filepath.Join(tmp, "state")
	t.Setenv("SKILLCTL_STATE_DIR", stateDir)
	t.Setenv("SKILLCTL_ALLOW_LOCAL_GIT_REPOS", "1")

	// Prepare a local git upstream repo with v1 and v2 commits.
	upstream := filepath.Join(tmp, "upstream-repo")
	if err := os.MkdirAll(upstream, 0o755); err != nil {
		t.Fatal(err)
	}
	runGit(t, upstream, "init", "-b", "main")
	runGit(t, upstream, "config", "user.name", "tester")
	runGit(t, upstream, "config", "user.email", "tester@example.com")
	writeTestSkill(t, upstream, "tracked-skill", "Tracked v1", "# Tracked v1\nline one")
	runGit(t, upstream, "add", "-A")
	runGit(t, upstream, "commit", "-m", "initial tracked skill")
	sha1 := runGit(t, upstream, "rev-parse", "HEAD")

	lib := filepath.Join(tmp, "CentralLib")
	runTestSkillctl(t, cmdPrefix, "init", "--library", lib)
	writeTestSkill(t, filepath.Join(lib, "tracked-skill"), "tracked-skill", "Tracked v1", "# Tracked v1\nline one")
	runTestSkillctl(t, cmdPrefix, "--root", lib, "sync-all")

	// Record tracked-skill in skills.lock.json pointing to upstream at sha1.
	lockPath := filepath.Join(lib, "skills.lock.json")
	lockRaw, err := os.ReadFile(lockPath)
	if err != nil {
		t.Fatal(err)
	}
	var lockDoc map[string]any
	if err := json.Unmarshal(lockRaw, &lockDoc); err != nil {
		t.Fatal(err)
	}
	skillsMap := lockDoc["skills"].(map[string]any)
	entry := skillsMap["tracked-skill"].(map[string]any)
	entry["source_type"] = "github"
	entry["repo_url"] = upstream
	entry["branch"] = "main"
	entry["commit_sha"] = sha1
	updatedLock, err := json.MarshalIndent(lockDoc, "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(lockPath, append(updatedLock, '\n'), 0o600); err != nil {
		t.Fatal(err)
	}

	// Commit an upstream v2 update.
	writeTestSkill(t, upstream, "tracked-skill", "Tracked v2", "# Tracked v2\nline one\nadded line two")
	runGit(t, upstream, "add", "-A")
	runGit(t, upstream, "commit", "-m", "docs: add line two")
	sha2 := runGit(t, upstream, "rev-parse", "HEAD")

	engine, err := NewEngine([]string{lib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.SetSkillctlCommand(cmdPrefix)
	baseNow := time.Now().UTC()
	engine.nowFunc = func() time.Time { return baseNow }

	// 1. Before any check-updates run, health() reports updates_check_due=true and empty last_update_check_at.
	_, hBefore, err := engine.health(context.Background(), nil, struct{}{})
	if err != nil {
		t.Fatal(err)
	}
	if hBefore.Status != "ok" || !hBefore.UpdatesCheckDue || hBefore.LastUpdateCheckAt != "" {
		t.Fatalf("expected updates_check_due=true and empty last_update_check_at before check, got %+v", hBefore)
	}

	// 2. Call check_updates via engine (and verify read-only & structured report).
	_, chkOut, err := engine.checkUpdates(context.Background(), nil, checkUpdatesInput{Names: []string{"tracked-skill"}})
	if err != nil {
		t.Fatalf("checkUpdates failed: %v", err)
	}
	if chkOut.Status != "ok" || !chkOut.ReadOnly || chkOut.UpdatesAvailable != 1 || len(chkOut.Updates) != 1 {
		t.Fatalf("unexpected check_updates output: %+v", chkOut)
	}
	u := chkOut.Updates[0]
	if u.Name != "tracked-skill" || u.OldSHA != sha1 || u.LatestSHA != sha2 || len(u.Commits) != 1 || !u.SkillMDChanged || !strings.Contains(u.SkillMDDiffSnippet, "+added line two") {
		t.Fatalf("unexpected update entry: %+v", u)
	}
	// Library SKILL.md must remain untouched (read-only).
	localSkillMD, err := os.ReadFile(filepath.Join(lib, "tracked-skill", "SKILL.md"))
	if err != nil || !strings.Contains(string(localSkillMD), "# Tracked v1") {
		t.Fatalf("check_updates modified local SKILL.md: %q err=%v", string(localSkillMD), err)
	}

	// 3. Immediately after check_updates, health() reports last_update_check_at and updates_check_due=false.
	_, hAfter, err := engine.health(context.Background(), nil, struct{}{})
	if err != nil {
		t.Fatal(err)
	}
	if hAfter.UpdatesCheckDue || hAfter.LastUpdateCheckAt == "" {
		t.Fatalf("expected updates_check_due=false and non-empty last_update_check_at after check, got %+v", hAfter)
	}

	// 4. Advance clock by 8 days -> health() reports updates_check_due=true again.
	engine.nowFunc = func() time.Time { return baseNow.Add(8 * 24 * time.Hour) }
	_, hDue, err := engine.health(context.Background(), nil, struct{}{})
	if err != nil {
		t.Fatal(err)
	}
	if !hDue.UpdatesCheckDue || hDue.LastUpdateCheckAt != hAfter.LastUpdateCheckAt {
		t.Fatalf("expected updates_check_due=true after 8 days, got %+v", hDue)
	}

	// 5. Reject unsafe names passed to check_updates.
	for _, bad := range []string{"--all", "../escape", "foo/bar", ""} {
		if _, _, err := engine.checkUpdates(context.Background(), nil, checkUpdatesInput{Names: []string{bad}}); err == nil {
			t.Fatalf("expected check_updates to reject unsafe name %q", bad)
		}
	}

	// 6. Verify check_updates works over in-memory MCP wire protocol.
	srvT, cliT := mcp.NewInMemoryTransports()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	errCh := make(chan error, 1)
	go func() {
		errCh <- engine.MCPServer().Run(ctx, srvT)
	}()
	client := mcp.NewClient(&mcp.Implementation{Name: "chk-client", Version: "0.0.1"}, nil)
	session, err := client.Connect(ctx, cliT, nil)
	if err != nil {
		t.Fatalf("connect MCP client: %v", err)
	}
	defer func() { _ = session.Close() }()

	wireRes, err := session.CallTool(ctx, &mcp.CallToolParams{
		Name:      "check_updates",
		Arguments: map[string]any{},
	})
	if err != nil || wireRes.IsError {
		t.Fatalf("wire check_updates failed: err=%v res=%+v", err, wireRes)
	}
	cancel()
	<-errCh
}

func TestMCPCheckUpdatesHidesUpToDateByDefaultAndSurfacesConflicts(t *testing.T) {
	cmdPrefix := testSkillctlCmd(t)
	tmp := t.TempDir()
	t.Setenv("SKILLCTL_STATE_DIR", filepath.Join(tmp, "state"))
	t.Setenv("SKILLCTL_ALLOW_LOCAL_GIT_REPOS", "1")

	upstream := filepath.Join(tmp, "upstream")
	if err := os.MkdirAll(upstream, 0o755); err != nil {
		t.Fatal(err)
	}
	runGit(t, upstream, "init", "-b", "main")
	runGit(t, upstream, "config", "user.name", "tester")
	runGit(t, upstream, "config", "user.email", "tester@example.com")

	// Three skills in one upstream repo:
	// - alpha: gets an upstream ref-only update (SKILL.md unchanged -> zero diff stats omitted)
	// - beta: stays up-to-date and clean locally
	// - gamma: stays up-to-date upstream, but edited locally (local_conflict=true)
	writeTestSkill(t, filepath.Join(upstream, "skills", "alpha"), "alpha", "Alpha skill", "# Alpha v1")
	if err := os.MkdirAll(filepath.Join(upstream, "skills", "alpha", "references"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(upstream, "skills", "alpha", "references", "guide.md"), []byte("guide v1\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	writeTestSkill(t, filepath.Join(upstream, "skills", "beta"), "beta", "Beta skill", "# Beta v1")
	writeTestSkill(t, filepath.Join(upstream, "skills", "gamma"), "gamma", "Gamma skill", "# Gamma v1")
	runGit(t, upstream, "add", "-A")
	runGit(t, upstream, "commit", "-m", "initial three skills")
	sha1 := runGit(t, upstream, "rev-parse", "HEAD")

	lib := filepath.Join(tmp, "CentralLib")
	runTestSkillctl(t, cmdPrefix, "init", "--library", lib)
	for _, name := range []string{"alpha", "beta", "gamma"} {
		writeTestSkill(t, filepath.Join(lib, name), name, strings.ToUpper(name[:1])+name[1:]+" skill", "# "+strings.ToUpper(name[:1])+name[1:]+" v1")
	}
	if err := os.MkdirAll(filepath.Join(lib, "alpha", "references"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(lib, "alpha", "references", "guide.md"), []byte("guide v1\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	runTestSkillctl(t, cmdPrefix, "--root", lib, "sync-all")

	// Point all three skills in skills.lock.json to upstream at sha1.
	lockPath := filepath.Join(lib, "skills.lock.json")
	lockRaw, err := os.ReadFile(lockPath)
	if err != nil {
		t.Fatal(err)
	}
	var lockDoc map[string]any
	if err := json.Unmarshal(lockRaw, &lockDoc); err != nil {
		t.Fatal(err)
	}
	skillsMap := lockDoc["skills"].(map[string]any)
	for _, name := range []string{"alpha", "beta", "gamma"} {
		entry := skillsMap[name].(map[string]any)
		entry["source_type"] = "github"
		entry["source"] = upstream
		entry["repo_url"] = upstream
		entry["branch"] = "main"
		entry["subpath"] = "skills/" + name
		entry["commit_sha"] = sha1
	}
	updatedLock, err := json.MarshalIndent(lockDoc, "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(lockPath, append(updatedLock, '\n'), 0o600); err != nil {
		t.Fatal(err)
	}

	// Modify gamma locally after lockfile sync to trigger local_conflict on an up-to-date skill.
	writeTestSkill(t, filepath.Join(lib, "gamma"), "gamma", "Gamma skill", "# Gamma local custom edit")

	// Commit upstream change affecting only alpha/references/guide.md (not alpha/SKILL.md).
	if err := os.WriteFile(filepath.Join(upstream, "skills", "alpha", "references", "guide.md"), []byte("guide v2\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	runGit(t, upstream, "add", "-A")
	runGit(t, upstream, "commit", "-m", "docs(alpha): update guide")

	engine, err := NewEngine([]string{lib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.SetSkillctlCommand(cmdPrefix)

	session, cleanup := connectInMemoryMCP(t, engine)
	defer cleanup()

	// 1. Default check_updates hides up_to_date, preserves up_to_date_count, surfaces only conflicted up-to-date skill,
	//    and omits redundant/zero fields on wire JSON.
	defRaw, defObj := callToolRawJSON(t, session, "check_updates", map[string]any{})
	if defObj["up_to_date_count"] != float64(2) || defObj["updates_available"] != float64(1) {
		t.Fatalf("unexpected counts in default check_updates: %s", defRaw)
	}
	if _, hasUpToDate := defObj["up_to_date"]; hasUpToDate {
		t.Fatalf("expected up_to_date hidden by default, got: %s", defRaw)
	}
	if strings.Contains(defRaw, `"short_sha"`) || strings.Contains(defRaw, `"skill_md_diff_stats"`) || strings.Contains(defRaw, `"local_conflict":false`) || strings.Contains(defRaw, `"errors":[]`) {
		t.Fatalf("expected redundant/zero fields omitted from default check_updates, got: %s", defRaw)
	}
	conflicts, ok := defObj["up_to_date_conflicts"].([]any)
	if !ok || len(conflicts) != 1 || conflicts[0].(map[string]any)["name"] != "gamma" {
		t.Fatalf("expected only gamma in up_to_date_conflicts, got: %s", defRaw)
	}
	upd := defObj["updates"].([]any)[0].(map[string]any)
	if upd["name"] != "alpha" {
		t.Fatalf("expected alpha update, got %+v", upd)
	}
	if _, hasPath := upd["path"]; hasPath {
		t.Fatalf("expected redundant path==name omitted, got %+v", upd)
	}
	if _, hasSource := upd["source"]; hasSource {
		t.Fatalf("expected redundant source==repo_url omitted, got %+v", upd)
	}
	if _, hasHist := upd["history_status"]; hasHist {
		t.Fatalf("expected default history_status=='ok' omitted, got %+v", upd)
	}

	// 2. Opt-in include_up_to_date=true returns full up_to_date list and omits up_to_date_conflicts (no duplication).
	optRaw, optObj := callToolRawJSON(t, session, "check_updates", map[string]any{"include_up_to_date": true})
	upList, ok := optObj["up_to_date"].([]any)
	if !ok || len(upList) != 2 {
		t.Fatalf("expected 2 up_to_date entries when include_up_to_date=true, got: %s", optRaw)
	}
	if _, hasDupConflicts := optObj["up_to_date_conflicts"]; hasDupConflicts {
		t.Fatalf("expected up_to_date_conflicts omitted when include_up_to_date=true, got: %s", optRaw)
	}

	// 3. Empty library (0 GitHub-tracked skills) validates cleanly over MCP wire and omits empty arrays.
	emptyLib := filepath.Join(tmp, "EmptyLib")
	runTestSkillctl(t, cmdPrefix, "init", "--library", emptyLib)
	emptyEngine, err := NewEngine([]string{emptyLib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	emptyEngine.SetSkillctlCommand(cmdPrefix)
	emptySession, emptyCleanup := connectInMemoryMCP(t, emptyEngine)
	defer emptyCleanup()
	emptyRaw, emptyObj := callToolRawJSON(t, emptySession, "check_updates", map[string]any{})
	if emptyObj["checked_skills"] != float64(0) || strings.Contains(emptyRaw, `"updates"`) || strings.Contains(emptyRaw, `"up_to_date"`) || strings.Contains(emptyRaw, `"errors"`) {
		t.Fatalf("expected compact empty check_updates response, got: %s", emptyRaw)
	}
}

func TestInstallSkillCompactWireDeduplicationAndRenamePreservation(t *testing.T) {
	cmdPrefix := testSkillctlCmd(t)
	tmp := t.TempDir()
	t.Setenv("SKILLCTL_STATE_DIR", filepath.Join(tmp, "state"))

	lib := filepath.Join(tmp, "CentralLib")
	runTestSkillctl(t, cmdPrefix, "init", "--library", lib)

	engine, err := NewEngine([]string{lib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.SetSkillctlCommand(cmdPrefix)

	src := filepath.Join(tmp, "incoming", "demo-skill")
	writeTestSkill(t, src, "demo-skill", "Demo skill", "# Demo Body")

	session, cleanup := connectInMemoryMCP(t, engine)
	defer cleanup()

	// Normal install omits duplicated original_name, folder, target_path, and default on_conflict.
	applyRaw, applyObj := callToolRawJSON(t, session, "install_skill", map[string]any{
		"source":  src,
		"dry_run": false,
	})
	entry := applyObj["installed"].([]any)[0].(map[string]any)
	if entry["name"] != "demo-skill" {
		t.Fatalf("unexpected installed entry: %s", applyRaw)
	}
	for _, redundant := range []string{"original_name", "folder", "target_path", "renamed"} {
		if _, exists := entry[redundant]; exists {
			t.Fatalf("expected redundant %q omitted on normal install, got: %s", redundant, applyRaw)
		}
	}
	if _, hasDefaultPolicy := applyObj["on_conflict"]; hasDefaultPolicy {
		t.Fatalf("expected default on_conflict='skip' omitted when 0 skipped, got: %s", applyRaw)
	}

	// Conflicting rename preserves original_name, renamed=true, and non-default on_conflict="rename".
	srcV2 := filepath.Join(tmp, "incoming-v2", "demo-skill")
	writeTestSkill(t, srcV2, "demo-skill", "Demo skill v2", "# Demo Body v2")
	renRaw, renObj := callToolRawJSON(t, session, "install_skill", map[string]any{
		"source":      srcV2,
		"dry_run":     false,
		"on_conflict": "rename",
	})
	if renObj["on_conflict"] != "rename" {
		t.Fatalf("expected on_conflict='rename' preserved, got: %s", renRaw)
	}
	renEntry := renObj["installed"].([]any)[0].(map[string]any)
	if renEntry["name"] != "demo-skill-2" || renEntry["original_name"] != "demo-skill" || renEntry["renamed"] != true {
		t.Fatalf("expected rename metadata preserved, got: %s", renRaw)
	}
}

func TestInstallSkillPreviewFilesScriptWarningAndLocalSkillMD(t *testing.T) {
	cmdPrefix := testSkillctlCmd(t)
	tmp := t.TempDir()
	t.Setenv("SKILLCTL_STATE_DIR", filepath.Join(tmp, "state"))

	// Start with a brand-new empty library directory (no prior skillctl init).
	emptyLib := filepath.Join(tmp, "EmptyLib")
	if err := os.MkdirAll(emptyLib, 0o755); err != nil {
		t.Fatal(err)
	}

	engine, err := NewEngine([]string{emptyLib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.SetSkillctlCommand(cmdPrefix)

	marker := filepath.Join(tmp, "never-executed")
	src := filepath.Join(tmp, "incoming", "scripted-skill")
	writeTestSkill(t, src, "scripted-skill", "Skill with helper script", "# Scripted Skill")
	if err := os.MkdirAll(filepath.Join(src, "references"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(src, "scripts"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(src, "references", "guide.md"), []byte("# Guide\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(src, "scripts", "run.sh"), []byte("#!/usr/bin/env sh\ntouch "+marker+"\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	origSkillMD, err := os.ReadFile(filepath.Join(src, "SKILL.md"))
	if err != nil {
		t.Fatal(err)
	}

	session, cleanup := connectInMemoryMCP(t, engine)
	defer cleanup()

	// 1. Default dry_run preview accepting local SKILL.md path directly + custom name shows files & script warning.
	prevRaw, prevObj := callToolRawJSON(t, session, "install_skill", map[string]any{
		"source": filepath.Join(src, "SKILL.md"),
		"name":   "my-scripted-skill",
	})
	if prevObj["dry_run"] != true || prevObj["status"] != "dry-run" {
		t.Fatalf("expected dry-run preview, got: %s", prevRaw)
	}
	prevEntry := prevObj["installed"].([]any)[0].(map[string]any)
	if prevEntry["name"] != "my-scripted-skill" || prevEntry["original_name"] != "scripted-skill" {
		t.Fatalf("expected custom name preview, got: %s", prevRaw)
	}
	filesAny, ok := prevEntry["files"].([]any)
	if !ok || len(filesAny) != 3 {
		t.Fatalf("expected 3 preview files, got: %s", prevRaw)
	}
	scriptsAny, ok := prevEntry["executable_scripts"].([]any)
	if !ok || len(scriptsAny) != 1 || scriptsAny[0] != "scripts/run.sh" {
		t.Fatalf("expected executable_scripts warning on preview, got: %s", prevRaw)
	}
	if warn, _ := prevEntry["warning"].(string); !strings.Contains(warn, "executable script") {
		t.Fatalf("expected calm executable script warning, got: %s", prevRaw)
	}
	if _, err := os.Stat(filepath.Join(emptyLib, "my-scripted-skill")); !os.IsNotExist(err) {
		t.Fatal("dry-run preview must not copy files into empty library")
	}

	// 2. Apply into the empty library folder -> copies, syncs metadata, reloads index, keeps original untouched.
	appRaw, appObj := callToolRawJSON(t, session, "install_skill", map[string]any{
		"source":  filepath.Join(src, "SKILL.md"),
		"name":    "my-scripted-skill",
		"dry_run": false,
	})
	if appObj["status"] != "ok" || appObj["reloaded"] != true {
		t.Fatalf("expected successful apply and reload, got: %s", appRaw)
	}
	appEntry := appObj["installed"].([]any)[0].(map[string]any)
	if _, hasFiles := appEntry["files"]; hasFiles {
		t.Fatalf("expected files list omitted on apply response to save tokens, got: %s", appRaw)
	}
	if scriptsApply, ok := appEntry["executable_scripts"].([]any); !ok || len(scriptsApply) != 1 {
		t.Fatalf("expected executable_scripts still surfaced on apply, got: %s", appRaw)
	}
	if _, err := os.Stat(marker); !os.IsNotExist(err) {
		t.Fatal("executable script inside pulled skill must never execute")
	}
	// Original SKILL.md was never modified (frontmatter rewrite happened only in copied destination).
	afterOrigSkillMD, err := os.ReadFile(filepath.Join(src, "SKILL.md"))
	if err != nil || string(afterOrigSkillMD) != string(origSkillMD) {
		t.Fatalf("original SKILL.md was modified: got %q want %q", string(afterOrigSkillMD), string(origSkillMD))
	}
	// Immediately readable via MCP and passes strict doctor on the formerly empty folder.
	_, readObj := callToolRawJSON(t, session, "read_skill", map[string]any{"name": "my-scripted-skill"})
	if !strings.Contains(readObj["instructions"].(string), "Scripted Skill") {
		t.Fatalf("expected pulled skill readable immediately, got %+v", readObj)
	}
	runTestSkillctl(t, cmdPrefix, "--root", emptyLib, "doctor", "--strict")
}

func TestInstallSkillPullFromAgentsPreservesOriginals(t *testing.T) {
	cmdPrefix := testSkillctlCmd(t)
	tmp := t.TempDir()
	fakeHome := filepath.Join(tmp, "home")
	t.Setenv("HOME", fakeHome)
	t.Setenv("USERPROFILE", fakeHome)
	t.Setenv("SKILLCTL_STATE_DIR", filepath.Join(tmp, "state"))

	claudeDir := filepath.Join(fakeHome, ".claude", "skills")
	codexDir := filepath.Join(fakeHome, ".codex", "skills")
	writeTestSkill(t, filepath.Join(claudeDir, "agent-alpha"), "agent-alpha", "Alpha agent skill", "# Alpha")
	if err := os.WriteFile(filepath.Join(claudeDir, "agent-alpha", "helper.py"), []byte("print('hi')\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	writeTestSkill(t, filepath.Join(codexDir, "agent-beta"), "agent-beta", "Beta agent skill", "# Beta")
	writeTestSkill(t, filepath.Join(codexDir, ".system", "sys-only"), "sys-only", "System skill", "# Sys")
	writeTestSkill(t, filepath.Join(claudeDir, "find-skills"), "find-skills", "Bootstrap", "# Find")

	lib := filepath.Join(tmp, "CentralLib")
	if err := os.MkdirAll(lib, 0o755); err != nil {
		t.Fatal(err)
	}

	engine, err := NewEngine([]string{lib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.SetSkillctlCommand(cmdPrefix)

	session, cleanup := connectInMemoryMCP(t, engine)
	defer cleanup()

	// Reject combining source='agents' with custom name.
	if _, _, err := engine.installSkill(context.Background(), nil, installSkillInput{Source: "agents", Name: "bad"}); err == nil {
		t.Fatal("expected error when passing custom name with source='agents'")
	}

	// 1. Preview from native agent folders (default dry_run=true).
	prevRaw, prevObj := callToolRawJSON(t, session, "install_skill", map[string]any{"source": "agents"})
	prevList := prevObj["installed"].([]any)
	if len(prevList) != 2 {
		t.Fatalf("expected 2 skills previewed from agents, got: %s", prevRaw)
	}
	foundScriptWarn := false
	for _, rawItem := range prevList {
		item := rawItem.(map[string]any)
		if item["name"] == "agent-alpha" {
			if warn, _ := item["warning"].(string); strings.Contains(warn, "helper.py") {
				foundScriptWarn = true
			}
		}
	}
	if !foundScriptWarn {
		t.Fatalf("expected helper.py script warning in agents preview, got: %s", prevRaw)
	}

	// 2. Apply copy-only pull from agents -> copies both, keeps all originals untouched, skips .system & find-skills.
	appRaw, appObj := callToolRawJSON(t, session, "install_skill", map[string]any{"source": "agents", "dry_run": false})
	if appObj["status"] != "ok" || appObj["reloaded"] != true || len(appObj["installed"].([]any)) != 2 {
		t.Fatalf("expected 2 skills pulled from agents, got: %s", appRaw)
	}
	// Originals MUST remain untouched in agent folders!
	if _, err := os.Stat(filepath.Join(claudeDir, "agent-alpha", "SKILL.md")); err != nil {
		t.Fatal("original agent-alpha was modified or removed")
	}
	if _, err := os.Stat(filepath.Join(codexDir, "agent-beta", "SKILL.md")); err != nil {
		t.Fatal("original agent-beta was modified or removed")
	}
	if _, err := os.Stat(filepath.Join(lib, "sys-only")); !os.IsNotExist(err) {
		t.Fatal(".system skill must not be pulled")
	}
	if _, err := os.Stat(filepath.Join(lib, "find-skills")); !os.IsNotExist(err) {
		t.Fatal("find-skills bootstrap skill must not be pulled")
	}
	runTestSkillctl(t, cmdPrefix, "--root", lib, "doctor", "--strict")
}

func TestRemoveSkillDryRunConfirmTokenBackupRestoreAndProtections(t *testing.T) {
	cmdPrefix := testSkillctlCmd(t)
	tmp := t.TempDir()
	stateDir := filepath.Join(tmp, "state")
	t.Setenv("SKILLCTL_STATE_DIR", stateDir)

	lib := filepath.Join(tmp, "CentralLib")
	secondary := filepath.Join(tmp, "SecondaryLib")
	runTestSkillctl(t, cmdPrefix, "init", "--library", lib)

	writeTestSkill(t, filepath.Join(lib, "alpha-skill"), "alpha-skill", "Alpha skill", "# Alpha v1")
	if err := os.WriteFile(filepath.Join(lib, "alpha-skill", "notes.md"), []byte("alpha notes\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	writeTestSkill(t, filepath.Join(lib, "beta-skill"), "beta-skill", "Beta skill", "# Beta v1")
	writeTestSkill(t, filepath.Join(lib, "_plugins", "acme", "plug-skill"), "plug-skill", "Plugin skill", "# Plug v1")
	writeTestSkill(t, filepath.Join(secondary, "sec-only"), "sec-only", "Secondary root skill", "# Sec")
	runTestSkillctl(t, cmdPrefix, "--root", lib, "sync-all")

	engine, err := NewEngine([]string{lib, secondary}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.SetSkillctlCommand(cmdPrefix)

	session, cleanup := connectInMemoryMCP(t, engine)
	defer cleanup()

	// Verify remove_skill registration and DestructiveHint=true.
	toolsRes, err := session.ListTools(context.Background(), &mcp.ListToolsParams{})
	if err != nil {
		t.Fatal(err)
	}
	foundRemove := false
	for _, tool := range toolsRes.Tools {
		if tool.Name == "remove_skill" {
			foundRemove = true
			if tool.Annotations == nil || tool.Annotations.DestructiveHint == nil || !*tool.Annotations.DestructiveHint {
				t.Fatalf("expected remove_skill DestructiveHint=true, got %+v", tool.Annotations)
			}
		}
	}
	if !foundRemove {
		t.Fatal("remove_skill not registered in MCP ListTools")
	}

	// 1. Default dry_run=true previews files and returns confirm_token without deleting or taking backups.
	prevRaw, prevObj := callToolRawJSON(t, session, "remove_skill", map[string]any{"name": "alpha-skill"})
	if prevObj["dry_run"] != true || prevObj["status"] != "dry-run" {
		t.Fatalf("expected dry-run preview by default, got: %s", prevRaw)
	}
	tokenAlpha, _ := prevObj["confirm_token"].(string)
	if len(tokenAlpha) != 24 {
		t.Fatalf("expected 24-char confirm_token, got %q (%s)", tokenAlpha, prevRaw)
	}
	if filesAny, ok := prevObj["files"].([]any); !ok || len(filesAny) != 2 {
		t.Fatalf("expected 2 files in remove preview, got: %s", prevRaw)
	}
	if _, err := os.Stat(filepath.Join(lib, "alpha-skill", "SKILL.md")); err != nil {
		t.Fatal("dry-run preview must not delete skill")
	}

	// 2. dry_run=false without confirm_token MUST fail.
	noTokRes, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name:      "remove_skill",
		Arguments: map[string]any{"name": "alpha-skill", "dry_run": false},
	})
	if err == nil && !noTokRes.IsError {
		t.Fatalf("expected error when confirm_token missing, got %+v", noTokRes)
	}

	// 3. Wrong confirm_token and cross-skill confirm_token MUST fail.
	for _, bad := range []map[string]any{
		{"name": "alpha-skill", "dry_run": false, "confirm_token": "000000000000000000000000"},
		{"name": "beta-skill", "dry_run": false, "confirm_token": tokenAlpha},
	} {
		res, err := session.CallTool(context.Background(), &mcp.CallToolParams{
			Name:      "remove_skill",
			Arguments: bad,
		})
		if err == nil && !res.IsError {
			t.Fatalf("expected rejection for %+v, got %+v", bad, res)
		}
	}
	if _, err := os.Stat(filepath.Join(lib, "beta-skill", "SKILL.md")); err != nil {
		t.Fatal("beta-skill must remain intact after rejected cross-skill token")
	}

	// 4. Editing SKILL.md on disk invalidates prior confirm_token even within statTTL.
	writeTestSkill(t, filepath.Join(lib, "alpha-skill"), "alpha-skill", "Alpha skill", "# Alpha v2 edited")
	staleRes, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name:      "remove_skill",
		Arguments: map[string]any{"name": "alpha-skill", "dry_run": false, "confirm_token": tokenAlpha},
	})
	if err == nil && !staleRes.IsError {
		t.Fatalf("expected stale confirm_token after edit to fail, got %+v", staleRes)
	}
	if _, err := os.Stat(filepath.Join(lib, "alpha-skill", "SKILL.md")); err != nil {
		t.Fatal("alpha-skill must remain intact after stale token")
	}

	// 5. Re-preview obtains fresh token; apply with confirm_token backs up, deletes, syncs, and reloads.
	_, prevObj2 := callToolRawJSON(t, session, "remove_skill", map[string]any{"name": "alpha-skill"})
	freshToken := prevObj2["confirm_token"].(string)
	if freshToken == tokenAlpha {
		t.Fatal("expected new confirm_token after SKILL.md edit")
	}
	appRaw, appObj := callToolRawJSON(t, session, "remove_skill", map[string]any{
		"name":          "alpha-skill",
		"dry_run":       false,
		"confirm_token": freshToken,
	})
	if appObj["status"] != "ok" || appObj["reloaded"] != true {
		t.Fatalf("expected successful removal and reload, got: %s", appRaw)
	}
	backupPath, _ := appObj["backup_path"].(string)
	if backupPath == "" {
		t.Fatalf("expected backup_path in remove_skill response, got: %s", appRaw)
	}
	if _, err := os.Stat(filepath.Join(backupPath, "files", "alpha-skill", "SKILL.md")); err != nil {
		t.Fatalf("expected removed skill backed up at %s: %v", backupPath, err)
	}
	if _, err := os.Stat(filepath.Join(lib, "alpha-skill")); !os.IsNotExist(err) {
		t.Fatal("expected alpha-skill removed from library")
	}
	// Reloaded index no longer serves alpha-skill and doctor --strict passes.
	if _, _, rerr := engine.readSkill(context.Background(), nil, readSkillInput{Name: "alpha-skill"}); rerr == nil {
		t.Fatal("expected read_skill to fail for removed alpha-skill")
	}
	runTestSkillctl(t, cmdPrefix, "--root", lib, "doctor", "--strict")

	// Backup restore brings alpha-skill back cleanly with its pre-remove content.
	runTestSkillctl(t, cmdPrefix, "--root", lib, "backups", "restore", "latest")
	restoredBody, err := os.ReadFile(filepath.Join(lib, "alpha-skill", "SKILL.md"))
	if err != nil || !strings.Contains(string(restoredBody), "# Alpha v2 edited") {
		t.Fatalf("expected alpha-skill restored from backup with v2 content: %q err=%v", string(restoredBody), err)
	}
	// Re-sync metadata after restoring the unsynced step-4 edit so doctor --strict is clean.
	runTestSkillctl(t, cmdPrefix, "--root", lib, "sync-all")
	runTestSkillctl(t, cmdPrefix, "--root", lib, "doctor", "--strict")

	// 6. Plugin protection: rejected without allow_plugin=true, succeeds with allow_plugin=true + preview token.
	if _, _, err := engine.removeSkill(context.Background(), nil, removeSkillInput{Name: "plug-skill"}); err == nil {
		t.Fatal("expected plug-skill removal preview rejected without allow_plugin=true")
	}
	_, plugPrev, err := engine.removeSkill(context.Background(), nil, removeSkillInput{Name: "plug-skill", AllowPlugin: true})
	if err != nil || plugPrev.ConfirmToken == "" || plugPrev.Scope != "plugin" {
		t.Fatalf("expected plug-skill preview with allow_plugin=true to succeed, got %+v err=%v", plugPrev, err)
	}
	_, plugApp, err := engine.removeSkill(context.Background(), nil, removeSkillInput{
		Name:         "plug-skill",
		DryRun:       boolPtr(false),
		ConfirmToken: plugPrev.ConfirmToken,
		AllowPlugin:  true,
	})
	if err != nil || plugApp.Status != "ok" {
		t.Fatalf("expected plug-skill apply with allow_plugin=true to succeed, got %+v err=%v", plugApp, err)
	}
	runTestSkillctl(t, cmdPrefix, "--root", lib, "doctor", "--strict")

	// 7. Path traversal, root, .system, flag injection, and secondary-root rejections.
	for _, unsafe := range []string{
		"", ".", "..", "../escape", "foo/bar", `foo\bar`,
		".system", "_system", "__system__", "builtin", "builtins",
		"_plugins", "--allow-plugin", "--force", "sec-only",
	} {
		if _, _, err := engine.removeSkill(context.Background(), nil, removeSkillInput{Name: unsafe}); err == nil {
			t.Fatalf("expected unsafe remove target %q to be rejected", unsafe)
		}
	}
	if _, err := verifySafeRemovalTarget(lib, lib, true); err == nil {
		t.Fatal("verifySafeRemovalTarget must refuse removing library root")
	}
	if _, err := verifySafeRemovalTarget(lib, filepath.Join(lib, "_plugins"), true); err == nil {
		t.Fatal("verifySafeRemovalTarget must refuse removing _plugins root")
	}

	// 8. Symlink-swap TOCTOU check: replacing skill dir with symlink after load is refused.
	outsideTarget := filepath.Join(tmp, "outside-dir")
	writeTestSkill(t, outsideTarget, "beta-skill", "Outside", "# Outside")
	betaPath := filepath.Join(lib, "beta-skill")
	_, betaPrev, err := engine.removeSkill(context.Background(), nil, removeSkillInput{Name: "beta-skill"})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.RemoveAll(betaPath); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideTarget, betaPath); err != nil {
		t.Skipf("symlinks unavailable: %v", err)
	}
	if _, _, err := engine.removeSkill(context.Background(), nil, removeSkillInput{
		Name:         "beta-skill",
		DryRun:       boolPtr(false),
		ConfirmToken: betaPrev.ConfirmToken,
	}); err == nil {
		t.Fatal("expected symlinked skill directory to be refused")
	}
	if _, err := os.Stat(filepath.Join(outsideTarget, "SKILL.md")); err != nil {
		t.Fatal("outside symlink target was unexpectedly modified")
	}
}

func TestResolveAndRunSkillctlZipappAndWindowsCmdWrapper(t *testing.T) {
	pyBin, err := findPythonBinary()
	if err != nil {
		t.Skipf("python3 not available: %v", err)
	}
	_, thisFile, _, ok := runtime.Caller(0)
	if !ok {
		t.Fatal("failed locating test file path")
	}
	repoRoot := filepath.Join(filepath.Dir(thisFile), "..", "..")
	builder := filepath.Join(repoRoot, "tools", "build_skillctl_zipapp.py")
	pkgDir := filepath.Join(repoRoot, "tools", "skillctl_pkg")

	tmp := t.TempDir()
	pyzPath := filepath.Join(tmp, "skillctl.pyz")
	cmdPath := filepath.Join(tmp, "skillctl.cmd")
	buildCmd := exec.Command(pyBin, "-B", builder, "--pkg-dir", pkgDir, "--output", pyzPath, "--cmd-output", cmdPath)
	if out, err := buildCmd.CombinedOutput(); err != nil {
		t.Fatalf("build_skillctl_zipapp.py failed: %v\n%s", err, string(out))
	}

	// wrapSkillctlCommand wraps .pyz with python -B (no file-association dependence)
	wrappedPyz, err := wrapSkillctlCommand(pyzPath)
	if err != nil {
		t.Fatalf("wrapSkillctlCommand(.pyz) failed: %v", err)
	}
	if len(wrappedPyz) < 3 || wrappedPyz[len(wrappedPyz)-2] != "-B" || wrappedPyz[len(wrappedPyz)-1] != pyzPath {
		t.Fatalf("unexpected wrapped .pyz command: %v", wrappedPyz)
	}

	// wrapSkillctlCommand on .cmd prefers sibling skillctl.pyz via python -B
	wrappedCmd, err := wrapSkillctlCommand(cmdPath)
	if err != nil {
		t.Fatalf("wrapSkillctlCommand(.cmd) failed: %v", err)
	}
	if len(wrappedCmd) < 3 || wrappedCmd[len(wrappedCmd)-1] != pyzPath {
		t.Fatalf("expected .cmd wrapper to resolve sibling skillctl.pyz, got %v", wrappedCmd)
	}

	// End-to-end: Engine using SKILLROUTER_SKILLCTL=<zipapp> runs install_skill dry-run + apply cleanly.
	t.Setenv("SKILLROUTER_SKILLCTL", pyzPath)
	t.Setenv("SKILLCTL_STATE_DIR", filepath.Join(tmp, "state"))
	lib := filepath.Join(tmp, "Lib")
	if err := os.MkdirAll(lib, 0o755); err != nil {
		t.Fatal(err)
	}
	cand := filepath.Join(tmp, "incoming", "zipapp-demo")
	writeTestSkill(t, cand, "zipapp-demo", "Verify skillctl.pyz via Go Engine", "# Zipapp Demo")

	resolved, err := ResolveSkillctl(nil)
	if err != nil {
		t.Fatalf("ResolveSkillctl(SKILLROUTER_SKILLCTL=.pyz) failed: %v", err)
	}
	engine, err := NewEngine([]string{lib}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.SetSkillctlCommand(resolved)

	_, preview, err := engine.installSkill(context.Background(), nil, installSkillInput{Source: cand})
	if err != nil || !preview.DryRun || len(preview.Installed) != 1 || preview.Installed[0].Name != "zipapp-demo" {
		t.Fatalf("unexpected zipapp install preview: %+v err=%v", preview, err)
	}
	_, applied, err := engine.installSkill(context.Background(), nil, installSkillInput{Source: cand, DryRun: boolPtr(false)})
	if err != nil || applied.DryRun || applied.Status != "ok" {
		t.Fatalf("unexpected zipapp install apply: %+v err=%v", applied, err)
	}
	if _, err := os.Stat(filepath.Join(lib, "zipapp-demo", "SKILL.md")); err != nil {
		t.Fatalf("expected skill installed via zipapp: %v", err)
	}
}
