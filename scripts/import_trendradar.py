#!/usr/bin/env python3
"""Export all TrendRadar daily digests, Goose reports, atomic deep-dive topics,
multi-platform raw hotlists, GitHub Trending aggregations, and a native
TiddlyWiki 5.4.1 interactive database portal into wiki/tiddlers/trendradar/.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

TRENDRADAR_ROOT = Path("/home/l7943416/Applications/TrendRadar")
REPORTS_DIR = TRENDRADAR_ROOT / "output" / "reports"
ANTIGRAVITY_REPORTS_DIR = REPORTS_DIR / "antigravity"
NEWS_DB_DIR = TRENDRADAR_ROOT / "output" / "news"
RSS_DB_DIR = TRENDRADAR_ROOT / "output" / "rss"
INTERESTS_FILE = TRENDRADAR_ROOT / "config" / "ai_interests.txt"

SIDECAR_EVENTS_DIR = Path(
    "/home/l7943416/.gemini/antigravity/sidecar_data/daily-trendradar-digest/events"
)
BRAIN_DIR = Path("/home/l7943416/.gemini/antigravity/brain")

TW_WIKI_DIR = Path("/home/l7943416/Projects/tiddlywiki/wiki")
OUT_DIR = TW_WIKI_DIR / "tiddlers" / "trendradar"

DATABASE_TITLE = "TrendRadar 热门话题数据库"
STATS_TITLE = "TrendRadar/跨日高频话题统计"
GITHUB_TITLE = "TrendRadar/GitHub每日趋势汇总"
INTERESTS_TITLE = "TrendRadar/兴趣基线配置"

DOMAIN_ORDER = [
    "AI 工程与大模型",
    "Linux 与开源系统",
    "GitHub 开源趋势",
    "硬核游戏与模拟生态",
    "芯片管制与宏观财经",
    "马来西亚本地动态",
]

SECRET_CHECK_PATS = [
    ("PRIVATE_KEY", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "GH_TOKEN",
        re.compile(r"\b(ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    ("AWS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GOOGLE_KEY", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("SLACK_TOK", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{15,}\b")),
    ("LOCAL_USER", re.compile(r"l7943416")),
    ("FILE_URI", re.compile(r"file:///")),
]


def tw_timestamp(ts: float | None = None) -> str:
    if ts is None:
        dt = datetime.now(tz=timezone.utc)
    else:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%Y%m%d%H%M%S000")


def tw_date_timestamp(date_str: str, hour_utc: int = 13, minute: int = 30) -> str:
    """Convert YYYY-MM-DD into a deterministic TiddlyWiki UTC timestamp (21:30 MYT = 13:30 UTC)."""
    parts = date_str.split("-")
    return f"{parts[0]}{parts[1]}{parts[2]}{hour_utc:02d}{minute:02d}00000"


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


def write_tid_file(path: Path, headers: dict[str, str], body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for k in sorted(headers.keys()):
        v = clean_header_value(headers[k])
        if v:
            lines.append(f"{k}: {v}")
    content = "\n".join(lines) + "\n\n" + body.lstrip("\r\n")
    path.write_text(content, encoding="utf-8")


def escape_md_cell(text: str) -> str:
    s = re.sub(r"\s+", " ", (text or "").replace("\r", " ").replace("\n", " ")).strip()
    return s.replace("|", "\\|")


def sanitize_markdown(text: str, known_daily_dates: set[str]) -> str:
    """Sanitize local file:// links, usernames, and relative report/evidence links."""

    def repl_file_link(m: re.Match) -> str:
        label = m.group(1).strip()
        target = m.group(2).strip()
        m_date = re.search(r"/output/reports/(20\d{2}-\d{2}-\d{2})\.md$", target)
        if m_date and m_date.group(1) in known_daily_dates:
            dt = m_date.group(1)
            safe_lbl = label.replace("|", " ").replace("]", "").strip() or dt
            return f"[[{safe_lbl}|TrendRadar/日报/{dt}]]"
        if "ai_interests.txt" in target:
            return f"[[{label or 'ai_interests.txt'}|{INTERESTS_TITLE}]]"
        rel = re.sub(r"^file:///home/[^/]+/Applications/TrendRadar/", "TrendRadar/", target)
        rel = re.sub(r"^file:///home/[^/]+/", "~/", rel)
        rel = rel.removeprefix("file://")
        if label and label != rel:
            return f"`{label}`（`{rel}`）"
        return f"`{rel}`"

    # 1. Replace [label](file://...) links
    text = re.sub(r"\[([^\]]*)\]\((file://[^)]+)\)", repl_file_link, text)

    # 2. Replace relative Markdown links in Goose reports (exclude http/https/mailto/#)
    def repl_rel_link(m: re.Match) -> str:
        label = m.group(1).strip()
        target = m.group(2).strip()
        if target.startswith(("http://", "https://", "mailto:", "#")):
            return m.group(0)
        m_daily = re.match(r"^(?:\./)?(20\d{2}-\d{2}-\d{2})\.md(?:#.*)?$", target)
        if m_daily and m_daily.group(1) in known_daily_dates:
            dt = m_daily.group(1)
            safe_lbl = label.replace("|", " ").replace("]", "").strip() or dt
            return f"[[{safe_lbl}|TrendRadar/日报/{dt}]]"
        # Local evidence CSV/JSON/log/bak files are not published into the static wiki
        clean_target = target.lstrip("./")
        if label:
            return f"`{label}`（本地归档 `{clean_target}`）"
        return f"`{clean_target}`"

    text = re.sub(r"(?<!!)\[([^\]]+)\]\(([^)\n]+)\)", repl_rel_link, text)

    # 3. Replace any bare /home/l7943416/... paths
    text = re.sub(r"/home/l7943416/Applications/TrendRadar/config/ai_interests\.txt", "TrendRadar/config/ai_interests.txt", text)
    text = re.sub(r"/home/l7943416/Applications/TrendRadar/", "TrendRadar/", text)
    text = re.sub(r"/home/l7943416/", "~/", text)
    text = text.replace("l7943416", "operator")
    return text


