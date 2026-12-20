"""Deterministic domain classification, lockfile sync, inventory, and routing generation."""

from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from .constants import (
    ROUTING_FENCE_BEGIN,
    ROUTING_FENCE_END,
    SkillRecord,
    utc_now_iso,
)
from .state import (
    atomic_write_text,
    create_backup_snapshot,
)
from .scanner import (
    compute_dir_sha256,
    scan_library,
)

CANONICAL_DOMAINS: tuple[str, ...] = (
    "Caveman & Context Engineering",
    "Remotion Video Suite",
    "Three.js & WebGL 3D",
    "Blender & 3D Production",
    "Short-Form, Character & Code-Driven Video",
    "NLE & Post-Production Tools",
    "FFmpeg, Video & VFX Pipelines",
    "Generative Media & Cinema Direction",
    "Audio, Voice, Music & DAW Production",
    "Android, Kotlin & Jetpack Compose",
    "Software Engineering, Architecture & Security",
    "General & Agent Utilities",
)

PREFIX_DOMAIN_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Caveman & Context Engineering",
        (
            "cavecrew", "caveman", "caveman-", "megacave", "ultracave",
            "context-engineering", "strategic-compact", "handoff",
            "principle-guard-the-context-window", "investigate-first", "verify-and-stop",
        ),
    ),
    ("Remotion Video Suite", ("remotion-",)),
    ("Three.js & WebGL 3D", ("threejs-",)),
    ("Blender & 3D Production", ("blender-", "text-to-blender", "animation-quality-gate")),
    (
        "Short-Form, Character & Code-Driven Video",
        (
            "cartoon-3d-short", "directing-stickman-videos", "stick-figure",
            "zach-d-films", "zach-3d-films", "shorts", "hyperframes", "hyperframes-",
            "manim-", "manimce-", "svg-character-animation",
        ),
    ),
    (
        "NLE & Post-Production Tools",
        (
            "davinci-resolve-", "capcut-", "after-effects", "premiere-pro-",
            "nle-bridge-skill", "auto-editor", "auto-editor-",
        ),
    ),
    (
        "FFmpeg, Video & VFX Pipelines",
        (
            "ffmpeg", "ffmpeg-", "video-director", "video-editing-skill", "video-shotcraft",
            "vfx-compositing", "media-analysis", "media-use", "qc-skill",
            "audio-reactive-video-composition", "gsap-", "moviepy", "color-grading",
            "color-motion",
        ),
    ),
    (
        "Generative Media & Cinema Direction",
        (
            "cinematic-", "comfyui-", "editing-montage", "generated-media-qa",
            "lighting-direction", "motion-design", "motion-graphics-direction",
            "performance-direction", "storyboard-previsualization",
            "title-kinetic-typography", "virtual-production-icvfx",
            "asset-continuity-management", "beat-sync-editing", "codex-imagegen",
        ),
    ),
    (
        "Audio, Voice, Music & DAW Production",
        (
            "audio-", "sound-", "dialogue-editing-adr", "music", "music-",
            "speech-", "text-to-speech", "transcription-skill", "subtitle-skill",
            "voice-", "dubbing", "earshot", "real-sound", "openverse-sfx",
            "strudel", "vocal-chain", "ui-sound-design", "podcast-production",
            "librosa-audio", "arrangement-coach", "mastering-prep", "mixer-doctor",
            "producer-mode",
        ),
    ),
    (
        "Android, Kotlin & Jetpack Compose",
        (
            "android-", "kotlin-", "compose-", "anr-audit-and-fix",
            "edge-to-edge", "jetpack-compose-performance", "navigation-3", "r8-analyzer",
        ),
    ),
    (
        "Software Engineering, Architecture & Security",
        (
            "api-", "archify", "backend-patterns", "change-impact", "coding-standards",
            "design-md", "e2e-testing", "find-security-vulnerabilities-in-code",
            "frontend-patterns", "graphify", "lean-build", "migration",
            "owasp-top-10-testing", "reverse-engineer-anything", "safe-refactor",
            "security-review", "surgical-patch", "tdd-workflow",
            "vercel-react-best-practices", "verification-loop",
        ),
    ),
)

