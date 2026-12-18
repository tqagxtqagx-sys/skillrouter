package server

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	DefaultAutoIngestInterval = 30 * time.Second
	autoIngestCycleTimeout    = 90 * time.Second
)

// DefaultAutoIngestRelDirs lists the 10 native agent skill directories monitored when --auto-ingest is enabled.
var DefaultAutoIngestRelDirs = []string{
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

var protectedAutoIngestDirNames = map[string]struct{}{
	".system":       {},
	"_system":       {},
	"__system__":    {},
	"builtin":       {},
	"builtins":      {},
	"system-skills": {},
}

var protectedBootstrapSkillNames = map[string]struct{}{
	"find-skills": {},
}

// AutoIngestConfig configures optional background ingestion of native agent skill folders.
type AutoIngestConfig struct {
	Interval  time.Duration
	WatchDirs []string
	Logger    *log.Logger
}

// AutoIngestResult summarizes a single RunOnce execution.
type AutoIngestResult struct {
	SkippedBusy      bool
	SkippedNoChanges bool
	Copied           []string
	ArchivedRemoved  []string
	ConflictsSkipped []string
	SkippedSystem    []string
	SkippedBootstrap []string
	SkippedSymlinks  []string
	InvalidSources   []string
	ArchivePath      string
	Reloaded         bool
}

// AutoIngestor periodically inspects native agent skill directories and safely ingests
// newly installed skills into the primary central SkillLibrary using skillctl migrate.
type AutoIngestor struct {
	engine *Engine
	cfg    AutoIngestConfig

	runMu   sync.Mutex
	sigMu   sync.Mutex
	lastSig string
}

// DefaultAutoIngestDirs returns the default native agent skill directories under home.
func DefaultAutoIngestDirs(home string) []string {
	if strings.TrimSpace(home) == "" {
		return nil
	}
	dirs := make([]string, 0, len(DefaultAutoIngestRelDirs))
	for _, rel := range DefaultAutoIngestRelDirs {
		dirs = append(dirs, filepath.Join(home, filepath.FromSlash(rel)))
	}
	return dirs
}

// NewAutoIngestor builds an AutoIngestor attached to the engine.
func (e *Engine) NewAutoIngestor(cfg AutoIngestConfig) *AutoIngestor {
	if cfg.Interval <= 0 {
		cfg.Interval = DefaultAutoIngestInterval
	}
	if cfg.Logger == nil {
		cfg.Logger = log.New(os.Stderr, "", 0)
	}
	return &AutoIngestor{
		engine: e,
		cfg:    cfg,
	}
}

// Run executes an initial ingestion cycle and then polls every cfg.Interval until ctx is cancelled.
func (a *AutoIngestor) Run(ctx context.Context) {
	if _, err := a.RunOnce(ctx); err != nil && ctx.Err() == nil {
		a.cfg.Logger.Printf("auto-ingest: cycle error: %v", err)
	}
	ticker := time.NewTicker(a.cfg.Interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if _, err := a.RunOnce(ctx); err != nil && ctx.Err() == nil {
				a.cfg.Logger.Printf("auto-ingest: cycle error: %v", err)
			}
		}
	}
}

type migrateJSONReport struct {
	SkippedSystem    []string `json:"skipped_system"`
	SkippedSymlinks  []string `json:"skipped_symlinks"`
	SkippedBootstrap []struct {
		Name string `json:"name"`
		Path string `json:"path"`
	} `json:"skipped_bootstrap"`
	InvalidSources []struct {
		Path  string `json:"path"`
		Error string `json:"error"`
	} `json:"invalid_sources"`
	ActionsTaken struct {
		Copied []struct {
			Name       string `json:"name"`
			SourcePath string `json:"source_path"`
			TargetPath string `json:"target_path"`
		} `json:"copied"`
		ArchivedAndRemoved []struct {
			Name        string `json:"name"`
			RemovedPath string `json:"removed_path"`
			Reason      string `json:"reason"`
		} `json:"archived_and_removed"`
		ConflictsSkipped []string `json:"conflicts_skipped"`
		ArchivePath      string   `json:"archive_path"`
	} `json:"actions_taken"`
}