def classify_domain(title: str, body: str) -> str:
    """Classify a deep-dive event into one of the 6 canonical ai_interests.txt domains."""
    t_low = title.lower()
    b_low = body[:1200].lower()

    # Check explicit bracket prefix from early Antigravity digests (e.g. 【芯片出口管制与马来西亚关联】)
    m_prefix = re.match(r"^[【\[]([^】\]]+)[】\]]", title.strip())
    if m_prefix:
        p = m_prefix.group(1)
        if "芯片" in p or "管制" in p or "财经" in p or "宏观" in p:
            return "芯片管制与宏观财经"
        if "马来西亚" in p or "大马" in p:
            return "马来西亚本地动态"
        if "linux" in p.lower() or "开源" in p:
            return "Linux 与开源系统"
        if "游戏" in p:
            return "硬核游戏与模拟生态"
        if "github" in p.lower():
            return "GitHub 开源趋势"
        if "ai" in p.lower():
            return "AI 工程与大模型"

    # 1. Pure AI Cryptography / PQC / AI Models & Agent Workbench
    if any(k in t_low for k in ["密码", "pqc", "rsa", "ecdsa", "p=bqp", "ml-kem", "lean 4"]):
        return "AI 工程与大模型"

    # 2. Pure Malaysia domestic policy / EV / digital infra (excluding US chip export controls)
    my_kw = ["马来西亚", "大马", "mysiren", "sara ", "sara援助", "mh370", "gentari", "mydigital id", "tng ", "petronas", "miti", "mcmc", "klia", "国家区块链政策"]
    chip_override = ["出口管制", "算力管制", "芯片出口", "算力债务", "黄仁勋", "英伟达", "nvidia", "nscale", "bis "]
    if any(k in t_low for k in my_kw) and not any(k in t_low for k in chip_override):
        return "马来西亚本地动态"

    # 3. Linux System / Kernel / Desktop / Proton infrastructure (Domain 2 outranks Domain 4 per ai_interests.txt)
    linux_kw = ["linux", "ubuntu", "canonical", "kde", "plasma", "gnome", "wayland", "nixos", "pop!_os", "alpine", "qemu", "mesa", "zen 6", "bazzite", "wine", "the ur project", "内核"]
    if any(k in t_low for k in linux_kw):
        # Exception: pure TGA game awards headline mentioning "PC/Linux 生态新作"
        if not any(k in t_low for k in ["tga ", "gta 6", "影之刃"]):
            return "Linux 与开源系统"

    # 4. Hardcore Gaming & Steam / Paradox / TGA
    game_kw = ["steam", "steamos", "valve", "paradox", "十字军之王", "群星", "stellaris", "rimworld", "边缘世界", "tga ", "gta ", "丝之歌", "影之刃", "next fest", "新品节", "godot", "反作弊", "堡垒之夜"]
    if any(k in t_low for k in game_kw):
        return "硬核游戏与模拟生态"

    # 5. GitHub / Agent-Native Dev Infra
    gh_kw = ["github", "cloudflare cli", "agent-native 开发者基建"]
    if any(k in t_low for k in gh_kw):
        return "GitHub 开源趋势"

    # 6. Chip Export Controls, Compute Infra & Macro Finance
    chip_macro_kw = ["英伟达", "nvidia", "黄仁勋", "台积电", "tsmc", "博通", "amd ", "美联储", "fomc", "加息", "购债", "非农", "中央经济工作会议", "nand", "ddr5", "dram", "存储超级周期", "算力", "昇腾", "华为", "出口管制", "芯片", "美股", "台股", "10-q", "nscale", "megaspeed", "油价", "gpu"]
    if any(k in t_low for k in chip_macro_kw):
        if any(k in t_low for k in ["gpt-", "openai", "anthropic", "claude", "gemini", "qwen", "antigravity", "deepseek 传筹备", "deepseek 撤下", "amazon ergo"]) and not any(k in t_low for k in ["英伟达", "nvidia", "美联储", "台积电", "华为", "出口管制", "算力云", "算力债务", "10-q", "nand", "芯片"]):
            return "AI 工程与大模型"
        return "芯片管制与宏观财经"

    # 7. AI Engineering & LLMs
    ai_kw = ["ai", "openai", "gpt", "anthropic", "claude", "gemini", "antigravity", "agy", "deepseek", "qwen", "minimax", "amazon ergo", "mcp", "agent", "智能体", "大模型", "开源", "提示词", "token"]
    if any(k in t_low for k in ai_kw):
        return "AI 工程与大模型"

    # Fallback to body keywords
    if any(k in b_low for k in ["马来西亚", "令吉", "mcmc"]):
        return "马来西亚本地动态"
    if any(k in b_low for k in ["linux", "ubuntu", "kde", "mesa"]):
        return "Linux 与开源系统"
    if any(k in b_low for k in ["steam", "paradox", "valve", "游戏"]):
        return "硬核游戏与模拟生态"
    if any(k in b_low for k in ["nvidia", "台积电", "美联储", "芯片"]):
        return "芯片管制与宏观财经"
    return "AI 工程与大模型"


