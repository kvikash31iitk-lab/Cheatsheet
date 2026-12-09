#!/usr/bin/env python3
"""Batch processor for CivilsTap lectures queued via the Chrome Extension.

Option B:
1. Automatically ingests queue from Chrome Extension LevelDB, Downloads, or civilstap_queue.json.
2. Downloads complete HD video (.mp4) via ffmpeg stream copy with required Akamai authentication headers.
3. Extracts audio (.mp3) and transcribes with Groq Whisper cascade.
4. Intelligently infers clean Subject and Lecture Title via Gemini if scraped name was a generic fallback.
5. Authors Refined Cheatsheet with Gemini.
6. Renders publication-ready PDF in C:/Users/HP/Desktop/Civils Tap/<Subject>/<Title>.pdf.
7. Updates queue manifest with status='completed'.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.author import author_refined_cheatsheet, _author_gemini
from scripts.build_cheatsheet_refined import build as build_cheatsheet_refined
from scripts.transcribe_with_frames import (
    probe_duration,
    split_audio,
    transcribe_chunks,
    write_outputs,
)

DEFAULT_OUTPUT_ROOT = Path.home() / "Desktop" / "Civils Tap"
CHROME_EXT_ID = "epbachlfoibejebijcfeenfbijianpbd"


def find_media_binary(name: str) -> str | None:
    """Locate ffmpeg or ffprobe across PATH, local bin/, WinGet, and common folders."""
    found = shutil.which(name)
    if found:
        return found

    exe = f"{name}.exe" if sys.platform == "win32" else name
    local_candidates = [
        PROJECT_ROOT / exe,
        PROJECT_ROOT / "bin" / exe,
        Path(r"C:\ffmpeg\bin") / exe,
        Path(r"C:\Program Files\ffmpeg\bin") / exe,
        Path(r"C:\ProgramData\chocolatey\bin") / exe,
    ]
    for cand in local_candidates:
        if cand.is_file():
            return str(cand)

    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        pattern = str(Path(local_app) / "Microsoft" / "WinGet" / "Packages" / "*FFmpeg*" / "**" / exe)
        matches = glob.glob(pattern, recursive=True)
        if matches:
            return matches[0]
    return None


def ensure_media_binaries_on_path() -> None:
    """Prepend discovered ffmpeg/ffprobe directory onto PATH for child subprocesses."""
    for bin_name in ("ffmpeg", "ffprobe"):
        path = find_media_binary(bin_name)
        if path:
            bin_dir = str(Path(path).resolve().parent)
            cur_path = os.environ.get("PATH", "")
            if bin_dir.lower() not in cur_path.lower():
                os.environ["PATH"] = f"{bin_dir}{os.pathsep}{cur_path}"


def get_stream_headers(item: dict[str, Any], stream_url: str) -> str:
    """Generate appropriate Referer and Origin headers for Akamai streams."""
    referer = item.get("referer") or "https://login.civilstap.in/"
    origin = item.get("origin") or "https://login.civilstap.in"
    origin = origin.rstrip("/")
    referer = referer if referer.endswith("/") else f"{referer}/"

    return (
        f"Referer: {referer}\r\n"
        f"Origin: {origin}\r\n"
        "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36\r\n"
    )


def clean_filename(name: str) -> str:
    """Sanitize strings for safe Windows filesystem paths."""
    clean = re.sub(r'[\\/*?:"<>|]', "_", name or "").strip()
    return re.sub(r"\s+", " ", clean) or "Untitled"


ALLOWED_STREAM_HOSTS = ("classplusapp.com", "classplus.co", "civilstap.in")
_EXP_RE = re.compile(r"(?:hdntl|hdnts)=[^/]*?\bexp=(\d+)")
_ISO_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
_ASSET_TRIM_RE = re.compile(r"/(?:hdntl|hdnts)=.*$", re.IGNORECASE)
_PLAYLIST_TAIL_RE = re.compile(r"/(?:master|playlist|\d+p\d*)\.m3u8$", re.IGNORECASE)


def _media_asset_key(url: str) -> str:
    """Return stable stream asset key without expiring tokens or playlist quality filename."""
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        path = _ASSET_TRIM_RE.sub("", parsed.path)
        path = _PLAYLIST_TAIL_RE.sub("", path)
        return f"{parsed.netloc.lower()}{path}"
    except Exception:
        return url.split("?", 1)[0]


def _is_civilstap_stream_url(url: str) -> bool:
    """Return True when stream URL belongs to a CivilsTap / Classplus host."""
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return False
    return any(host == h or host.endswith(f".{h}") for h in ALLOWED_STREAM_HOSTS)


def _is_stream_token_expired(url: str, now_ts: float | None = None) -> bool:
    """Return True if URL uses a dead hdnts token or an already-expired hdntl exp timestamp."""
    if "hdnts=" in url and "hdntl=" not in url:
        return True
    m = _EXP_RE.search(url)
    if m:
        exp_ts = int(m.group(1))
        if exp_ts < int(now_ts if now_ts is not None else time.time()):
            return True
    return False


def _has_cached_video(item: dict[str, Any]) -> bool:
    """Return True if a usable local video_hd.mp4 already exists for this item."""
    key = clean_filename(item.get("id") or item.get("title") or "")
    if not key:
        return False
    cached = PROJECT_ROOT / "data" / "civilstap-work" / key / "video_hd.mp4"
    try:
        return cached.exists() and cached.stat().st_size > 100 * 1024
    except OSError:
        return False


def _snapshot_recency_key(
    data: list[dict[str, Any]], is_log: int, mtime: float, offset: int
) -> tuple[str, int, float, int]:
    """Rank LevelDB queue snapshots by newest valid ISO timestamp, WAL log preference, mtime, and offset."""
    # Validate ISO format so LevelDB 32KB block-split control bytes (e.g. '20L\\x01...') cannot outrank real dates
    max_ts = max(
        (
            str(ts)
            for x in data
            if isinstance(x, dict)
            for ts in (x.get("updated_at") or x.get("added_at") or "",)
            if _ISO_TS_RE.match(str(ts))
        ),
        default="",
    )
    return (max_ts, is_log, mtime, offset)


def _extract_queue_arrays_from_leveldb(ext_dir: Path) -> list[dict[str, Any]]:
    """Extract the chronologically latest valid civilstap_queue JSON array from a Chromium LevelDB folder."""
    best_items: list[dict[str, Any]] = []
    best_score: tuple[str, int, float, int] | None = None
    files = list(ext_dir.glob("*.log")) + list(ext_dir.glob("*.ldb"))
    for f in sorted(files, key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            st = f.stat()
            raw = f.read_bytes().decode("utf-8", errors="ignore")
        except OSError:
            continue
        is_log = 1 if f.suffix.lower() == ".log" else 0
        pos = 0
        while True:
            idx = raw.find("civilstap_queue", pos)
            if idx == -1:
                break
            pos = idx + 15
            chunk = raw[idx:]
            start = chunk.find("[")
            if start == -1 or start > 200:
                continue
            depth = 0
            in_str = False
            esc = False
            end = -1
            for i in range(start, len(chunk)):
                ch = chunk[i]
                if esc:
                    esc = False
                    continue
                if ch == "\\" and in_str:
                    esc = True
                    continue
                if ch == '"':
                    in_str = not in_str
                    continue
                if not in_str:
                    if ch == "[":
                        depth += 1
                    elif ch == "]":
                        depth -= 1
                        if depth == 0:
                            end = i + 1
                            break
            if end != -1:
                try:
                    data = json.loads(chunk[start:end], strict=False)
                    if (
                        isinstance(data, list)
                        and any(isinstance(x, dict) and x.get("stream_url") for x in data)
                    ):
                        # Compare chronologically rather than by array length so cleared/smaller newer queues win
                        score = _snapshot_recency_key(data, is_log, st.st_mtime, idx)
                        if best_score is None or score > best_score:
                            best_score = score
                            best_items = data
                except Exception:
                    pass
    return best_items


def ingest_chrome_extension_db() -> list[dict[str, Any]]:
    """Scan all Chromium profiles & extension IDs (portable across different PCs/installs)."""
    local_app = os.environ.get("LOCALAPPDATA")
    if not local_app:
        return []

    base_app = Path(local_app)
    browser_roots = [
        base_app / "Google" / "Chrome" / "User Data",
        base_app / "Microsoft" / "Edge" / "User Data",
        base_app / "BraveSoftware" / "Brave-Browser" / "User Data",
    ]

    merged: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for user_data in browser_roots:
        if not user_data.is_dir():
            continue
        for ext_settings in user_data.glob("*/Local Extension Settings/*"):
            if not ext_settings.is_dir():
                continue
            items = _extract_queue_arrays_from_leveldb(ext_settings)
            if items:
                print(
                    f"[CivilsTap] Discovered {len(items)} lecture(s) in "
                    f"{user_data.parent.name} ({ext_settings.parent.parent.name} / {ext_settings.name[:8]}...)"
                )
                for it in items:
                    u = (it.get("stream_url") or "").strip()
                    if u and u not in seen_urls:
                        seen_urls.add(u)
                        merged.append(it)
    return merged


def _find_matching_item(items: list[dict[str, Any]], candidate: dict[str, Any]) -> dict[str, Any] | None:
    """Find an existing item matching candidate for the same underlying video asset."""
    cand_id = candidate.get("id")
    cand_key = _media_asset_key(candidate.get("stream_url") or "")
    cand_subj = clean_filename(candidate.get("subject") or "")
    cand_title = clean_filename(candidate.get("title") or "")
    for existing in items:
        ex_key = _media_asset_key(existing.get("stream_url") or "")
        # Distinct video assets must remain separate queue entries even when they share a lecture title
        if cand_key and ex_key and cand_key != ex_key:
            continue
        if cand_key and ex_key and cand_key == ex_key:
            return existing
        if cand_id and existing.get("id") == cand_id:
            return existing
        if (
            cand_title
            and clean_filename(existing.get("subject") or "") == cand_subj
            and clean_filename(existing.get("title") or "") == cand_title
        ):
            return existing
    return None


def load_queue_file(output_root: Path = DEFAULT_OUTPUT_ROOT) -> tuple[Path, list[dict[str, Any]]]:
    """Find and merge the active queue file across common paths and Chrome DB."""
    output_root.mkdir(parents=True, exist_ok=True)
    target_queue_path = output_root / "civilstap_queue.json"

    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    now_ts = time.time()

    def add_items(source_items: list[dict[str, Any]], src_label: str) -> None:
        added = 0
        refreshed = 0
        skipped_expired = 0
        skipped_non_course = 0
        is_saved_queue = src_label == target_queue_path.name

        for it in source_items:
            url = (it.get("stream_url") or "").strip()
            if not url:
                continue

            status = it.get("status")
            if status != "completed" and (
                any(ord(ch) < 32 for ch in url) or not _is_civilstap_stream_url(url)
            ):
                skipped_non_course += 1
                continue

            expired_now = status == "token_expired" or (
                status != "completed"
                and _is_stream_token_expired(url, now_ts)
                and not _has_cached_video(it)
            )
            if expired_now:
                if is_saved_queue:
                    # Keep saved token_expired entries in seen_urls so Chrome DB does not re-ingest them as pending
                    if url not in seen_urls:
                        it["status"] = "token_expired"
                        it.setdefault(
                            "error",
                            "Akamai 24h stream token expired. Re-click/play lecture in CivilsTap Chrome to refresh.",
                        )
                        seen_urls.add(url)
                        items.append(it)
                else:
                    if url not in seen_urls:
                        skipped_expired += 1
                continue

            if url in seen_urls:
                for existing in items:
                    if existing.get("stream_url") == url and status == "completed":
                        existing["status"] = "completed"
                        existing["video_path"] = it.get("video_path")
                        existing["pdf_path"] = it.get("pdf_path")
                continue

            # Upgrade an existing token_expired/failed entry in place when a fresh URL arrives for the same lecture
            match = _find_matching_item(items, it)
            if match is not None and not is_saved_queue:
                if match.get("status") == "completed":
                    seen_urls.add(url)
                    continue
                if match.get("status") in ("token_expired", "failed", "pending"):
                    match["stream_url"] = url
                    match["status"] = "pending"
                    match.pop("error", None)
                    if it.get("updated_at"):
                        match["updated_at"] = it["updated_at"]
                    seen_urls.add(url)
                    refreshed += 1
                    continue

            seen_urls.add(url)
            items.append(it)
            added += 1

        if added > 0:
            print(f"[CivilsTap] Ingested {added} new lecture(s) from {src_label}")
        if refreshed > 0:
            print(f"[CivilsTap] Refreshed {refreshed} expired/failed lecture(s) from {src_label}")
        if skipped_expired > 0:
            print(
                f"[CivilsTap] Skipped {skipped_expired} expired stream(s) in {src_label} "
                "(re-play in CivilsTap Chrome for 24h token)"
            )
        if skipped_non_course > 0:
            print(f"[CivilsTap] Filtered {skipped_non_course} non-CivilsTap stream(s) from {src_label}")

    # 1. Existing target queue file
    if target_queue_path.exists():
        try:
            curr_data = json.loads(target_queue_path.read_text(encoding="utf-8"))
            if isinstance(curr_data, list):
                add_items(curr_data, target_queue_path.name)
        except Exception as exc:
            print(f"[CivilsTap] Warning: could not read {target_queue_path}: {exc}")

    # 2. Check Downloads folder for fresh exports (including civilstap_queue (1).json etc.)
    downloads_dir = Path.home() / "Downloads"
    if downloads_dir.is_dir():
        for dl_queue in sorted(downloads_dir.glob("civilstap_queue*.json"), key=lambda p: p.stat().st_mtime):
            try:
                dl_data = json.loads(dl_queue.read_text(encoding="utf-8"))
                if isinstance(dl_data, list):
                    add_items(dl_data, f"Downloads/{dl_queue.name}")
                    dl_queue.unlink(missing_ok=True)
            except Exception as exc:
                print(f"[CivilsTap] Could not read {dl_queue.name}: {exc}")

    # 3. Ingest directly from Chrome Extension storage
    chrome_items = ingest_chrome_extension_db()
    if chrome_items:
        add_items(chrome_items, "Chrome Extension Storage")

    # 4. Fallback to data/ dir
    data_queue = PROJECT_ROOT / "data" / "civilstap_queue.json"
    if data_queue.exists():
        try:
            dq_data = json.loads(data_queue.read_text(encoding="utf-8"))
            if isinstance(dq_data, list):
                add_items(dq_data, "data/civilstap_queue.json")
        except Exception:
            pass

    # Save consolidated
    target_queue_path.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")
    return target_queue_path, items


def save_queue(queue_path: Path, items: list[dict[str, Any]]) -> None:
    queue_path.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")


def format_bytes(num_bytes: int) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if num_bytes < 1024.0:
            return f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024.0
    return f"{num_bytes:.1f} TB"


def infer_subject_and_title(transcript_text: str, current_subject: str, current_title: str) -> tuple[str, str]:
    """Use Gemini to infer clean Subject and Lecture Title if currently generic/fallback."""
    is_generic_subject = (
        not current_subject
        or "UPDATE" in current_subject.upper()
        or current_subject.lower() in ("general", "general studies", "unknown")
    )
    is_generic_title = (
        not current_title
        or current_title.startswith("Lecture_202")
        or current_title.lower() in ("untitled", "unknown")
    )

    if not is_generic_subject and not is_generic_title:
        return current_subject, current_title

    snippet = transcript_text[:3000].strip()
    if not snippet or len(snippet) < 40:
        return current_subject, current_title

    prompt = f"""You are an expert academic organizer for UPSC EPFO / APFC CivilsTap courses.