// RunOnce performs one safe, non-overlapping auto-ingest pass.
func (a *AutoIngestor) RunOnce(ctx context.Context) (AutoIngestResult, error) {
	if !a.runMu.TryLock() {
		return AutoIngestResult{SkippedBusy: true}, nil
	}
	defer a.runMu.Unlock()

	if len(a.engine.roots) == 0 {
		return AutoIngestResult{}, fmt.Errorf("no primary skills root configured")
	}

	sources := a.eligibleWatchDirs()
	if len(sources) == 0 {
		return AutoIngestResult{SkippedNoChanges: true}, nil
	}

	hasCandidates, preSig := a.scanCandidates(sources)
	a.sigMu.Lock()
	prevSig := a.lastSig
	a.sigMu.Unlock()

	if !hasCandidates {
		a.sigMu.Lock()
		a.lastSig = preSig
		a.sigMu.Unlock()
		return AutoIngestResult{SkippedNoChanges: true}, nil
	}
	if prevSig != "" && preSig == prevSig {
		return AutoIngestResult{SkippedNoChanges: true}, nil
	}

	cmdPrefix, err := ResolveSkillctl(a.engine.getSkillctlCommand())
	if err != nil {
		return AutoIngestResult{}, err
	}

	if ctx == nil {
		ctx = context.Background()
	}
	runCtx, cancel := context.WithTimeout(ctx, autoIngestCycleTimeout)
	defer cancel()

	args := []string{
		"--root", a.engine.roots[0],
		"migrate",
		"--apply",
		"--on-conflict", "skip",
		"--prune-migrated",
		"--json",
	}
	for _, src := range sources {
		args = append(args, "--source", src)
	}

	a.engine.mutateMu.Lock()
	stdout, stderr, runErr := runSkillctl(runCtx, cmdPrefix, args)
	if runErr != nil {
		a.engine.mutateMu.Unlock()
		detail := strings.TrimSpace(stderr)
		if detail == "" {
			detail = strings.TrimSpace(stdout)
		}
		if detail == "" {
			detail = runErr.Error()
		}
		return AutoIngestResult{}, fmt.Errorf("skillctl migrate failed: %s", detail)
	}

	var rep migrateJSONReport
	if err := json.Unmarshal([]byte(strings.TrimSpace(stdout)), &rep); err != nil {
		a.engine.mutateMu.Unlock()
		return AutoIngestResult{}, fmt.Errorf("parse skillctl migrate JSON: %w", err)
	}

	var res AutoIngestResult
	res.ArchivePath = rep.ActionsTaken.ArchivePath
	res.SkippedSystem = append(res.SkippedSystem, rep.SkippedSystem...)
	res.SkippedSymlinks = append(res.SkippedSymlinks, rep.SkippedSymlinks...)
	for _, b := range rep.SkippedBootstrap {
		res.SkippedBootstrap = append(res.SkippedBootstrap, b.Name)
	}
	for _, inv := range rep.InvalidSources {
		res.InvalidSources = append(res.InvalidSources, fmt.Sprintf("%s: %s", inv.Path, inv.Error))
	}
	for _, c := range rep.ActionsTaken.Copied {
		res.Copied = append(res.Copied, c.Name)
		a.cfg.Logger.Printf("auto-ingest: ingested skill %q (%s -> %s)", c.Name, c.SourcePath, c.TargetPath)
	}
	for _, r := range rep.ActionsTaken.ArchivedAndRemoved {
		res.ArchivedRemoved = append(res.ArchivedRemoved, r.Name)
		a.cfg.Logger.Printf("auto-ingest: archived and removed legacy copy %q (%s, reason=%s)", r.Name, r.RemovedPath, r.Reason)
	}
	if res.ArchivePath != "" {
		a.cfg.Logger.Printf("auto-ingest: safety backup archive written to %s", res.ArchivePath)
	}
	for _, name := range rep.ActionsTaken.ConflictsSkipped {
		res.ConflictsSkipped = append(res.ConflictsSkipped, name)
		a.cfg.Logger.Printf("auto-ingest: skipped conflicting skill %q (preserved existing central and legacy copies)", name)
	}
	for _, sp := range res.SkippedSymlinks {
		a.cfg.Logger.Printf("auto-ingest: skipped symlink %s", sp)
	}
	for _, inv := range res.InvalidSources {
		a.cfg.Logger.Printf("auto-ingest: skipped invalid skill %s", inv)
	}

	var reloadErr error
	if len(res.Copied) > 0 || len(res.ArchivedRemoved) > 0 {
		if err := a.engine.reload(); err != nil {
			reloadErr = fmt.Errorf("auto-ingest migrated skills but reload failed: %w", err)
		} else {
			res.Reloaded = true
			a.engine.mu.RLock()
			total := len(a.engine.snapshot.Skills)
			a.engine.mu.RUnlock()
			a.cfg.Logger.Printf("auto-ingest: reloaded SkillRouter index (%d skills)", total)
		}
	}
	a.engine.mutateMu.Unlock()

	_, postSig := a.scanCandidates(sources)
	a.sigMu.Lock()
	a.lastSig = postSig
	a.sigMu.Unlock()

	return res, reloadErr
}

func (a *AutoIngestor) configuredWatchDirs() []string {
	if len(a.cfg.WatchDirs) > 0 {
		return append([]string(nil), a.cfg.WatchDirs...)
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return nil
	}
	return DefaultAutoIngestDirs(home)
}