REPO_DOMAIN_HINTS: tuple[tuple[str, str], ...] = (
    ("elevenlabs", "Audio, Voice, Music & DAW Production"),
    ("ableton", "Audio, Voice, Music & DAW Production"),
    ("davinci-resolve", "NLE & Post-Production Tools"),
    ("generative-media", "Generative Media & Cinema Direction"),
    ("hyperframes", "Short-Form, Character & Code-Driven Video"),
    ("manim", "Short-Form, Character & Code-Driven Video"),
    ("animation-skills", "Short-Form, Character & Code-Driven Video"),
    ("stickman", "Short-Form, Character & Code-Driven Video"),
    ("gsap", "FFmpeg, Video & VFX Pipelines"),
    ("remotion", "Remotion Video Suite"),
    ("threejs", "Three.js & WebGL 3D"),
    ("blender", "Blender & 3D Production"),
    ("android", "Android, Kotlin & Jetpack Compose"),
    ("caveman", "Caveman & Context Engineering"),
)

DOMAIN_KEYWORD_LEXICON: tuple[tuple[str, tuple[tuple[str, int], ...]], ...] = (
    (
        "Android, Kotlin & Jetpack Compose",
        (
            ("jetpack compose", 6), ("android", 5), ("kotlin", 5), ("gradle", 4),
            ("adb", 4), ("avd", 4), ("anr", 5), ("coroutines", 4), ("apk", 3),
        ),
    ),
    (
        "Blender & 3D Production",
        (("blender", 6), ("bpy", 5), ("eevee", 5), ("cycles", 4), ("fbx", 3), ("armature", 4)),
    ),
    (
        "Three.js & WebGL 3D",
        (("three.js", 6), ("threejs", 6), ("react three fiber", 6), ("webgl", 5), ("glsl", 4)),
    ),
    (
        "Remotion Video Suite",
        (("remotion", 7), ("@remotion", 7)),
    ),
    (
        "NLE & Post-Production Tools",
        (
            ("davinci resolve", 7), ("after effects", 7), ("premiere pro", 7),
            ("capcut", 7), ("fcpxml", 6), ("opentimelineio", 6), ("auto-editor", 6),
        ),
    ),
    (
        "Short-Form, Character & Code-Driven Video",
        (
            ("stickman", 6), ("stick-figure", 6), ("stick figure", 6), ("manim", 7),
            ("hyperframes", 7), ("youtube shorts", 5), ("tiktok", 4), ("cartoon", 4),
        ),
    ),
    (
        "Audio, Voice, Music & DAW Production",
        (
            ("elevenlabs", 7), ("ableton", 7), ("earshot", 7), ("strudel", 7),
            ("foley", 6), ("loudness", 5), ("lufs", 5), ("voiceover", 5),
            ("text-to-speech", 6), ("speech-to-text", 6), ("transcription", 5),
            ("subtitle", 5), ("sfx", 5), ("audio", 4), ("podcast", 5), ("vocal", 5),
        ),
    ),
    (
        "Generative Media & Cinema Direction",
        (
            ("comfyui", 7), ("storyboard", 5), ("cinematic", 5), ("cinematography", 5),
            ("color grading", 5), ("kinetic typography", 6), ("icvfx", 6), ("imagegen", 5),
        ),
    ),
    (
        "FFmpeg, Video & VFX Pipelines",
        (("ffmpeg", 6), ("ffprobe", 6), ("gsap", 6), ("moviepy", 6), ("vfx", 5), ("video", 3)),
    ),
    (
        "Caveman & Context Engineering",
        (("caveman", 7), ("context window", 5), ("token efficiency", 5), ("handoff", 5)),
    ),
    (
        "Software Engineering, Architecture & Security",
        (
            ("owasp", 6), ("vulnerability", 5), ("security", 4), ("refactor", 5),
            ("reverse engineer", 6), ("architecture", 4), ("api", 3), ("tdd", 5),
            ("e2e", 4), ("react", 3), ("typescript", 3),
        ),
    ),
)


