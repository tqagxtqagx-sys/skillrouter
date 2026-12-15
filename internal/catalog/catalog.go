package catalog

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"unicode"
	"unicode/utf8"

	"gopkg.in/yaml.v3"
)

const (
	DefaultMaxFileBytes     int64 = 1 << 20 // 1 MiB for SKILL.md
	DefaultMaxResourceBytes int64 = 8 << 20 // 8 MiB ceiling for streamed text resources (e.g. large JSON catalogs)

	MaxSummaryRunes          = 160
	DefaultListedResources   = 30
	HardMaxListedResources   = 50
	DefaultReadResourceLines = 200
	HardMaxReadResourceLines = 400
	HardMaxReadResourceBytes = 32 * 1024 // 32 KiB per MCP response
)

type Skill struct {
	Name             string
	Description      string
	Summary          string
	Keywords         []string
	Body             string
	Path             string
	Dir              string
	Root             string
	Resources        []string // Full allowlist of non-binary text resources (including assets/* & *.svg)
	DefaultResources []string // Filtered progressive-disclosure list (excludes assets/*, boilerplate, *.svg)
	ResourceDirs     []string // Compact summary like ["references (12)", "scripts (2)"]
	HiddenAssets     int      // Count of text resources under assets/ omitted from default listings
	Fingerprint      string
}

type Snapshot struct {
	Skills        map[string]Skill
	Names         []string
	Shadowed      map[string][]string
	Invalid       map[string]string
	Signature     string
	DiskSignature string
	Roots         []string
}

type frontmatter struct {
	Name        string   `yaml:"name"`
	Description string   `yaml:"description"`
	WhenToUse   string   `yaml:"when_to_use"`
	Tags        []string `yaml:"tags"`
	Keywords    []string `yaml:"keywords"`
	Metadata    struct {
		Keywords []string `yaml:"keywords"`
		Category string   `yaml:"category"`
		Domain   string   `yaml:"domain"`
	} `yaml:"metadata"`
}

type ResourceQuery struct {
	Path      string
	StartLine int
	EndLine   int
	MaxLines  int
	Limit     int
	Offset    int
}

type PagedResource struct {
	Path       string
	IsDir      bool
	Content    string
	Entries    []string
	StartLine  int
	EndLine    int
	TotalLines int
	TotalCount int
	Offset     int
	Truncated  bool
	NextLine   int
}

var (
	summaryNegClauseRE = regexp.MustCompile(`(?i)(?:^|[.;!]\s*)(?:do\s+not\s+use|don't\s+use|not\s+for|never\s+use|do\s+not\s+trigger|always\s+read\s+this\s+skill)\b.*`)
	summaryLeadInRE    = regexp.MustCompile(`(?i)^(?:this\s+skill\s+should\s+be\s+used\s+when(?:ever)?(?:\s+the\s+user\s+asks(?:\s+for\s+help\s+with|\s+anything\s+about|\s+to)?)?\s*|use\s+this\s+skill\s+(?:every\s+time|whenever|when|for|to)\s*(?:the\s+user\s+(?:wants\s+to|asks\s+(?:for\s+help\s+with|to))?\s*)?|use\s+when(?:ever)?\s*)`)
)

// CompactSummary produces a single-line, UTF-8 rune-safe summary (<= MaxSummaryRunes)
// while preserving the full Skill.Description for BM25F/semantic indexing.
func CompactSummary(desc string) string {
	collapsed := strings.Join(strings.Fields(desc), " ")
	if collapsed == "" {
		return ""
	}
	cleaned := collapsed
	if loc := summaryNegClauseRE.FindStringIndex(cleaned); loc != nil {
		prefixRunes := utf8.RuneCountInString(strings.TrimSpace(cleaned[:loc[0]]))
		if prefixRunes >= 40 {
			cleaned = strings.TrimSpace(cleaned[:loc[0]])
		}
	}
	if m := summaryLeadInRE.FindStringIndex(cleaned); m != nil {
		rem := strings.TrimSpace(cleaned[m[1]:])
		rem = strings.TrimLeft(rem, ":,-— ")
		if utf8.RuneCountInString(rem) >= 24 {
			r, size := utf8.DecodeRuneInString(rem)
			if r != utf8.RuneError {
				cleaned = string(unicode.ToUpper(r)) + rem[size:]
			}
		}
	}
	runes := []rune(cleaned)
	if len(runes) <= MaxSummaryRunes {
		return cleaned
	}
	window := string(runes[:MaxSummaryRunes])
	for _, sep := range []string{". ", "; ", " — ", " - "} {
		if idx := strings.Index(window, sep); idx >= 0 {
			candRunes := utf8.RuneCountInString(window[:idx])
			if candRunes >= 65 {
				return strings.TrimSpace(window[:idx])
			}
		}
	}
	cut := MaxSummaryRunes - 1
	for i := cut; i >= 60; i-- {
		if unicode.IsSpace(runes[i]) {
			return strings.TrimRightFunc(string(runes[:i]), unicode.IsSpace) + "…"
		}
	}
	return string(runes[:cut]) + "…"
}

