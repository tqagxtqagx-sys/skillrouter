package search

import (
	"testing"

	"github.com/tqagxtqagx-sys/skillrouter/internal/catalog"
)

type fakeEmbedder struct{}

func (fakeEmbedder) ID() string { return "fake" }
func (fakeEmbedder) Embed(texts []string) ([][]float64, error) {
	out := make([][]float64, len(texts))
	for i, text := range texts {
		if contains(text, "db-safe") || contains(text, "database") || contains(text, "migration") {
			out[i] = []float64{1, 0}
		} else {
			out[i] = []float64{0, 1}
		}
	}
	return out, nil
}

func TestLexicalSearchFindsDescriptionMatch(t *testing.T) {
	s := &catalog.Snapshot{Skills: map[string]catalog.Skill{
		"db-safe": {Name: "db-safe", Description: "plan a safe database migration"},
		"ui":      {Name: "ui", Description: "review frontend accessibility"},
	}, Names: []string{"db-safe", "ui"}}
	idx, err := New(s, nil)
	if err != nil {
		t.Fatal(err)
	}
	results, mode, _, err := idx.Search("database migration", 5)
	if err != nil {
		t.Fatal(err)
	}
	if mode != "lexical" || len(results) == 0 || results[0].Name != "db-safe" {
		t.Fatalf("mode=%s results=%v", mode, results)
	}
}

func TestHybridSearchUsesEmbeddings(t *testing.T) {
	s := &catalog.Snapshot{Skills: map[string]catalog.Skill{
		"db-safe": {Name: "db-safe", Description: "safe schema changes"},
		"ui":      {Name: "ui", Description: "frontend accessibility"},
	}, Names: []string{"db-safe", "ui"}}
	idx, err := New(s, fakeEmbedder{})
	if err != nil {
		t.Fatal(err)
	}
	results, mode, _, err := idx.Search("database migration", 5)
	if err != nil {
		t.Fatal(err)
	}
	if mode != "hybrid" || len(results) == 0 || results[0].Name != "db-safe" {
		t.Fatalf("mode=%s results=%v", mode, results)
	}
}

func TestAbstainsOnVagueAndOffTopicQueries(t *testing.T) {
	skills := map[string]catalog.Skill{
		"api-design":        {Name: "api-design", Description: "Design REST API endpoints with cursor pagination and idempotency.", Body: "Use HTTP status codes and clean resource paths."},
		"editing-montage":   {Name: "editing-montage", Description: "Editing and montage direction to make this video look better.", Body: "Pacing and sequencing for trailers."},
		"subtitle-skill":    {Name: "subtitle-skill", Description: "Deterministic SRT and WebVTT subtitle generation and burn-in.", Body: "Read timestamps carefully."},
		"threejs-lighting":  {Name: "threejs-lighting", Description: "Three.js lighting types, shadows, and HDRI sunlight.", Body: "Configure directional light."},
		"blender-materials": {Name: "blender-materials", Description: "PBR materials and shaders in Blender.", Body: "Make surfaces look cleaner."},
		"s1":                {Name: "s1", Description: "Kotlin coroutines and StateFlow."},
		"s2":                {Name: "s2", Description: "Firestore security rules authoring."},
		"s3":                {Name: "s3", Description: "Android ANR diagnostics."},
		"s4":                {Name: "s4", Description: "Chrome DevTools memory leak debugging."},
		"s5":                {Name: "s5", Description: "PubMed clinical trials literature search."},
		"s6":                {Name: "s6", Description: "FFmpeg local video silence removal."},
	}
	names := make([]string, 0, len(skills))
	for k := range skills {
		names = append(names, k)
	}
	idx, err := New(&catalog.Snapshot{Skills: skills, Names: names}, nil)
	if err != nil {
		t.Fatal(err)
	}

	for _, q := range []string{
		"Make it better.",
		"حسّن هذا الشيء لو سمحت.",
		"What is the capital city of France?",
		"ما هي عاصمة السعودية؟",
		"Decode the invisible rainbow aura of an imaginary crystal unicorn.",
	} {
		results, _, _, err := idx.Search(q, 5)
		if err != nil {
			t.Fatal(err)
		}
		if len(results) != 0 {
			t.Fatalf("expected abstention for %q, got %+v", q, results)
		}
	}
}