def classify_skill_record(
    rec: SkillRecord,
    lock_meta: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Deterministically classify a skill into (domain_label, source_tier)."""
    if rec.scope == "plugin":
        return f"plugin:{rec.plugin_group or '_plugins'}", "plugin"

    # Tier 0: Explicit frontmatter override
    if rec.explicit_domain and rec.explicit_domain in CANONICAL_DOMAINS:
        return rec.explicit_domain, "override"

    top_folder = rec.rel_dir.split("/", 1)[0]
    candidates_names = (rec.name.lower(), top_folder.lower())

    # Tier 1: High-precision prefix / exact suite rules
    for domain, prefixes in PREFIX_DOMAIN_RULES:
        for pref in prefixes:
            for cname in candidates_names:
                if pref.endswith("-"):
                    if cname.startswith(pref) or cname == pref[:-1]:
                        return domain, "prefix"
                elif cname == pref:
                    return domain, "prefix"

    # Tier 2: Provenance repository URL / source hints
    if lock_meta:
        prov = f"{lock_meta.get('source') or ''} {lock_meta.get('repo_url') or ''}".lower()
        for needle, domain in REPO_DOMAIN_HINTS:
            if needle in prov:
                return domain, "repo"

    # Tier 3: Weighted keyword scorer across name + description + metadata keywords
    hay = f"{rec.name} {rec.description} {' '.join(rec.keywords)}".lower()
    best_domain = "General & Agent Utilities"
    best_score = 0
    for domain, terms in DOMAIN_KEYWORD_LEXICON:
        score = 0
        for phrase, weight in terms:
            if re.search(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", hay):
                score += weight
        if score > best_score:
            best_score = score
            best_domain = domain
    if best_score >= 4:
        return best_domain, "keywords"

    # Tier 4: General fallback
    return "General & Agent Utilities", "fallback"


def lockfile_path(root: Path) -> Path:
    return root / "skills.lock.json"


def load_lockfile(root: Path) -> dict[str, Any]:
    lpath = lockfile_path(root)
    if lpath.is_file():
        try:
            parsed = json.loads(lpath.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, OSError) as exc:
            print(f"warning: corrupt lockfile at {lpath} ({exc}); rebuilding from disk", file=sys.stderr)
    return {
        "schema_version": 1,
        "library_root": str(root),
        "generated_at": utc_now_iso(),
        "skills": {},
    }


def build_synced_lockfile(
    root: Path,
    existing: dict[str, Any] | None = None,
    overrides: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Build synchronized lockfile dict and return (new_lock, changed)."""
    root = root.expanduser().resolve()
    prev = existing if existing is not None else load_lockfile(root)
    prev_skills: dict[str, Any] = prev.get("skills", {}) if isinstance(prev.get("skills"), dict) else {}
    ack_large: dict[str, Any] = (
        dict(prev["acknowledged_large_files"])
        if isinstance(prev.get("acknowledged_large_files"), dict)
        else {}
    )
    overrides = overrides or {}
    now = utc_now_iso()

    records, _ = scan_library(root)
    prev_by_path = {
        v.get("path"): v for v in prev_skills.values() if isinstance(v, dict) and v.get("path")
    }

    new_skills: dict[str, Any] = {}
    for rec in sorted(records, key=lambda r: (r.name, r.rel_dir)):
        if not rec.valid:
            continue
        if rec.name in new_skills:
            # Deterministic first-path retention; doctor flags duplicate_name explicitly
            continue
        digest = compute_dir_sha256(rec.skill_dir)
        old = overrides.get(rec.name) or prev_skills.get(rec.name) or prev_by_path.get(rec.rel_dir) or {}
        default_source_type = "plugin-sync" if rec.scope == "plugin" else "legacy-local"
        old_digest = old.get("content_sha256")
        updated_at = old.get("updated_at") if (old_digest == digest and old.get("updated_at")) else now
        domain_label, class_src = classify_skill_record(rec, old)

        new_skills[rec.name] = {
            "path": rec.rel_dir,
            "scope": rec.scope,
            "domain": domain_label,
            "classification_source": class_src,
            "source_type": old.get("source_type", default_source_type),
            "source": old.get("source"),
            "repo_url": old.get("repo_url"),
            "branch": old.get("branch"),
            "subpath": old.get("subpath"),
            "commit_sha": old.get("commit_sha"),
            "content_sha256": digest,
            "updated_at": updated_at,
        }

    prev_ack = prev.get("acknowledged_large_files")
    changed = (
        new_skills != prev_skills
        or prev.get("library_root") != str(root)
        or (bool(ack_large) and prev_ack != ack_large)
    )
    generated_at = now if (changed or not prev.get("generated_at")) else prev["generated_at"]
    doc: dict[str, Any] = {
        "schema_version": 1,
        "library_root": str(root),
        "generated_at": generated_at,
        "skills": new_skills,
    }
    if ack_large:
        doc["acknowledged_large_files"] = dict(sorted(ack_large.items()))
    return doc, changed


def write_lockfile(root: Path, overrides: dict[str, dict[str, Any]] | None = None) -> bool:
    existing = load_lockfile(root)
    existed_on_disk = lockfile_path(root).is_file()
    doc, changed = build_synced_lockfile(root, existing=existing, overrides=overrides)
    if changed or not existed_on_disk:
        atomic_write_text(
            lockfile_path(root),
            json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=False) + "\n",
        )
        return True
    return False