func Load(roots []string, maxFileBytes int64) (*Snapshot, error) {
	if maxFileBytes <= 0 {
		maxFileBytes = DefaultMaxFileBytes
	}
	cleanRoots, err := normalizeRoots(roots)
	if err != nil {
		return nil, err
	}

	s := &Snapshot{
		Skills:   map[string]Skill{},
		Shadowed: map[string][]string{},
		Invalid:  map[string]string{},
		Roots:    cleanRoots,
	}

	for _, root := range cleanRoots {
		var paths []string
		err = filepath.WalkDir(root, func(path string, d fs.DirEntry, walkErr error) error {
			if walkErr != nil {
				return walkErr
			}
			if d.IsDir() && path != root && shouldIgnoreDir(d.Name()) {
				return filepath.SkipDir
			}
			if d.Type()&os.ModeSymlink != 0 {
				if strings.EqualFold(d.Name(), "SKILL.md") {
					if _, statErr := os.Stat(path); statErr != nil {
						s.Invalid[path] = "broken symlink"
					} else {
						s.Invalid[path] = "symlink SKILL.md skipped"
					}
					return nil
				}
				if d.IsDir() {
					return filepath.SkipDir
				}
				return nil
			}
			if !d.IsDir() && strings.EqualFold(d.Name(), "SKILL.md") {
				paths = append(paths, path)
			}
			return nil
		})
		if err != nil {
			return nil, fmt.Errorf("scan skills root %q: %w", root, err)
		}
		sort.Strings(paths)
		for _, path := range paths {
			skill, err := parseSkill(root, path, maxFileBytes)
			if err != nil {
				s.Invalid[path] = err.Error()
				continue
			}
			if existing, exists := s.Skills[skill.Name]; exists {
				if _, recorded := s.Shadowed[skill.Name]; !recorded {
					s.Shadowed[skill.Name] = []string{existing.Path}
				}
				s.Shadowed[skill.Name] = append(s.Shadowed[skill.Name], skill.Path)
				continue
			}
			s.Skills[skill.Name] = skill
		}
	}

	s.Names = make([]string, 0, len(s.Skills))
	for name := range s.Skills {
		s.Names = append(s.Names, name)
	}
	sort.Strings(s.Names)
	s.Signature = signature(s)
	diskSig, err := statSignature(cleanRoots)
	if err != nil {
		return nil, err
	}
	s.DiskSignature = diskSig
	return s, nil
}

func StatSignature(roots []string) (string, error) {
	cleanRoots, err := normalizeRoots(roots)
	if err != nil {
		return "", err
	}
	return statSignature(cleanRoots)
}

func normalizeRoots(roots []string) ([]string, error) {
	var cleanRoots []string
	seen := map[string]bool{}
	for _, root := range roots {
		root = strings.TrimSpace(root)
		if root == "" {
			continue
		}
		abs, err := filepath.Abs(expandHome(root))
		if err != nil {
			return nil, fmt.Errorf("resolve skills root %q: %w", root, err)
		}
		resolved, err := filepath.EvalSymlinks(abs)
		if err != nil {
			return nil, fmt.Errorf("stat skills root %q: %w", abs, err)
		}
		info, err := os.Stat(resolved)
		if err != nil {
			return nil, fmt.Errorf("stat skills root %q: %w", resolved, err)
		}
		if !info.IsDir() {
			return nil, fmt.Errorf("skills root %q is not a directory", resolved)
		}
		if !seen[resolved] {
			seen[resolved] = true
			cleanRoots = append(cleanRoots, resolved)
		}
	}
	if len(cleanRoots) == 0 {
		return nil, errors.New("at least one skills directory is required")
	}
	return cleanRoots, nil
}