func TestArabicAndMixedRetrieval(t *testing.T) {
	skills := map[string]catalog.Skill{
		"api-design":      {Name: "api-design", Description: "Design REST API endpoints with cursor pagination and idempotency."},
		"firestore-rules": {Name: "firestore-rules", Description: "Write and harden Firestore security rules preventing privilege escalation."},
		"media-analysis":  {Name: "media-analysis", Description: "Inspect WAV media streams, codec, sample rate, and channel count with ffprobe."},
		"qc-skill":        {Name: "qc-skill", Description: "Delivery quality control validation returning pass or fail against specifications."},
		"video-director":  {Name: "video-director", Description: "AI Video Production Director (فيديو مونتاج إعلان)."},
	}
	names := []string{"api-design", "firestore-rules", "media-analysis", "qc-skill", "video-director"}
	idx, err := New(&catalog.Snapshot{Skills: skills, Names: names}, nil)
	if err != nil {
		t.Fatal(err)
	}

	arRes, _, _, err := idx.Search("صمّم واجهة برمجية للطلبات مع ترقيم الصفحات بالمؤشر ومنع التكرار", 5)
	if err != nil {
		t.Fatal(err)
	}
	if len(arRes) == 0 || arRes[0].Name != "api-design" {
		t.Fatalf("expected api-design for Arabic query, got %+v", arRes)
	}
	if arRes[0].Score >= 1.0 {
		t.Fatalf("expected calibrated non-1.0 confidence score, got %v", arRes[0].Score)
	}

	multiRes, _, _, err := idx.Search("Inspect a WAV file for codec and sample rate, then run delivery quality control pass/fail validation", 5)
	if err != nil {
		t.Fatal(err)
	}
	found := map[string]bool{}
	for _, c := range multiRes {
		found[c.Name] = true
	}
	if !found["media-analysis"] || !found["qc-skill"] {
		t.Fatalf("expected both media-analysis and qc-skill in composite results, got %+v", multiRes)
	}
}

func TestAliasIDFCapPreventsFirebaseHijackAndKeywordsMatch(t *testing.T) {
	skills := map[string]catalog.Skill{
		"security-review":                 {Name: "security-review", Description: "Security review of repository source code for vulnerabilities and injection bugs."},
		"firebase-security-rules-auditor": {Name: "firebase-security-rules-auditor", Description: "Audit Firebase Firestore and Storage security rules for missing auth checks."},
		"anr-audit-and-fix":               {Name: "anr-audit-and-fix", Description: "Diagnose Android freezes.", Keywords: []string{"main thread", "responsiveness", "ANR stack dump"}},
	}
	// Pad corpus so IDF differences between rare "auditor" and common "review" manifest realistically
	names := []string{"security-review", "firebase-security-rules-auditor", "anr-audit-and-fix"}
	for n := 0; n < 20; n++ {
		id := "code-helper-" + string(rune('a'+n))
		skills[id] = catalog.Skill{Name: id, Description: "Review code formatting and documentation style."}
		names = append(names, id)
	}
	idx, err := New(&catalog.Snapshot{Skills: skills, Names: names}, nil)
	if err != nil {
		t.Fatal(err)
	}

	generic, _, _, err := idx.Search("security review of my repository source code", 5)
	if err != nil || len(generic) == 0 || generic[0].Name != "security-review" {
		t.Fatalf("expected security-review #1 on generic code security review, got %+v", generic)
	}

	fb, _, _, err := idx.Search("audit firebase firestore security rules", 5)
	if err != nil || len(fb) == 0 || fb[0].Name != "firebase-security-rules-auditor" {
		t.Fatalf("expected firebase-security-rules-auditor #1 on firebase query, got %+v", fb)
	}

	kw, _, _, err := idx.Search("diagnose Android main thread responsiveness ANR stack dump", 5)
	if err != nil || len(kw) == 0 || kw[0].Name != "anr-audit-and-fix" {
		t.Fatalf("expected metadata keywords match for anr-audit-and-fix, got %+v", kw)
	}
}

