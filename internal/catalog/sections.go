package catalog

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"strings"
)

// SkillSection describes one ATX Markdown heading section within a SKILL.md body.
type SkillSection struct {
	Level     int    `json:"level"`
	Heading   string `json:"heading"`
	StartLine int    `json:"start_line"`
	EndLine   int    `json:"end_line"`
}

// ContentHash returns a stable 16-hex-char SHA-256 prefix identifying this skill's
// content for conditional read_skill caching (if_none_match).
func (s Skill) ContentHash() string {
	if len(s.Fingerprint) >= 16 {
		return strings.ToLower(s.Fingerprint[:16])
	}
	sum := sha256.Sum256([]byte(s.Body))
	return hex.EncodeToString(sum[:8])
}

// RepresentationHash returns a 16-hex-char SHA-256 hash scoped to a non-default
// read_skill representation (such as toc_only or a specific heading section) so
// if_none_match tokens never collide across full, TOC, and section responses.
func RepresentationHash(kind, content string) string {
	h := sha256.New()
	_, _ = h.Write([]byte(kind))
	_, _ = h.Write([]byte{0})
	_, _ = h.Write([]byte(content))
	return hex.EncodeToString(h.Sum(nil)[:8])
}

// ParseSections extracts ATX Markdown heading sections (ignoring headings inside
// fenced code blocks) and returns the section list along with total line count.
func ParseSections(body string) ([]SkillSection, int) {
	normalized := strings.ReplaceAll(body, "\r\n", "\n")
	if normalized == "" {
		return nil, 0
	}
	lines := strings.Split(normalized, "\n")
	totalLines := len(lines)

	var sections []SkillSection
	inFence := false
	var fenceChar byte
	fenceLen := 0

	for idx, line := range lines {
		if inFence {
			if isClosingFence(line, fenceChar, fenceLen) {
				inFence = false
				fenceChar = 0
				fenceLen = 0
			}
			continue
		}
		if ch, n, ok := parseOpeningFence(line); ok {
			inFence = true
			fenceChar = ch
			fenceLen = n
			continue
		}
		if level, heading, ok := parseATXHeading(line); ok {
			sections = append(sections, SkillSection{
				Level:     level,
				Heading:   heading,
				StartLine: idx + 1,
			})
		}
	}

	for i := range sections {
		endLine := totalLines
		for j := i + 1; j < len(sections); j++ {
			if sections[j].Level <= sections[i].Level {
				endLine = sections[j].StartLine - 1
				break
			}
		}
		for endLine > sections[i].StartLine && strings.TrimSpace(lines[endLine-1]) == "" {
			endLine--
		}
		sections[i].EndLine = endLine
	}

	return sections, totalLines
}

// ExtractSection locates a single Markdown heading section by exact case-insensitive
// match (falling back to unique substring match) and returns the section metadata,
// verbatim section content, and total body line count.
func ExtractSection(body, query string) (SkillSection, string, int, error) {
	normQuery := normalizeHeadingQuery(query)
	if normQuery == "" {
		return SkillSection{}, "", 0, fmt.Errorf("section name is required")
	}

	normalized := strings.ReplaceAll(body, "\r\n", "\n")
	lines := strings.Split(normalized, "\n")
	sections, totalLines := ParseSections(normalized)
	if len(sections) == 0 {
		return SkillSection{}, "", totalLines, fmt.Errorf("skill has no markdown headings")
	}

	var exact []SkillSection
	for _, sec := range sections {
		if normalizeHeadingText(sec.Heading) == normQuery {
			exact = append(exact, sec)
		}
	}
	if len(exact) == 1 {
		sec := exact[0]
		return sec, strings.Join(lines[sec.StartLine-1:sec.EndLine], "\n"), totalLines, nil
	}
	if len(exact) > 1 {
		return SkillSection{}, "", totalLines, fmt.Errorf("ambiguous section %q matches multiple headings: %s", query, formatSectionChoices(exact, 10))
	}

	var partial []SkillSection
	for _, sec := range sections {
		if strings.Contains(normalizeHeadingText(sec.Heading), normQuery) {
			partial = append(partial, sec)
		}
	}
	if len(partial) == 1 {
		sec := partial[0]
		return sec, strings.Join(lines[sec.StartLine-1:sec.EndLine], "\n"), totalLines, nil
	}
	if len(partial) > 1 {
		return SkillSection{}, "", totalLines, fmt.Errorf("ambiguous section %q; specify one of: %s", query, formatSectionChoices(partial, 10))
	}

	return SkillSection{}, "", totalLines, fmt.Errorf("section %q not found; available sections: %s", query, formatSectionChoices(sections, 20))
}

func formatSectionChoices(sections []SkillSection, limit int) string {
	shown := sections
	if len(shown) > limit {
		shown = shown[:limit]
	}
	names := make([]string, 0, len(shown))
	for _, s := range shown {
		names = append(names, s.Heading)
	}
	out := strings.Join(names, ", ")
	if len(sections) > limit {
		out += fmt.Sprintf(" (+%d more)", len(sections)-limit)
	}
	return out
}

func normalizeHeadingQuery(raw string) string {
	s := strings.TrimSpace(raw)
	s = strings.TrimLeft(s, "#")
	return normalizeHeadingText(s)
}

func normalizeHeadingText(s string) string {
	return strings.ToLower(strings.Join(strings.Fields(s), " "))
}

func leadingIndent(line string) (int, string) {
	spaces := 0
	for spaces < len(line) && line[spaces] == ' ' && spaces < 4 {
		spaces++
	}
	return spaces, line[spaces:]
}

func parseOpeningFence(line string) (byte, int, bool) {
	spaces, rest := leadingIndent(line)
	if spaces > 3 || len(rest) < 3 {
		return 0, 0, false
	}
	ch := rest[0]
	if ch != '`' && ch != '~' {
		return 0, 0, false
	}
	n := 0
	for n < len(rest) && rest[n] == ch {
		n++
	}
	if n < 3 {
		return 0, 0, false
	}
	info := rest[n:]
	// CommonMark: backtick fence info string cannot contain backticks.
	if ch == '`' && strings.IndexByte(info, '`') >= 0 {
		return 0, 0, false
	}
	return ch, n, true
}

func isClosingFence(line string, fenceChar byte, minLen int) bool {
	spaces, rest := leadingIndent(line)
	if spaces > 3 || len(rest) < minLen {
		return false
	}
	n := 0
	for n < len(rest) && rest[n] == fenceChar {
		n++
	}
	if n < minLen {
		return false
	}
	return strings.Trim(rest[n:], " \t") == ""
}

func parseATXHeading(line string) (int, string, bool) {
	spaces, rest := leadingIndent(line)
	if spaces > 3 || len(rest) == 0 || rest[0] != '#' {
		return 0, "", false
	}
	level := 0
	for level < len(rest) && rest[level] == '#' {
		level++
	}
	if level < 1 || level > 6 {
		return 0, "", false
	}
	if level >= len(rest) || (rest[level] != ' ' && rest[level] != '\t') {
		return 0, "", false
	}
	text := strings.TrimSpace(rest[level:])
	// Strip optional CommonMark closing sequence of '#' preceded by whitespace.
	trimmedRight := strings.TrimRight(text, "#")
	if len(trimmedRight) < len(text) && (trimmedRight == "" || strings.HasSuffix(trimmedRight, " ") || strings.HasSuffix(trimmedRight, "\t")) {
		text = strings.TrimSpace(trimmedRight)
	}
	if text == "" {
		return 0, "", false
	}
	return level, text, true
}
