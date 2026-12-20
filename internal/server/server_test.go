package server

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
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

func connectInMemoryMCP(t *testing.T, engine *Engine) (*mcp.ClientSession, func()) {
	t.Helper()
	srvT, cliT := mcp.NewInMemoryTransports()
	ctx, cancel := context.WithCancel(context.Background())
	errCh := make(chan error, 1)
	go func() {
		errCh <- engine.MCPServer().Run(ctx, srvT)
	}()
	client := mcp.NewClient(&mcp.Implementation{Name: "test-client", Version: "0.0.1"}, nil)
	session, err := client.Connect(ctx, cliT, nil)
	if err != nil {
		cancel()
		<-errCh
		t.Fatalf("connect in-memory MCP client: %v", err)
	}
	cleanup := func() {
		_ = session.Close()
		cancel()
		<-errCh
	}
	return session, cleanup
}

func callToolRawJSON(t *testing.T, session *mcp.ClientSession, name string, args map[string]any) (string, map[string]any) {
	t.Helper()
	res, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name:      name,
		Arguments: args,
	})
	if err != nil {
		t.Fatalf("CallTool(%s) rpc error: %v", name, err)
	}
	if res.IsError {
		t.Fatalf("CallTool(%s) tool error: %+v", name, res)
	}
	var raw string
	for _, item := range res.Content {
		if tc, ok := item.(*mcp.TextContent); ok {
			raw = tc.Text
			break
		}
	}
	if raw == "" {
		t.Fatalf("CallTool(%s) returned empty text content", name)
	}
	var parsed map[string]any
	if err := json.Unmarshal([]byte(raw), &parsed); err != nil {
		t.Fatalf("CallTool(%s) invalid JSON %q: %v", name, raw, err)
	}
	return raw, parsed
}

