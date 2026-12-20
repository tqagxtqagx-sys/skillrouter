package catalog

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestLoadUsesRootOrderForCollisionsAndDiscoversResources(t *testing.T) {
	first, second := t.TempDir(), t.TempDir()
	writeSkill(t, first, "review", "First", "first body")
	writeSkill(t, second, "review", "Second", "second body")
	if err := os.WriteFile(filepath.Join(first, "review", "references.md"), []byte("ref"), 0o600); err != nil {
		t.Fatal(err)
	}
	s, err := Load([]string{first, second}, DefaultMaxFileBytes)
	if err != nil {
		t.Fatal(err)
	}
	if got := s.Skills["review"].Description; got != "First" {
		t.Fatalf("description=%q", got)
	}
	if len(s.Shadowed["review"]) != 2 {
		t.Fatalf("shadowed=%v", s.Shadowed["review"])
	}
	if len(s.Skills["review"].Resources) != 1 || s.Skills["review"].Resources[0] != "references.md" {
		t.Fatalf("resources=%v", s.Skills["review"].Resources)
	}
}

func TestReadResourceRejectsTraversal(t *testing.T) {
	root := t.TempDir()
	writeSkill(t, root, "review", "Review", "body")
	s, err := Load([]string{root}, DefaultMaxFileBytes)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.ReadResource("review", "../secret", DefaultMaxFileBytes); err == nil {
		t.Fatal("expected traversal error")
	}
}

