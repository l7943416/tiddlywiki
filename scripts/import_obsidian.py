#!/usr/bin/env python3
"""Convert obsidian-vault Markdown notes, structured Bases metadata, ledger, and full-vault static images into TiddlyWiki 5."""

from __future__ import annotations

import hashlib
import io
import json
import mimetypes
import os
import posixpath
import re
import shutil
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote

import yaml
from PIL import Image, ImageOps

VAULT_ROOT = Path("/home/l7943416/Documents/syncthing/obsidian-vault")
TW_WIKI_DIR = Path("/home/l7943416/Projects/tiddlywiki/wiki")
OUT_TIDDLERS_DIR = TW_WIKI_DIR / "tiddlers" / "vault"
OUT_FILES_DIR = TW_WIKI_DIR / "files"

HOT_DIRS = {
    "00_Index",
    "10_AI_Engineering",
    "20_Linux_System",
    "30_Gaming_Lab",
    "40_Life_Analytics",
}
WARM_DIRS = {
    "70_Recipes",
    "80_Inbox_Sources",
}
COLD_DIRS = {
    "50_Literature_Writing",
    "60_History",
    "90_Cold_Archive",
}
INCLUDE_DIRS = HOT_DIRS | WARM_DIRS | COLD_DIRS
SKIP_SUBDIRS = {
    "90_Cold_Archive/legacy_mirror_logs",
    "90_Cold_Archive/legacy_plugins",
}
ROOT_INCLUDE_FILES = {"_INDEX.md"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
RASTER_WEBP_EXTS = {".png", ".jpg", ".jpeg"}
WEBP_QUALITY = 82
WEBP_METHOD = 4
WEBP_MAX_DIM = 16383
STRUCTURAL_STEMS = {"_INDEX", "_index", "index", "_目录", "README", "AGENT"}

BASE_LINK_MAP = {
    "50_Literature_Writing/文学/书目与合集库.base": "书目与合集库",
    "50_Literature_Writing/文学/文学作品库.base": "文学作品库",
    "50_Literature_Writing/文学/文艺春秋数据库.base": "文艺春秋数据库",
    "50_Literature_Writing/文学/作者数据库.base": "作者数据库",
    "文学/书目与合集库.base": "书目与合集库",
    "文学/文学作品库.base": "文学作品库",
    "文学/文艺春秋数据库.base": "文艺春秋数据库",
    "文学/作者数据库.base": "作者数据库",
}

FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)
FENCE_SPLIT_RE = re.compile(r"(```.*?```|~~~.*?~~~|`[^`\n]+`)", re.DOTALL)
MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\n]+)\)")
MD_LINK_RE = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)\n]+)\)")
OB_IMG_EMBED_RE = re.compile(r"!\[\[([^\]\n]+)\]\]")
OB_WIKILINK_RE = re.compile(r"(?<!!)\[\[([^\]\n]+)\]\]")
HTML_IMG_SRC_RE = re.compile(r'(<img\s[^>]*?\bsrc=["\'])([^"\']+)(["\'])', re.IGNORECASE)
WIDTH_SPEC_RE = re.compile(r"^\d+(?:x\d+)?$", re.IGNORECASE)