def detect_multi_plugin_variants(records: list[SkillRecord]) -> list[tuple[SkillRecord, SkillRecord]]:
    """Dynamically detect disambiguated multi-plugin / personal+plugin variant pairs."""
    valid = [r for r in records if r.valid]
    by_folder_base: dict[str, list[SkillRecord]] = defaultdict(list)
    for r in valid:
        folder_base = Path(r.rel_dir).name.lower().replace("_", "-")
        by_folder_base[folder_base].append(r)

    pairs: list[tuple[SkillRecord, SkillRecord]] = []
    seen_pairs: set[tuple[str, str]] = set()

    for _, group in sorted(by_folder_base.items()):
        if len(group) == 2 and group[0].name != group[1].name:
            a, b = sorted(group, key=lambda x: x.name)
            key = (a.name, b.name)
            if key not in seen_pairs:
                seen_pairs.add(key)
                pairs.append((a, b))

    # Also catch stem-suffixed plugin variants (e.g. foo vs foo-plugin / foo-gcp / foo-chemistry)
    by_name = {r.name: r for r in valid}
    suffixes = ("-plugin", "-gcp", "-chemistry", "-literature", "-scientific-literature")
    for r in sorted(valid, key=lambda x: x.name):
        for suf in suffixes:
            if r.name.endswith(suf):
                stem = r.name[: -len(suf)]
                if stem in by_name and by_name[stem].name != r.name:
                    a, b = sorted((by_name[stem], r), key=lambda x: x.name)
                    key = (a.name, b.name)
                    if key not in seen_pairs:
                        seen_pairs.add(key)
                        pairs.append((a, b))
    pairs.sort(key=lambda ab: (ab[0].name, ab[1].name))
    return pairs