func writeSkill(t *testing.T, root, name, description, body string) {
	t.Helper()
	dir := filepath.Join(root, name)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	content := "---\nname: " + name + "\ndescription: " + description + "\n---\n\n" + body + "\n"
	if err := os.WriteFile(filepath.Join(dir, "SKILL.md"), []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
}

func TestStatSignatureChangesWhenResourceChanges(t *testing.T) {
	root := t.TempDir()
	writeSkill(t, root, "review", "Review", "body")
	resource := filepath.Join(root, "review", "reference.md")
	if err := os.WriteFile(resource, []byte("one"), 0o600); err != nil {
		t.Fatal(err)
	}
	before, err := StatSignature([]string{root})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(resource, []byte("two-and-longer"), 0o600); err != nil {
		t.Fatal(err)
	}
	after, err := StatSignature([]string{root})
	if err != nil {
		t.Fatal(err)
	}
	if before == after {
		t.Fatal("expected resource change to alter disk signature")
	}
}

func TestReadResourceRejectsSymlinkSwapAfterDiscovery(t *testing.T) {
	root := t.TempDir()
	writeSkill(t, root, "review", "Review", "body")
	resource := filepath.Join(root, "review", "reference.md")
	if err := os.WriteFile(resource, []byte("inside"), 0o600); err != nil {
		t.Fatal(err)
	}
	s, err := Load([]string{root}, DefaultMaxFileBytes)
	if err != nil {
		t.Fatal(err)
	}
	outside := filepath.Join(t.TempDir(), "outside.md")
	if err := os.WriteFile(outside, []byte("outside"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(resource); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, resource); err != nil {
		t.Skipf("symlinks unavailable: %v", err)
	}
	if _, err := s.ReadResource("review", "reference.md", DefaultMaxFileBytes); err == nil {
		t.Fatal("expected symlink swap to be rejected")
	}
}

func TestReadResourceNormalizesNonPositiveLimit(t *testing.T) {
	root := t.TempDir()
	writeSkill(t, root, "review", "Review", "body")
	resource := filepath.Join(root, "review", "reference.md")
	if err := os.WriteFile(resource, []byte("inside"), 0o600); err != nil {
		t.Fatal(err)
	}
	s, err := Load([]string{root}, 0)
	if err != nil {
		t.Fatal(err)
	}
	got, err := s.ReadResource("review", "reference.md", 0)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != "inside" {
		t.Fatalf("content=%q", got)
	}
}

func TestProgressiveDisclosureSummaryAssetsAndPagedRead(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "demo")
	for _, sub := range []string{"references", "assets", "nested"} {
		if err := os.MkdirAll(filepath.Join(dir, sub), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	longDesc := "Use this skill whenever the user asks to create high-precision Arabic مونتاج فيديو animations with smooth camera transitions and structured cues across multiple scenes and timelines in local projects. Do NOT use for static PDFs."
	if err := os.WriteFile(filepath.Join(dir, "SKILL.md"), []byte("---\nname: demo\ndescription: "+longDesc+"\ntags:\n  - animation\nmetadata:\n  keywords:\n    - storyboard\n---\n\nbody\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	// Reference file with 500 lines
	var big string
	for i := 1; i <= 500; i++ {
		big += "line-" + string(rune('0'+(i%10))) + "-مرحبا\n"
	}
	if err := os.WriteFile(filepath.Join(dir, "references", "STYLE_BIBLE.md"), []byte(big), 0o600); err != nil {
		t.Fatal(err)
	}
	// Asset text file + binary NUL file + nested skill
	if err := os.WriteFile(filepath.Join(dir, "assets", "theme.ts"), []byte("export const theme = {};\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "assets", "blob.dat"), []byte("abc\x00def"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "nested", "SKILL.md"), []byte("---\nname: child-skill\ndescription: Child\n---\nchild\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "nested", "child-ref.md"), []byte("child ref\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	s, err := Load([]string{root}, DefaultMaxFileBytes)
	if err != nil {
		t.Fatal(err)
	}
	sk := s.Skills["demo"]
	if len([]rune(sk.Summary)) > MaxSummaryRunes || sk.Summary == "" {
		t.Fatalf("unexpected summary (%d runes): %q", len([]rune(sk.Summary)), sk.Summary)
	}
	if len(sk.Keywords) < 2 {
		t.Fatalf("expected keywords/tags parsed, got %v", sk.Keywords)
	}
	// DefaultResources hides assets/theme.ts, binary blob.dat, and nested child-ref.md
	if len(sk.DefaultResources) != 1 || sk.DefaultResources[0] != "references/STYLE_BIBLE.md" {
		t.Fatalf("unexpected DefaultResources: %v", sk.DefaultResources)
	}
	// Full Resources keeps assets/theme.ts readable, excludes NUL binary and nested child skill files
	if len(sk.Resources) != 2 {
		t.Fatalf("expected 2 allowlist resources, got %v", sk.Resources)
	}

	// Directory listing hides assets by default
	dirList, err := s.ReadResourcePaged("demo", ResourceQuery{Path: "."})
	if err != nil || !dirList.IsDir || len(dirList.Entries) != 1 {
		t.Fatalf("unexpected root listing: %+v err=%v", dirList, err)
	}
	// Explicit assets/ listing works
	assetList, err := s.ReadResourcePaged("demo", ResourceQuery{Path: "assets/"})
	if err != nil || !assetList.IsDir || len(assetList.Entries) != 1 || assetList.Entries[0] != "assets/theme.ts" {
		t.Fatalf("unexpected assets listing: %+v err=%v", assetList, err)
	}
	// Bare filename auto-resolution + line-range window
	paged, err := s.ReadResourcePaged("demo", ResourceQuery{Path: "STYLE_BIBLE.md", StartLine: 10, EndLine: 25})
	if err != nil {
		t.Fatal(err)
	}
	if paged.Path != "references/STYLE_BIBLE.md" || paged.StartLine != 10 || paged.EndLine != 25 || paged.TotalLines != 500 || !paged.Truncated {
		t.Fatalf("unexpected paged result: %+v", paged)
	}
}

func TestContentHashAndRepresentationHash(t *testing.T) {
	root := t.TempDir()
	writeSkill(t, root, "demo", "Demo skill", "# Title\n\nBody text.")
	snap, err := Load([]string{root}, DefaultMaxFileBytes)
	if err != nil {
		t.Fatal(err)
	}
	sk := snap.Skills["demo"]
	if len(sk.ContentHash()) != 16 {
		t.Fatalf("expected 16-char ContentHash, got %q", sk.ContentHash())
	}
	if sk.ContentHash() != sk.Fingerprint[:16] {
		t.Fatalf("expected ContentHash %q to equal Fingerprint prefix %q", sk.ContentHash(), sk.Fingerprint[:16])
	}
	// Fallback when Fingerprint is empty (e.g. synthetic Skill)
	synth := Skill{Name: "s", Body: "hello"}
	if len(synth.ContentHash()) != 16 {
		t.Fatalf("expected 16-char fallback ContentHash, got %q", synth.ContentHash())
	}
	tocH := RepresentationHash("toc", sk.ContentHash())
	secH := RepresentationHash("section:Title", "# Title")
	if tocH == sk.ContentHash() || secH == sk.ContentHash() || tocH == secH {
		t.Fatalf("expected distinct representation hashes, got full=%s toc=%s sec=%s", sk.ContentHash(), tocH, secH)
	}
}

func TestParseSectionsAndExtractSection(t *testing.T) {
	body := strings.Join([]string{
		"# Main Guide",
		"",
		"Intro paragraph.",
		"",
		"## Setup ##",
		"",
		"```bash",
		"# Not a heading inside backticks",
		"echo ok",
		"```",
		"",
		"~~~python",
		"## Not a heading inside tildes",
		"~~~",
		"",
		"### Prerequisites",
		"",
		"- Go 1.25+",
		"",
		"## Incident Response",
		"",
		"Mitigate first.",
		"",
		"### Escalation Path",
		"",
		"Page on-call.",
		"",
		"## Appendix",
		"",
		"Reference notes.",
	}, "\n")

	sections, total := ParseSections(body)
	if total != 30 {
		t.Fatalf("expected 30 lines, got %d", total)
	}
	wantHeadings := []string{"Main Guide", "Setup", "Prerequisites", "Incident Response", "Escalation Path", "Appendix"}
	if len(sections) != len(wantHeadings) {
		t.Fatalf("expected %d sections (ignoring fenced comments), got %+v", len(wantHeadings), sections)
	}
	for i, want := range wantHeadings {
		if sections[i].Heading != want {
			t.Fatalf("section[%d] heading=%q want=%q", i, sections[i].Heading, want)
		}
	}

	// Exact match (case-insensitive, with optional leading ##) includes nested ### subsection.
	sec, content, totalLines, err := ExtractSection(body, "## incident response")
	if err != nil {
		t.Fatalf("ExtractSection failed: %v", err)
	}
	if sec.Heading != "Incident Response" || sec.StartLine != 20 || sec.EndLine != 26 || totalLines != 30 {
		t.Fatalf("unexpected section metadata: %+v total=%d", sec, totalLines)
	}
	if !strings.Contains(content, "Mitigate first.") || !strings.Contains(content, "### Escalation Path") || strings.Contains(content, "## Appendix") {
		t.Fatalf("unexpected section content:\n%s", content)
	}

	// Unique substring fallback
	subSec, subContent, _, err := ExtractSection(body, "escalation")
	if err != nil || subSec.Heading != "Escalation Path" || !strings.Contains(subContent, "Page on-call.") {
		t.Fatalf("substring section match failed: sec=%+v content=%q err=%v", subSec, subContent, err)
	}

	// Missing section returns helpful error listing available sections
	if _, _, _, err := ExtractSection(body, "nonexistent"); err == nil || !strings.Contains(err.Error(), "Incident Response") {
		t.Fatalf("expected helpful not-found error, got %v", err)
	}

	// Ambiguous substring returns helpful error
	if _, _, _, err := ExtractSection(body, "e"); err == nil || !strings.Contains(err.Error(), "ambiguous") {
		t.Fatalf("expected ambiguity error, got %v", err)
	}

	// Headingless doc
	if _, _, _, err := ExtractSection("plain text only", "intro"); err == nil {
		t.Fatal("expected error for headingless body")
	}
}