func statSignature(roots []string) (string, error) {
	h := sha256.New()
	for rootIndex, root := range roots {
		err := filepath.WalkDir(root, func(path string, d fs.DirEntry, walkErr error) error {
			if walkErr != nil {
				return walkErr
			}
			if d.IsDir() && path != root && shouldIgnoreDir(d.Name()) {
				return filepath.SkipDir
			}
			if d.Type()&os.ModeSymlink != 0 {
				rel, relErr := filepath.Rel(root, path)
				if relErr == nil {
					target, _ := os.Readlink(path)
					_, _ = fmt.Fprintf(h, "L\x00%d\x00%s\x00%s\n", rootIndex, filepath.ToSlash(rel), target)
				}
				if d.IsDir() {
					return filepath.SkipDir
				}
				return nil
			}
			if d.IsDir() {
				return nil
			}
			if shouldIgnoreResourceFile(d.Name()) || isBinaryResourceExt(d.Name()) {
				return nil
			}
			info, err := d.Info()
			if err != nil {
				return err
			}
			if !info.Mode().IsRegular() {
				return nil
			}
			rel, err := filepath.Rel(root, path)
			if err != nil {
				return err
			}
			_, _ = fmt.Fprintf(h, "%d\x00%s\x00%d\x00%d\n", rootIndex, filepath.ToSlash(rel), info.Size(), info.ModTime().UnixNano())
			return nil
		})
		if err != nil {
			return "", fmt.Errorf("fingerprint skills root %q: %w", root, err)
		}
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func parseSkill(root, path string, maxSkillBytes int64) (Skill, error) {
	rawBytes, err := readBoundedFileWithin(root, path, maxSkillBytes)
	if err != nil {
		return Skill{}, err
	}
	if bytes.IndexByte(rawBytes, 0) >= 0 || !utf8.Valid(rawBytes) {
		return Skill{}, fmt.Errorf("SKILL.md is not valid UTF-8 text")
	}
	raw := strings.TrimPrefix(string(rawBytes), "\uFEFF")
	raw = strings.ReplaceAll(raw, "\r\n", "\n")
	fmText, body, ok := splitFrontmatter(raw)
	if !ok {
		return Skill{}, fmt.Errorf("missing YAML frontmatter")
	}
	var fm frontmatter
	if err := yaml.Unmarshal([]byte(fmText), &fm); err != nil {
		return Skill{}, fmt.Errorf("parse frontmatter: %w", err)
	}
	name := strings.TrimSpace(fm.Name)
	if name == "" {
		name = filepath.Base(filepath.Dir(path))
	}
	if name == "" {
		return Skill{}, fmt.Errorf("skill name is empty")
	}
	description := strings.TrimSpace(fm.Description)
	if extra := strings.TrimSpace(fm.WhenToUse); extra != "" {
		if description != "" {
			description += " "
		}
		description += extra
	}
	var kw []string
	seenKW := map[string]bool{}
	for _, list := range [][]string{fm.Tags, fm.Keywords, fm.Metadata.Keywords} {
		for _, item := range list {
			item = strings.TrimSpace(item)
			if item != "" && !seenKW[strings.ToLower(item)] {
				seenKW[strings.ToLower(item)] = true
				kw = append(kw, item)
			}
		}
	}
	for _, extraCat := range []string{fm.Metadata.Category, fm.Metadata.Domain} {
		extraCat = strings.TrimSpace(extraCat)
		if extraCat != "" && !seenKW[strings.ToLower(extraCat)] {
			seenKW[strings.ToLower(extraCat)] = true
			kw = append(kw, extraCat)
		}
	}

	dir := filepath.Dir(path)
	resMax := DefaultMaxResourceBytes
	if maxSkillBytes > resMax {
		resMax = maxSkillBytes
	}
	allRes, defRes, resDirs, hiddenAssets, err := discoverResources(dir, path, resMax)
	if err != nil {
		return Skill{}, err
	}
	h := sha256.Sum256(rawBytes)
	return Skill{
		Name:             name,
		Description:      description,
		Summary:          CompactSummary(description),
		Keywords:         kw,
		Body:             strings.TrimSpace(body),
		Path:             path,
		Dir:              dir,
		Root:             root,
		Resources:        allRes,
		DefaultResources: defRes,
		ResourceDirs:     resDirs,
		HiddenAssets:     hiddenAssets,
		Fingerprint:      hex.EncodeToString(h[:]),
	}, nil
}

func splitFrontmatter(raw string) (string, string, bool) {
	firstNL := strings.IndexByte(raw, '\n')
	if firstNL < 0 {
		return "", "", false
	}
	if strings.TrimRight(raw[:firstNL], " \t") != "---" {
		return "", "", false
	}
	rest := raw[firstNL+1:]
	offset := 0
	for offset <= len(rest) {
		nl := strings.IndexByte(rest[offset:], '\n')
		var line string
		var after int
		if nl < 0 {
			line = rest[offset:]
			after = len(rest)
		} else {
			line = rest[offset : offset+nl]
			after = offset + nl + 1
		}
		if strings.TrimRight(line, " \t") == "---" {
			fmText := strings.TrimSuffix(rest[:offset], "\n")
			return fmText, rest[after:], true
		}
		if nl < 0 {
			break
		}
		offset = after
	}
	return "", "", false
}

func shouldIgnoreDir(name string) bool {
	switch name {
	case ".git", "__pycache__", "node_modules", ".venv", "venv",
		".pytest_cache", ".mypy_cache", ".ruff_cache", "_tools",
		".github", ".gitlab", ".claude", ".claude-plugin",
		".codex", ".codex-plugin", ".cursor", ".cursor-plugin",
		".agents", ".clusterfuzzlite", ".tox", ".nox",
		".next", ".turbo", ".cache", "coverage", "htmlcov",
		"dist", "build", "target":
		return true
	}
	return strings.HasSuffix(name, ".egg-info")
}

func shouldIgnoreResourceFile(name string) bool {
	switch name {
	case ".DS_Store", "Thumbs.db",
		"package-lock.json", "pnpm-lock.yaml", "yarn.lock",
		"bun.lock", "bun.lockb", "uv.lock", "poetry.lock",
		"Cargo.lock", "go.sum":
		return true
	}
	return strings.HasSuffix(name, ".pyc") ||
		strings.HasSuffix(name, ".pyo") ||
		strings.HasSuffix(name, ".tmp") ||
		strings.HasSuffix(name, ".bak")
}

func isBinaryResourceExt(name string) bool {
	switch strings.ToLower(filepath.Ext(name)) {
	case ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v",
		".wav", ".mp3", ".ogg", ".opus", ".flac", ".m4a", ".aac", ".aiff", ".mid", ".midi", ".sf2",
		".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".bmp", ".tiff", ".icns", ".psd", ".ai", ".exr", ".hdr", ".dds", ".ktx2",
		".ttf", ".otf", ".woff", ".woff2",
		".blend", ".blend1", ".fbx", ".glb", ".usdc", ".usdz", ".usd", ".ply", ".stl",
		".onnx", ".safetensors", ".gguf", ".tflite", ".pt", ".pth", ".npy", ".npz", ".parquet", ".pkl",
		".sqlite", ".sqlite3", ".db",
		".node", ".dylib", ".so", ".dll", ".exe", ".o", ".a", ".class", ".jar", ".whl", ".wasm",
		".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".zst", ".7z", ".rar", ".dmg", ".iso", ".bin":
		return true
	}
	return false
}

func isDefaultHiddenResource(relSlash string) bool {
	lower := strings.ToLower(relSlash)
	if strings.HasSuffix(lower, ".svg") {
		return true
	}
	first := lower
	if idx := strings.IndexByte(lower, '/'); idx >= 0 {
		first = lower[:idx]
	} else {
		// Top-level repo boilerplate files hidden from default listings unless requested
		switch lower {
		case ".gitignore", ".gitattributes", ".npmignore", ".editorconfig",
			"changelog.md", "contributing.md", "code_of_conduct.md", "security.md", "citation.cff":
			return true
		}
		if strings.HasPrefix(lower, "license") {
			return true
		}
		return false
	}
	switch first {
	case "assets", "demos", "fixtures", "tests", "evals", "benchmarks", "fuzz", "licenses":
		return true
	}
	return strings.Contains(lower, "/assets/")
}

func looksLikeTextFile(path string) bool {
	f, err := os.Open(path)
	if err != nil {
		return false
	}
	defer f.Close()
	var buf [512]byte
	n, err := f.Read(buf[:])
	if err != nil && !errors.Is(err, io.EOF) {
		return false
	}
	if n == 0 {
		return true
	}
	sample := buf[:n]
	if bytes.IndexByte(sample, 0) >= 0 {
		return false
	}
	// Trim trailing incomplete multi-byte rune at the 512-byte boundary before UTF-8 check
	for len(sample) > 0 && !utf8.Valid(sample) && len(sample) > n-4 {
		sample = sample[:len(sample)-1]
	}
	return utf8.Valid(sample)
}

func hasOwnSkillMD(dir string) bool {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return false
	}
	for _, e := range entries {
		if !e.IsDir() && strings.EqualFold(e.Name(), "SKILL.md") {
			return true
		}
	}
	return false
}

func discoverResources(dir, skillPath string, maxFileBytes int64) ([]string, []string, []string, int, error) {
	var allRes []string
	var defRes []string
	dirCounts := map[string]int{}
	hiddenAssets := 0

	err := filepath.WalkDir(dir, func(path string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		if d.IsDir() && path != dir {
			if shouldIgnoreDir(d.Name()) || hasOwnSkillMD(path) {
				return filepath.SkipDir
			}
		}
		if d.Type()&os.ModeSymlink != 0 {
			if d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		if d.IsDir() || path == skillPath {
			return nil
		}
		if shouldIgnoreResourceFile(d.Name()) || isBinaryResourceExt(d.Name()) {
			return nil
		}
		info, err := d.Info()
		if err != nil || !info.Mode().IsRegular() || info.Size() > maxFileBytes {
			return nil
		}
		if !looksLikeTextFile(path) {
			return nil
		}
		rel, err := filepath.Rel(dir, path)
		if err != nil {
			return nil
		}
		relSlash := filepath.ToSlash(rel)
		allRes = append(allRes, relSlash)
		if isDefaultHiddenResource(relSlash) {
			if strings.HasPrefix(strings.ToLower(relSlash), "assets/") || strings.Contains(strings.ToLower(relSlash), "/assets/") {
				hiddenAssets++
			}
			return nil
		}
		defRes = append(defRes, relSlash)
		bucket := "."
		if idx := strings.IndexByte(relSlash, '/'); idx >= 0 {
			bucket = relSlash[:idx]
		}
		dirCounts[bucket]++
		return nil
	})
	if err != nil {
		return nil, nil, nil, 0, err
	}
	sort.Strings(allRes)
	sort.Strings(defRes)

	type bucketItem struct {
		name  string
		count int
	}
	buckets := make([]bucketItem, 0, len(dirCounts))
	for k, c := range dirCounts {
		buckets = append(buckets, bucketItem{name: k, count: c})
	}
	sort.Slice(buckets, func(i, j int) bool {
		if buckets[i].count == buckets[j].count {
			return buckets[i].name < buckets[j].name
		}
		return buckets[i].count > buckets[j].count
	})
	resDirs := make([]string, 0, minInt(len(buckets), 8))
	for i := 0; i < len(buckets) && i < 8; i++ {
		resDirs = append(resDirs, fmt.Sprintf("%s (%d)", buckets[i].name, buckets[i].count))
	}
	return allRes, defRes, resDirs, hiddenAssets, nil
}

func minInt(a, b int) int {
	if a < b {
		return a
	}
	return b
}

// FilterSkillResources returns a bounded slice of resource paths for read_skill(include_resources=true).
// Excludes assets/* and default-hidden boilerplate unless prefix explicitly targets them.
func (s Skill) FilterSkillResources(prefix string, limit int) ([]string, int, bool) {
	if limit <= 0 {
		limit = DefaultListedResources
	}
	if limit > HardMaxListedResources {
		limit = HardMaxListedResources
	}
	cleanPrefix := strings.Trim(filepath.ToSlash(strings.TrimSpace(prefix)), "/")
	source := s.DefaultResources
	if cleanPrefix != "" && isExplicitHiddenPrefix(cleanPrefix) {
		source = s.Resources
	}
	var matched []string
	for _, r := range source {
		if cleanPrefix == "" || cleanPrefix == "." || r == cleanPrefix || strings.HasPrefix(r, cleanPrefix+"/") {
			matched = append(matched, r)
		}
	}
	total := len(matched)
	truncated := false
	if len(matched) > limit {
		matched = matched[:limit]
		truncated = true
	}
	return matched, total, truncated
}

func isExplicitHiddenPrefix(cleanPrefix string) bool {
	lower := strings.ToLower(cleanPrefix)
	first := lower
	if idx := strings.IndexByte(lower, '/'); idx >= 0 {
		first = lower[:idx]
	}
	switch first {
	case "assets", "demos", "fixtures", "tests", "evals", "benchmarks", "fuzz", "licenses":
		return true
	}
	return strings.Contains(lower, "/assets") || strings.HasSuffix(lower, ".svg")
}

// ReadResource preserves backwards-compatible full-file bounded reading for existing Go callers/tests.
func (s *Snapshot) ReadResource(skillName, resource string, maxFileBytes int64) ([]byte, error) {
	skill, ok := s.Skills[skillName]
	if !ok {
		return nil, fmt.Errorf("unknown skill %q", skillName)
	}
	resource = filepath.FromSlash(strings.TrimSpace(resource))
	if resource == "" || filepath.IsAbs(resource) {
		return nil, fmt.Errorf("resource path must be relative")
	}
	clean := filepath.Clean(resource)
	if clean == "." || clean == ".." || strings.HasPrefix(clean, ".."+string(filepath.Separator)) {
		return nil, fmt.Errorf("resource path escapes skill directory")
	}
	allowed := false
	for _, candidate := range skill.Resources {
		if filepath.Clean(filepath.FromSlash(candidate)) == clean {
			allowed = true
			break
		}
	}
	if !allowed {
		return nil, fmt.Errorf("resource %q is not declared by the discovered skill", resource)
	}
	path := filepath.Join(skill.Dir, clean)
	content, err := readBoundedFileWithin(skill.Dir, path, maxFileBytes)
	if err != nil {
		return nil, err
	}
	if bytes.IndexByte(content, 0) >= 0 || !utf8.Valid(content) {
		return nil, fmt.Errorf("resource is not valid UTF-8 text")
	}
	return content, nil
}

// ReadResourcePaged provides Progressive Disclosure directory listing, unique basename resolution,
// and streaming line-range + UTF-8-safe byte-capped reading.
func (s *Snapshot) ReadResourcePaged(skillName string, q ResourceQuery) (PagedResource, error) {
	skill, ok := s.Skills[skillName]
	if !ok {
		return PagedResource{}, fmt.Errorf("unknown skill %q", skillName)
	}
	rawReq := strings.TrimSpace(q.Path)
	slashReq := strings.ReplaceAll(rawReq, "\\", "/")

	// 1. Root directory listing ("", ".", "/")
	if slashReq == "" || slashReq == "." || slashReq == "./" || slashReq == "/" {
		return paginateDirEntries(".", skill.DefaultResources, q.Limit, q.Offset), nil
	}
	if strings.HasPrefix(slashReq, "/") {
		return PagedResource{}, fmt.Errorf("resource path must be relative")
	}
	wantsDir := strings.HasSuffix(slashReq, "/")
	cleanSlash := filepath.ToSlash(filepath.Clean(filepath.FromSlash(slashReq)))
	if cleanSlash == ".." || strings.HasPrefix(cleanSlash, "../") {
		return PagedResource{}, fmt.Errorf("resource path escapes skill directory")
	}

	// 2. Exact file match in full allowlist (unless caller explicitly put trailing '/')
	exactMatch := ""
	if !wantsDir {
		for _, candidate := range skill.Resources {
			if candidate == cleanSlash {
				exactMatch = candidate
				break
			}
		}
	}

	// 3. Directory prefix listing (either trailing '/' or matches a known directory prefix in Resources)
	if exactMatch == "" {
		source := skill.DefaultResources
		if isExplicitHiddenPrefix(cleanSlash) {
			source = skill.Resources
		}
		var dirMatches []string
		prefix := cleanSlash + "/"
		for _, candidate := range source {
			if strings.HasPrefix(candidate, prefix) {
				dirMatches = append(dirMatches, candidate)
			}
		}
		// If default-hidden (e.g. only assets/ had files under that subdir), fall back to full Resources
		if len(dirMatches) == 0 && len(source) != len(skill.Resources) {
			for _, candidate := range skill.Resources {
				if strings.HasPrefix(candidate, prefix) {
					dirMatches = append(dirMatches, candidate)
				}
			}
		}
		if len(dirMatches) > 0 {
			return paginateDirEntries(cleanSlash+"/", dirMatches, q.Limit, q.Offset), nil
		}
		if wantsDir {
			return PagedResource{}, fmt.Errorf("directory %q has no discovered text resources in skill %q", rawReq, skillName)
		}
	}

	// 4. Unambiguous basename auto-resolution (when agent passes bare filename like "STYLE_BIBLE.md")
	if exactMatch == "" && !strings.Contains(cleanSlash, "/") {
		var nonAssetMatches []string
		for _, candidate := range skill.DefaultResources {
			if filepath.Base(candidate) == cleanSlash {
				nonAssetMatches = append(nonAssetMatches, candidate)
			}
		}
		if len(nonAssetMatches) == 1 {
			exactMatch = nonAssetMatches[0]
		} else if len(nonAssetMatches) > 1 {
			shown := nonAssetMatches
			if len(shown) > 8 {
				shown = shown[:8]
			}
			return PagedResource{}, fmt.Errorf("ambiguous resource %q; specify one of: %s", rawReq, strings.Join(shown, ", "))
		} else {
			var allMatches []string
			for _, candidate := range skill.Resources {
				if filepath.Base(candidate) == cleanSlash {
					allMatches = append(allMatches, candidate)
				}
			}
			if len(allMatches) == 1 {
				exactMatch = allMatches[0]
			} else if len(allMatches) > 1 {
				shown := allMatches
				if len(shown) > 8 {
					shown = shown[:8]
				}
				return PagedResource{}, fmt.Errorf("ambiguous resource %q; specify one of: %s", rawReq, strings.Join(shown, ", "))
			}
		}
	}

	if exactMatch == "" {
		return PagedResource{}, fmt.Errorf("resource %q is not declared by skill %q (pass path=\".\" to list resources)", rawReq, skillName)
	}

	// 5. Validate line-range parameters
	if q.StartLine < 0 || q.EndLine < 0 || q.MaxLines < 0 {
		return PagedResource{}, fmt.Errorf("line numbers must be non-negative")
	}
	startLine := q.StartLine
	if startLine == 0 {
		startLine = 1
	}
	if q.EndLine > 0 && q.EndLine < startLine {
		return PagedResource{}, fmt.Errorf("end_line (%d) must be >= start_line (%d)", q.EndLine, startLine)
	}
	windowLines := q.MaxLines
	if windowLines <= 0 {
		if q.EndLine > 0 {
			windowLines = q.EndLine - startLine + 1
		} else {
			windowLines = DefaultReadResourceLines
		}
	}
	if windowLines > HardMaxReadResourceLines {
		windowLines = HardMaxReadResourceLines
	}
	targetEndLine := startLine + windowLines - 1
	if q.EndLine > 0 && q.EndLine < targetEndLine {
		targetEndLine = q.EndLine
	}

	fullPath := filepath.Join(skill.Dir, filepath.FromSlash(exactMatch))
	return streamBoundedLinesWithin(skill.Dir, fullPath, exactMatch, startLine, targetEndLine)
}

func paginateDirEntries(dirPath string, matches []string, limit, offset int) PagedResource {
	if limit <= 0 {
		limit = DefaultListedResources
	}
	if limit > HardMaxListedResources {
		limit = HardMaxListedResources
	}
	if offset < 0 {
		offset = 0
	}
	total := len(matches)
	if offset >= total {
		return PagedResource{
			Path:       dirPath,
			IsDir:      true,
			Entries:    []string{},
			TotalCount: total,
			Offset:     offset,
		}
	}
	end := offset + limit
	truncated := false
	if end > total {
		end = total
	} else if end < total {
		truncated = true
	}
	return PagedResource{
		Path:       dirPath,
		IsDir:      true,
		Entries:    matches[offset:end],
		TotalCount: total,
		Offset:     offset,
		Truncated:  truncated,
	}
}

func openVerifiedRegularFileWithin(base, path string) (*os.File, os.FileInfo, error) {
	// Pre-open Lstat check prevents blocking indefinitely on a swapped named FIFO pipe.
	linfo, err := os.Lstat(path)
	if err != nil {
		return nil, nil, err
	}
	if !linfo.Mode().IsRegular() {
		return nil, nil, fmt.Errorf("file is not regular")
	}
	resolvedBase, err := filepath.EvalSymlinks(base)
	if err != nil {
		return nil, nil, err
	}
	resolvedBefore, err := filepath.EvalSymlinks(path)
	if err != nil {
		return nil, nil, err
	}
	if !pathWithin(resolvedBase, resolvedBefore) {
		return nil, nil, fmt.Errorf("file path escapes allowed directory")
	}

	file, err := os.Open(path)
	if err != nil {
		return nil, nil, err
	}
	openedInfo, err := file.Stat()
	if err != nil {
		_ = file.Close()
		return nil, nil, err
	}
	if !openedInfo.Mode().IsRegular() {
		_ = file.Close()
		return nil, nil, fmt.Errorf("file is not regular")
	}

	resolvedBaseAfter, err := filepath.EvalSymlinks(base)
	if err != nil {
		_ = file.Close()
		return nil, nil, err
	}
	resolvedAfter, err := filepath.EvalSymlinks(path)
	if err != nil {
		_ = file.Close()
		return nil, nil, err
	}
	if resolvedBaseAfter != resolvedBase || !pathWithin(resolvedBaseAfter, resolvedAfter) {
		_ = file.Close()
		return nil, nil, fmt.Errorf("file path changed while opening")
	}
	currentInfo, err := os.Stat(resolvedAfter)
	if err != nil {
		_ = file.Close()
		return nil, nil, err
	}
	if !os.SameFile(openedInfo, currentInfo) {
		_ = file.Close()
		return nil, nil, fmt.Errorf("file changed while opening")
	}
	return file, openedInfo, nil
}

func streamBoundedLinesWithin(base, path, canonicalRel string, startLine, targetEndLine int) (PagedResource, error) {
	file, info, err := openVerifiedRegularFileWithin(base, path)
	if err != nil {
		return PagedResource{}, err
	}
	defer file.Close()

	if info.Size() > DefaultMaxResourceBytes {
		return PagedResource{}, fmt.Errorf("file exceeds %d byte limit", DefaultMaxResourceBytes)
	}

	reader := bufio.NewReaderSize(io.LimitReader(file, DefaultMaxResourceBytes+1), 32*1024)
	var out strings.Builder
	lineNum := 0
	actualEnd := 0
	byteTruncated := false

	for {
		chunk, readErr := reader.ReadBytes('\n')
		if len(chunk) > 0 {
			if bytes.IndexByte(chunk, 0) >= 0 || !utf8.Valid(chunk) {
				return PagedResource{}, fmt.Errorf("resource is not valid UTF-8 text")
			}
			lineNum++
			if lineNum >= startLine && lineNum <= targetEndLine && !byteTruncated {
				lineStr := strings.TrimSuffix(string(chunk), "\n")
				lineStr = strings.TrimSuffix(lineStr, "\r")
				prefix := ""
				if out.Len() > 0 {
					prefix = "\n"
				}
				rem := HardMaxReadResourceBytes - out.Len() - len(prefix)
				if rem <= 0 {
					byteTruncated = true
				} else if len(lineStr) > rem {
					out.WriteString(prefix)
					out.WriteString(truncateUTF8StringBytes(lineStr, rem))
					actualEnd = lineNum
					byteTruncated = true
				} else {
					out.WriteString(prefix)
					out.WriteString(lineStr)
					actualEnd = lineNum
				}
			}
		}
		if errors.Is(readErr, io.EOF) {
			break
		}
		if readErr != nil {
			return PagedResource{}, readErr
		}
	}

	truncated := byteTruncated || (lineNum > targetEndLine)
	nextLine := 0
	if truncated && actualEnd > 0 && actualEnd < lineNum {
		nextLine = actualEnd + 1
	} else if byteTruncated && actualEnd == lineNum {
		nextLine = actualEnd
	}
	if actualEnd == 0 && lineNum > 0 && startLine <= lineNum {
		actualEnd = startLine
	}

	return PagedResource{
		Path:       canonicalRel,
		Content:    out.String(),
		StartLine:  startLine,
		EndLine:    actualEnd,
		TotalLines: lineNum,
		Truncated:  truncated,
		NextLine:   nextLine,
	}, nil
}

func truncateUTF8StringBytes(s string, maxBytes int) string {
	if maxBytes <= 0 || len(s) == 0 {
		return ""
	}
	if len(s) <= maxBytes {
		return s
	}
	cut := maxBytes
	for cut > 0 && !utf8.RuneStart(s[cut]) {
		cut--
	}
	return s[:cut]
}

// readBoundedFileWithin opens one regular file beneath base, verifies containment/identity,
// and reads at most maxFileBytes+1 bytes.
func readBoundedFileWithin(base, path string, maxFileBytes int64) ([]byte, error) {
	if maxFileBytes <= 0 {
		maxFileBytes = DefaultMaxFileBytes
	}
	file, _, err := openVerifiedRegularFileWithin(base, path)
	if err != nil {
		return nil, err
	}
	defer file.Close()

	limit := maxFileBytes + 1
	if limit <= 0 {
		limit = maxFileBytes
	}
	content, err := io.ReadAll(io.LimitReader(file, limit))
	if err != nil {
		return nil, err
	}
	if int64(len(content)) > maxFileBytes {
		return nil, fmt.Errorf("file exceeds %d byte limit", maxFileBytes)
	}
	return content, nil
}

func pathWithin(base, target string) bool {
	rel, err := filepath.Rel(base, target)
	if err != nil || filepath.IsAbs(rel) {
		return false
	}
	return rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))
}

func signature(s *Snapshot) string {
	h := sha256.New()
	for _, name := range s.Names {
		skill := s.Skills[name]
		_, _ = fmt.Fprintf(h, "%s\x00%s\x00%s\n", name, skill.Path, skill.Fingerprint)
	}
	return hex.EncodeToString(h.Sum(nil))
}

func expandHome(path string) string {
	if path == "~" || strings.HasPrefix(path, "~/") || strings.HasPrefix(path, "~\\") {
		if home, err := os.UserHomeDir(); err == nil {
			if path == "~" {
				return home
			}
			return filepath.Join(home, path[2:])
		}
	}
	return path
}