def generate_inventory_markdown(root: Path) -> str:
    root = root.expanduser().resolve()
    records, _ = scan_library(root)
    valid_records = [r for r in records if r.valid]
    lock_skills = load_lockfile(root).get("skills", {})

    personal = [r for r in valid_records if r.scope == "personal"]
    plugins = [r for r in valid_records if r.scope == "plugin"]

    name_counts: dict[str, int] = defaultdict(int)
    for r in valid_records:
        name_counts[r.name] += 1
    collision_count = sum(1 for c in name_counts.values() if c > 1)

    # Group top-level personal skills by their actual classified SkillRecord
    top_level_by_folder: dict[str, SkillRecord] = {}
    for rec in personal:
        top = rec.rel_dir.split("/", 1)[0]
        if "/" not in rec.rel_dir or top not in top_level_by_folder:
            top_level_by_folder[top] = rec

    nested_personal = [r for r in personal if "/" in r.rel_dir]

    by_domain: dict[str, list[str]] = defaultdict(list)
    for folder, rec in sorted(top_level_by_folder.items()):
        dom, _ = classify_skill_record(rec, lock_skills.get(rec.name))
        by_domain[dom].append(folder)

    by_plugin: dict[str, list[SkillRecord]] = defaultdict(list)
    for rec in plugins:
        by_plugin[rec.plugin_group or "_plugins"].append(rec)

    lines: list[str] = [
        "# SkillLibrary Inventory",
        "",
        f"Centralized skill directory: `{root}/`",
        "",
        "## Summary",
        f"- **Total indexed skills (`SKILL.md`):** `{len(valid_records)}` (`{collision_count}` shadowed collisions)",
        f"- **Personal skills:** `{len(personal)}` skills across `{len(top_level_by_folder)}` top-level folders"
        + (f" (including `{len(nested_personal)}` nested skills)" if nested_personal else ""),
        f"- **Plugin skills (`_plugins/`):** `{len(plugins)}` skills across `{len(by_plugin)}` plugin groups",
        "- **Routing guide:** See `ROUTING.md` for disambiguation rules across overlapping domains.",
        "- **Provenance lockfile:** Tracked in `skills.lock.json`.",
        "",
        "## Personal Skills by Domain",
    ]

    for label in CANONICAL_DOMAINS:
        folders = sorted(by_domain.get(label, []))
        if not folders:
            continue
        sample = ", ".join(f"`{name}`" for name in folders)
        lines.append(f"- **{label} (`{len(folders)}`):** {sample}")

    if nested_personal:
        lines.extend(["", "### Nested Personal Skills"])
        for rec in nested_personal:
            lines.append(f"- `{rec.name}` (`{rec.rel_skill_md}`)")

    lines.extend(["", "## Plugin Skills (`_plugins/`)"])
    for pgroup in sorted(by_plugin):
        recs = sorted(by_plugin[pgroup], key=lambda r: r.name)
        names = ", ".join(f"`{r.name}`" for r in recs)
        lines.append(f"- **`{pgroup}` (`{len(recs)}`):** {names}")

    variants = detect_multi_plugin_variants(valid_records)
    if variants:
        lines.extend(["", "## Disambiguated Multi-Plugin Variants"])
        for a, b in variants:
            lines.append(f"- `{a.name}` (`{a.rel_dir}/`) vs `{b.name}` (`{b.rel_dir}/`)")

    lines.extend(
        [
            "",
            "## Management (`skillctl`)",
            "- Initialize a library: `skillctl init --library ~/SkillLibrary`",
            "- Migrate native harness skills safely: `skillctl migrate --dry-run` then `skillctl migrate --apply`",
            "- Install skills (GitHub or local): `skillctl add <source>`",
            "- Update GitHub-tracked skills: `skillctl update --all` or `skillctl update <name>`",
            "- Remove a personal skill: `skillctl remove <name>`",
            "- Audit catalogue health: `skillctl doctor --strict`",
            "- Sync all metadata (`skills.lock.json`, `INVENTORY.md`, `ROUTING.md`): `skillctl sync-all`",
            "",
        ]
    )
    return "\n".join(lines)


def _extract_curated_routing_body(existing_text: str | None) -> str:
    if not existing_text:
        return (
            "# SkillLibrary Domain Routing Guide\n\n"
            "Canonical disambiguation rules when `skillrouter.search_skills` returns overlapping skills.\n"
        )
    if ROUTING_FENCE_BEGIN in existing_text and ROUTING_FENCE_END in existing_text:
        before = existing_text.split(ROUTING_FENCE_BEGIN, 1)[0]
        return before.rstrip() + "\n"
    return existing_text.rstrip() + "\n"


def _curated_referenced_tokens(curated_text: str) -> set[str]:
    return set(re.findall(r"`([a-z0-9][a-z0-9_-]*)`", curated_text))


def find_stale_routing_references(root: Path) -> list[str]:
    """Detect skill-like backticked names in curated ROUTING.md that do not match any skill or prefix."""
    rpath = root / "ROUTING.md"
    if not rpath.is_file():
        return []
    curated = _extract_curated_routing_body(rpath.read_text(encoding="utf-8", errors="replace"))
    records, _ = scan_library(root)
    valid_names = {r.name for r in records if r.valid}
    plugin_groups = {r.plugin_group for r in records if r.valid and r.plugin_group}

    # Extract backticked tokens specifically inside Markdown table cells (exclude tool/CLI prose tokens)
    non_skill_literals = {
        "ffprobe", "ffmpeg", "glb", "fbx", "usd", "chemistry", "scientific-literature",
        "google-developer-knowledge", "google-cloud-developer", "make.sh",
    }
    stale: list[str] = []
    for line in curated.splitlines():
        if not line.lstrip().startswith("|"):
            continue
        for tok in re.findall(r"`([a-z0-9][a-z0-9_*-]*)`", line):
            if tok in non_skill_literals or tok in valid_names or tok in plugin_groups:
                continue
            if tok.endswith("-*"):
                pref = tok[:-1]
                if any(n.startswith(pref) for n in valid_names):
                    continue
            if any(n.startswith(tok + "-") for n in valid_names):
                continue
            if tok.startswith("-"):
                continue
            # Flag hyphenated skill-shaped identifiers missing from disk
            if "-" in tok:
                stale.append(tok)
    return sorted(set(stale))