func (a *AutoIngestor) resolvedRoots() []string {
	roots := make([]string, 0, len(a.engine.roots))
	for _, r := range a.engine.roots {
		abs, err := filepath.Abs(r)
		if err != nil {
			continue
		}
		if eval, err := filepath.EvalSymlinks(abs); err == nil {
			abs = eval
		}
		roots = append(roots, filepath.Clean(abs))
	}
	return roots
}

func (a *AutoIngestor) eligibleWatchDirs() []string {
	roots := a.resolvedRoots()
	candidates := a.configuredWatchDirs()
	seen := make(map[string]struct{}, len(candidates))
	eligible := make([]string, 0, len(candidates))

	for _, raw := range candidates {
		info, err := os.Lstat(raw)
		if err != nil {
			continue
		}
		// Never follow symlinked agent skill roots.
		if info.Mode()&os.ModeSymlink != 0 {
			continue
		}
		if !info.IsDir() {
			continue
		}
		abs, err := filepath.Abs(raw)
		if err != nil {
			continue
		}
		resolved := abs
		if eval, err := filepath.EvalSymlinks(abs); err == nil {
			resolved = eval
		}
		resolved = filepath.Clean(resolved)

		overlapsRoot := false
		for _, root := range roots {
			if resolved == root || isWithinDir(root, resolved) || isWithinDir(resolved, root) {
				overlapsRoot = true
				break
			}
		}
		if overlapsRoot {
			continue
		}
		if _, dup := seen[resolved]; dup {
			continue
		}
		seen[resolved] = struct{}{}
		eligible = append(eligible, resolved)
	}
	sort.Strings(eligible)
	return eligible
}

func isProtectedAutoIngestDir(name string) bool {
	if strings.HasPrefix(name, ".") {
		return true
	}
	_, protected := protectedAutoIngestDirNames[name]
	return protected
}

func (a *AutoIngestor) scanCandidates(sources []string) (bool, string) {
	roots := a.resolvedRoots()
	h := sha256.New()

	a.engine.mu.RLock()
	if a.engine.snapshot != nil {
		_, _ = io.WriteString(h, "lib:"+a.engine.snapshot.DiskSignature+"\n")
	}
	a.engine.mu.RUnlock()

	hasCandidates := false
	var walkDir func(dir string, depth int)
	walkDir = func(dir string, depth int) {
		if depth > 4 {
			return
		}
		entries, err := os.ReadDir(dir)
		if err != nil {
			return
		}
		for _, entry := range entries {
			name := entry.Name()
			if isProtectedAutoIngestDir(name) {
				continue
			}
			if depth == 0 {
				if _, isBoot := protectedBootstrapSkillNames[name]; isBoot {
					continue
				}
			}
			full := filepath.Join(dir, name)
			info, err := os.Lstat(full)
			if err != nil {
				continue
			}
			// Never follow symlinks during scan.
			if info.Mode()&os.ModeSymlink != 0 {
				continue
			}
			if !info.IsDir() {
				continue
			}
			resolved := full
			if eval, err := filepath.EvalSymlinks(full); err == nil {
				resolved = eval
			}
			skipRoot := false
			for _, root := range roots {
				if resolved == root || isWithinDir(root, resolved) || isWithinDir(resolved, root) {
					skipRoot = true
					break
				}
			}
			if skipRoot {
				continue
			}

			// Check for a non-symlink SKILL.md (case-insensitive) directly inside this candidate folder.
			subEntries, rerr := os.ReadDir(full)
			if rerr != nil {
				continue
			}
			var smdInfo os.FileInfo
			for _, se := range subEntries {
				if strings.EqualFold(se.Name(), "SKILL.md") {
					if si, lerr := os.Lstat(filepath.Join(full, se.Name())); lerr == nil && si.Mode()&os.ModeSymlink == 0 && !si.IsDir() {
						smdInfo = si
					}
					break
				}
			}
			if smdInfo != nil {
				hasCandidates = true
				_, _ = fmt.Fprintf(h, "cand:%s|%d|%d\n", full, smdInfo.ModTime().UnixNano(), smdInfo.Size())
				// Do not descend inside a skill folder, but include immediate entries mtimes for drift detection.
				for _, se := range subEntries {
					if si, lerr := os.Lstat(filepath.Join(full, se.Name())); lerr == nil {
						_, _ = fmt.Fprintf(h, "  sub:%s|%d|%d|%v\n", se.Name(), si.ModTime().UnixNano(), si.Size(), si.Mode())
					}
				}
				continue
			}

			// Descend into non-skill grouping directories (e.g. plugin subdirectories).
			walkDir(full, depth+1)
		}
	}

	for _, src := range sources {
		_, _ = io.WriteString(h, "src:"+src+"\n")
		walkDir(src, 0)
	}
	return hasCandidates, hex.EncodeToString(h.Sum(nil))
}