func TestSearchDefaultLimitIsThree(t *testing.T) {
	skills := map[string]catalog.Skill{}
	names := make([]string, 0, 26)
	for n := 0; n < 10; n++ {
		id := "api-helper-" + string(rune('a'+n))
		skills[id] = catalog.Skill{
			Name:        id,
			Description: "Design REST API endpoints with pagination and structured error responses.",
		}
		names = append(names, id)
	}
	// Add unrelated corpus entries so REST/API terms have realistic IDF.
	for n := 0; n < 16; n++ {
		id := "unrelated-domain-" + string(rune('a'+n))
		skills[id] = catalog.Skill{
			Name:        id,
			Description: "Manage Kubernetes cluster telemetry, container storage, and audio mastering.",
		}
		names = append(names, id)
	}
	idx, err := New(&catalog.Snapshot{Skills: skills, Names: names}, nil)
	if err != nil {
		t.Fatal(err)
	}
	def, _, _, err := idx.Search("REST API pagination error", 0)
	if err != nil {
		t.Fatal(err)
	}
	if len(def) != 3 {
		t.Fatalf("expected default limit=3 results, got %d", len(def))
	}
	five, _, _, err := idx.Search("REST API pagination error", 5)
	if err != nil || len(five) != 5 {
		t.Fatalf("expected explicit limit=5 results, got %d err=%v", len(five), err)
	}
}

type countingEmbedder struct {
	id    string
	dim   int
	calls [][]string
}

func (c *countingEmbedder) ID() string { return c.id }
func (c *countingEmbedder) Embed(texts []string) ([][]float64, error) {
	cp := append([]string(nil), texts...)
	c.calls = append(c.calls, cp)
	out := make([][]float64, len(texts))
	for i := range texts {
		vec := make([]float64, c.dim)
		vec[i%c.dim] = 1.0
		out[i] = vec
	}
	return out, nil
}

type memVectorCache struct {
	store map[string]map[string][]float64
}

func (m *memVectorCache) Load(embeddingID string) (map[string][]float64, error) {
	if m.store == nil || m.store[embeddingID] == nil {
		return map[string][]float64{}, nil
	}
	cp := make(map[string][]float64, len(m.store[embeddingID]))
	for k, v := range m.store[embeddingID] {
		vc := append([]float64(nil), v...)
		cp[k] = vc
	}
	return cp, nil
}

func (m *memVectorCache) Save(embeddingID string, vectors map[string][]float64) error {
	if m.store == nil {
		m.store = map[string]map[string][]float64{}
	}
	if m.store[embeddingID] == nil {
		m.store[embeddingID] = map[string][]float64{}
	}
	for k, v := range vectors {
		m.store[embeddingID][k] = append([]float64(nil), v...)
	}
	return nil
}

func TestIncrementalCacheDimensionMismatchRebuildsSafely(t *testing.T) {
	snap := &catalog.Snapshot{
		Skills: map[string]catalog.Skill{
			"alpha": {Name: "alpha", Description: "Alpha", Body: "body a", Fingerprint: "aaaa"},
			"beta":  {Name: "beta", Description: "Beta", Body: "body b", Fingerprint: "bbbb"},
		},
		Names: []string{"alpha", "beta"},
	}
	cache := &memVectorCache{}
	// Seed alpha with a 2-dim vector while embedder now returns 4-dim vectors.
	_ = cache.Save("model-v1", map[string][]float64{"aaaa": {1, 0}})

	emb := &countingEmbedder{id: "model-v1", dim: 4}
	idx, err := NewWithCache(snap, emb, cache)
	if err != nil {
		t.Fatal(err)
	}
	if !idx.SemanticEnabled() || idx.CacheHits() != 0 || idx.CacheMisses() != 2 {
		t.Fatalf("expected clean dimension-mismatch full rebuild, got sem=%v hits=%d misses=%d err=%q", idx.SemanticEnabled(), idx.CacheHits(), idx.CacheMisses(), idx.SemanticError())
	}
	// Second load hits 100% cache with 0 embed calls.
	emb.calls = nil
	idx2, err := NewWithCache(snap, emb, cache)
	if err != nil {
		t.Fatal(err)
	}
	if len(emb.calls) != 0 || idx2.CacheHits() != 2 || idx2.CacheMisses() != 0 {
		t.Fatalf("expected 0 embed calls after rebuild, got calls=%d hits=%d misses=%d", len(emb.calls), idx2.CacheHits(), idx2.CacheMisses())
	}
}

func contains(s, sub string) bool {
	for i := 0; i+len(sub) <= len(s); i++ {
		if s[i:i+len(sub)] == sub {
			return true
		}
	}
	return false
}