Below is the opening transcript of a lecture:
\"\"\"{snippet}\"\"\"

Determine:
1. The Subject (e.g. Reasoning, Industrial Relations & Labour Laws, Indian Polity, Social Security, General Accounting Principles, Quantitative Aptitude, Indian Economy, General Science).
2. The specific Lecture Topic Title (e.g. "Alphabet Test - Basics & Opposites", "Lecture 1 - Introduction to Labour Laws", "Coding Decoding Practice").

Return ONLY valid JSON matching this schema:
{{"subject": "<Clean Subject Name>", "title": "<Clean Lecture Title>"}}
"""
    try:
        raw_res = _author_gemini(
            system="You are an expert academic classifier. Output ONLY valid JSON, no markdown explanation.",
            user=prompt,
            max_tokens=400,
        )
        # Parse JSON
        m = re.search(r"\{.*\}", raw_res, re.DOTALL)
        if m:
            data = json.loads(m.group(0))
            new_subject = (data.get("subject") or "").strip()
            new_title = (data.get("title") or "").strip()
            if new_subject and is_generic_subject:
                current_subject = clean_filename(new_subject)
            if new_title and is_generic_title:
                current_title = clean_filename(new_title)
            print(f"  [✓] Auto-identified Lecture: [{current_subject}] {current_title}")
    except Exception as exc:
        print(f"  [!] Subject/Title inference note: {exc}")

    return current_subject, current_title


def is_valid_media(file_path: Path) -> bool:
    if not file_path.exists() or file_path.stat().st_size < 1024 * 100:
        return False
    try:
        res = subprocess.run(["ffprobe", "-v", "error", str(file_path)], capture_output=True)
        return res.returncode == 0
    except Exception:
        return False


def process_lecture(item: dict[str, Any], output_root: Path, save_video: bool = True) -> bool:
    subject = clean_filename(item.get("subject") or "General Studies")
    title = clean_filename(item.get("title") or f"Lecture_{int(time.time())}")
    stream_url = item.get("stream_url") or ""

    if not stream_url:
        print(f"  [!] Missing stream URL for '{title}'; skipping.")
        return False

    work_dir = PROJECT_ROOT / "data" / "civilstap-work" / clean_filename(item.get("id") or title)
    work_dir.mkdir(parents=True, exist_ok=True)

    temp_video_path = work_dir / "video_hd.mp4"
    audio_path = work_dir / "session_full.mp3"
    stream_headers = get_stream_headers(item, stream_url)

    print(f"\n{'='*70}")
    print(f"Queued Item : [{subject}] {title}")
    print(f"Stream URL  : {stream_url[:70]}...")
    print(f"{'='*70}")

    # Step 1: Download Video with Akamai auth headers
    if save_video:
        if temp_video_path.exists() and not is_valid_media(temp_video_path):
            print(f"  [!] Detected corrupt/incomplete video file; removing and re-downloading...")
            temp_video_path.unlink(missing_ok=True)

        if temp_video_path.exists() and is_valid_media(temp_video_path):
            print(f"  [1/5] Video stream already cached: ({format_bytes(temp_video_path.stat().st_size)})")
        else:
            print(f"  [1/5] Downloading HD video (.mp4) stream copy via ffmpeg...")
            t0 = time.time()
            cmd_video = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-headers", stream_headers,
                "-i", stream_url,
                "-c", "copy",
                "-bsf:a", "aac_adtstoasc",
                str(temp_video_path),
            ]
            res = subprocess.run(cmd_video, capture_output=True, text=True)
            if res.returncode != 0:
                # Retry basic stream copy without bsf if needed
                cmd_retry = [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-headers", stream_headers,
                    "-i", stream_url,
                    "-c", "copy",
                    str(temp_video_path),
                ]
                res_retry = subprocess.run(cmd_retry, capture_output=True, text=True)
                if res_retry.returncode != 0:
                    err_text = (res.stderr or res_retry.stderr or "").strip()
                    if "403 Forbidden" in err_text:
                        print("  [!] 403 Forbidden: Akamai CDN stream token expired.")
                        print("      (This URL had a short-lived hdnts handshake token).")
                        print("      To download this video, please click/play it again to capture a fresh 24h stream.")
                        item["status"] = "token_expired"
                        item["error"] = "Token expired (403 Forbidden). Re-click in portal to capture fresh 24h stream."
                    else:
                        print(f"  [!] Video download failed: {err_text}")
                        item["status"] = "failed"
                        item["error"] = f"Video download failed: {err_text}"
                    return False
            el = time.time() - t0
            size_str = format_bytes(temp_video_path.stat().st_size) if temp_video_path.exists() else "0 B"
            print(f"  [✓] Video saved ({size_str}) in {el:.1f}s")

    # Step 2: Extract / Decode Audio for Whisper
    if audio_path.exists() and audio_path.stat().st_size > 50 * 1024:
        print(f"  [2/5] Audio track ready: {audio_path.name}")
    else:
        print(f"  [2/5] Extracting audio track for transcription...")
        src_for_audio = str(temp_video_path) if temp_video_path.exists() else stream_url
        cmd_audio = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        ]
        if src_for_audio.startswith("http"):
            cmd_audio.extend(["-headers", stream_headers])
        cmd_audio.extend([
            "-i", src_for_audio,
            "-vn", "-ac", "1", "-ar", "16000", "-b:a", "64k",
            str(audio_path),
        ])
        res_a = subprocess.run(cmd_audio, capture_output=True, text=True)
        if res_a.returncode != 0:
            print(f"  [!] Audio extraction failed: {res_a.stderr}")
            return False
        print(f"  [✓] Audio decoded: {format_bytes(audio_path.stat().st_size)}")

    duration_secs = probe_duration(audio_path)

    # Step 3: Transcription
    transcript_txt = work_dir / "transcript.txt"
    if transcript_txt.exists() and transcript_txt.stat().st_size > 100:
        print(f"  [3/5] Transcript cached ({transcript_txt.stat().st_size} bytes)")
    else:
        print(f"  [3/5] Transcribing audio ({duration_secs / 60:.1f} mins) with Whisper cascade...")
        t0 = time.time()
        chunks = split_audio(audio_path, work_dir)
        segments = transcribe_chunks(chunks)
        write_outputs(segments, work_dir, None)
        print(f"  [✓] Transcribed {len(segments)} segments in {time.time() - t0:.1f}s")

    transcript_content = transcript_txt.read_text(encoding="utf-8", errors="replace")

    # Intelligent Auto-Titler: Check if Subject / Title should be resolved from transcript
    resolved_subject, resolved_title = infer_subject_and_title(transcript_content, subject, title)
    subject = clean_filename(resolved_subject)
    title = clean_filename(resolved_title)
    item["subject"] = subject
    item["title"] = title

    # Organize files in final destination: Output Root / Subject / Title.*
    subject_dir = output_root / subject
    subject_dir.mkdir(parents=True, exist_ok=True)

    candidate_title = title
    part = 2
    while True:
        final_video_path = subject_dir / f"{candidate_title}.mp4"
        final_pdf_path = subject_dir / f"{candidate_title}.pdf"
        final_md_path = subject_dir / f"{candidate_title}.md"
        owns_vid = item.get("video_path") == str(final_video_path)
        diff_video_on_disk = (
            not owns_vid
            and final_video_path.exists()
            and final_video_path.stat().st_size > 1024 * 1024
            and abs(probe_duration(final_video_path) - duration_secs) > 15
        )
        if not diff_video_on_disk:
            break
        candidate_title = f"{title} (Part {part})"
        part += 1

    if candidate_title != title:
        title = candidate_title
        item["title"] = title
        print(f"  [!] Another video already occupies base filename; saving as '{title}'")

    if save_video and temp_video_path.exists():
        if not final_video_path.exists() or final_video_path.stat().st_size < 1024 * 1024:
            shutil.copy2(temp_video_path, final_video_path)
            print(f"  [✓] Video saved -> {final_video_path}")

    # Step 4: Author Refined Cheatsheet Notes
    if final_md_path.exists() and final_md_path.stat().st_size > 500:
        print(f"  [4/5] Notes markdown cached: {final_md_path.name}")
        md_text = final_md_path.read_text(encoding="utf-8")
    else:
        print(f"  [4/5] Authoring Refined Cheatsheet with Gemini...")
        t0 = time.time()
        md_text = author_refined_cheatsheet(
            transcript_txt,
            title_hint=f"{subject} - {title}",
            duration_seconds=duration_secs,
        )
        final_md_path.write_text(md_text, encoding="utf-8")
        print(f"  [✓] Notes authored ({len(md_text)} chars) in {time.time() - t0:.1f}s")

    # Step 5: Render Styled PDF
    print(f"  [5/5] Building publication-ready PDF via ReportLab...")
    t0 = time.time()
    build_cheatsheet_refined(
        final_md_path,
        final_pdf_path,
        title=f"{subject}: {title}",
    )
    print(f"  [✓] PDF generated -> {final_pdf_path.name} in {time.time() - t0:.1f}s")

    item["status"] = "completed"
    item["video_path"] = str(final_video_path) if final_video_path.exists() else None
    item["pdf_path"] = str(final_pdf_path)
    item["md_path"] = str(final_md_path)
    item["completed_at"] = datetime.now(timezone.utc).isoformat()
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Process CivilsTap lecture queue.")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_ROOT, help="Output root folder")
    parser.add_argument("--no-video", action="store_true", help="Download audio only, skip HD .mp4 video")
    parser.add_argument("--subject", type=str, default="", help="Only process matching subject")
    parser.add_argument("--force", action="store_true", help="Re-process already completed lectures")
    parser.add_argument("--limit", type=int, default=0, help="Limit number of lectures to process in this run")
    parser.add_argument("--clean-expired", action="store_true", help="Remove expired token items from queue")
    args = parser.parse_args()

    ensure_media_binaries_on_path()
    queue_path, items = load_queue_file(args.output_dir)
    print(f"\n[CivilsTap Queue Processor]")
    print(f"Queue File  : {queue_path}")
    print(f"Output Root : {args.output_dir}")
    print(f"Save Video  : {not args.no_video} (Option B)")

    if args.clean_expired:
        before = len(items)
        items = [it for it in items if it.get("status") != "token_expired"]
        save_queue(queue_path, items)
        print(f"[CivilsTap] Cleaned {before - len(items)} expired token entries from queue.")

    completed_count = sum(1 for it in items if it.get("status") == "completed")
    expired_count = sum(1 for it in items if it.get("status") == "token_expired")

    pending = [
        it for it in items
        if (args.force or it.get("status") not in ("completed", "token_expired"))
        and (not args.subject or args.subject.lower() in (it.get("subject") or "").lower())
    ]

    print(f"Total Items   : {len(items)}")
    print(f"Completed     : {completed_count}")
    if expired_count:
        print(f"Token Expired : {expired_count} (re-click in CivilsTap to re-capture with 24h token)")
    print(f"To Process    : {len(pending)}")

    if not pending:
        print("\nAll queued lectures are already completed! Use --force to re-process.")
        return

    if args.limit > 0:
        pending = pending[:args.limit]
        print(f"Limited run : Processing first {len(pending)} lecture(s).")

    success_count = 0
    fail_count = 0

    for idx, item in enumerate(pending, 1):
        print(f"\n[{idx}/{len(pending)}] Processing: {item.get('subject')} / {item.get('title')}")
        try:
            ok = process_lecture(item, args.output_dir, save_video=not args.no_video)
            if ok:
                success_count += 1
            else:
                fail_count += 1
        except Exception as exc:
            print(f"  [ERROR] Failed processing {item.get('title')}: {exc}")
            item["status"] = "failed"
            item["error"] = str(exc)
            fail_count += 1
        finally:
            save_queue(queue_path, items)

    print(f"\n{'='*70}")
    print(f"Batch Complete: {success_count} succeeded, {fail_count} failed.")
    print(f"All files saved to: {args.output_dir}")
    print(f"{'='*70}\n")


if __name__ == "__main__":
    main()