def generate_routing_markdown(root: Path) -> str:
    """Preserve curated ROUTING.md rules outside fence while auto-syncing the managed Domain & Delta Index."""
    root = root.expanduser().resolve()
    rpath = root / "ROUTING.md"
    existing = rpath.read_text(encoding="utf-8") if rpath.is_file() else None
    curated = _extract_curated_routing_body(existing)

    records, _ = scan_library(root)
    valid = [r for r in records if r.valid]
    lock_skills = load_lockfile(root).get("skills", {})

    # Check which personal skills are already covered in curated tables (exact name or prefix wildcard `foo-*`)
    curated_exact = _curated_referenced_tokens(curated)
    curated_wildcards = tuple(
        m[:-1] for m in re.findall(r"`([a-z0-9][a-z0-9_-]*-\*)`", curated)
    )

    def is_curated(skill_name: str) -> bool:
        if skill_name in curated_exact:
            return True
        return any(skill_name.startswith(pref) for pref in curated_wildcards)

    personal = [r for r in valid if r.scope == "personal"]
    by_domain: dict[str, list[SkillRecord]] = defaultdict(list)
    for rec in personal:
        dom, _ = classify_skill_record(rec, lock_skills.get(rec.name))
        by_domain[dom].append(rec)

    managed: list[str] = [
        ROUTING_FENCE_BEGIN,
        "",
        "---",
        "",
        "## Auto-Synced Domain & Skill Index (`skillctl`)",
        "",
        "> Automatically maintained by `skillctl` on `add` / `update` / `remove` / `sync-all`. Edit sections above this block for custom disambiguation rules.",
        "",
        "| Domain | Indexed | Additional Auto-Indexed Skills (Not Listed Above) |",
        "|---|---:|---|",
    ]

    for dom in CANONICAL_DOMAINS:
        recs = sorted(by_domain.get(dom, []), key=lambda r: r.name)
        if not recs:
            continue
        uncurated = [r.name for r in recs if not is_curated(r.name)]
        if not uncurated:
            delta_cell = "_All skills covered in curated tables_"
        else:
            shown = ", ".join(f"`{n}`" for n in uncurated)
            delta_cell = shown
        managed.append(f"| **{dom}** | `{len(recs)}` | {delta_cell} |")

    variants = detect_multi_plugin_variants(valid)
    if variants:
        managed.extend(
            [
                "",
                "### Auto-Detected Multi-Plugin & Scope Variants",
                "",
            ]
        )
        for a, b in variants:
            managed.append(f"- `{a.name}` (`{a.rel_dir}/`) ↔ `{b.name}` (`{b.rel_dir}/`)")

    managed.append("")
    managed.append(ROUTING_FENCE_END)
    return curated.rstrip() + "\n\n" + "\n".join(managed) + "\n"


def write_inventory(root: Path) -> bool:
    inv_path = root / "INVENTORY.md"
    expected = generate_inventory_markdown(root)
    current = inv_path.read_text(encoding="utf-8") if inv_path.is_file() else None
    if current != expected:
        atomic_write_text(inv_path, expected)
        return True
    return False


def write_routing(root: Path) -> bool:
    rpath = root / "ROUTING.md"
    expected = generate_routing_markdown(root)
    current = rpath.read_text(encoding="utf-8") if rpath.is_file() else None
    if current != expected:
        atomic_write_text(rpath, expected)
        return True
    return False


def sync_metadata_files(
    root: Path,
    overrides: dict[str, dict[str, Any]] | None = None,
    take_backup: bool = True,
) -> dict[str, bool]:
    root = root.expanduser().resolve()
    if take_backup and root.exists():
        create_backup_snapshot(root, "sync-metadata")
    lock_updated = write_lockfile(root, overrides=overrides)
    inv_updated = write_inventory(root)
    rout_updated = write_routing(root)
    return {"lockfile": lock_updated, "inventory": inv_updated, "routing": rout_updated}