SECRET_CHECK_PATS = [
    ("PRIVATE_KEY", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("GH_TOKEN", re.compile(r"\b(ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("AWS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GOOGLE_KEY", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("SLACK_TOK", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{15,}\b")),
]


def tw_timestamp(ts: float) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%Y%m%d%H%M%S000")


def clean_header_value(val: object) -> str:
    s = str(val).replace("\r", " ").replace("\n", " ").strip()
    return re.sub(r"\s+", " ", s)


def format_tw_tag(tag: str) -> str:
    t = clean_header_value(tag).replace("[[", "").replace("]]", "").strip()
    if not t:
        return ""
    if any(c.isspace() for c in t) or "[" in t or "]" in t:
        return f"[[{t}]]"
    return t


def format_tw_tags(tags: list[str]) -> str:
    seen: set[str] = set()
    out: list[str] = []
    for raw in tags:
        t = clean_header_value(raw).replace("[[", "").replace("]]", "").strip()
        if not t or t in seen:
            continue
        seen.add(t)
        formatted = format_tw_tag(t)
        if formatted:
            out.append(formatted)
    return " ".join(out)


def safe_disk_filename(rel_no_ext: str) -> str:
    base = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", rel_no_ext).strip("_")
    h = hashlib.sha1(rel_no_ext.encode("utf-8")).hexdigest()[:8]
    if len(base.encode("utf-8")) > 120:
        chars = []
        byte_len = 0
        for ch in base:
            clen = len(ch.encode("utf-8"))
            if byte_len + clen > 100:
                break
            chars.append(ch)
            byte_len += clen
        base = "".join(chars).rstrip("_")
    return f"{base}_{h}.tid"


def parse_frontmatter(text: str) -> tuple[dict, str]:
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    raw_yaml = m.group(1)
    body = text[m.end() :]
    try:
        parsed = yaml.safe_load(raw_yaml)
        if not isinstance(parsed, dict):
            return {}, text
        return parsed, body
    except Exception:
        return {}, text


def sanitize_body(text: str) -> str:
    return text.replace("/home/l7943416", "~")


def zone_tier_tag(top_dir: str) -> str:
    if top_dir in HOT_DIRS:
        return "热区主档"
    if top_dir in WARM_DIRS:
        return "温区参考"
    if top_dir in COLD_DIRS:
        return "冷区归档"
    return "全库入口"


def collect_markdown_files() -> list[tuple[str, str, Path]]:
    items: list[tuple[str, str, Path]] = []
    for fname in sorted(ROOT_INCLUDE_FILES):
        p = VAULT_ROOT / fname
        if p.is_file():
            items.append((".", fname, p))

    for top in sorted(INCLUDE_DIRS):
        base = VAULT_ROOT / top
        if not base.is_dir():
            continue
        for root, dirs, files in os.walk(base):
            rel_root = Path(root).relative_to(VAULT_ROOT).as_posix()
            dirs[:] = sorted(
                d
                for d in dirs
                if not d.startswith(".")
                and f"{rel_root}/{d}" not in SKIP_SUBDIRS
            )
            for f in sorted(files):
                if not f.endswith(".md"):
                    continue
                full = Path(root) / f
                rel = full.relative_to(VAULT_ROOT).as_posix()
                items.append((top, rel, full))
    return items


def collect_all_images() -> list[tuple[str, str, Path]]:
    imgs: list[tuple[str, str, Path]] = []
    for top in sorted(INCLUDE_DIRS):
        base = VAULT_ROOT / top
        if not base.is_dir():
            continue
        for root, dirs, files in os.walk(base):
            rel_root = Path(root).relative_to(VAULT_ROOT).as_posix()
            dirs[:] = sorted(
                d
                for d in dirs
                if not d.startswith(".")
                and f"{rel_root}/{d}" not in SKIP_SUBDIRS
            )
            for f in sorted(files):
                if Path(f).suffix.lower() in IMAGE_EXTS:
                    full = Path(root) / f
                    rel = full.relative_to(VAULT_ROOT).as_posix()
                    imgs.append((top, rel, full))
    return imgs


def convert_to_webp_bytes(src: Path) -> bytes | None:
    try:
        with Image.open(src) as im:
            if getattr(im, "is_animated", False):
                return None
            if max(im.size) > WEBP_MAX_DIM:
                return None
            im = ImageOps.exif_transpose(im)
            has_alpha = im.mode in ("RGBA", "LA", "PA") or (
                im.mode == "P" and "transparency" in im.info
            )
            target_mode = "RGBA" if has_alpha else "RGB"
            if im.mode != target_mode:
                im = im.convert(target_mode)
            buf = io.BytesIO()
            im.save(buf, format="WEBP", quality=WEBP_QUALITY, method=WEBP_METHOD)
            return buf.getvalue()
    except Exception:
        return None


def export_and_optimize_images(
    all_imgs: list[tuple[str, str, Path]],
    stats: Counter,
) -> tuple[dict[str, str], dict[str, list[str]], int, int]:
    """Export all pure vault images into wiki/files/, converting raster PNG/JPG to smaller WebP."""
    orig_rel_to_out_rel: dict[str, str] = {}
    img_by_base: dict[str, list[str]] = defaultdict(list)

    # Reserve native non-raster paths first so converted .webp outputs never collide with existing files.
    used_out_rels: set[str] = {
        rel for _, rel, src in all_imgs if src.suffix.lower() not in RASTER_WEBP_EXTS
    }
    raw_bytes_total = 0
    out_bytes_total = 0

    for top, rel, src in all_imgs:
        orig_size = src.stat().st_size
        raw_bytes_total += orig_size
        ext = src.suffix.lower()
        out_rel = rel

        if ext in RASTER_WEBP_EXTS:
            webp_bytes = convert_to_webp_bytes(src)
            if webp_bytes is not None and len(webp_bytes) < orig_size:
                stem_webp = str(Path(rel).with_suffix(".webp").as_posix())
                if stem_webp not in used_out_rels:
                    out_rel = stem_webp
                else:
                    out_rel = f"{rel}.webp"
                dst = OUT_FILES_DIR / out_rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(webp_bytes)
                out_bytes_total += len(webp_bytes)
                stats["images_webp_converted"] += 1
            else:
                if out_rel in used_out_rels:
                    out_rel = rel
                dst = OUT_FILES_DIR / out_rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                out_bytes_total += orig_size
                if webp_bytes is None:
                    stats["images_fallback_copy"] += 1
                else:
                    stats["images_kept_original"] += 1
        else:
            dst = OUT_FILES_DIR / out_rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            out_bytes_total += orig_size
            stats["images_copied_native"] += 1

        used_out_rels.add(out_rel)
        orig_rel_to_out_rel[rel] = out_rel
        img_by_base[src.name].append(rel)

        # Keep _canonical_uri asset tiddlers for hot-core images only (avoid polluting sidebar/index.html)
        if top in HOT_DIRS:
            mime = "image/webp" if out_rel.endswith(".webp") else (
                mimetypes.guess_type(out_rel)[0] or "application/octet-stream"
            )
            uri = quote(f"files/{out_rel}", safe="/")
            img_title = f"assets/{out_rel}"
            img_tid = OUT_TIDDLERS_DIR / "assets" / safe_disk_filename(out_rel)
            write_tid_file(
                img_tid,
                {
                    "_canonical_uri": uri,
                    "tags": format_tw_tags(["热区图片", "obsidian-vault"]),
                    "title": img_title,
                    "type": mime,
                    "vault-path": rel,
                    "vault-zone": top,
                },
                "",
            )
            stats["hot_asset_tiddlers"] += 1

    return orig_rel_to_out_rel, img_by_base, raw_bytes_total, out_bytes_total


def resolve_image_out_rel(
    current_rel: str,
    raw_target: str,
    orig_rel_to_out_rel: dict[str, str],
    img_by_base: dict[str, list[str]],
) -> str | None:
    target = unquote(raw_target.split("#", 1)[0].split("?", 1)[0].strip().strip("<>"))
    if not target:
        return None
    # Strip optional Markdown title suffix: path/to/img.png "title"
    if ' "' in target and target.endswith('"'):
        target = target.rsplit(' "', 1)[0].strip()
    if target.startswith(("http://", "https://", "data:", "files/")):
        return None

    cur_dir = posixpath.dirname(current_rel)
    top = current_rel.split("/", 1)[0]

    # Tier 1: relative to current note directory
    c1 = posixpath.normpath(posixpath.join(cur_dir, target)).lstrip("./")
    if c1 in orig_rel_to_out_rel:
        return orig_rel_to_out_rel[c1]

    # Tier 2: relative to vault root
    c2 = posixpath.normpath(target).lstrip("./")
    if c2 in orig_rel_to_out_rel:
        return orig_rel_to_out_rel[c2]

    # Tier 3: relative to top-level partition (e.g. 70_Recipes/assets/... or 80_Inbox_Sources/_resources/...)
    c3 = posixpath.normpath(posixpath.join(top, target)).lstrip("./")
    if c3 in orig_rel_to_out_rel:
        return orig_rel_to_out_rel[c3]

    # Tier 4: ancestor directory walk-up
    parts = cur_dir.split("/") if cur_dir else []
    for i in range(len(parts) - 1, -1, -1):
        cand = posixpath.normpath(posixpath.join("/".join(parts[:i]), target)).lstrip("./")
        if cand in orig_rel_to_out_rel:
            return orig_rel_to_out_rel[cand]

    # Tier 5: unique basename or deterministic disambiguation
    base = posixpath.basename(target)
    cands = img_by_base.get(base, [])
    if len(cands) == 1:
        return orig_rel_to_out_rel[cands[0]]
    if len(cands) > 1:
        cleaned_suffix = target.lstrip("./")
        for pred in (
            lambda c: cur_dir and c.startswith(cur_dir + "/"),
            lambda c: c == cleaned_suffix or c.endswith("/" + cleaned_suffix),
            lambda c: c.startswith(top + "/"),
        ):
            matches = [c for c in cands if pred(c)]
            if len(matches) == 1:
                return orig_rel_to_out_rel[matches[0]]

    return None


def collect_existing_non_vault_titles() -> set[str]:
    existing: set[str] = {
        "书目与合集库",
        "文学作品库",
        "文艺春秋数据库",
        "作者数据库",
        "剪藏蒸馏账本数据库",
    }
    tiddlers_root = TW_WIKI_DIR / "tiddlers"
    if not tiddlers_root.is_dir():
        return existing
    for root, dirs, files in os.walk(tiddlers_root):
        rel_root = Path(root).relative_to(tiddlers_root)
        if rel_root.parts and rel_root.parts[0] == "vault":
            dirs[:] = []
            continue
        for f in files:
            if not f.endswith(".tid"):
                continue
            p = Path(root) / f
            try:
                for line in p.open(encoding="utf-8", errors="replace"):
                    if line.startswith("title:"):
                        existing.add(line.split(":", 1)[1].strip())
                        break
                    if line.strip() == "":
                        break
            except OSError:
                continue
    return existing


def build_title_maps(
    md_items: list[tuple[str, str, Path]],
    reserved_titles: set[str],
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    stem_counts = Counter(Path(rel).stem for _, rel, _ in md_items)
    rel_to_title: dict[str, str] = {}
    unique_stem_to_title: dict[str, str] = {}
    rel_no_ext_to_title: dict[str, str] = {}
    used_titles: set[str] = set(reserved_titles)

    for _, rel, _ in md_items:
        p = Path(rel)
        stem = p.stem
        rel_no_ext = rel[:-3] if rel.endswith(".md") else rel
        if rel == "_INDEX.md":
            title = "Obsidian全库总目录"
        elif (
            stem_counts[stem] == 1
            and stem not in STRUCTURAL_STEMS
            and stem not in reserved_titles
            and not stem.startswith("$:/")
        ):
            title = stem
        else:
            title = rel_no_ext

        if title.startswith("$:/"):
            title = "vault/" + title.lstrip("$:/")
        if title in used_titles:
            title = rel_no_ext
        idx = 2
        base_title = title
        while title in used_titles:
            title = f"{base_title} ({idx})"
            idx += 1

        used_titles.add(title)
        rel_to_title[rel] = title
        rel_no_ext_to_title[rel_no_ext] = title
        if stem_counts[stem] == 1 and stem not in STRUCTURAL_STEMS and stem not in reserved_titles:
            unique_stem_to_title[stem] = title

    return rel_to_title, rel_no_ext_to_title, unique_stem_to_title


def resolve_relative_path(current_rel: str, target: str) -> str:
    target_clean = unquote(target.split("#", 1)[0].split("?", 1)[0].strip())
    if not target_clean:
        return ""
    cur_dir = posixpath.dirname(current_rel)
    joined = posixpath.normpath(posixpath.join(cur_dir, target_clean))
    return joined.lstrip("./")


def resolve_wikilink_field(
    raw_val: object,
    current_rel: str,
    rel_to_title: dict[str, str],
    rel_no_ext_to_title: dict[str, str],
    unique_stem_to_title: dict[str, str],
) -> str:
    if not raw_val:
        return ""
    s = clean_header_value(raw_val)
    m = re.match(r"^\[\[(.+)\]\]$", s)
    if m:
        s = m.group(1).split("|", 1)[0].strip()
    s_no_hash = s.split("#", 1)[0].strip()
    if not s_no_hash:
        return ""
    resolved = (
        rel_no_ext_to_title.get(s_no_hash)
        or rel_to_title.get(s_no_hash)
        or rel_to_title.get(s_no_hash + ".md")
        or unique_stem_to_title.get(s_no_hash)
    )
    if not resolved:
        rel_try = resolve_relative_path(current_rel, s_no_hash)
        resolved = rel_no_ext_to_title.get(rel_try) or rel_to_title.get(rel_try + ".md")
    return resolved or ""


def rewrite_segment(
    seg: str,
    current_rel: str,
    rel_to_title: dict[str, str],
    all_titles: set[str],
    rel_no_ext_to_title: dict[str, str],
    unique_stem_to_title: dict[str, str],
    orig_rel_to_out_rel: dict[str, str],
    img_by_base: dict[str, list[str]],
    stats: Counter,
) -> str:
    # 1. Rewrite Markdown images pointing to any vault static image
    def repl_md_img(m: re.Match) -> str:
        alt, raw_target = m.group(1), m.group(2).strip()
        if raw_target.strip("<>").startswith(("http://", "https://", "data:", "files/")):
            stats["images_external"] += 1
            return m.group(0)
        out_rel = resolve_image_out_rel(current_rel, raw_target, orig_rel_to_out_rel, img_by_base)
        if out_rel:
            stats["images_rewritten"] += 1
            stats["images_rewritten_md"] += 1
            encoded = quote(f"files/{out_rel}", safe="/")
            return f"![{alt}]({encoded})"
        stats["images_unresolved_md"] += 1
        return m.group(0)

    seg = MD_IMG_RE.sub(repl_md_img, seg)

    # 2. Rewrite Obsidian ![[image.png]] embeds (including |alt, |500 width, and table \| escapes)
    def repl_ob_img(m: re.Match) -> str:
        inner = m.group(1).strip()
        split_parts = re.split(r"\\?\|", inner, maxsplit=1)
        target_part = split_parts[0].strip()
        raw_alt = split_parts[1].strip() if len(split_parts) > 1 else ""
        ext = Path(target_part.split("#", 1)[0]).suffix.lower()
        if ext not in IMAGE_EXTS:
            return m.group(0)
        out_rel = resolve_image_out_rel(current_rel, target_part, orig_rel_to_out_rel, img_by_base)
        if out_rel:
            stats["images_rewritten"] += 1
            stats["images_rewritten_ob"] += 1
            clean_alt = raw_alt.strip().strip('"').replace("|", " ").replace("]", "").strip()
            if not clean_alt or WIDTH_SPEC_RE.match(clean_alt):
                clean_alt = Path(posixpath.basename(target_part)).stem
            encoded = quote(f"files/{out_rel}", safe="/")
            return f"![{clean_alt}]({encoded})"
        stats["images_unresolved_ob"] += 1
        return m.group(0)

    seg = OB_IMG_EMBED_RE.sub(repl_ob_img, seg)

    # 2b. Rewrite raw HTML <img src="..."> pointing to local vault images
    def repl_html_img(m: re.Match) -> str:
        prefix, raw_src, suffix = m.group(1), m.group(2).strip(), m.group(3)
        if raw_src.startswith(("http://", "https://", "data:", "files/")):
            return m.group(0)
        out_rel = resolve_image_out_rel(current_rel, raw_src, orig_rel_to_out_rel, img_by_base)
        if out_rel:
            stats["images_rewritten"] += 1
            stats["images_rewritten_html"] += 1
            encoded = quote(f"files/{out_rel}", safe="/")
            return f"{prefix}{encoded}{suffix}"
        return m.group(0)

    seg = HTML_IMG_SRC_RE.sub(repl_html_img, seg)

    # 3. Rewrite relative Markdown links [label](target.md or target.base) -> [[label|TiddlerTitle]]
    def repl_md_link(m: re.Match) -> str:
        label, raw_target = m.group(1), m.group(2).strip()
        if raw_target.startswith(("http://", "https://", "mailto:", "#", "file://")):
            return m.group(0)
        resolved = resolve_relative_path(current_rel, raw_target)
        # First check .base database links
        base_target = BASE_LINK_MAP.get(resolved)
        if base_target:
            stats["base_links_rewritten"] += 1
            safe_label = label.replace("|", " ").replace("]", "").strip()
            if not safe_label or safe_label == base_target:
                return f"[[{base_target}]]"
            return f"[[{safe_label}|{base_target}]]"

        target_title = rel_to_title.get(resolved)
        if not target_title and not resolved.endswith(".md"):
            target_title = rel_to_title.get(resolved + ".md")
        if not target_title:
            target_title = rel_no_ext_to_title.get(resolved)
        if target_title:
            stats["md_links_rewritten"] += 1
            safe_label = label.replace("|", " ").replace("]", "").strip()
            if not safe_label or safe_label == target_title:
                return f"[[{target_title}]]"
            return f"[[{safe_label}|{target_title}]]"
        return m.group(0)

    seg = MD_LINK_RE.sub(repl_md_link, seg)

    # 4. Rewrite Obsidian [[Target|Alias]] -> TW5 [[Alias|ResolvedTitle]] (flipped alias order!)
    def repl_ob_wiki(m: re.Match) -> str:
        inner = m.group(1).strip()
        if not inner:
            return m.group(0)
        if "|" in inner:
            raw_target, alias = inner.split("|", 1)
            raw_target = raw_target.strip()
            alias = alias.strip()
            if alias in all_titles and raw_target not in unique_stem_to_title and raw_target not in rel_no_ext_to_title:
                return m.group(0)
        else:
            raw_target, alias = inner, ""

        target_no_hash = raw_target.split("#", 1)[0].strip()
        if not target_no_hash:
            return m.group(0)

        if target_no_hash in BASE_LINK_MAP:
            bt = BASE_LINK_MAP[target_no_hash]
            stats["base_links_rewritten"] += 1
            return f"[[{alias}|{bt}]]" if alias and alias != bt else f"[[{bt}]]"

        resolved_title = (
            rel_no_ext_to_title.get(target_no_hash)
            or rel_to_title.get(target_no_hash)
            or rel_to_title.get(target_no_hash + ".md")
            or unique_stem_to_title.get(target_no_hash)
        )
        if not resolved_title:
            rel_try = resolve_relative_path(current_rel, target_no_hash)
            resolved_title = rel_no_ext_to_title.get(rel_try) or rel_to_title.get(rel_try + ".md")

        if resolved_title:
            if alias:
                stats["wikilinks_flipped"] += 1
                if alias == resolved_title:
                    return f"[[{resolved_title}]]"
                return f"[[{alias}|{resolved_title}]]"
            if resolved_title != raw_target:
                stats["wikilinks_resolved"] += 1
                return f"[[{raw_target}|{resolved_title}]]"
        return m.group(0)

    seg = OB_WIKILINK_RE.sub(repl_ob_wiki, seg)
    return seg


def rewrite_markdown_body(
    body: str,
    current_rel: str,
    rel_to_title: dict[str, str],
    all_titles: set[str],
    rel_no_ext_to_title: dict[str, str],
    unique_stem_to_title: dict[str, str],
    orig_rel_to_out_rel: dict[str, str],
    img_by_base: dict[str, list[str]],
    stats: Counter,
) -> str:
    parts = FENCE_SPLIT_RE.split(body)
    for i in range(0, len(parts), 2):
        parts[i] = rewrite_segment(
            parts[i],
            current_rel,
            rel_to_title,
            all_titles,
            rel_no_ext_to_title,
            unique_stem_to_title,
            orig_rel_to_out_rel,
            img_by_base,
            stats,
        )
    return "".join(parts)


def to_num(val: object) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(str(val).strip())
    except ValueError:
        return None


def write_tid_file(path: Path, headers: dict[str, str], body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for k in sorted(headers.keys()):
        v = clean_header_value(headers[k])
        if v:
            lines.append(f"{k}: {v}")
    content = "\n".join(lines) + "\n\n" + body.lstrip("\r\n")
    path.write_text(content, encoding="utf-8")


def load_clippings_ledger() -> dict[str, dict]:
    ledger_path = VAULT_ROOT / "00_Index" / "_CLIPPINGS_LEDGER.json"
    if not ledger_path.is_file():
        return {}
    try:
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
        entries = data.get("entries", {})
        return entries if isinstance(entries, dict) else {}
    except Exception:
        return {}


def main() -> None:
    if OUT_TIDDLERS_DIR.exists():
        shutil.rmtree(OUT_TIDDLERS_DIR)
    if OUT_FILES_DIR.exists():
        shutil.rmtree(OUT_FILES_DIR)
    OUT_TIDDLERS_DIR.mkdir(parents=True, exist_ok=True)
    OUT_FILES_DIR.mkdir(parents=True, exist_ok=True)

    md_items = collect_markdown_files()
    all_imgs = collect_all_images()
    reserved_titles = collect_existing_non_vault_titles()
    rel_to_title, rel_no_ext_to_title, unique_stem_to_title = build_title_maps(md_items, reserved_titles)
    all_titles = set(rel_to_title.values()) | set(BASE_LINK_MAP.values())
    ledger_entries = load_clippings_ledger()

    stats: Counter = Counter()
    zone_counts: Counter = Counter()
    db_counts: Counter = Counter()
    secret_alerts: list[tuple[str, str]] = []

    orig_rel_to_out_rel, img_by_base, raw_img_bytes, out_img_bytes = export_and_optimize_images(
        all_imgs, stats
    )

    scalar_field_map = {
        "title": "note-title",
        "type": "note-type",
        "book_title": "book-title",
        "domain": "domain",
        "kind": "kind",
        "status": "status",
        "evidence_grade": "evidence-grade",
        "valid_as_of": "valid-as-of",
        "review_after": "review-after",
        "source_url": "source-url",
        "source": "note-source",
        "author": "author",
        "author_name": "author-name",
        "collection": "collection",
        "category": "category",
        "circle": "circle",
        "region": "region",
        "genre": "genre",
        "section": "section",
        "column": "column",
        "tier": "tier",
        "item_count": "item-count",
        "total_chars": "total-chars",
        "char_count": "char-count",
        "chapter_no": "chapter-no",
        "pub_date": "pub-date",
        "pub_year": "pub-year",
        "reading_status": "reading-status",
        "books_count": "books-count",
        "standalone_count": "standalone-count",
        "sinchew_count": "sinchew-count",
        "works_count": "works-count",
        "primary_count": "primary-count",
        "active_years": "active-years",
        "first_year": "first-year",
        "last_year": "last-year",
    }

    for top, rel, full_path in md_items:
        raw_text = full_path.read_text(encoding="utf-8", errors="replace")
        for sname, spat in SECRET_CHECK_PATS:
            if spat.search(raw_text):
                secret_alerts.append((sname, rel))

        fm, body = parse_frontmatter(raw_text)
        body = sanitize_body(body)
        body = rewrite_markdown_body(
            body,
            rel,
            rel_to_title,
            all_titles,
            rel_no_ext_to_title,
            unique_stem_to_title,
            orig_rel_to_out_rel,
            img_by_base,
            stats,
        )

        title = rel_to_title[rel]
        stat = full_path.stat()
        mtime_tw = tw_timestamp(stat.st_mtime)

        tags: list[str] = ["obsidian-vault", zone_tier_tag(top)]
        if top != ".":
            tags.append(top)
        parts = rel.split("/")
        if len(parts) >= 3:
            tags.append(parts[1])

        fm_tags = fm.get("tags")
        if isinstance(fm_tags, list):
            tags.extend(str(t) for t in fm_tags if t is not None)
        elif isinstance(fm_tags, str):
            tags.extend(re.split(r"[,，\s]+", fm_tags))

        note_type = clean_header_value(fm.get("type", "")) if fm.get("type") is not None else ""
        # Add O(1) indexed database scope tags matching the 4 Obsidian Bases filters
        if rel.startswith("50_Literature_Writing/文学/作品集/") and note_type == "collection":
            tags.append("db-lit-collection")
            db_counts["db-lit-collection"] += 1
        if rel.startswith("50_Literature_Writing/文学/") and note_type == "work":
            tags.append("db-lit-work")
            db_counts["db-lit-work"] += 1
        if rel.startswith("50_Literature_Writing/文学/sinchew_文艺春秋/") and note_type == "work":
            tags.append("db-lit-sinchew")
            db_counts["db-lit-sinchew"] += 1
        if rel.startswith("50_Literature_Writing/文学/作者/") and note_type == "author":
            tags.append("db-lit-author")
            db_counts["db-lit-author"] += 1

        headers: dict[str, str] = {
            "created": mtime_tw,
            "modified": mtime_tw,
            "title": title,
            "type": "text/markdown",
            "vault-path": rel,
            "vault-zone": "root" if top == "." else top,
        }

        for fk, tk in scalar_field_map.items():
            val = fm.get(fk)
            if val is not None and not isinstance(val, (dict, list)):
                cleaned = sanitize_body(clean_header_value(val))
                if cleaned != "" and tk not in headers:
                    headers[tk] = cleaned

        # Resolve list fields (columns, genres) into readable strings
        for lk in ("columns", "genres"):
            lv = fm.get(lk)
            if isinstance(lv, list) and lv:
                joined = "、".join(clean_header_value(x) for x in lv if clean_header_value(x))
                if joined:
                    headers[lk] = joined

        # Resolve author_page and collection_page links to exact Tiddler titles
        ap = resolve_wikilink_field(
            fm.get("author_page"), rel, rel_to_title, rel_no_ext_to_title, unique_stem_to_title
        )
        if ap:
            headers["author-page"] = ap
        cp = resolve_wikilink_field(
            fm.get("collection_page"), rel, rel_to_title, rel_no_ext_to_title, unique_stem_to_title
        )
        if cp:
            headers["collection-page"] = cp

        # Precompute Obsidian Bases formulas for instant table/card/kanban rendering
        tc = to_num(fm.get("total_chars"))
        if tc is not None and tc > 0:
            headers["total-k"] = f"{tc / 1000:.1f} 千字"
            headers["est-hours"] = f"{tc / 30000:.1f} 小时"
        cc = to_num(fm.get("char_count"))
        if cc is not None and cc > 0:
            headers["word-k"] = f"{cc / 1000:.1f} 千字"
            headers["est-read-min"] = f"{round(cc / 500)} 分钟"

        if note_type == "author":
            bc = to_num(fm.get("books_count")) or 0
            sc = to_num(fm.get("standalone_count")) or 0
            snc = to_num(fm.get("sinchew_count")) or 0
            if bc > 0 and snc > 0:
                headers["cross-badge"] = "跨库（书+刊）"
            elif sc > 0 and snc > 0:
                headers["cross-badge"] = "跨库（散篇+刊）"
            elif bc > 0:
                headers["cross-badge"] = "单行本"
            elif sc > 0:
                headers["cross-badge"] = "散篇"
            else:
                headers["cross-badge"] = "文艺春秋"

        # Enrich Clippings from 00_Index/_CLIPPINGS_LEDGER.json
        if rel in ledger_entries:
            le = ledger_entries[rel]
            tags.append("db-clippings-ledger")
            db_counts["db-clippings-ledger"] += 1
            if le.get("status"):
                headers["ledger-status"] = clean_header_value(le["status"])
            if le.get("cluster"):
                headers["ledger-cluster"] = clean_header_value(le["cluster"])
            if le.get("notes"):
                headers["ledger-notes"] = sanitize_body(clean_header_value(le["notes"]))
            if le.get("processed_at"):
                headers["ledger-processed"] = clean_header_value(le["processed_at"])
            corrs = le.get("corrections") or []
            if isinstance(corrs, list) and corrs:
                headers["ledger-has-warnings"] = "yes"
                headers["ledger-warnings"] = sanitize_body(
                    clean_header_value("；".join(str(x) for x in corrs))
                )
            else:
                headers["ledger-has-warnings"] = "no"
            tw_target = le.get("target_wiki")
            if isinstance(tw_target, str) and tw_target.strip():
                resolved_target = rel_to_title.get(tw_target.strip()) or rel_no_ext_to_title.get(
                    tw_target.strip().removesuffix(".md")
                )
                if resolved_target:
                    headers["ledger-target"] = resolved_target

        headers["tags"] = format_tw_tags(tags)

        zone_dir = "root" if top == "." else top
        out_path = OUT_TIDDLERS_DIR / zone_dir / safe_disk_filename(rel[:-3] if rel.endswith(".md") else rel)
        write_tid_file(out_path, headers, body)
        stats["notes_imported"] += 1
        zone_counts[zone_dir] += 1

    if secret_alerts:
        raise SystemExit(f"ABORTED: Secret pattern detected in {secret_alerts}")

    raw_mb = raw_img_bytes / (1024 * 1024)
    out_mb = out_img_bytes / (1024 * 1024)
    saved_pct = (1.0 - out_img_bytes / raw_img_bytes) * 100.0 if raw_img_bytes else 0.0

    print(f"Imported notes: {stats['notes_imported']}")
    print(f"Exported static images: {len(all_imgs)} (hot asset tiddlers: {stats['hot_asset_tiddlers']})")
    print(
        f"  WebP converted: {stats['images_webp_converted']}, "
        f"kept original (smaller): {stats['images_kept_original']}, "
        f"native copied (webp/svg/gif): {stats['images_copied_native']}, "
        f"fallback copied: {stats['images_fallback_copy']}"
    )
    print(f"  Image payload: {raw_mb:.2f} MB -> {out_mb:.2f} MB (-{saved_pct:.1f}%)")
    print(f"MD links rewritten: {stats['md_links_rewritten']}")
    print(f"Base links rewritten: {stats['base_links_rewritten']}")
    print(f"Wikilinks flipped (alias): {stats['wikilinks_flipped']}")
    print(f"Wikilinks resolved: {stats['wikilinks_resolved']}")
    print(
        f"Images rewritten: {stats['images_rewritten']} "
        f"(md: {stats['images_rewritten_md']}, ob: {stats['images_rewritten_ob']}, html: {stats['images_rewritten_html']})"
    )
    print(
        f"Images external (untouched): {stats['images_external']}, "
        f"unresolved local refs (missing in source vault): md={stats['images_unresolved_md']}, ob={stats['images_unresolved_ob']}"
    )
    print("Database scope counts:")
    for dbk, c in sorted(db_counts.items()):
        print(f"  {dbk}: {c}")
    print("Per-zone counts:")
    for z, c in sorted(zone_counts.items()):
        print(f"  {z}: {c}")


if __name__ == "__main__":
    main()