def load_antigravity_digests() -> dict[str, dict]:
    """Load all scheduled Antigravity daily-trendradar-digest reports keyed by YYYY-MM-DD.

    Reads both historical sidecar conversation transcripts and canonical on-disk
    digests written by the scheduled task to output/reports/antigravity/YYYY-MM-DD.md
    (avoiding any transcript-flush race condition when publishing within the same run).
    """
    digests: dict[str, dict] = {}
    if SIDECAR_EVENTS_DIR.exists():
        for ev_path in sorted(SIDECAR_EVENTS_DIR.glob("*.json")):
            try:
                ev = json.loads(ev_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            cid = ev.get("payload", {}).get("newConversation", {}).get("conversationId", "")
            if not cid:
                continue
            fname = ev_path.name
            date_str = f"{fname[:4]}-{fname[4:6]}-{fname[6:8]}"
            t_full = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
            t_compact = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
            src_path = t_full if t_full.exists() else t_compact
            if not src_path.exists():
                continue

            candidates: list[tuple[int, str, str]] = []
            with src_path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except Exception:
                        continue
                    if row.get("type") == "PLANNER_RESPONSE":
                        content = str(row.get("content") or "")
                        if len(content) >= 5000 and (
                            "数据覆盖" in content or "重点事件" in content or "兴趣域" in content
                        ):
                            candidates.append((len(content), row.get("created_at") or "", content))
            if not candidates:
                continue
            best_len, created_iso, best_text = max(candidates, key=lambda x: x[0])
            prev = digests.get(date_str)
            if prev is None or best_len > len(prev["raw_text"]):
                digests[date_str] = {
                    "date": date_str,
                    "source": "Antigravity 解读",
                    "source_tag": "Antigravity解读",
                    "conversation_id": cid,
                    "created_iso": created_iso,
                    "raw_text": best_text,
                }

    if ANTIGRAVITY_REPORTS_DIR.exists():
        for md_path in sorted(ANTIGRAVITY_REPORTS_DIR.glob("20*.md")):
            m = re.match(r"^(20\d{2}-\d{2}-\d{2})\.md$", md_path.name)
            if not m:
                continue
            date_str = m.group(1)
            raw_text = md_path.read_text(encoding="utf-8").strip()
            if len(raw_text) < 1500 or not (
                "数据覆盖" in raw_text or "重点事件" in raw_text or "兴趣域" in raw_text
            ):
                continue
            prev = digests.get(date_str)
            if prev is None or len(raw_text) >= int(len(prev["raw_text"]) * 0.85):
                digests[date_str] = {
                    "date": date_str,
                    "source": "Antigravity 解读",
                    "source_tag": "Antigravity解读",
                    "file_name": md_path.name,
                    "created_iso": datetime.fromtimestamp(
                        md_path.stat().st_mtime, tz=timezone.utc
                    ).isoformat(),
                    "raw_text": raw_text,
                }

    return digests


def load_goose_reports() -> tuple[dict[str, dict], list[dict]]:
    """Load Goose daily reports (YYYY-MM-DD.md) and special briefs (YYYY-MM-DD-*.md)."""
    daily: dict[str, dict] = {}
    specials: list[dict] = []
    if not REPORTS_DIR.exists():
        return daily, specials

    for md_path in sorted(REPORTS_DIR.glob("20*.md")):
        name = md_path.name
        if name.endswith(".bak"):
            continue
        raw_text = md_path.read_text(encoding="utf-8")
        m_daily = re.match(r"^(20\d{2}-\d{2}-\d{2})\.md$", name)
        if m_daily:
            dt = m_daily.group(1)
            daily[dt] = {
                "date": dt,
                "source": "Goose 巡检",
                "source_tag": "Goose巡检",
                "file_name": name,
                "mtime": md_path.stat().st_mtime,
                "raw_text": raw_text,
            }
            continue
        m_spec = re.match(r"^(20\d{2}-\d{2}-\d{2})-(.+)\.md$", name)
        if m_spec:
            dt = m_spec.group(1)
            slug = m_spec.group(2)
            first_h1 = ""
            for ln in raw_text.splitlines():
                if ln.strip().startswith("# "):
                    first_h1 = ln.strip()[2:].strip()
                    break
            specials.append(
                {
                    "date": dt,
                    "slug": slug,
                    "headline": first_h1 or slug,
                    "source": "专题简报",
                    "source_tag": "专题简报",
                    "file_name": name,
                    "mtime": md_path.stat().st_mtime,
                    "raw_text": raw_text,
                }
            )
    return daily, specials


def extract_antigravity_deep_dives(date_str: str, sanitized_body: str) -> list[dict]:
    """Parse Section 二 (重点事件深度解读) subsections into atomic topic records."""
    m_sec2 = re.search(
        r"(?:^|\n)(#{2,3})\s*二、[^\n]*\n(.*?)(?=\n#{2,3}\s*三、|\Z)",
        sanitized_body,
        re.DOTALL,
    )
    if not m_sec2:
        return []
    sec_level = len(m_sec2.group(1))
    sub_hashes = "#" * (sec_level + 1)
    sec2_body = m_sec2.group(2)

    pattern = re.compile(rf"(?m)^{re.escape(sub_hashes)}\s+(.+)$")
    matches = list(pattern.finditer(sec2_body))
    if not matches:
        # Fallback to H3 or H4
        pattern = re.compile(r"(?m)^#{3,4}\s+(.+)$")
        matches = list(pattern.finditer(sec2_body))

    topics: list[dict] = []
    for idx, m in enumerate(matches, start=1):
        raw_head = m.group(1).strip()
        start = m.end()
        end = matches[idx].start() if idx < len(matches) else len(sec2_body)
        sub_body = sec2_body[start:end].strip()
        # Strip leading numbering like "1. " or "（1）"
        clean_head = re.sub(r"^(?:\d+[\.、]\s*|（\d+）\s*)", "", raw_head).strip()
        # Remove backticks from title for clean display/header
        display_head = clean_head.replace("`", "")
        domain = classify_domain(clean_head, sub_body)
        url_cnt = len(re.findall(r"https?://[^\s)\]>]+", sub_body))
        topics.append(
            {
                "date": date_str,
                "index": idx,
                "title": f"TrendRadar/深度议题/{date_str}-{idx:02d}",
                "headline": display_head,
                "raw_head": clean_head,
                "domain": domain,
                "urls_count": url_cnt,
                "char_count": len(sub_body),
                "body": sub_body,
            }
        )
    return topics


def extract_goose_highlights(sanitized_body: str) -> list[str]:
    """Extract bold event titles from Section 二 (全网核心热点 Top 10) of Goose reports."""
    m_sec2 = re.search(
        r"(?:^|\n)##\s*二、[^\n]*\n(.*?)(?=\n##\s*三、|\Z)",
        sanitized_body,
        re.DOTALL,
    )
    if not m_sec2:
        return []
    highlights: list[str] = []
    for ln in m_sec2.group(1).splitlines():
        m = re.match(r"^\s*\d+\.\s+\*\*([^*]+)\*\*", ln)
        if m:
            highlights.append(m.group(1).strip())
    return highlights


def load_news_dbs() -> tuple[dict[str, dict], dict[str, str]]:
    """Read all SQLite news DBs across all dates."""
    by_date: dict[str, dict] = {}
    platform_names: dict[str, str] = {}
    if not NEWS_DB_DIR.exists():
        return by_date, platform_names

    for db_path in sorted(NEWS_DB_DIR.glob("20*.db")):
        date_str = db_path.stem
        con = sqlite3.connect(str(db_path))
        try:
            p_map = dict(con.execute("SELECT id, name FROM platforms").fetchall())
            platform_names.update(p_map)
            crawls = con.execute(
                "SELECT crawl_time, total_items FROM crawl_records ORDER BY crawl_time"
            ).fetchall()
            rows = con.execute(
                """
                SELECT platform_id, rank, title, url, mobile_url,
                       first_crawl_time, last_crawl_time, crawl_count
                FROM news_items
                ORDER BY platform_id, rank, id
                """
            ).fetchall()
        finally:
            con.close()

        grouped: dict[str, list[dict]] = defaultdict(list)
        for pid, rank, title, url, mobile_url, first_ct, last_ct, crawl_cnt in rows:
            clean_title = re.sub(r"\s+", " ", (title or "").strip())
            best_url = (url or mobile_url or "").strip()
            grouped[pid].append(
                {
                    "platform_id": pid,
                    "platform_name": p_map.get(pid, pid),
                    "rank": rank,
                    "title": clean_title,
                    "url": best_url,
                    "first_crawl_time": first_ct or "",
                    "last_crawl_time": last_ct or "",
                    "crawl_count": crawl_cnt or 1,
                }
            )

        by_date[date_str] = {
            "date": date_str,
            "platforms": p_map,
            "crawls": crawls,
            "last_crawl": crawls[-1][0] if crawls else "",
            "total_items": len(rows),
            "platform_count": len(grouped),
            "grouped": grouped,
        }
    return by_date, platform_names


def load_github_rss_summaries() -> dict[str, dict]:
    """Load github-trending-daily repo descriptions & dates from output/rss/*.db."""
    repos: dict[str, dict] = {}
    if not RSS_DB_DIR.exists():
        return repos

    for db_path in sorted(RSS_DB_DIR.glob("20*.db")):
        date_str = db_path.stem
        con = sqlite3.connect(str(db_path))
        try:
            rows = con.execute(
                "SELECT title, url, summary FROM rss_items WHERE feed_id = 'github-trending-daily'"
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
        finally:
            con.close()

        for title, url, summary in rows:
            repo_key = re.sub(r"\s+", "", (title or "").strip())
            if not repo_key:
                continue
            # Clean HTML tags out of RSS summary
            plain_sum = re.sub(r"<[^>]+>", " ", summary or "")
            plain_sum = re.sub(r"\s+", " ", plain_sum).strip()
            # Keep concise first 220 chars
            if len(plain_sum) > 220:
                plain_sum = plain_sum[:217].rstrip() + "..."
            rec = repos.setdefault(
                repo_key.lower(),
                {
                    "repo": repo_key,
                    "url": (url or f"https://github.com/{repo_key}").strip(),
                    "summary": "",
                    "rss_dates": set(),
                },
            )
            rec["rss_dates"].add(date_str)
            if plain_sum and len(plain_sum) > len(rec["summary"]):
                rec["summary"] = plain_sum
            if url:
                rec["url"] = url.strip()
    return repos


def build_hotlist_tiddler_body(
    date_str: str,
    day_data: dict,
    daily_exists: bool,
    prev_date: str | None,
    next_date: str | None,
) -> str:
    """Render a clean Markdown full-platform hotlist snapshot for one date."""
    nav_parts = [f"[[返回数据库|{DATABASE_TITLE}]]"]
    if daily_exists:
        nav_parts.append(f"[[当日深度解读日报|TrendRadar/日报/{date_str}]]")
    if prev_date:
        nav_parts.append(f"[[上一日热榜（{prev_date}）|TrendRadar/热榜/{prev_date}]]")
    if next_date:
        nav_parts.append(f"[[下一日热榜（{next_date}）|TrendRadar/热榜/{next_date}]]")
    nav_parts.append(f"[[跨日高频话题统计|{STATS_TITLE}]]")

    lines = [
        f"> {' · '.join(nav_parts)}",
        "",
        f"# TrendRadar 全平台原始热榜快照（{date_str}）",
        "",
        f"- **统计日期**：`{date_str}`",
        f"- **入库条目**：`{day_data['total_items']}` 条（覆盖 `{day_data['platform_count']}` 个平台）",
        f"- **末次抓取时刻**：`{day_data['last_crawl'] or '—'}`（批次共 `{len(day_data['crawls'])}` 次）",
        "",
        "## 平台分布概览",
        "",
        "| 平台 | 平台 ID | 收录条数 |",
        "| --- | --- | ---: |",
    ]

    platform_order = [
        "github-trending-today",
        "wallstreetcn-hot",
        "cls-hot",
        "zhihu",
        "thepaper",
        "baidu",
        "toutiao",
        "bilibili-hot-search",
        "weibo",
        "douyin",
        "ifeng",
        "tieba",
    ]
    present_pids = list(day_data["grouped"].keys())
    ordered_pids = [p for p in platform_order if p in day_data["grouped"]] + sorted(
        p for p in present_pids if p not in platform_order
    )

    for pid in ordered_pids:
        items = day_data["grouped"][pid]
        pname = day_data["platforms"].get(pid, pid)
        lines.append(f"| {escape_md_cell(pname)} | `{pid}` | {len(items)} |")

    lines.append("")
    lines.append("## 各平台完整热榜明细")
    lines.append("")

    for pid in ordered_pids:
        items = day_data["grouped"][pid]
        pname = day_data["platforms"].get(pid, pid)
        lines.append(f"### {pname}（`{pid}` · {len(items)} 条）")
        lines.append("")
        lines.append("| 排名 | 标题 | 首次/末次抓取 | 次数 |")
        lines.append("| ---: | --- | --- | ---: |")
        for it in items:
            t_esc = escape_md_cell(it["title"])
            if it["url"].startswith(("http://", "https://")):
                # Escape brackets inside markdown link text
                link_lbl = t_esc.replace("[", "（").replace("]", "）")
                title_cell = f"[{link_lbl}]({it['url']})"
            else:
                title_cell = t_esc
            crawl_span = (
                it["first_crawl_time"]
                if it["first_crawl_time"] == it["last_crawl_time"]
                else f"{it['first_crawl_time']}–{it['last_crawl_time']}"
            )
            lines.append(
                f"| #{it['rank']} | {title_cell} | `{crawl_span}` | {it['crawl_count']} |"
            )
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def build_github_leaderboard_tiddler(
    news_by_date: dict[str, dict], gh_rss: dict[str, dict]
) -> tuple[str, int]:
    """Merge github-trending-today (news DB) + github-trending-daily (RSS DB) across all dates."""
    merged: dict[str, dict] = {}
    gh_dates: list[str] = []

    for date_str in sorted(news_by_date.keys()):
        items = news_by_date[date_str]["grouped"].get("github-trending-today", [])
        if items:
            gh_dates.append(date_str)
        for it in items:
            repo_clean = re.sub(r"\s*/\s*", "/", it["title"]).strip()
            key = repo_clean.lower()
            rec = merged.setdefault(
                key,
                {
                    "repo": repo_clean,
                    "url": it["url"] or f"https://github.com/{repo_clean}",
                    "dates": set(),
                    "best_rank": 999,
                    "summary": "",
                },
            )
            rec["dates"].add(date_str)
            if it["rank"] < rec["best_rank"]:
                rec["best_rank"] = it["rank"]
            if it["url"]:
                rec["url"] = it["url"]

    for key, rinfo in gh_rss.items():
        rec = merged.setdefault(
            key,
            {
                "repo": rinfo["repo"],
                "url": rinfo["url"],
                "dates": set(),
                "best_rank": 999,
                "summary": "",
            },
        )
        rec["dates"].update(rinfo["rss_dates"])
        if rinfo["summary"] and not rec["summary"]:
            rec["summary"] = rinfo["summary"]

    ranked = sorted(
        merged.values(),
        key=lambda x: (-len(x["dates"]), x["best_rank"], -int(max(x["dates"]).replace("-", "")), x["repo"].lower()),
    )

    date_span = f"{gh_dates[0]} – {gh_dates[-1]}" if gh_dates else "暂无"
    lines = [
        f"> [[返回数据库|{DATABASE_TITLE}]] · [[跨日高频话题统计|{STATS_TITLE}]] · [[兴趣基线配置|{INTERESTS_TITLE}]]",
        "",
        "# TrendRadar GitHub 每日趋势跨日汇总榜",
        "",
        f"- **统计周期**：`{date_span}`（覆盖 `{len(gh_dates)}` 个实时抓取日，融合 `github-trending-today` 实时排名与 `github-trending-daily` 项目简介）",
        f"- **累计去重仓库**：`{len(ranked)}` 个",
        "",
        "| 上榜天数 | 最高排名 | 开源仓库 | 出现日期 | 项目简介（RSS 摘要） |",
        "| ---: | ---: | --- | --- | --- |",
    ]
    for r in ranked:
        rank_str = f"#{r['best_rank']}" if r["best_rank"] < 999 else "RSS"
        sorted_ds = sorted(r["dates"])
        span_str = sorted_ds[0] if len(sorted_ds) == 1 else f"{sorted_ds[0]} → {sorted_ds[-1]}"
        repo_esc = escape_md_cell(r["repo"])
        sum_esc = escape_md_cell(r["summary"]) if r["summary"] else "—"
        lines.append(
            f"| {len(r['dates'])} 天 | {rank_str} | [{repo_esc}]({r['url']}) | `{span_str}` | {sum_esc} |"
        )
    return "\n".join(lines) + "\n", len(ranked)


def build_cross_day_stats_tiddler(
    news_by_date: dict[str, dict],
    platform_names: dict[str, str],
    daily_meta: dict[str, dict],
) -> str:
    """Compute deterministic cross-day statistics & recurring trending topics across all 22 DBs."""
    all_dates = sorted(news_by_date.keys())
    total_items = sum(d["total_items"] for d in news_by_date.values())

    # Platform aggregates
    plat_items: Counter = Counter()
    plat_days: Counter = Counter()
    # Title persistence across days & platforms
    title_records: dict[str, dict] = {}

    for date_str in all_dates:
        day_data = news_by_date[date_str]
        for pid, items in day_data["grouped"].items():
            plat_items[pid] += len(items)
            plat_days[pid] += 1
            for it in items:
                norm_title = re.sub(r"\s+", " ", it["title"]).strip()
                if not norm_title:
                    continue
                rec = title_records.setdefault(
                    norm_title,
                    {
                        "title": norm_title,
                        "dates": set(),
                        "platforms": set(),
                        "best_rank": 999,
                        "url": "",
                        "hits": 0,
                    },
                )
                rec["dates"].add(date_str)
                rec["platforms"].add(platform_names.get(pid, pid))
                rec["hits"] += 1
                if it["rank"] < rec["best_rank"]:
                    rec["best_rank"] = it["rank"]
                    if it["url"]:
                        rec["url"] = it["url"]
                elif not rec["url"] and it["url"]:
                    rec["url"] = it["url"]

    # Persistent multi-day or multi-platform topics
    recurring = [
        r
        for r in title_records.values()
        if len(r["dates"]) >= 2 or len(r["platforms"]) >= 2
    ]
    recurring.sort(
        key=lambda x: (-len(x["platforms"]), -len(x["dates"]), x["best_rank"], -x["hits"])
    )

    lines = [
        f"> [[返回数据库|{DATABASE_TITLE}]] · [[GitHub 每日趋势跨日汇总|{GITHUB_TITLE}]] · [[兴趣基线配置|{INTERESTS_TITLE}]]",
        "",
        "# TrendRadar 跨日高频话题与全量采集统计",
        "",
        f"- **数据范围**：`{all_dates[0]}` 至 `{all_dates[-1]}`（共 `{len(all_dates)}` 个有效抓取日；`2026-11-17` 及 `2026-11-20`–`2026-11-28` 为历史停机空窗）",
        f"- **原始热榜总条目**：`{total_items:,}` 条（唯一标题 `{len(title_records):,}` 条，覆盖 `{len(plat_items)}` 个平台）",
        f"- **跨日或跨平台复现话题**：`{len(recurring)}` 条（下表展示前 80 条共振最强话题）",
        "",
        "## 一、12 大热榜平台全周期采集覆盖",
        "",
        "| 平台 | 平台 ID | 活跃天数 | 累计入库条数 | 日均条数 |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for pid, cnt in plat_items.most_common():
        days = plat_days[pid]
        avg = cnt / days if days else 0
        pname = escape_md_cell(platform_names.get(pid, pid))
        lines.append(f"| {pname} | `{pid}` | {days} 天 | {cnt:,} | {avg:.1f} |")

    lines.extend(
        [
            "",
            "## 二、跨平台与跨日强共振热榜话题（Top 80）",
            "",
            "| 覆盖平台数 | 上榜天数 | 最高排名 | 话题标题 | 出现周期 | 命中平台 |",
            "| ---: | ---: | ---: | --- | --- | --- |",
        ]
    )
    for r in recurring[:80]:
        t_esc = escape_md_cell(r["title"])
        if r["url"].startswith(("http://", "https://")):
            lbl = t_esc.replace("[", "（").replace("]", "）")
            t_cell = f"[{lbl}]({r['url']})"
        else:
            t_cell = t_esc
        ds = sorted(r["dates"])
        span = ds[0] if len(ds) == 1 else f"{ds[0]} → {ds[-1]}"
        plats = "、".join(sorted(r["platforms"]))
        lines.append(
            f"| {len(r['platforms'])} | {len(r['dates'])} 天 | #{r['best_rank']} | {t_cell} | `{span}` | {escape_md_cell(plats)} |"
        )

    lines.extend(
        [
            "",
            "## 三、22 日全周期归档索引表",
            "",
            "| 日期 | 报告来源 | 深度解读日报 | 原始热榜快照 | 热榜条数 | 平台数 |",
            "| --- | --- | --- | --- | ---: | ---: |",
        ]
    )
    for dt in reversed(all_dates):
        dinfo = news_by_date[dt]
        meta = daily_meta.get(dt)
        src_lbl = meta["source"] if meta else "—"
        daily_link = f"[[{dt} 日报|TrendRadar/日报/{dt}]]" if meta else "—"
        hot_link = f"[[{dt} 热榜|TrendRadar/热榜/{dt}]]"
        lines.append(
            f"| `{dt}` | {src_lbl} | {daily_link} | {hot_link} | {dinfo['total_items']} | {dinfo['platform_count']} |"
        )

    return "\n".join(lines) + "\n"


def build_database_portal_tiddler(
    earliest_date: str,
    latest_date: str,
    total_days: int,
    total_reports: int,
    total_topics: int,
    total_hotlist_items: int,
    gh_repo_count: int,
) -> str:
    """Generate native TiddlyWiki 5.4.1 interactive database portal (zero $__* edits)."""
    return f"""\\function tr.match-q(q)
[<q>is[blank]] ~[<currentTiddler>search:title,note-title,caption,tr-highlights,tr-domain,tr-source,tr-date<q>]
\\end

\\function tr.match-field(fname, val)
[<val>is[blank]] ~[<currentTiddler>get<fname>match<val>]
\\end

<div class="tw-db-wrap">

! TrendRadar 热门话题与全网热榜知识库（{earliest_date} – {latest_date}）

> 由本地 `TrendRadar` 全周期数据自动同步生成（可运行 `npm run sync:trendradar` 增量更新） · 快捷入口：[[跨日高频话题统计|{STATS_TITLE}]] · [[GitHub 每日趋势汇总|{GITHUB_TITLE}]] · [[兴趣基线配置|{INTERESTS_TITLE}]] · [[返回首页|首页]]

<div class="tw-db-summary">
  <span class="tw-db-stat">覆盖日期 <span class="tw-db-stat-val"><$count filter="[tag[db-trendradar-hotlist]]"/></span> 天</span>
  <span class="tw-db-stat">深度报告 <span class="tw-db-stat-val"><$count filter="[tag[db-trendradar-daily]]"/></span> 篇</span>
  <span class="tw-db-stat">原子深度议题 <span class="tw-db-stat-val"><$count filter="[tag[db-trendradar-topic]]"/></span> 篇</span>
  <span class="tw-db-stat">原始热榜条目 <span class="tw-db-stat-val">{total_hotlist_items:,}</span> 条</span>
  <span class="tw-db-stat">GitHub 趋势仓库 <span class="tw-db-stat-val">{gh_repo_count}</span> 个</span>
</div>

<$let activeTab={{{{{{ [{{$:/state/db/trendradar/tab}}!is[blank]else[daily]] }}}}}}>
<div class="tw-db-tabs">
  <$button set="$:/state/db/trendradar/tab" setTo="daily" class={{{{{{ [<activeTab>match[daily]then[tw-db-tab-btn tw-db-tab-active]else[tw-db-tab-btn]] }}}}}}>每日解读时间轴（{total_reports}）</$button>
  <$button set="$:/state/db/trendradar/tab" setTo="topics" class={{{{{{ [<activeTab>match[topics]then[tw-db-tab-btn tw-db-tab-active]else[tw-db-tab-btn]] }}}}}}>重点事件深度解读库（{total_topics}）</$button>
  <$button set="$:/state/db/trendradar/tab" setTo="domains" class={{{{{{ [<activeTab>match[domains]then[tw-db-tab-btn tw-db-tab-active]else[tw-db-tab-btn]] }}}}}}>按 6 大兴趣域分组</$button>
  <$button set="$:/state/db/trendradar/tab" setTo="hotlist" class={{{{{{ [<activeTab>match[hotlist]then[tw-db-tab-btn tw-db-tab-active]else[tw-db-tab-btn]] }}}}}}>全平台原始热榜归档（{total_days}）</$button>
  <$button set="$:/state/db/trendradar/tab" setTo="analytics" class={{{{{{ [<activeTab>match[analytics]then[tw-db-tab-btn tw-db-tab-active]else[tw-db-tab-btn]] }}}}}}>跨日统计与 GitHub 趋势</$button>
</div>

<%if [<activeTab>match[daily]] %>
<$let
  q={{{{$:/temp/db/trendradar/daily-q}}}}
  fSource={{{{$:/temp/db/trendradar/daily-source}}}}
  fMonth={{{{$:/temp/db/trendradar/daily-month}}}}
>
<div class="tw-db-toolbar">
  <span>搜索：<$edit-text tiddler="$:/temp/db/trendradar/daily-q" tag="input" placeholder="日期 / 核心热点关键词" default=""/></span>
  <span>来源：<$select tiddler="$:/temp/db/trendradar/daily-source" default=""><option value="">全部来源</option><$list filter="[tag[db-trendradar-daily]get[tr-source]unique[]sort[]]"><option value=<<currentTiddler>>><$text text=<<currentTiddler>>/></option></$list></$select></span>
  <span>月份：<$select tiddler="$:/temp/db/trendradar/daily-month" default=""><option value="">全部月份</option><$list filter="[tag[db-trendradar-daily]get[tr-month]unique[]!sort[]]"><option value=<<currentTiddler>>><$text text=<<currentTiddler>>/></option></$list></$select></span>
</div>
<$let baseMatch="[tag[db-trendradar-daily]] :filter[tr.match-q<q>] :filter[tr.match-field[tr-source],<fSource>] :filter[tr.match-field[tr-month],<fMonth>]">
<p>当前筛选命中 ''<$count filter=<<baseMatch>>/>'' 篇深度报告（按日期倒序）：</p>
<div class="tw-db-scroll">
<table class="tw-db-table">
<thead><tr><th class="tw-db-nowrap">日期</th><th class="tw-db-nowrap">来源</th><th>报告入口</th><th>当日核心看点</th><th class="tw-db-num">篇幅</th><th class="tw-db-nowrap">原始热榜</th></tr></thead>
<tbody>
<$list filter="[subfilter<baseMatch>!sort[tr-date]!sort[title]]">
<tr>
  <td class="tw-db-nowrap"><$text text={{{{!!tr-date}}}}/></td>
  <td class="tw-db-nowrap"><span class="tw-db-badge"><$text text={{{{!!tr-source}}}}/></span></td>
  <td class="tw-db-nowrap"><$link><$text text={{{{{{ [{{!!note-title}}!is[blank]else{{!!title}}] }}}}}}/></$link></td>
  <td><$text text={{{{!!tr-highlights}}}}/></td>
  <td class="tw-db-num"><$text text={{{{!!tr-word-k}}}}/></td>
  <td class="tw-db-nowrap"><%if [{{!!tr-hotlist-ref}}!is[blank]] %><$link to={{{{!!tr-hotlist-ref}}}}>热榜（<$text text={{{{!!tr-hotlist-count}}}}/>）</$link><%else%>—<%endif%></td>
</tr>
</$list>
</tbody>
</table>
</div>
</$let>
</$let>

<%elseif [<activeTab>match[topics]] %>
<$let
  q={{{{$:/temp/db/trendradar/topic-q}}}}
  fDomain={{{{$:/temp/db/trendradar/topic-domain}}}}
  fMonth={{{{$:/temp/db/trendradar/topic-month}}}}
>
<div class="tw-db-toolbar">
  <span>搜索：<$edit-text tiddler="$:/temp/db/trendradar/topic-q" tag="input" placeholder="事件标题 / 关键词" default=""/></span>
  <span>兴趣域：<$select tiddler="$:/temp/db/trendradar/topic-domain" default=""><option value="">全部 6 大兴趣域</option><$list filter="[tag[db-trendradar-topic]get[tr-domain]unique[]sort[]]"><option value=<<currentTiddler>>><$text text=<<currentTiddler>>/></option></$list></$select></span>
  <span>月份：<$select tiddler="$:/temp/db/trendradar/topic-month" default=""><option value="">全部月份</option><$list filter="[tag[db-trendradar-topic]get[tr-month]unique[]!sort[]]"><option value=<<currentTiddler>>><$text text=<<currentTiddler>>/></option></$list></$select></span>
</div>
<$let baseMatch="[tag[db-trendradar-topic]] :filter[tr.match-q<q>] :filter[tr.match-field[tr-domain],<fDomain>] :filter[tr.match-field[tr-month],<fMonth>]">
<p>当前筛选命中 ''<$count filter=<<baseMatch>>/>'' 篇重点事件深度解读（均含一手原文核实与趋势研判）：</p>
<div class="tw-db-scroll">
<table class="tw-db-table">
<thead><tr><th class="tw-db-nowrap">日期</th><th class="tw-db-nowrap">所属兴趣域</th><th>重点事件深度解读</th><th class="tw-db-num">外链</th><th class="tw-db-nowrap">所属日报</th></tr></thead>
<tbody>
<$list filter="[subfilter<baseMatch>!sort[tr-date]sort[tr-index]]">
<tr>
  <td class="tw-db-nowrap"><$text text={{{{!!tr-date}}}}/></td>
  <td class="tw-db-nowrap"><span class="tw-db-badge"><$text text={{{{!!tr-domain}}}}/></span></td>
  <td><$link><$text text={{{{!!note-title}}}}/></$link></td>
  <td class="tw-db-num"><$text text={{{{!!tr-urls-count}}}}/></td>
  <td class="tw-db-nowrap"><$link to={{{{!!tr-daily-ref}}}}>查看当日全文</$link></td>
</tr>
</$list>
</tbody>
</table>
</div>
</$let>
</$let>

<%elseif [<activeTab>match[domains]] %>
<p>依据 [[兴趣基线配置|{INTERESTS_TITLE}]] 优先级排序，按 6 大核心兴趣域分组浏览全部 ''<$count filter="[tag[db-trendradar-topic]]"/>'' 篇深度解读事件：</p>
<$list filter="[[AI 工程与大模型]] [[Linux 与开源系统]] [[GitHub 开源趋势]] [[硬核游戏与模拟生态]] [[芯片管制与宏观财经]] [[马来西亚本地动态]]" variable="grpDom">
<%if [tag[db-trendradar-topic]field:tr-domain<grpDom>count[]compare:number:gt[0]] %>
<div class="tw-db-group-head"><$text text=<<grpDom>>/>（<$count filter="[tag[db-trendradar-topic]field:tr-domain<grpDom>]"/> 篇）</div>
<div class="tw-db-scroll">
<table class="tw-db-table">
<thead><tr><th class="tw-db-nowrap">日期</th><th>事件标题</th><th class="tw-db-num">外链</th><th class="tw-db-nowrap">所属日报</th></tr></thead>
<tbody>
<$list filter="[tag[db-trendradar-topic]field:tr-domain<grpDom>!sort[tr-date]sort[tr-index]]">
<tr>
  <td class="tw-db-nowrap"><$text text={{{{!!tr-date}}}}/></td>
  <td><$link><$text text={{{{!!note-title}}}}/></$link></td>
  <td class="tw-db-num"><$text text={{{{!!tr-urls-count}}}}/></td>
  <td class="tw-db-nowrap"><$link to={{{{!!tr-daily-ref}}}}>日报全文</$link></td>
</tr>
</$list>
</tbody>
</table>
</div>
<%endif%>
</$list>

<%elseif [<activeTab>match[hotlist]] %>
<p>完整归档本地 SQLite `output/news/*.db` 全部 ''<$count filter="[tag[db-trendradar-hotlist]]"/>'' 天、累计 ''{total_hotlist_items:,}'' 条多平台原始热榜记录（涵盖 12 个热榜平台）：</p>
<div class="tw-db-scroll">
<table class="tw-db-table">
<thead><tr><th class="tw-db-nowrap">日期</th><th>原始热榜快照</th><th class="tw-db-num">入库条数</th><th class="tw-db-num">平台数</th><th class="tw-db-nowrap">末次抓取</th><th class="tw-db-nowrap">对应深度解读</th></tr></thead>
<tbody>
<$list filter="[tag[db-trendradar-hotlist]!sort[tr-date]]">
<tr>
  <td class="tw-db-nowrap"><$text text={{{{!!tr-date}}}}/></td>
  <td><$link><$text text={{{{!!note-title}}}}/></$link></td>
  <td class="tw-db-num"><$text text={{{{!!tr-items-count}}}}/></td>
  <td class="tw-db-num"><$text text={{{{!!tr-platforms-count}}}}/></td>
  <td class="tw-db-nowrap"><$text text={{{{!!tr-crawl-time}}}}/></td>
  <td class="tw-db-nowrap"><%if [{{!!tr-daily-ref}}!is[blank]] %><$link to={{{{!!tr-daily-ref}}}}>查看日报</$link><%else%>—<%endif%></td>
</tr>
</$list>
</tbody>
</table>
</div>

<%elseif [<activeTab>match[analytics]] %>
<div class="tw-db-cards">
  <div class="tw-db-card">
    <div class="tw-db-card-title">[[跨日高频话题与全量采集统计|{STATS_TITLE}]]</div>
    <div class="tw-db-card-meta"><span>12 平台全周期覆盖</span><span>·</span><span>Top 80 跨平台/跨日强共振热榜</span></div>
    <div>基于全部 {total_days} 天 SQLite 原始热榜计算，展示平台活跃度、跨日/跨平台复现话题与每日归档矩阵。</div>
  </div>
  <div class="tw-db-card">
    <div class="tw-db-card-title">[[GitHub 每日趋势跨日汇总榜|{GITHUB_TITLE}]]</div>
    <div class="tw-db-card-meta"><span>{gh_repo_count} 个去重仓库</span><span>·</span><span>实时榜 + RSS 简介融合</span></div>
    <div>汇总 `github-trending-today` 实时排名与 `github-trending-daily` 项目摘要，按上榜天数与最高排名排序。</div>
  </div>
  <div class="tw-db-card">
    <div class="tw-db-card-title">[[TrendRadar 个人兴趣基线配置|{INTERESTS_TITLE}]]</div>
    <div class="tw-db-card-meta"><span>6 大优先级兴趣域</span><span>·</span><span>降噪排除规则</span></div>
    <div>记录每日深度解读所遵循的 6 大主题优先级与内容降噪筛选标准（对应 `ai_interests.txt`）。</div>
  </div>
</div>
<%endif%>

</$let>
</div>
"""


def scan_secrets(root: Path) -> list[tuple[str, str]]:
    alerts: list[tuple[str, str]] = []
    for p in sorted(root.rglob("*.tid")):
        txt = p.read_text(encoding="utf-8")
        for name, pat in SECRET_CHECK_PATS:
            if pat.search(txt):
                alerts.append((name, str(p.relative_to(root))))
    return alerts


def main() -> None:
    ag_digests = load_antigravity_digests()
    goose_daily, goose_specials = load_goose_reports()
    news_by_date, platform_names = load_news_dbs()
    gh_rss = load_github_rss_summaries()

    # Merge daily reports (Antigravity overrides Goose if same date ever occurs)
    daily_reports: dict[str, dict] = {}
    daily_reports.update(goose_daily)
    daily_reports.update(ag_digests)

    all_daily_dates = sorted(daily_reports.keys())
    all_hotlist_dates = sorted(news_by_date.keys())
    known_daily_set = set(all_daily_dates)

    # Clean & recreate dedicated trendradar tiddler directory
    if OUT_DIR.exists():
        shutil.rmtree(OUT_DIR)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    counts: Counter = Counter()
    all_topics: list[dict] = []

    # 1. Export all 22 daily reports + extract atomic deep-dive topics
    for idx, date_str in enumerate(all_daily_dates):
        rec = daily_reports[date_str]
        prev_dt = all_daily_dates[idx - 1] if idx > 0 else None
        next_dt = all_daily_dates[idx + 1] if idx + 1 < len(all_daily_dates) else None
        has_hotlist = date_str in news_by_date
        hotlist_count = news_by_date[date_str]["total_items"] if has_hotlist else 0

        sanitized = sanitize_markdown(rec["raw_text"], known_daily_set)
        url_cnt = len(re.findall(r"https?://[^\s)\]>]+", sanitized))
        char_cnt = len(sanitized)

        topics_for_day: list[dict] = []
        highlights: list[str] = []
        if rec["source_tag"] == "Antigravity解读":
            topics_for_day = extract_antigravity_deep_dives(date_str, sanitized)
            highlights = [t["headline"] for t in topics_for_day]
        else:
            highlights = extract_goose_highlights(sanitized)[:5]

        # Build top navigation bar
        nav = [f"[[返回数据库|{DATABASE_TITLE}]]"]
        if prev_dt:
            nav.append(f"[[上一期（{prev_dt}）|TrendRadar/日报/{prev_dt}]]")
        if next_dt:
            nav.append(f"[[下一期（{next_dt}）|TrendRadar/日报/{next_dt}]]")
        if has_hotlist:
            nav.append(f"[[当日全平台热榜（{hotlist_count} 条）|TrendRadar/热榜/{date_str}]]")

        header_lines = [f"> {' · '.join(nav)}", ""]
        if topics_for_day:
            header_lines.append("**本篇已拆解为原子深度议题卡片**：")
            for t in topics_for_day:
                lbl = t["headline"].replace("|", " ").replace("]", "").strip()
                header_lines.append(f"- `[{t['domain']}]` [[{lbl}|{t['title']}]]")
            header_lines.append("")
            header_lines.append("---")
            header_lines.append("")

        full_body = "\n".join(header_lines) + sanitized.lstrip("\r\n")
        if not full_body.endswith("\n"):
            full_body += "\n"

        # Determine timestamp
        ts_tw = tw_date_timestamp(date_str)
        domains_for_day = sorted({t["domain"] for t in topics_for_day})
        tags = [
            "TrendRadar",
            "TrendRadar日报",
            "db-trendradar-daily",
            rec["source_tag"],
            date_str[:7],
            *domains_for_day,
        ]
        summary_hl = "；".join(h[:38] for h in highlights[:3])
        if len(highlights) > 3:
            summary_hl += f" 等 {len(highlights)} 项"

        headers = {
            "caption": f"{date_str} {rec['source']}",
            "created": ts_tw,
            "modified": ts_tw,
            "note-title": f"{date_str} 热门话题日报",
            "tags": format_tw_tags(tags),
            "title": f"TrendRadar/日报/{date_str}",
            "tr-char-count": str(char_cnt),
            "tr-date": date_str,
            "tr-events-count": str(len(topics_for_day) if topics_for_day else len(highlights)),
            "tr-highlights": summary_hl,
            "tr-hotlist-count": str(hotlist_count),
            "tr-hotlist-ref": f"TrendRadar/热榜/{date_str}" if has_hotlist else "",
            "tr-month": date_str[:7],
            "tr-source": rec["source"],
            "tr-urls-count": str(url_cnt),
            "tr-word-k": f"{char_cnt / 1000:.1f} 千字",
            "type": "text/markdown",
        }
        write_tid_file(OUT_DIR / "daily" / f"daily_{date_str}.tid", headers, full_body)
        counts["daily_reports"] += 1

        # Write atomic deep-dive topic tiddlers
        for t in topics_for_day:
            all_topics.append(t)
            t_nav = [
                f"[[返回数据库|{DATABASE_TITLE}]]",
                f"[[返回 {date_str} 日报全文|TrendRadar/日报/{date_str}]]",
            ]
            if has_hotlist:
                t_nav.append(f"[[当日全平台热榜|TrendRadar/热榜/{date_str}]]")
            t_body = (
                f"> {' · '.join(t_nav)}\n\n"
                f"# {t['raw_head']}\n\n"
                f"- **归档日期**：`{date_str}` · **兴趣域**：`{t['domain']}` · **来源**：[[TrendRadar/日报/{date_str}]]\n\n"
                f"{t['body']}\n"
            )
            t_headers = {
                "caption": t["headline"],
                "created": ts_tw,
                "modified": ts_tw,
                "note-title": t["headline"],
                "tags": format_tw_tags(
                    [
                        "TrendRadar",
                        "TrendRadar深度议题",
                        "db-trendradar-topic",
                        t["domain"],
                        date_str[:7],
                    ]
                ),
                "title": t["title"],
                "tr-char-count": str(t["char_count"]),
                "tr-daily-ref": f"TrendRadar/日报/{date_str}",
                "tr-date": date_str,
                "tr-domain": t["domain"],
                "tr-index": f"{t['index']:02d}",
                "tr-month": date_str[:7],
                "tr-urls-count": str(t["urls_count"]),
                "type": "text/markdown",
            }
            write_tid_file(
                OUT_DIR / "topics" / f"topic_{date_str}_{t['index']:02d}.tid",
                t_headers,
                t_body,
            )
            counts["atomic_topics"] += 1

    # 2. Export special briefs (e.g. 2026-11-11-tech-games-linux-brief.md)
    for sp in goose_specials:
        date_str = sp["date"]
        sanitized = sanitize_markdown(sp["raw_text"], known_daily_set)
        char_cnt = len(sanitized)
        url_cnt = len(re.findall(r"https?://[^\s)\]>]+", sanitized))
        has_hotlist = date_str in news_by_date
        hotlist_count = news_by_date[date_str]["total_items"] if has_hotlist else 0
        title = f"TrendRadar/专题/{date_str}-{sp['slug']}"
        nav = [f"[[返回数据库|{DATABASE_TITLE}]]"]
        if date_str in known_daily_set:
            nav.append(f"[[当日完整日报|TrendRadar/日报/{date_str}]]")
        if has_hotlist:
            nav.append(f"[[当日全平台热榜|TrendRadar/热榜/{date_str}]]")
        body = f"> {' · '.join(nav)}\n\n" + sanitized.lstrip("\r\n")
        ts_tw = tw_date_timestamp(date_str, hour_utc=4, minute=30)
        headers = {
            "caption": f"{date_str} {sp['headline']}",
            "created": ts_tw,
            "modified": ts_tw,
            "note-title": f"{date_str} {sp['headline']}",
            "tags": format_tw_tags(
                ["TrendRadar", "TrendRadar日报", "TrendRadar专题", "db-trendradar-daily", "专题简报", date_str[:7]]
            ),
            "title": title,
            "tr-char-count": str(char_cnt),
            "tr-date": date_str,
            "tr-events-count": "1",
            "tr-highlights": sp["headline"],
            "tr-hotlist-count": str(hotlist_count),
            "tr-hotlist-ref": f"TrendRadar/热榜/{date_str}" if has_hotlist else "",
            "tr-month": date_str[:7],
            "tr-source": sp["source"],
            "tr-urls-count": str(url_cnt),
            "tr-word-k": f"{char_cnt / 1000:.1f} 千字",
            "type": "text/markdown",
        }
        safe_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", sp["slug"])
        write_tid_file(OUT_DIR / "specials" / f"special_{date_str}_{safe_slug}.tid", headers, body)
        counts["special_briefs"] += 1

    # 3. Export all 22 daily multi-platform raw hotlist snapshots
    total_hotlist_items = 0
    for idx, date_str in enumerate(all_hotlist_dates):
        ddata = news_by_date[date_str]
        total_hotlist_items += ddata["total_items"]
        prev_dt = all_hotlist_dates[idx - 1] if idx > 0 else None
        next_dt = all_hotlist_dates[idx + 1] if idx + 1 < len(all_hotlist_dates) else None
        daily_exists = date_str in known_daily_set
        body = build_hotlist_tiddler_body(date_str, ddata, daily_exists, prev_dt, next_dt)
        ts_tw = tw_date_timestamp(date_str, hour_utc=12, minute=35)
        headers = {
            "caption": f"{date_str} 全平台热榜（{ddata['total_items']} 条）",
            "created": ts_tw,
            "modified": ts_tw,
            "note-title": f"{date_str} 全平台原始热榜快照",
            "tags": format_tw_tags(
                ["TrendRadar", "TrendRadar热榜", "db-trendradar-hotlist", date_str[:7]]
            ),
            "title": f"TrendRadar/热榜/{date_str}",
            "tr-crawl-time": ddata["last_crawl"] or "—",
            "tr-daily-ref": f"TrendRadar/日报/{date_str}" if daily_exists else "",
            "tr-date": date_str,
            "tr-items-count": str(ddata["total_items"]),
            "tr-month": date_str[:7],
            "tr-platforms-count": str(ddata["platform_count"]),
            "type": "text/markdown",
        }
        write_tid_file(OUT_DIR / "hotlist" / f"hotlist_{date_str}.tid", headers, body)
        counts["hotlist_snapshots"] += 1

    # 4. Export cross-day trending statistics, GitHub Trending leaderboard, and interest rubric
    now_tw = tw_timestamp()
    stats_body = build_cross_day_stats_tiddler(news_by_date, platform_names, daily_reports)
    write_tid_file(
        OUT_DIR / "TrendRadar_跨日高频话题统计.tid",
        {
            "created": now_tw,
            "modified": now_tw,
            "note-title": "TrendRadar 跨日高频话题与全量采集统计",
            "tags": format_tw_tags(["TrendRadar", "TrendRadar统计", "导航"]),
            "title": STATS_TITLE,
            "type": "text/markdown",
        },
        stats_body,
    )
    counts["meta_tiddlers"] += 1

    gh_body, gh_repo_count = build_github_leaderboard_tiddler(news_by_date, gh_rss)
    write_tid_file(
        OUT_DIR / "TrendRadar_GitHub每日趋势汇总.tid",
        {
            "created": now_tw,
            "modified": now_tw,
            "note-title": "TrendRadar GitHub 每日趋势跨日汇总榜",
            "tags": format_tw_tags(["TrendRadar", "TrendRadar统计", "GitHub开源趋势", "导航"]),
            "title": GITHUB_TITLE,
            "type": "text/markdown",
        },
        gh_body,
    )
    counts["meta_tiddlers"] += 1

    if INTERESTS_FILE.exists():
        raw_int = INTERESTS_FILE.read_text(encoding="utf-8")
        int_body = (
            f"> [[返回数据库|{DATABASE_TITLE}]] · [[跨日高频话题统计|{STATS_TITLE}]]\n\n"
            f"# TrendRadar 个人兴趣基线配置（`ai_interests.txt`）\n\n"
            f"以下为每日 `TrendRadar` 热门话题筛选、优先级排序与降噪过滤所使用的口径说明：\n\n"
            f"```text\n{raw_int.strip()}\n```\n"
        )
        write_tid_file(
            OUT_DIR / "TrendRadar_兴趣基线配置.tid",
            {
                "created": now_tw,
                "modified": now_tw,
                "note-title": "TrendRadar 个人兴趣基线配置",
                "tags": format_tw_tags(["TrendRadar", "TrendRadar配置"]),
                "title": INTERESTS_TITLE,
                "type": "text/markdown",
            },
            int_body,
        )
        counts["meta_tiddlers"] += 1

    # 5. Export native TiddlyWiki interactive database portal
    earliest = min(all_daily_dates[0], all_hotlist_dates[0])
    latest = max(all_daily_dates[-1], all_hotlist_dates[-1])
    total_reports = counts["daily_reports"] + counts["special_briefs"]
    db_body = build_database_portal_tiddler(
        earliest_date=earliest,
        latest_date=latest,
        total_days=len(all_hotlist_dates),
        total_reports=total_reports,
        total_topics=counts["atomic_topics"],
        total_hotlist_items=total_hotlist_items,
        gh_repo_count=gh_repo_count,
    )
    write_tid_file(
        OUT_DIR / "TrendRadar_热门话题数据库.tid",
        {
            "created": now_tw,
            "modified": now_tw,
            "tags": format_tw_tags(["数据库", "导航", "TrendRadar"]),
            "title": DATABASE_TITLE,
            "type": "text/vnd.tiddlywiki",
        },
        db_body,
    )
    counts["portal_tiddlers"] += 1

    # 6. Strict leak/secret check across all generated tiddlers
    alerts = scan_secrets(OUT_DIR)
    if alerts:
        raise SystemExit(f"ABORTED: Sanitization/secret alert detected: {alerts[:10]}")

    # Print structured summary
    domain_counts = Counter(t["domain"] for t in all_topics)
    print(f"TrendRadar export completed -> {OUT_DIR}")
    print(f"  Date range: {earliest} .. {latest}")
    print(f"  Daily reports: {counts['daily_reports']} (Antigravity: {len(ag_digests)}, Goose: {len(goose_daily)})")
    print(f"  Special briefs: {counts['special_briefs']}")
    print(f"  Atomic deep-dive topics: {counts['atomic_topics']}")
    for d in DOMAIN_ORDER:
        print(f"    - {d}: {domain_counts.get(d, 0)}")
    print(f"  Raw hotlist snapshots: {counts['hotlist_snapshots']} days ({total_hotlist_items:,} items)")
    print(f"  GitHub Trending unique repos: {gh_repo_count}")
    print(f"  Meta & portal tiddlers: {counts['meta_tiddlers'] + counts['portal_tiddlers']}")
    print(f"  Total .tid files written: {sum(counts.values())}")


if __name__ == "__main__":
    main()
