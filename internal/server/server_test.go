package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
	"github.com/tqagxtqagx-sys/skillrouter/internal/catalog"
	"github.com/tqagxtqagx-sys/skillrouter/internal/embed"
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
		var errText string
		for _, item := range res.Content {
			if tc, ok := item.(*mcp.TextContent); ok {
				errText += tc.Text
			}
		}
		t.Fatalf("CallTool(%s) tool error: %s", name, errText)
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

func TestListSkillsPaginationFiltersAnd160CharCapOverMCP(t *testing.T) {
	root := t.TempDir()
	longDesc := strings.Repeat("Detailed technical workflow covering architecture, security, observability, and deployment validation across production microservices. ", 3)

	// Create 35 skills: 6 api-* skills, 28 general skills (one with a >300-char description), and 1 _plugins skill.
	for i := 1; i <= 6; i++ {
		name := fmt.Sprintf("api-tool-%02d", i)
		dir := filepath.Join(root, name)
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		content := fmt.Sprintf("---\nname: %s\ndescription: REST API helper %d.\n---\n\n# %s\n", name, i, name)
		if err := os.WriteFile(filepath.Join(dir, "SKILL.md"), []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	for i := 1; i <= 28; i++ {
		name := fmt.Sprintf("gen-skill-%02d", i)
		dir := filepath.Join(root, name)
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		desc := fmt.Sprintf("General helper skill %d.", i)
		if i == 1 {
			desc = longDesc
		}
		content := fmt.Sprintf("---\nname: %s\ndescription: %q\n---\n\n# %s\n", name, desc, name)
		if err := os.WriteFile(filepath.Join(dir, "SKILL.md"), []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	plugDir := filepath.Join(root, "_plugins", "acme", "plug-helper")
	if err := os.MkdirAll(plugDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(plugDir, "SKILL.md"), []byte("---\nname: plug-helper\ndescription: Plugin workflow helper.\n---\n\n# Plugin\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	// Write a skills.lock.json recording GitHub provenance for api-tool-01 and local for api-tool-02.
	lockDoc := `{
  "schema_version": 1,
  "skills": {
    "api-tool-01": {"source_type": "github", "source": "https://github.com/example-org/api-skills", "repo_url": "https://github.com/example-org/api-skills.git", "scope": "personal"},
    "api-tool-02": {"source_type": "local", "scope": "personal"},
    "plug-helper": {"source_type": "plugin-sync", "scope": "plugin"}
  }
}`
	if err := os.WriteFile(filepath.Join(root, "skills.lock.json"), []byte(lockDoc), 0o600); err != nil {
		t.Fatal(err)
	}

	engine, err := NewEngine([]string{root}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	session, cleanup := connectInMemoryMCP(t, engine)
	defer cleanup()

	// Verify tool annotations declare read-only & idempotent.
	toolsRes, err := session.ListTools(context.Background(), &mcp.ListToolsParams{})
	if err != nil {
		t.Fatal(err)
	}
	foundList := false
	for _, tool := range toolsRes.Tools {
		if tool.Name == "list_skills" {
			foundList = true
			if tool.Annotations == nil || !tool.Annotations.ReadOnlyHint || !tool.Annotations.IdempotentHint {
				t.Fatalf("expected list_skills ReadOnlyHint+IdempotentHint, got %+v", tool.Annotations)
			}
		}
	}
	if !foundList {
		t.Fatal("list_skills not registered in MCP ListTools")
	}

	// 1. Default page: limit=30, offset=0 omitted, truncated=true, next_offset=30, all descriptions <= 160 runes.
	p1Raw, p1Obj := callToolRawJSON(t, session, "list_skills", map[string]any{})
	p1Skills := p1Obj["skills"].([]any)
	if len(p1Skills) != 30 || p1Obj["total"] != float64(35) || p1Obj["truncated"] != true || p1Obj["next_offset"] != float64(30) {
		t.Fatalf("unexpected page 1 list_skills: %s", p1Raw)
	}
	if strings.Contains(p1Raw, `"offset"`) {
		t.Fatalf("expected offset=0 omitted on page 1, got: %s", p1Raw)
	}
	for _, rawItem := range p1Skills {
		item := rawItem.(map[string]any)
		desc := item["description"].(string)
		if len([]rune(desc)) > catalog.MaxSummaryRunes {
			t.Fatalf("description exceeded %d runes (%d): %q", catalog.MaxSummaryRunes, len([]rune(desc)), desc)
		}
	}

	// 2. Page 2 (offset=30): remaining 5 items, truncated & next_offset omitted.
	p2Raw, p2Obj := callToolRawJSON(t, session, "list_skills", map[string]any{"offset": 30})
	if len(p2Obj["skills"].([]any)) != 5 || p2Obj["offset"] != float64(30) || strings.Contains(p2Raw, `"truncated"`) || strings.Contains(p2Raw, `"next_offset"`) {
		t.Fatalf("unexpected page 2 list_skills: %s", p2Raw)
	}

	// 3. Case-insensitive prefix filter + pagination.
	prefRaw, prefObj := callToolRawJSON(t, session, "list_skills", map[string]any{"prefix": "API-", "limit": 4})
	if len(prefObj["skills"].([]any)) != 4 || prefObj["total"] != float64(6) || prefObj["truncated"] != true || prefObj["next_offset"] != float64(4) {
		t.Fatalf("unexpected prefix filter output: %s", prefRaw)
	}

	// 4. Source filters: github, repo URL substring, plugin, and local.
	_, ghObj := callToolRawJSON(t, session, "list_skills", map[string]any{"source": "github"})
	if ghObj["total"] != float64(1) || ghObj["skills"].([]any)[0].(map[string]any)["name"] != "api-tool-01" {
		t.Fatalf("expected only api-tool-01 for source='github', got %+v", ghObj)
	}
	_, repoObj := callToolRawJSON(t, session, "list_skills", map[string]any{"source": "example-org/api-skills"})
	if repoObj["total"] != float64(1) {
		t.Fatalf("expected repo substring match, got %+v", repoObj)
	}
	_, plugObj := callToolRawJSON(t, session, "list_skills", map[string]any{"source": "plugin"})
	if plugObj["total"] != float64(1) || plugObj["skills"].([]any)[0].(map[string]any)["name"] != "plug-helper" {
		t.Fatalf("expected only plug-helper for source='plugin', got %+v", plugObj)
	}
	_, locObj := callToolRawJSON(t, session, "list_skills", map[string]any{"source": "local", "limit": 100})
	if locObj["total"] != float64(33) {
		t.Fatalf("expected 33 local skills (35 - 1 github - 1 plugin), got %+v", locObj)
	}

	// 5. Negative offset returns error.
	badRes, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name:      "list_skills",
		Arguments: map[string]any{"offset": -1},
	})
	if err == nil && !badRes.IsError {
		t.Fatalf("expected error for negative offset, got %+v", badRes)
	}

	// 6. Hard cap max 100 verified on 105-skill root.
	bigRoot := t.TempDir()
	for i := 1; i <= 105; i++ {
		name := fmt.Sprintf("s-%03d", i)
		d := filepath.Join(bigRoot, name)
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(d, "SKILL.md"), []byte(fmt.Sprintf("---\nname: %s\ndescription: Skill %d.\n---\n\nbody\n", name, i)), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	bigEngine, err := NewEngine([]string{bigRoot}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	_, maxOut, err := bigEngine.listSkills(context.Background(), nil, listSkillsInput{Limit: 250})
	if err != nil {
		t.Fatal(err)
	}
	if len(maxOut.Skills) != 100 || maxOut.Total != 105 || !maxOut.Truncated || maxOut.NextOffset != 100 {
		t.Fatalf("expected limit clamped to 100 of 105, got len=%d total=%d trunc=%v next=%d", len(maxOut.Skills), maxOut.Total, maxOut.Truncated, maxOut.NextOffset)
	}
}

func TestIncrementalEmbeddingsCacheReindexPartialUpdateCorruptAndPerms(t *testing.T) {
	root := t.TempDir()
	cacheDir := filepath.Join(t.TempDir(), "skillrouter-cache")
	t.Setenv("SKILLROUTER_CACHE_DIR", cacheDir)

	writeSk := func(name, desc, body string) {
		dir := filepath.Join(root, name)
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		raw := fmt.Sprintf("---\nname: %s\ndescription: %s\n---\n\n%s\n", name, desc, body)
		if err := os.WriteFile(filepath.Join(dir, "SKILL.md"), []byte(raw), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	writeSk("alpha-db", "Plan safe database schema migrations", "# Alpha DB v1")
	writeSk("beta-api", "Design REST API cursor pagination", "# Beta API v1")
	writeSk("gamma-sec", "Audit code diffs for security vulnerabilities", "# Gamma Sec v1")

	var mu sync.Mutex
	var recordedBatches [][]string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req struct {
			Model string   `json:"model"`
			Input []string `json:"input"`
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		mu.Lock()
		recordedBatches = append(recordedBatches, append([]string(nil), req.Input...))
		mu.Unlock()

		data := make([]map[string]any, len(req.Input))
		for idx, txt := range req.Input {
			vec := []float64{0.1, 0.2, 0.3}
			if strings.Contains(txt, "alpha-db") {
				vec = []float64{1, 0, 0}
			} else if strings.Contains(txt, "beta-api") {
				vec = []float64{0, 1, 0}
			} else if strings.Contains(txt, "gamma-sec") {
				vec = []float64{0, 0, 1}
			}
			data[idx] = map[string]any{"index": idx, "embedding": vec}
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"data": data})
	}))
	defer srv.Close()

	takeBatches := func() [][]string {
		mu.Lock()
		defer mu.Unlock()
		out := recordedBatches
		recordedBatches = nil
		return out
	}

	embedder := &embed.OpenAICompatible{URL: srv.URL, Model: "test-embed-v1"}

	// First cold startup embeds all 3 skills (0 hits, 3 misses) and writes cache atomically.
	engine, err := NewEngine([]string{root}, 0, embedder)
	if err != nil {
		t.Fatal(err)
	}
	batches := takeBatches()
	if len(batches) != 1 || len(batches[0]) != 3 {
		t.Fatalf("expected 1 HTTP batch with 3 texts on cold start, got %+v", batches)
	}

	session, cleanup := connectInMemoryMCP(t, engine)
	defer cleanup()

	hColdRaw, hCold := callToolRawJSON(t, session, "health", map[string]any{})
	if hCold["search_mode"] != "hybrid" || hCold["cache_hits"] != float64(0) || hCold["cache_misses"] != float64(3) {
		t.Fatalf("expected cold health cache_hits=0 cache_misses=3, got: %s", hColdRaw)
	}

	// Acceptance (4): user-only permissions on cache dir (0700) and cache file (0600) on POSIX.
	dc, err := embed.NewDiskCache(cacheDir)
	if err != nil {
		t.Fatal(err)
	}
	cacheFile := dc.CacheFilePath(embedder.ID())
	if runtime.GOOS != "windows" {
		dirInfo, err := os.Stat(cacheDir)
		if err != nil || dirInfo.Mode().Perm() != 0o700 {
			t.Fatalf("expected cache dir mode 0700, got %v err=%v", dirInfo.Mode().Perm(), err)
		}
		fileInfo, err := os.Stat(cacheFile)
		if err != nil || fileInfo.Mode().Perm() != 0o600 {
			t.Fatalf("expected cache file mode 0600, got %v err=%v", fileInfo.Mode().Perm(), err)
		}
	}

	// Acceptance (1): reindex with NO changes makes 0 HTTP calls and reports cache_hits=3, cache_misses=0.
	reRaw, reObj := callToolRawJSON(t, session, "reindex", map[string]any{})
	if got := takeBatches(); len(got) != 0 {
		t.Fatalf("expected 0 HTTP calls on unchanged reindex, got %+v", got)
	}
	if reObj["mode"] != "hybrid" || reObj["cache_hits"] != float64(3) || reObj["cache_misses"] != float64(0) {
		t.Fatalf("expected reindex cache_hits=3 cache_misses=0, got: %s", reRaw)
	}
	hWarmRaw, hWarm := callToolRawJSON(t, session, "health", map[string]any{})
	if hWarm["cache_hits"] != float64(3) || hWarm["cache_misses"] != float64(0) {
		t.Fatalf("expected health cache_hits=3 cache_misses=0 after warm reindex, got: %s", hWarmRaw)
	}

	// Cold restart (brand-new Engine reading same disk cache) also makes 0 HTTP calls.
	engine2, err := NewEngine([]string{root}, 0, embedder)
	if err != nil {
		t.Fatal(err)
	}
	if got := takeBatches(); len(got) != 0 {
		t.Fatalf("expected 0 HTTP calls on fresh Engine with warm disk cache, got %+v", got)
	}
	_, hRestart, err := engine2.health(context.Background(), nil, struct{}{})
	if err != nil || hRestart.CacheHits == nil || *hRestart.CacheHits != 3 || hRestart.CacheMisses == nil || *hRestart.CacheMisses != 0 {
		t.Fatalf("expected restart health cache_hits=3 cache_misses=0, got %+v err=%v", hRestart, err)
	}

	// Acceptance (2): edit ONLY beta-api -> reindex embeds ONLY beta-api (1 HTTP call, 1 input text).
	writeSk("beta-api", "Design REST API cursor pagination", "# Beta API v2 updated")
	reModRaw, reMod := callToolRawJSON(t, session, "reindex", map[string]any{})
	modBatches := takeBatches()
	if len(modBatches) != 1 || len(modBatches[0]) != 1 || !strings.Contains(modBatches[0][0], "Beta API v2 updated") {
		t.Fatalf("expected exactly 1 HTTP call embedding only changed beta-api, got %+v", modBatches)
	}
	if reMod["cache_hits"] != float64(2) || reMod["cache_misses"] != float64(1) {
		t.Fatalf("expected cache_hits=2 cache_misses=1 after 1 skill edit, got: %s", reModRaw)
	}

	// Acceptance (3a): corrupt/truncated cache JSON triggers safe full rebuild without crashing.
	if err := os.WriteFile(cacheFile, []byte(`{"schema_version":1,"vectors":{"broken":[0.1,`), 0o600); err != nil {
		t.Fatal(err)
	}
	reCorruptRaw, reCorrupt := callToolRawJSON(t, session, "reindex", map[string]any{})
	corruptBatches := takeBatches()
	if len(corruptBatches) != 1 || len(corruptBatches[0]) != 3 {
		t.Fatalf("expected full 3-skill rebuild after corrupt cache, got %+v", corruptBatches)
	}
	if reCorrupt["mode"] != "hybrid" || reCorrupt["cache_hits"] != float64(0) || reCorrupt["cache_misses"] != float64(3) {
		t.Fatalf("expected cache_hits=0 cache_misses=3 on corrupt rebuild, got: %s", reCorruptRaw)
	}
	// Immediately after rebuild, next reindex hits 100% cache with 0 HTTP calls.
	_, _ = callToolRawJSON(t, session, "reindex", map[string]any{})
	if got := takeBatches(); len(got) != 0 {
		t.Fatalf("expected 0 HTTP calls after corrupt cache self-healed, got %+v", got)
	}

	// Acceptance (3b): incomplete cache (only 1 of 3 skills persisted) re-embeds only the 2 missing skills.
	rawValid, err := os.ReadFile(cacheFile)
	if err != nil {
		t.Fatal(err)
	}
	var parsedCache struct {
		SchemaVersion int                  `json:"schema_version"`
		EmbeddingID   string               `json:"embedding_id"`
		Dim           int                  `json:"dim"`
		Vectors       map[string][]float64 `json:"vectors"`
	}
	if err := json.Unmarshal(rawValid, &parsedCache); err != nil {
		t.Fatal(err)
	}
	alphaFP := engine.snapshot.Skills["alpha-db"].Fingerprint
	parsedCache.Vectors = map[string][]float64{alphaFP: parsedCache.Vectors[alphaFP]}
	partialBytes, err := json.Marshal(parsedCache)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cacheFile, partialBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	rePartRaw, rePart := callToolRawJSON(t, session, "reindex", map[string]any{})
	partBatches := takeBatches()
	if len(partBatches) != 1 || len(partBatches[0]) != 2 {
		t.Fatalf("expected 1 HTTP call for only 2 missing skills on incomplete cache, got %+v", partBatches)
	}
	if rePart["cache_hits"] != float64(1) || rePart["cache_misses"] != float64(2) {
		t.Fatalf("expected cache_hits=1 cache_misses=2 on incomplete cache, got: %s", rePartRaw)
	}

	// Lexical engine omits cache_hits and cache_misses cleanly from health and reindex JSON.
	lexEngine, err := NewEngine([]string{root}, 0, nil)
	if err != nil {
		t.Fatal(err)
	}
	lexSess, lexCleanup := connectInMemoryMCP(t, lexEngine)
	defer lexCleanup()
	lexHRaw, _ := callToolRawJSON(t, lexSess, "health", map[string]any{})
	lexRRaw, _ := callToolRawJSON(t, lexSess, "reindex", map[string]any{})
	if strings.Contains(lexHRaw, "cache_hits") || strings.Contains(lexRRaw, "cache_hits") {
		t.Fatalf("expected cache_hits omitted in lexical mode, got health=%s reindex=%s", lexHRaw, lexRRaw)
	}
}
