package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"
)

const (
	installSkillTimeout     = 2 * time.Minute
	removeSkillTimeout      = 1 * time.Minute
	checkUpdatesTimeout     = 2 * time.Minute
	updateCheckDueThreshold = 7 * 24 * time.Hour
	maxSubprocessBytes      = 1 << 20 // 1 MiB cap per stream
)

var (
	validSkillNameRe        = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)
	validGHSegmentRe        = regexp.MustCompile(`^[A-Za-z0-9_.-]+$`)
	validGHBranchRe         = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$`)
	protectedSystemDirNames = map[string]bool{
		".system":       true,
		"_system":       true,
		"__system__":    true,
		"builtin":       true,
		"builtins":      true,
		"system-skills": true,
	}
)

type limitedBuffer struct {
	buf       bytes.Buffer
	limit     int
	truncated bool
}

func (l *limitedBuffer) Write(p []byte) (int, error) {
	origLen := len(p)
	remaining := l.limit - l.buf.Len()
	if remaining <= 0 {
		l.truncated = true
		return origLen, nil
	}
	if len(p) > remaining {
		p = p[:remaining]
		l.truncated = true
	}
	_, _ = l.buf.Write(p)
	return origLen, nil
}

func (l *limitedBuffer) String() string {
	return l.buf.String()
}

// ResolveSkillctl locates the skillctl CLI next to the running skillrouter binary,
// in PATH, or in ~/.local/bin. An explicit command override (for tests) or
// SKILLROUTER_SKILLCTL takes precedence.
func ResolveSkillctl(explicit []string) ([]string, error) {
	if len(explicit) > 0 {
		return append([]string(nil), explicit...), nil
	}
	if envPath := strings.TrimSpace(os.Getenv("SKILLROUTER_SKILLCTL")); envPath != "" {
		return wrapSkillctlCommand(envPath)
	}

	var candidates []string
	if exe, err := os.Executable(); err == nil {
		if resolved, rerr := filepath.EvalSymlinks(exe); rerr == nil {
			exe = resolved
		}
		exeDir := filepath.Dir(exe)
		if runtime.GOOS == "windows" {
			candidates = append(candidates,
				filepath.Join(exeDir, "skillctl.pyz"),
				filepath.Join(exeDir, "skillctl.cmd"),
				filepath.Join(exeDir, "skillctl"),
				filepath.Join(exeDir, "skillctl.py"),
			)
		} else {
			candidates = append(candidates,
				filepath.Join(exeDir, "skillctl"),
				filepath.Join(exeDir, "skillctl.pyz"),
				filepath.Join(exeDir, "skillctl.py"),
			)
		}
	}
	lookNames := []string{"skillctl", "skillctl.pyz"}
	if runtime.GOOS == "windows" {
		lookNames = []string{"skillctl.pyz", "skillctl.cmd", "skillctl"}
	}
	for _, name := range lookNames {
		if found, err := exec.LookPath(name); err == nil {
			candidates = append(candidates, found)
		}
	}
	if runtime.GOOS == "windows" {
		if localAppData := strings.TrimSpace(os.Getenv("LOCALAPPDATA")); localAppData != "" {
			winBinDir := filepath.Join(localAppData, "skillrouter", "bin")
			candidates = append(candidates,
				filepath.Join(winBinDir, "skillctl.pyz"),
				filepath.Join(winBinDir, "skillctl.cmd"),
				filepath.Join(winBinDir, "skillctl"),
			)
		}
	}
	if home, err := os.UserHomeDir(); err == nil && home != "" {
		binDir := filepath.Join(home, ".local", "bin")
		if runtime.GOOS == "windows" {
			candidates = append(candidates,
				filepath.Join(binDir, "skillctl.pyz"),
				filepath.Join(binDir, "skillctl.cmd"),
				filepath.Join(binDir, "skillctl"),
			)
		} else {
			candidates = append(candidates,
				filepath.Join(binDir, "skillctl"),
				filepath.Join(binDir, "skillctl.pyz"),
			)
		}
	}

	for _, cand := range candidates {
		info, err := os.Stat(cand)
		if err != nil || info.IsDir() {
			continue
		}
		return wrapSkillctlCommand(cand)
	}
	return nil, errors.New("skillctl CLI not found alongside skillrouter, in PATH, or in ~/.local/bin (install via ./install.sh)")
}

func wrapSkillctlCommand(path string) ([]string, error) {
	info, err := os.Stat(path)
	if err != nil {
		return nil, fmt.Errorf("skillctl not accessible at %s: %w", path, err)
	}
	if info.IsDir() {
		return nil, fmt.Errorf("skillctl path is a directory: %s", path)
	}
	lower := strings.ToLower(path)
	if strings.HasSuffix(lower, ".cmd") || strings.HasSuffix(lower, ".bat") {
		siblingPyz := filepath.Join(filepath.Dir(path), "skillctl.pyz")
		if pyzInfo, serr := os.Stat(siblingPyz); serr == nil && !pyzInfo.IsDir() {
			if pyCmd, perr := findPythonCommand(); perr == nil {
				return append(pyCmd, "-B", siblingPyz), nil
			}
		}
		if runtime.GOOS == "windows" {
			return []string{"cmd.exe", "/c", path}, nil
		}
	}
	needsPython := runtime.GOOS == "windows" || strings.HasSuffix(lower, ".py") || strings.HasSuffix(lower, ".pyz") || (info.Mode()&0o111 == 0)
	if !needsPython {
		return []string{path}, nil
	}
	pyCmd, err := findPythonCommand()
	if err != nil {
		return nil, err
	}
	return append(pyCmd, "-B", path), nil
}

func isWindowsAppsStub(p string) bool {
	if runtime.GOOS != "windows" {
		return false
	}
	return strings.Contains(strings.ToLower(p), `\microsoft\windowsapps\`)
}

func findPythonCommand() ([]string, error) {
	if runtime.GOOS == "windows" {
		if p, err := exec.LookPath("python"); err == nil && !isWindowsAppsStub(p) {
			return []string{p}, nil
		}
		if p, err := exec.LookPath("py"); err == nil && !isWindowsAppsStub(p) {
			return []string{p, "-3"}, nil
		}
		if p, err := exec.LookPath("python3"); err == nil && !isWindowsAppsStub(p) {
			return []string{p}, nil
		}
		return nil, errors.New("python3 is required to run skillctl")
	}
	pyBin, err := findPythonBinary()
	if err != nil {
		return nil, err
	}
	return []string{pyBin}, nil
}

func findPythonBinary() (string, error) {
	names := []string{"python3", "python"}
	if runtime.GOOS == "windows" {
		names = []string{"python", "python3"}
	}
	for _, name := range names {
		if p, err := exec.LookPath(name); err == nil && !isWindowsAppsStub(p) {
			return p, nil
		}
	}
	return "", errors.New("python3 is required to run skillctl")
}

func runSkillctl(ctx context.Context, cmdPrefix []string, args []string) (string, string, error) {
	if len(cmdPrefix) == 0 {
		return "", "", errors.New("empty skillctl command")
	}
	fullArgs := make([]string, 0, len(cmdPrefix)-1+len(args))
	fullArgs = append(fullArgs, cmdPrefix[1:]...)
	fullArgs = append(fullArgs, args...)

	cmd := exec.CommandContext(ctx, cmdPrefix[0], fullArgs...)
	stdout := &limitedBuffer{limit: maxSubprocessBytes}
	stderr := &limitedBuffer{limit: maxSubprocessBytes}
	cmd.Stdout = stdout
	cmd.Stderr = stderr

	err := cmd.Run()
	return stdout.String(), stderr.String(), err
}

func containsControlOrNul(s string) bool {
	for _, r := range s {
		if r < 0x20 || r == 0x7f {
			return true
		}
	}
	return false
}

func hasPathTraversalSegment(raw string) bool {
	normalized := strings.ReplaceAll(raw, "\\", "/")
	for _, seg := range strings.Split(normalized, "/") {
		if seg == ".." {
			return true
		}
	}
	return false
}

func validateInstallName(raw string) (string, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return "", nil
	}
	if containsControlOrNul(trimmed) {
		return "", errors.New("name contains invalid control characters")
	}
	if strings.Contains(trimmed, "/") || strings.Contains(trimmed, "\\") || strings.Contains(trimmed, "..") {
		return "", fmt.Errorf("invalid skill name %q: path separators and '..' are not allowed", trimmed)
	}
	if strings.HasPrefix(trimmed, "-") || strings.HasPrefix(trimmed, "_") || strings.HasPrefix(trimmed, ".") {
		return "", fmt.Errorf("invalid skill name %q: must start with an alphanumeric character", trimmed)
	}
	if !validSkillNameRe.MatchString(trimmed) {
		return "", fmt.Errorf("invalid skill name %q: only letters, digits, '.', '_', '-' are allowed", trimmed)
	}
	return trimmed, nil
}

func validateOnConflict(raw string) (string, error) {
	trimmed := strings.ToLower(strings.TrimSpace(raw))
	if trimmed == "" {
		return "skip", nil
	}
	if trimmed != "skip" && trimmed != "rename" {
		return "", fmt.Errorf("invalid on_conflict %q: must be 'skip' or 'rename'", raw)
	}
	return trimmed, nil
}

// validateInstallSource ensures source is either a safe HTTPS GitHub repo/tree/blob URL
// (or owner/repo shorthand) or an existing local directory without path traversal or escaping symlinks.
// GitHub /blob/<branch>/<subpath>/SKILL.md (or /blob/<branch>/<subpath>) URLs are safely normalized
// to their corresponding /tree/<branch>[/<subpath>] directory URL.
func validateInstallSource(raw string) (string, bool, error) {
	src := strings.TrimSpace(raw)
	if src == "" {
		return "", false, errors.New("source is required")
	}
	if containsControlOrNul(src) {
		return "", false, errors.New("source contains invalid control characters")
	}
	if strings.HasPrefix(src, "-") {
		return "", false, errors.New("source must not start with '-'")
	}
	lower := strings.ToLower(src)
	if strings.HasPrefix(lower, "ext::") {
		return "", false, errors.New("unsupported git remote helper scheme in source")
	}

	// URL form: only allow HTTPS github.com repo/tree/blob URLs
	if strings.Contains(src, "://") {
		parsed, err := url.Parse(src)
		if err != nil {
			return "", false, fmt.Errorf("invalid source URL: %w", err)
		}
		if strings.ToLower(parsed.Scheme) != "https" {
			return "", false, fmt.Errorf("unsupported URL scheme %q: only https://github.com URLs or local directory paths are allowed", parsed.Scheme)
		}
		if strings.ToLower(parsed.Host) != "github.com" {
			return "", false, fmt.Errorf("unsupported host %q: only github.com URLs or local directory paths are allowed", parsed.Host)
		}
		if parsed.User != nil || parsed.RawQuery != "" || parsed.Fragment != "" {
			return "", false, errors.New("GitHub URL must not contain credentials, query parameters, or fragments")
		}
		if hasPathTraversalSegment(parsed.Path) || (parsed.RawPath != "" && hasPathTraversalSegment(parsed.RawPath)) || strings.Contains(parsed.Path, "\\") {
			return "", false, errors.New("path traversal is not allowed in GitHub URL subpath")
		}
		cleanParts := strings.Split(strings.Trim(parsed.Path, "/"), "/")
		if len(cleanParts) < 2 {
			return "", false, errors.New("GitHub URL must include owner and repository")
		}
		owner := cleanParts[0]
		repo := strings.TrimSuffix(cleanParts[1], ".git")
		if !isSafeGHSegment(owner) || !isSafeGHSegment(repo) {
			return "", false, errors.New("invalid GitHub owner or repository name")
		}
		if len(cleanParts) > 2 {
			kind := cleanParts[2]
			if (kind != "tree" && kind != "blob") || len(cleanParts) < 4 {
				return "", false, errors.New("GitHub URL path must be a repository root, /tree/<branch>[/<subpath>], or /blob/<branch>[/<subpath>]")
			}
			branch := cleanParts[3]
			if !validGHBranchRe.MatchString(branch) || hasPathTraversalSegment(branch) {
				return "", false, fmt.Errorf("invalid branch name %q in GitHub URL", branch)
			}
			subParts := cleanParts[4:]
			for _, seg := range subParts {
				if seg == "" || seg == "." || seg == ".." || strings.Contains(seg, "\\") {
					return "", false, errors.New("path traversal is not allowed in GitHub URL subpath")
				}
			}
			if kind == "blob" {
				if len(subParts) > 0 && strings.EqualFold(subParts[len(subParts)-1], "SKILL.md") {
					subParts = subParts[:len(subParts)-1]
				}
				if len(subParts) == 0 {
					return fmt.Sprintf("https://github.com/%s/%s/tree/%s", owner, repo, branch), false, nil
				}
				return fmt.Sprintf("https://github.com/%s/%s/tree/%s/%s", owner, repo, branch, strings.Join(subParts, "/")), false, nil
			}
		}
		return src, false, nil
	}

	// Reject explicit ssh/scp-like remote forms (git@...)
	if strings.HasPrefix(lower, "git@") {
		return "", false, errors.New("SSH git URLs are not supported; use an https://github.com URL or local directory path")
	}

	// Reject path traversal in any non-URL input before filesystem resolution
	if hasPathTraversalSegment(src) {
		return "", false, errors.New("path traversal ('..') is not allowed in source")
	}

	// Unified keyword to collect skills from native agent folders (copy-only; originals untouched)
	if lower == "agents" {
		return "agents", false, nil
	}

	// Local path detection (absolute, ~/, ./, or existing path on disk)
	expanded := src
	if strings.HasPrefix(src, "~/") || src == "~" {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", false, fmt.Errorf("resolve home directory: %w", err)
		}
		if src == "~" {
			expanded = home
		} else {
			expanded = filepath.Join(home, src[2:])
		}
	}

	isExplicitLocal := filepath.IsAbs(expanded) || strings.HasPrefix(src, "~") || strings.HasPrefix(src, "./") || strings.HasPrefix(src, ".\\") || strings.Contains(src, "\\")
	if info, err := os.Lstat(expanded); err == nil {
		if info.Mode()&os.ModeSymlink != 0 {
			return "", false, errors.New("symlinked local source directory is not allowed")
		}
		targetDir := expanded
		if !info.IsDir() {
			if !strings.EqualFold(filepath.Base(expanded), "SKILL.md") {
				return "", false, errors.New("local source must be a directory containing SKILL.md or a SKILL.md file")
			}
			parent := filepath.Dir(expanded)
			pinfo, perr := os.Lstat(parent)
			if perr != nil {
				return "", false, fmt.Errorf("stat parent directory of SKILL.md: %w", perr)
			}
			if pinfo.Mode()&os.ModeSymlink != 0 || !pinfo.IsDir() {
				return "", false, errors.New("symlinked local source directory is not allowed")
			}
			targetDir = parent
		}
		absPath, err := filepath.Abs(targetDir)
		if err != nil {
			return "", false, fmt.Errorf("resolve local source: %w", err)
		}
		if err := validateLocalCandidateTree(absPath); err != nil {
			return "", false, err
		}
		return absPath, true, nil
	} else if isExplicitLocal {
		return "", false, fmt.Errorf("local source directory not found: %s", src)
	}

	// GitHub owner/repo[@skill] or owner/repo/subpath shorthand
	repoPart := src
	if strings.Contains(src, "@") {
		parts := strings.SplitN(src, "@", 2)
		repoPart = parts[0]
		skillHint := parts[1]
		if skillHint == "" || strings.Contains(skillHint, "/") || strings.Contains(skillHint, "\\") || strings.HasPrefix(skillHint, "-") || hasPathTraversalSegment(skillHint) {
			return "", false, fmt.Errorf("invalid skill selector %q in source", skillHint)
		}
	}
	segs := strings.Split(strings.Trim(repoPart, "/"), "/")
	if len(segs) < 2 || !isSafeGHSegment(segs[0]) || !isSafeGHSegment(strings.TrimSuffix(segs[1], ".git")) {
		return "", false, fmt.Errorf("unsupported source %q: provide an https://github.com URL, owner/repo, or an existing local directory", src)
	}
	for _, seg := range segs[2:] {
		if seg == "" || seg == "." || seg == ".." || strings.HasPrefix(seg, "-") {
			return "", false, fmt.Errorf("invalid subpath segment %q in source", seg)
		}
	}
	return src, false, nil
}

func isSafeGHSegment(s string) bool {
	return s != "" && s != "." && s != ".." && !strings.HasPrefix(s, "-") && validGHSegmentRe.MatchString(s)
}

func validateLocalCandidateTree(root string) error {
	resolvedRoot, err := filepath.EvalSymlinks(root)
	if err != nil {
		return fmt.Errorf("resolve local source: %w", err)
	}
	var walk func(dir string) error
	walk = func(dir string) error {
		entries, err := os.ReadDir(dir)
		if err != nil {
			return err
		}
		for _, entry := range entries {
			name := entry.Name()
			if name == ".git" || name == "__pycache__" || name == "node_modules" {
				continue
			}
			full := filepath.Join(dir, name)
			info, err := os.Lstat(full)
			if err != nil {
				return err
			}
			if info.Mode()&os.ModeSymlink != 0 {
				if strings.EqualFold(name, "SKILL.md") {
					return fmt.Errorf("symlinked SKILL.md is not allowed in %s", dir)
				}
				target, err := filepath.EvalSymlinks(full)
				if err != nil {
					return fmt.Errorf("broken symlink inside candidate skill: %s", name)
				}
				if !isWithinDir(resolvedRoot, target) {
					return fmt.Errorf("external symlink escaping skill directory is prohibited: %s", name)
				}
				continue
			}
			if info.IsDir() {
				if err := walk(full); err != nil {
					return err
				}
			}
		}
		return nil
	}
	return walk(resolvedRoot)
}

func isWithinDir(base, candidate string) bool {
	rel, err := filepath.Rel(base, candidate)
	if err != nil {
		return false
	}
	if rel == "." {
		return true
	}
	return rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))
}

type skillctlAddReport struct {
	Status      string                `json:"status"`
	DryRun      bool                  `json:"dry_run"`
	OnConflict  string                `json:"on_conflict"`
	LibraryRoot string                `json:"library_root"`
	Installed   []installedSkillEntry `json:"installed"`
	Skipped     []skippedSkillEntry   `json:"skipped"`
}

func parseSkillctlAddJSON(raw string) (skillctlAddReport, error) {
	var rep skillctlAddReport
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return rep, errors.New("empty JSON output from skillctl add")
	}
	if err := json.Unmarshal([]byte(trimmed), &rep); err != nil {
		return rep, fmt.Errorf("parse skillctl add output: %w", err)
	}
	return rep, nil
}

func validateCheckUpdatesNames(names []string) ([]string, error) {
	if len(names) == 0 {
		return nil, nil
	}
	seen := make(map[string]struct{}, len(names))
	validated := make([]string, 0, len(names))
	for _, raw := range names {
		if strings.TrimSpace(raw) == "" {
			return nil, errors.New("skill name in names must not be empty")
		}
		clean, err := validateInstallName(raw)
		if err != nil {
			return nil, err
		}
		if _, dup := seen[clean]; dup {
			continue
		}
		seen[clean] = struct{}{}
		validated = append(validated, clean)
	}
	return validated, nil
}

func parseSkillctlCheckUpdatesJSON(raw string) (checkUpdatesOutput, error) {
	var rep checkUpdatesOutput
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return rep, errors.New("empty JSON output from skillctl check-updates")
	}
	if err := json.Unmarshal([]byte(trimmed), &rep); err != nil {
		return rep, fmt.Errorf("parse skillctl check-updates output: %w", err)
	}
	if rep.Status == "" {
		return rep, errors.New("unexpected JSON output from skillctl check-updates: missing status")
	}
	return rep, nil
}

func compactCheckUpdatesReport(rep checkUpdatesOutput, includeUpToDate bool) checkUpdatesOutput {
	if len(rep.Updates) == 0 {
		rep.Updates = nil
	} else {
		for i := range rep.Updates {
			u := &rep.Updates[i]
			if u.Path == u.Name {
				u.Path = ""
			}
			if u.Source == u.RepoURL {
				u.Source = ""
			}
			if u.HistoryStatus == "ok" {
				u.HistoryStatus = ""
			}
			if !u.SkillMDChanged && (u.SkillMDDiffStats == nil || (u.SkillMDDiffStats.Added == 0 && u.SkillMDDiffStats.Removed == 0)) {
				u.SkillMDDiffStats = nil
			}
			for j := range u.Commits {
				c := &u.Commits[j]
				if c.SHA != "" && c.ShortSHA != "" && strings.HasPrefix(c.SHA, c.ShortSHA) {
					c.ShortSHA = ""
				}
			}
		}
	}

	var conflicts []upToDateSkillEntry
	for i := range rep.UpToDate {
		item := &rep.UpToDate[i]
		if item.OldSHA != "" && item.OldSHA == item.LatestSHA {
			item.OldSHA = ""
		}
		if item.LocalConflict {
			conflicts = append(conflicts, *item)
		}
	}

	if includeUpToDate {
		if len(rep.UpToDate) == 0 {
			rep.UpToDate = nil
		}
		rep.UpToDateConflicts = nil
	} else {
		rep.UpToDate = nil
		rep.UpToDateConflicts = conflicts
	}

	if len(rep.Errors) == 0 {
		rep.Errors = nil
	}
	return rep
}

func skillctlStateDir() (string, error) {
	if envDir := strings.TrimSpace(os.Getenv("SKILLCTL_STATE_DIR")); envDir != "" {
		if strings.HasPrefix(envDir, "~/") || envDir == "~" {
			home, err := os.UserHomeDir()
			if err != nil {
				return "", err
			}
			if envDir == "~" {
				return home, nil
			}
			return filepath.Join(home, envDir[2:]), nil
		}
		return envDir, nil
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, ".local", "state", "skillctl"), nil
}

func canonicalPath(p string) string {
	trimmed := strings.TrimSpace(p)
	if trimmed == "" {
		return ""
	}
	abs, err := filepath.Abs(trimmed)
	if err != nil {
		return filepath.Clean(trimmed)
	}
	if eval, err := filepath.EvalSymlinks(abs); err == nil {
		return filepath.Clean(eval)
	}
	return filepath.Clean(abs)
}

type updateCheckLibraryState struct {
	LastUpdateCheckAt string `json:"last_update_check_at"`
}

type updateCheckStateFile struct {
	LastUpdateCheckAt string                             `json:"last_update_check_at"`
	LibraryRoot       string                             `json:"library_root"`
	ByLibrary         map[string]updateCheckLibraryState `json:"by_library"`
}

func sameCanonicalPath(a, b string) bool {
	ca := canonicalPath(a)
	cb := canonicalPath(b)
	if runtime.GOOS == "windows" {
		return strings.EqualFold(ca, cb)
	}
	return ca == cb
}

// readUpdateCheckStatus reads $SKILLCTL_STATE_DIR/update_check_state.json and returns
// (last_update_check_at, updates_check_due). A missing, unreadable, or >= 7 day old
// timestamp reports updates_check_due=true.
func readUpdateCheckStatus(primaryRoot string, now time.Time) (string, bool) {
	stateDir, err := skillctlStateDir()
	if err != nil || stateDir == "" {
		return "", true
	}
	data, err := os.ReadFile(filepath.Join(stateDir, "update_check_state.json"))
	if err != nil {
		return "", true
	}
	var st updateCheckStateFile
	if err := json.Unmarshal(data, &st); err != nil {
		return "", true
	}

	targetCanon := canonicalPath(primaryRoot)
	var rawTS string
	if len(st.ByLibrary) > 0 {
		if entry, ok := st.ByLibrary[targetCanon]; ok {
			rawTS = strings.TrimSpace(entry.LastUpdateCheckAt)
		} else {
			for k, entry := range st.ByLibrary {
				if sameCanonicalPath(k, targetCanon) {
					rawTS = strings.TrimSpace(entry.LastUpdateCheckAt)
					break
				}
			}
		}
	} else {
		if strings.TrimSpace(st.LibraryRoot) == "" || sameCanonicalPath(st.LibraryRoot, targetCanon) {
			rawTS = strings.TrimSpace(st.LastUpdateCheckAt)
		}
	}

	if rawTS == "" {
		return "", true
	}
	parsed, err := time.Parse(time.RFC3339Nano, rawTS)
	if err != nil {
		return "", true
	}
	if now.IsZero() {
		now = time.Now().UTC()
	}
	due := now.UTC().Sub(parsed.UTC()) >= updateCheckDueThreshold
	return rawTS, due
}

func validateRemoveName(raw string) (string, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return "", errors.New("name is required")
	}
	if containsControlOrNul(trimmed) {
		return "", errors.New("name contains invalid control characters")
	}
	if trimmed == "." || trimmed == ".." || strings.Contains(trimmed, "/") || strings.Contains(trimmed, "\\") || hasPathTraversalSegment(trimmed) {
		return "", fmt.Errorf("invalid skill name %q: path separators and traversal segments are not allowed", trimmed)
	}
	if strings.HasPrefix(trimmed, ".") || strings.HasPrefix(trimmed, "-") || strings.HasPrefix(trimmed, "_") || protectedSystemDirNames[strings.ToLower(trimmed)] {
		return "", fmt.Errorf("refusing to remove protected or invalid skill name %q", trimmed)
	}
	if !validSkillNameRe.MatchString(trimmed) {
		return "", fmt.Errorf("invalid skill name %q: only letters, digits, '.', '_', '-' are allowed", trimmed)
	}
	return trimmed, nil
}

func hasProtectedRelSegment(relSlash string) bool {
	for _, seg := range strings.Split(relSlash, "/") {
		if seg == "" || seg == "." {
			continue
		}
		if seg == ".." || strings.HasPrefix(seg, ".") || protectedSystemDirNames[strings.ToLower(seg)] {
			return true
		}
	}
	return false
}

// verifySafeRemovalTarget verifies that skillDir is a non-symlink directory strictly
// beneath primaryRoot, is neither the library root nor a protected/.system path, and
// enforces allowPlugin for skills located under _plugins/.
func verifySafeRemovalTarget(primaryRoot, skillDir string, allowPlugin bool) (string, error) {
	if strings.TrimSpace(primaryRoot) == "" || strings.TrimSpace(skillDir) == "" {
		return "", errors.New("library root and skill path are required")
	}
	linfo, err := os.Lstat(skillDir)
	if err != nil {
		return "", fmt.Errorf("stat skill directory: %w", err)
	}
	if linfo.Mode()&os.ModeSymlink != 0 {
		return "", errors.New("refusing to remove symlinked skill directory")
	}
	if !linfo.IsDir() {
		return "", errors.New("target skill path is not a directory")
	}
	canonRoot, err := filepath.EvalSymlinks(primaryRoot)
	if err != nil {
		return "", fmt.Errorf("resolve primary library root: %w", err)
	}
	canonSkill, err := filepath.EvalSymlinks(skillDir)
	if err != nil {
		return "", fmt.Errorf("resolve skill directory: %w", err)
	}
	if canonSkill == canonRoot {
		return "", errors.New("refusing to remove library root")
	}
	rel, err := filepath.Rel(canonRoot, canonSkill)
	if err != nil || filepath.IsAbs(rel) || rel == "." || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return "", errors.New("refusing to remove skill outside primary library root")
	}
	relSlash := filepath.ToSlash(rel)
	if relSlash == "_plugins" {
		return "", errors.New("refusing to remove _plugins root directory")
	}
	if hasProtectedRelSegment(relSlash) {
		return "", fmt.Errorf("refusing to remove protected or system path %q", relSlash)
	}
	if strings.HasPrefix(relSlash, "_plugins/") && !allowPlugin {
		return "", fmt.Errorf("skill is inside _plugins/ (%s); pass allow_plugin=true to remove it", relSlash)
	}
	return relSlash, nil
}

type skillctlRemoveReport struct {
	Status          string   `json:"status"`
	DryRun          bool     `json:"dry_run"`
	Name            string   `json:"name"`
	Path            string   `json:"path"`
	Scope           string   `json:"scope"`
	LibraryRoot     string   `json:"library_root"`
	Files           []string `json:"files"`
	FileCount       int      `json:"file_count"`
	FilesTruncated  bool     `json:"files_truncated"`
	BackupPath      string   `json:"backup_path"`
	StaleRoutingRef bool     `json:"stale_routing_ref"`
}

func parseSkillctlRemoveJSON(raw string) (skillctlRemoveReport, error) {
	var rep skillctlRemoveReport
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return rep, errors.New("empty JSON output from skillctl remove")
	}
	if err := json.Unmarshal([]byte(trimmed), &rep); err != nil {
		return rep, fmt.Errorf("parse skillctl remove output: %w", err)
	}
	if rep.Status == "" {
		return rep, errors.New("unexpected JSON output from skillctl remove: missing status")
	}
	return rep, nil
}

type lockSkillMeta struct {
	SourceType string `json:"source_type"`
	Source     string `json:"source"`
	RepoURL    string `json:"repo_url"`
	Scope      string `json:"scope"`
}

type lockFileDoc struct {
	Skills map[string]lockSkillMeta `json:"skills"`
}

// readLockfileSources reads optional skills.lock.json metadata across roots (first root wins).
func readLockfileSources(roots []string) map[string]lockSkillMeta {
	out := map[string]lockSkillMeta{}
	for _, root := range roots {
		data, err := os.ReadFile(filepath.Join(root, "skills.lock.json"))
		if err != nil || len(data) == 0 {
			continue
		}
		var doc lockFileDoc
		if err := json.Unmarshal(data, &doc); err != nil {
			continue
		}
		for name, meta := range doc.Skills {
			if _, exists := out[name]; !exists {
				out[name] = meta
			}
		}
	}
	return out
}

func matchesSourceFilter(filter string, meta lockSkillMeta, isPlugin bool) bool {
	q := strings.ToLower(strings.TrimSpace(filter))
	if q == "" {
		return true
	}
	st := strings.ToLower(strings.TrimSpace(meta.SourceType))
	if st == "" {
		if isPlugin {
			st = "plugin"
		} else {
			st = "local"
		}
	}
	scope := strings.ToLower(strings.TrimSpace(meta.Scope))
	if scope == "" {
		if isPlugin {
			scope = "plugin"
		} else {
			scope = "personal"
		}
	}
	if st == q || scope == q {
		return true
	}
	if q == "local" && (st == "local" || st == "legacy-local") {
		return true
	}
	if q == "plugin" && (st == "plugin" || st == "plugin-sync") {
		return true
	}
	if meta.Source != "" && strings.Contains(strings.ToLower(meta.Source), q) {
		return true
	}
	if meta.RepoURL != "" && strings.Contains(strings.ToLower(meta.RepoURL), q) {
		return true
	}
	return false
}

func compactSourceLabel(meta lockSkillMeta, isPlugin bool) string {
	st := strings.TrimSpace(meta.SourceType)
	switch strings.ToLower(st) {
	case "", "legacy-local":
		if isPlugin {
			return "plugin"
		}
		return "local"
	case "plugin-sync":
		return "plugin"
	default:
		return st
	}
}