func TestSearchSkillsDefaultLimit3AndMax10OverMCP(t *testing.T) {
	root := t.TempDir()
	for i := 1; i <= 12; i++ {
		name := fmt.Sprintf("rest-api-%02d", i)
		dir := filepath.Join(root, name)
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		content := fmt.Sprintf("---\nname: %s\ndescription: Design REST API pagination and HTTP error responses (%d).\n---\n\n# %s\n", name, i, name)
		if err := os.WriteFile(filepath.Join(dir, "SKILL.md"), []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	// Add unrelated corpus entries so REST/API terms have realistic IDF.
	for i := 1; i <= 16; i++ {
		name := fmt.Sprintf("other-domain-%02d", i)
		dir := filepath.Join(root, name)
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		content := fmt.Sprintf("---\nname: %s\ndescription: Manage Kubernetes cluster telemetry, container storage, and audio mastering (%d).\n---\n\n# %s\n", name, i, name)
		if err := os.WriteFile(filepath.Join(dir, "SKILL.md"), []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
	}

	engine, err := NewEngine([]string{root}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	session, cleanup := connectInMemoryMCP(t, engine)
	defer cleanup()

	// Default limit omitted -> 3 results
	_, defObj := callToolRawJSON(t, session, "search_skills", map[string]any{"query": "REST API pagination error"})
	defCands := defObj["candidates"].([]any)
	if len(defCands) != 3 {
		t.Fatalf("expected default search_skills limit=3, got %d", len(defCands))
	}

	// Explicit limit=5 -> 5 results
	_, fiveObj := callToolRawJSON(t, session, "search_skills", map[string]any{"query": "REST API pagination error", "limit": 5})
	if len(fiveObj["candidates"].([]any)) != 5 {
		t.Fatalf("expected explicit limit=5, got %d", len(fiveObj["candidates"].([]any)))
	}

	// Explicit limit=10 -> 10 results
	_, tenObj := callToolRawJSON(t, session, "search_skills", map[string]any{"query": "REST API pagination error", "limit": 10})
	if len(tenObj["candidates"].([]any)) != 10 {
		t.Fatalf("expected explicit limit=10, got %d", len(tenObj["candidates"].([]any)))
	}

	// Explicit limit=25 -> clamped to max 10
	_, maxObj := callToolRawJSON(t, session, "search_skills", map[string]any{"query": "REST API pagination error", "limit": 25})
	if len(maxObj["candidates"].([]any)) != 10 {
		t.Fatalf("expected limit=25 clamped to 10, got %d", len(maxObj["candidates"].([]any)))
	}
}

func TestReadSkillContentHashIfNoneMatchAndLiveReload(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "cached-skill")
	if err := os.MkdirAll(filepath.Join(dir, "references"), 0o755); err != nil {
		t.Fatal(err)
	}
	skillPath := filepath.Join(dir, "SKILL.md")
	v1Body := "# Cached Skill\n\nFollow all rules carefully."
	if err := os.WriteFile(skillPath, []byte("---\nname: cached-skill\ndescription: Caching test\n---\n\n"+v1Body+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "references", "ref.md"), []byte("ref line\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	// Also create a zero-resource skill to verify resource_count=0 is omitted on wire.
	zeroDir := filepath.Join(root, "zero-res")
	if err := os.MkdirAll(zeroDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(zeroDir, "SKILL.md"), []byte("---\nname: zero-res\ndescription: No resources\n---\n\n# Zero\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	engine, err := NewEngine([]string{root}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	engine.statTTL = 0
	session, cleanup := connectInMemoryMCP(t, engine)
	defer cleanup()

	// Zero-resource skill omits "resource_count":0 on JSON wire.
	zeroRaw, zeroObj := callToolRawJSON(t, session, "read_skill", map[string]any{"name": "zero-res"})
	if strings.Contains(zeroRaw, `"resource_count"`) {
		t.Fatalf("expected resource_count omitted when 0, got: %s", zeroRaw)
	}
	if zeroObj["instructions"] != "# Zero" {
		t.Fatalf("unexpected zero-res instructions: %+v", zeroObj)
	}

	// First load returns lossless full body + 16-char content_hash
	firstRaw, firstObj := callToolRawJSON(t, session, "read_skill", map[string]any{"name": "cached-skill"})
	hash1, _ := firstObj["content_hash"].(string)
	if len(hash1) != 16 {
		t.Fatalf("expected 16-char content_hash, got %q (%s)", hash1, firstRaw)
	}
	if firstObj["instructions"] != v1Body {
		t.Fatalf("expected lossless full body, got %q", firstObj["instructions"])
	}
	if _, hasNotMod := firstObj["not_modified"]; hasNotMod {
		t.Fatalf("expected not_modified omitted on first load, got %s", firstRaw)
	}

	// Repeat load with matching if_none_match (exact, sha256: prefix, quoted) omits instructions
	for _, token := range []string{hash1, "sha256:" + hash1, `"` + hash1 + `"`} {
		repRaw, repObj := callToolRawJSON(t, session, "read_skill", map[string]any{
			"name":          "cached-skill",
			"if_none_match": token,
		})
		if repObj["not_modified"] != true {
			t.Fatalf("expected not_modified=true for token %q, got %s", token, repRaw)
		}
		if _, hasInstr := repObj["instructions"]; hasInstr {
			t.Fatalf("expected instructions omitted when not_modified=true, got %s", repRaw)
		}
		if repObj["content_hash"] != hash1 {
			t.Fatalf("expected matching content_hash %q, got %+v", hash1, repObj)
		}
	}

	// Repeat load with if_none_match + include_resources still returns resources without re-sending body
	_, resObj := callToolRawJSON(t, session, "read_skill", map[string]any{
		"name":              "cached-skill",
		"if_none_match":     hash1,
		"include_resources": true,
	})
	if resObj["not_modified"] != true || resObj["instructions"] != nil {
		t.Fatalf("expected not_modified without body when listing resources, got %+v", resObj)
	}
	if resList, ok := resObj["resources"].([]any); !ok || len(resList) != 1 || resList[0] != "references/ref.md" {
		t.Fatalf("expected resources still returned on not_modified+include_resources, got %+v", resObj)
	}

	// Edit SKILL.md on disk -> stale hash no longer matches, updated lossless body is returned
	v2Body := "# Cached Skill v2\n\nUpdated instructions after disk edit."
	if err := os.WriteFile(skillPath, []byte("---\nname: cached-skill\ndescription: Caching test\n---\n\n"+v2Body+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	updRaw, updObj := callToolRawJSON(t, session, "read_skill", map[string]any{
		"name":          "cached-skill",
		"if_none_match": hash1,
	})
	hash2, _ := updObj["content_hash"].(string)
	if hash2 == "" || hash2 == hash1 {
		t.Fatalf("expected new content_hash after disk edit, got old=%q new=%q (%s)", hash1, hash2, updRaw)
	}
	if updObj["instructions"] != v2Body {
		t.Fatalf("expected updated body after edit, got %s", updRaw)
	}
	if _, hasNotMod := updObj["not_modified"]; hasNotMod {
		t.Fatalf("expected not_modified omitted when content changed, got %s", updRaw)
	}
}

func TestReadSkillOptionalTocOnlyAndSectionOverMCP(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "huge-guide")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	body := strings.Join([]string{
		"# Huge Guide",
		"",
		"Overview text.",
		"",
		"## Architecture",
		"",
		"Service boundaries.",
		"",
		"## Incident Response",
		"",
		"Mitigate immediately.",
		"",
		"### Postmortem",
		"",
		"Write blameless timeline.",
	}, "\n")
	if err := os.WriteFile(filepath.Join(dir, "SKILL.md"), []byte("---\nname: huge-guide\ndescription: Large multi-section guide\n---\n\n"+body+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	engine, err := NewEngine([]string{root}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	session, cleanup := connectInMemoryMCP(t, engine)
	defer cleanup()

	// 1. Default read_skill returns FULL lossless body (never TOC-only by default).
	fullRaw, fullObj := callToolRawJSON(t, session, "read_skill", map[string]any{"name": "huge-guide"})
	if fullObj["instructions"] != body {
		t.Fatalf("default read_skill must return full lossless body, got %s", fullRaw)
	}
	if _, hasTOC := fullObj["toc"]; hasTOC {
		t.Fatalf("default read_skill must omit toc, got %s", fullRaw)
	}
	fullHash := fullObj["content_hash"].(string)

	// 2. Optional toc_only=true returns headings TOC and omits instructions.
	tocRaw, tocObj := callToolRawJSON(t, session, "read_skill", map[string]any{"name": "huge-guide", "toc_only": true})
	if _, hasInstr := tocObj["instructions"]; hasInstr {
		t.Fatalf("toc_only must omit instructions, got %s", tocRaw)
	}
	tocItems, ok := tocObj["toc"].([]any)
	if !ok || len(tocItems) != 4 {
		t.Fatalf("expected 4 TOC entries, got %s", tocRaw)
	}
	tocHash := tocObj["content_hash"].(string)
	if tocHash == fullHash {
		t.Fatalf("expected toc content_hash to differ from full content_hash (%s)", tocHash)
	}

	// 3. Cross-mode cache safety: passing tocHash to full or section read MUST NOT falsely return not_modified.
	_, secFromTocHash := callToolRawJSON(t, session, "read_skill", map[string]any{
		"name":          "huge-guide",
		"section":       "Incident Response",
		"if_none_match": tocHash,
	})
	if secFromTocHash["not_modified"] == true {
		t.Fatalf("toc hash must not falsely short-circuit section read: %+v", secFromTocHash)
	}
	secInstr, _ := secFromTocHash["instructions"].(string)
	if !strings.Contains(secInstr, "Mitigate immediately.") || !strings.Contains(secInstr, "### Postmortem") || strings.Contains(secInstr, "## Architecture") {
		t.Fatalf("unexpected extracted section body: %q", secInstr)
	}
	secHash := secFromTocHash["content_hash"].(string)

	// 4. Repeat section read with secHash returns not_modified=true without re-sending body.
	secRepeatRaw, secRepeatObj := callToolRawJSON(t, session, "read_skill", map[string]any{
		"name":          "huge-guide",
		"section":       "Incident Response",
		"if_none_match": secHash,
	})
	if secRepeatObj["not_modified"] != true || secRepeatObj["instructions"] != nil {
		t.Fatalf("expected not_modified=true for unchanged section, got %s", secRepeatRaw)
	}

	// 5. Passing secHash to full read returns full body (no cross-mode collision).
	_, fullFromSecHash := callToolRawJSON(t, session, "read_skill", map[string]any{
		"name":          "huge-guide",
		"if_none_match": secHash,
	})
	if fullFromSecHash["not_modified"] == true || fullFromSecHash["instructions"] != body {
		t.Fatalf("section hash must not short-circuit full body read: %+v", fullFromSecHash)
	}

	// 6. Combining toc_only and section returns an error.
	badRes, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name:      "read_skill",
		Arguments: map[string]any{"name": "huge-guide", "toc_only": true, "section": "Architecture"},
	})
	if err == nil && !badRes.IsError {
		t.Fatalf("expected error when combining toc_only and section, got %+v", badRes)
	}
}

func TestCompactHealthWireOmitsFalseBooleans(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "demo")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "SKILL.md"), []byte("---\nname: demo\ndescription: Demo\n---\n\nbody\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	stateDir := t.TempDir()
	t.Setenv("SKILLCTL_STATE_DIR", stateDir)
	stateDoc := fmt.Sprintf(`{"last_update_check_at":"2026-12-20T12:00:00Z","library_root":%q}`, root)
	if err := os.WriteFile(filepath.Join(stateDir, "update_check_state.json"), []byte(stateDoc), 0o600); err != nil {
		t.Fatal(err)
	}

	engine, err := NewEngine([]string{root}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	baseNow := time.Date(2026, 12, 20, 13, 0, 0, 0, time.UTC)
	engine.nowFunc = func() time.Time { return baseNow }

	session, cleanup := connectInMemoryMCP(t, engine)
	defer cleanup()

	// Fresh check timestamp -> stale=false, updates_check_due=false omitted on JSON wire.
	raw, _ := callToolRawJSON(t, session, "health", map[string]any{})
	if strings.Contains(raw, `"stale"`) || strings.Contains(raw, `"updates_check_due"`) {
		t.Fatalf("expected false booleans omitted from health JSON, got %s", raw)
	}

	// 8 days later -> updates_check_due=true is emitted on JSON wire.
	engine.nowFunc = func() time.Time { return baseNow.Add(8 * 24 * time.Hour) }
	rawDue, dueObj := callToolRawJSON(t, session, "health", map[string]any{})
	if dueObj["updates_check_due"] != true {
		t.Fatalf("expected updates_check_due=true after 8 days, got %s", rawDue)
	}
}
