#!/usr/bin/env python3
"""Multi-Source Lecture Elaboration Engine.

Fuses:
  1. Lecture Video (.mp4 / cached CivilsTap or Studio Whisper transcript)
  2. Existing Base Cheatsheet (.md, optional)
  3. Handout PDF(s) (digital PyMuPDF text + Gemini Vision OCR for scanned slides)
  4. MCQ Bank PDF(s) (auto-indexed by topic sections and answer-key solutions)

Outputs publication-grade elaborated Markdown + ReportLab PDF (using scripts/rebuild_pdf.py)
and optionally syncs to `<Subject>/<Subject> pdf/` alongside root `<Subject>/`.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Optional

import fitz  # PyMuPDF

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv

load_dotenv(PROJECT_ROOT / ".env", override=True)

from bot.author import _author, _author_gemini
from scripts.rebuild_pdf import render_md_file
from scripts.transcribe_with_frames import probe_duration, split_audio, transcribe_chunks, write_outputs

CIVILSTAP_WORK_ROOT = PROJECT_ROOT / "data" / "civilstap-work"
STUDIO_WORK_ROOT = PROJECT_ROOT / "data" / "studio-work"
STUDIO_WORK_ROOT.mkdir(parents=True, exist_ok=True)
TEXT_CACHE_DIR = STUDIO_WORK_ROOT / "_pdf_text_cache"
TEXT_CACHE_DIR.mkdir(parents=True, exist_ok=True)

_FOOTER_RE = re.compile(
    r"^(Website\s*:|Contact\s*us\s*:|Call\s*@|Civilstap22@|www\.civilstap)",
    re.IGNORECASE,
)
_AGGREGATE_PDF_RE = re.compile(
    r"(^(\d+-\d+|Complete|POLITY|MODERN\s+\d+-\d+)|^polity\s+\d+|^modern\s+\d+|^test)",
    re.IGNORECASE,
)


def clean_filename(name: str) -> str:
    clean = re.sub(r'[\\/*?:"<>|]', "_", name or "").strip()
    return re.sub(r"\s+", " ", clean) or "Untitled"


def _lecture_sort_key(stem: str) -> tuple[int, str]:
    m = re.search(r"Lecture\s+(\d+)", stem, re.IGNORECASE)
    return (int(m.group(1)) if m else 9999, stem.lower())


def _dedup_pdf_paths(paths: list[Path]) -> list[Path]:
    """Keep unique PDFs by (file_size, normalized_stem) so '(1).pdf' browser duplicates are ignored."""
    by_sig: dict[tuple[int, str], Path] = {}
    for p in sorted(paths, key=lambda x: (len(x.name), x.name.lower())):
        if not p.is_file() or p.suffix.lower() != ".pdf":
            continue
        norm = re.sub(r"\s*\(\d+\)$", "", p.stem).strip().lower()
        sig = (p.stat().st_size, norm)
        if sig not in by_sig:
            by_sig[sig] = p
    return sorted(by_sig.values(), key=lambda x: x.name.lower())


def find_cached_transcript(video_path: Optional[Path] = None, stem: Optional[str] = None) -> Optional[Path]:
    """Locate an existing Whisper transcript in civilstap_queue.json, civilstap-work, or studio-work."""
    vsize = video_path.stat().st_size if video_path and video_path.exists() else 0

    # 1. Studio local cache keyed by video size + stem
    if stem:
        slug = clean_filename(stem)
        cand = STUDIO_WORK_ROOT / slug / "transcript.txt"
        if cand.exists() and cand.stat().st_size > 200:
            return cand

    # 2. Match against Desktop/Civils Tap/civilstap_queue.json
    q_file = Path.home() / "Desktop" / "Civils Tap" / "civilstap_queue.json"
    if q_file.exists():
        try:
            q = json.loads(q_file.read_text(encoding="utf-8", errors="ignore"))
            for it in q:
                wid = it.get("id") or ""
                if not wid:
                    continue
                tr = CIVILSTAP_WORK_ROOT / clean_filename(wid) / "transcript.txt"
                if not (tr.exists() and tr.stat().st_size > 200):
                    continue
                vp = it.get("video_path") or ""
                mp = it.get("md_path") or ""
                if video_path and vp and Path(vp).resolve() == video_path.resolve():
                    return tr
                if stem and mp and Path(mp).stem.lower() == stem.lower():
                    return tr
        except Exception:
            pass

    # 3. Exact MP4 byte-size match across data/civilstap-work/*/video_hd.mp4
    if vsize > 100_000 and CIVILSTAP_WORK_ROOT.is_dir():
        for wd in CIVILSTAP_WORK_ROOT.iterdir():
            if not wd.is_dir():
                continue
            vh = wd / "video_hd.mp4"
            tr = wd / "transcript.txt"
            if vh.exists() and tr.exists() and vh.stat().st_size == vsize and tr.stat().st_size > 200:
                return tr

    return None


def ensure_transcript(
    video_path: Optional[Path],
    stem: str,
    on_progress: Optional[Callable[[str], None]] = None,
) -> tuple[str, float]:
    """Return (transcript_text, duration_seconds), transcribing via Whisper only when uncached."""
    cached = find_cached_transcript(video_path, stem)
    if cached:
        txt = cached.read_text(encoding="utf-8", errors="replace")
        mp3 = cached.parent / "session_full.mp3"
        dur = probe_duration(mp3) if mp3.exists() else (probe_duration(video_path) if video_path and video_path.exists() else 0.0)
        return txt, dur

    if not video_path or not video_path.exists():
        return "", 0.0

    work_dir = STUDIO_WORK_ROOT / clean_filename(stem)
    work_dir.mkdir(parents=True, exist_ok=True)
    audio_path = work_dir / "session_full.mp3"
    tr_path = work_dir / "transcript.txt"

    if on_progress:
        on_progress(f"Extracting audio from {video_path.name}...")
    if not (audio_path.exists() and audio_path.stat().st_size > 50_000):
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "64k",
            str(audio_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"Audio extraction failed for {video_path.name}: {res.stderr[:300]}")

    dur = probe_duration(audio_path)
    if on_progress:
        on_progress(f"Transcribing {dur / 60:.1f} min via Groq Whisper...")
    chunks = split_audio(audio_path, work_dir)
    segments = transcribe_chunks(chunks)
    write_outputs(segments, work_dir, None)
    return tr_path.read_text(encoding="utf-8", errors="replace"), dur


def _vision_ocr_pages(pdf_path: Path, page_nums_1based: list[int]) -> dict[int, str]:
    """OCR image-heavy or scanned PDF pages with Gemini Vision."""
    import base64
    import requests
    from bot.config import GEMINI_API_KEY, GEMINI_API_KEYS

    keys = [k.strip() for k in (GEMINI_API_KEYS or [GEMINI_API_KEY]) if k and k.strip()]
    models = ["gemini-3-flash-preview", "gemini-3.1-flash-lite", "gemini-flash-lite-latest"]
    if not keys or not page_nums_1based:
        return {}

    doc = fitz.open(pdf_path)
    results: dict[int, str] = {}
    batch_size = 4
    try:
        for start in range(0, len(page_nums_1based), batch_size):
            batch = page_nums_1based[start : start + batch_size]
            parts: list[dict[str, Any]] = []
            for pno in batch:
                pix = doc[pno - 1].get_pixmap(dpi=150)
                parts.append({
                    "inline_data": {
                        "mime_type": "image/png",
                        "data": base64.b64encode(pix.tobytes("png")).decode("utf-8"),
                    }
                })
            parts.append({
                "text": (
                    f"Transcribe ALL text, slide bullets, tables, headings, dates, names, and MCQs from these "
                    f"{len(batch)} slide/handout pages ({batch}). Prefix each page strictly with `=== PAGE <num> ===`. "
                    f"Output clean English/Romanized text only."
                )
            })
            payload = {
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {"temperature": 0.15, "maxOutputTokens": 8000},
            }
            text_out = ""
            for key in keys[:4]:
                for mod in models:
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{mod}:generateContent?key={key}"
                    try:
                        r = requests.post(url, json=payload, headers={"Content-Type": "application/json"}, timeout=60)
                        if r.status_code == 200:
                            cands = r.json().get("candidates") or []
                            cparts = (cands[0].get("content") or {}).get("parts", []) if cands else []
                            nt = [p.get("text", "") for p in cparts if p.get("text") and not p.get("thought")]
                            text_out = "\n".join(nt or [p.get("text", "") for p in cparts if p.get("text")]).strip()
                            if text_out:
                                break
                    except Exception:
                        continue
                if text_out:
                    break

            if text_out:
                segs = re.split(r"===\s*PAGE\s+(\d+)\s*===", text_out)
                if len(segs) >= 3:
                    for i in range(1, len(segs), 2):
                        pno_hit = int(segs[i])
                        results[pno_hit] = segs[i + 1].strip()
                elif len(batch) == 1:
                    results[batch[0]] = text_out
                else:
                    for pno in batch:
                        results[pno] = text_out
    finally:
        doc.close()
    return results


def extract_pdf_pages_cached(pdf_path: Path, ocr_scanned: bool = True) -> dict[int, str]:
    """Extract cleaned per-page text for a PDF, caching results by path + mtime + size."""
    st = pdf_path.stat()
    sig = hashlib.sha1(f"{pdf_path.resolve()}|{st.st_mtime}|{st.st_size}".encode()).hexdigest()[:16]
    cache_file = TEXT_CACHE_DIR / f"{sig}.json"
    if cache_file.exists():
        try:
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
            return {int(k): v for k, v in raw.items()}
        except Exception:
            pass

    doc = fitz.open(pdf_path)
    pmap: dict[int, str] = {}
    sparse_pages: list[int] = []
    for i, pg in enumerate(doc, 1):
        lines = [ln for ln in pg.get_text("text").splitlines() if not _FOOTER_RE.match(ln.strip())]
        body = "\n".join(lines).strip()
        pmap[i] = body
        if len(body) < 80:
            sparse_pages.append(i)
    doc.close()

    if ocr_scanned and sparse_pages and len(sparse_pages) <= 45:
        ocr_res = _vision_ocr_pages(pdf_path, sparse_pages)
        for pno, txt in ocr_res.items():
            if len(txt) > len(pmap.get(pno, "")):
                pmap[pno] = txt

    cache_file.write_text(json.dumps({str(k): v for k, v in pmap.items()}, ensure_ascii=False), encoding="utf-8")
    return pmap


def inspect_handout_summary(pdf_path: Path) -> dict[str, Any]:
    """Extract fast structural summary for a handout/MCQ PDF (no heavy OCR during quick scan)."""
    doc = fitz.open(pdf_path)
    page_count = len(doc)
    first_text = ""
    mcq_pages = 0
    for idx in range(min(page_count, 12)):
        t = doc[idx].get_text("text")
        if idx < 2 and t.strip():
            first_text += " " + re.sub(r"\s+", " ", t).strip()
        if re.search(r"\b(Consider the following|Which of the following|SOLUTIONS\s*:|Answer\s*:)\b", t, re.I):
            mcq_pages += 1
    doc.close()
    return {
        "path": str(pdf_path),
        "name": pdf_path.name,
        "page_count": page_count,
        "size_kb": round(pdf_path.stat().st_size / 1024.0, 1),
        "mcq_signal": mcq_pages,
        "snippet": first_text.strip()[:280],
    }


def index_mcq_bank(mcq_pdf: Path) -> list[dict[str, Any]]:
    """Index an MCQ bank PDF into clean topic/solution slices (<= 14 pages each)."""
    if not mcq_pdf.exists():
        return []
    pmap = extract_pdf_pages_cached(mcq_pdf, ocr_scanned=False)
    total = len(pmap)
    sections: list[dict[str, Any]] = []

    markers: list[tuple[int, str]] = []
    for pno in range(1, total + 1):
        lines = [l.strip() for l in pmap.get(pno, "").splitlines() if l.strip()]
        for l in lines:
            if (
                re.match(r"^(\d+\.\s+[A-Z][A-Z\s,&.\-/()]{4,}|[A-Z][A-Z\s,&\-()0-9]{7,})$", l)
                and not l.startswith(("(", "NOTE", "ANS", "CODE", "LIST", "B."))
                and not l.endswith(":")
                and "SOLUTION" not in l.upper()
                and "ANSWER" not in l.upper()
                and len(l) <= 80
            ):
                if not markers or pno - markers[-1][0] >= 4:
                    markers.append((pno, l[:70]))
                break

    raw_spans: list[tuple[int, int, str]] = []
    if len(markers) >= 3:
        for i, (sp, title) in enumerate(markers):
            ep = markers[i + 1][0] - 1 if i + 1 < len(markers) else total
            raw_spans.append((sp, max(sp, ep), title))
    else:
        raw_spans.append((1, total, "MCQ Bank"))

    idx_counter = 1
    for sp, ep, title in raw_spans:
        span_len = ep - sp + 1
        if span_len <= 14:
            sections.append({"id": f"mcq_{idx_counter}", "title": f"{title} [pp.{sp}-{ep}]", "start_page": sp, "end_page": ep})
            idx_counter += 1
        else:
            for sub_sp in range(sp, ep + 1, 12):
                sub_ep = min(ep, sub_sp + 11)
                sub_lines = [l.strip() for l in pmap.get(sub_sp, "").splitlines() if len(l.strip()) > 6 and "SOLUTION" not in l.upper()][:2]
                sub_lbl = " / ".join(sub_lines)[:50]
                sections.append({
                    "id": f"mcq_{idx_counter}",
                    "title": f"{title} [pp.{sub_sp}-{sub_ep}]: {sub_lbl}",
                    "start_page": sub_sp,
                    "end_page": sub_ep,
                })
                idx_counter += 1
    return sections


def _subject_match_score(subj_name: str, cand_name: str) -> int:
    a = set(re.findall(r"[a-z]+", subj_name.lower())) - {"of", "and", "in", "the", "india", "indian"}
    b = set(re.findall(r"[a-z]+", cand_name.lower())) - {"of", "and", "in", "the", "india", "indian"}
    return len(a & b)


def discover_related_sources(subject_dir: Path) -> dict[str, Any]:
    """Scan a subject folder + sibling Civils Tap CT pdf / MCQs folders cleanly."""
    parent = subject_dir.parent
    handout_pdfs: list[Path] = []

    # 1. Handouts nested inside the subject folder (excluding already generated lecture PDFs / aggregates)
    for sub_name in ("Complete pdf", "pdf", "handouts", "Handouts", "notes", "Notes"):
        sd = subject_dir / sub_name
        if sd.is_dir():
            handout_pdfs.extend(sd.glob("*.pdf"))

    # Also check sibling CT pdf folders matching subject keywords (e.g. CT pdf/History)
    ct_root = parent / "CT pdf"
    if ct_root.is_dir():
        for sub in ct_root.iterdir():
            if sub.is_dir() and _subject_match_score(subject_dir.name, sub.name) >= 1:
                handout_pdfs.extend(sub.glob("*.pdf"))

    # Skip Hindi duplicates unless only Hindi exists, and deduplicate '(1).pdf'
    all_ho = _dedup_pdf_paths(handout_pdfs)
    hindi_skipped = [p for p in all_ho if "- hindi" not in p.name.lower()]
    if hindi_skipped:
        all_ho = hindi_skipped

    # 2. Discover MCQ Bank PDFs under parent/MCQs
    mcq_banks: list[Path] = []
    mcq_dir = parent / "MCQs"
    if mcq_dir.is_dir():
        scored = []
        for mp in sorted(mcq_dir.glob("*.pdf")):
            sc = _subject_match_score(subject_dir.name, mp.stem)
            scored.append((sc, mp))
        scored.sort(key=lambda x: x[0], reverse=True)
        mcq_banks = [mp for sc, mp in scored if sc >= 1]

    # 3. Discover lectures (.mp4 preferred, plus standalone .md if no .mp4)
    lecture_map: dict[str, dict[str, Any]] = {}
    for mp4 in subject_dir.glob("*.mp4"):
        if mp4.name.lower().startswith(("loaded_", "play", "1.75x")):
            continue
        stem = mp4.stem
        lecture_map[stem] = {
            "stem": stem,
            "video_path": str(mp4),
            "md_path": str(subject_dir / f"{stem}.md") if (subject_dir / f"{stem}.md").exists() else str(subject_dir / f"{stem}.md"),
            "has_base_md": (subject_dir / f"{stem}.md").exists(),
        }

    # Check "<Subdir> video" folders too (like Polity video/)
    for vd in subject_dir.glob("*video*"):
        if vd.is_dir():
            for mp4 in vd.glob("*.mp4"):
                if mp4.name.lower().startswith(("loaded_", "play", "1.75x")):
                    continue
                if mp4.stem not in lecture_map and (subject_dir / f"{mp4.stem}.md").exists():
                    lecture_map[mp4.stem] = {
                        "stem": mp4.stem,
                        "video_path": str(mp4),
                        "md_path": str(subject_dir / f"{mp4.stem}.md"),
                        "has_base_md": True,
                    }

    # Include .md lectures that don't have local .mp4 yet
    for md in subject_dir.glob("*.md"):
        if md.stem.lower().startswith(("loaded_", "play", "1.75x")):
            continue
        if md.stem not in lecture_map:
            lecture_map[md.stem] = {
                "stem": md.stem,
                "video_path": None,
                "md_path": str(md),
                "has_base_md": True,
            }

    lectures = sorted(lecture_map.values(), key=lambda x: _lecture_sort_key(x["stem"]))
    for idx, lec in enumerate(lectures, 1):
        lec["index"] = idx
        vp = Path(lec["video_path"]) if lec["video_path"] else None
        tr = find_cached_transcript(vp, lec["stem"])
        lec["transcript_path"] = str(tr) if tr else None
        lec["transcript_cached"] = tr is not None
        md_p = Path(lec["md_path"])
        lec["base_md_size"] = md_p.stat().st_size if md_p.exists() else 0
        # Read brief topic hint from base .md H2 headings or opening transcript
        hint = ""
        if md_p.exists():
            lines = md_p.read_text(encoding="utf-8", errors="ignore").splitlines()
            h2s = [l[3:].strip() for l in lines if l.startswith("## ")][:6]
            hint = "; ".join(h2s)
        elif tr:
            hint = tr.read_text(encoding="utf-8", errors="ignore")[:500].replace("\n", " ")
        lec["topic_hint"] = hint[:240]

    handout_infos = [inspect_handout_summary(p) for p in all_ho if not _AGGREGATE_PDF_RE.match(p.stem)]
    if not handout_infos and all_ho:
        handout_infos = [inspect_handout_summary(p) for p in all_ho]

    # Filter out obvious unrelated computer PDFs accidentally dropped inside non-computer folders
    if "computer" not in subject_dir.name.lower():
        handout_infos = [
            h for h in handout_infos
            if not any(kw in h["snippet"].lower() for kw in ("secondary storage", "generation and types of computers", "input devices", "computer mixed questions", "motherboard", "cpu register"))
        ]

    mcq_info = []
    if mcq_banks:
        primary_mcq = mcq_banks[0]
        mcq_info = {
            "path": str(primary_mcq),
            "name": primary_mcq.name,
            "sections": index_mcq_bank(primary_mcq),
        }
    else:
        mcq_info = None

    return {
        "subject_dir": str(subject_dir),
        "subject_name": subject_dir.name,
        "output_pdf_dir": str(subject_dir / f"{clean_filename(subject_dir.name)} pdf"),
        "lectures": lectures,
        "handouts": handout_infos,
        "mcq_bank": mcq_info,
        "all_mcq_banks": [str(p) for p in mcq_banks],
    }


def auto_pair_lectures(scan_result: dict[str, Any]) -> list[dict[str, Any]]:
    """Use Gemini (+ deterministic fallback) to pair each lecture with relevant handouts and MCQ chapters."""
    lectures = scan_result.get("lectures", [])
    handouts = scan_result.get("handouts", [])
    mcq_bank = scan_result.get("mcq_bank")
    mcq_sections = (mcq_bank or {}).get("sections", [])

    if not lectures:
        return []

    ho_brief = [
        {"idx": i, "name": h["name"], "pages": h["page_count"], "snippet": h["snippet"][:180]}
        for i, h in enumerate(handouts)
    ]
    mcq_brief = [
        {"idx": i, "id": s["id"], "title": s["title"], "pages": f"{s['start_page']}-{s['end_page']}"}
        for i, s in enumerate(mcq_sections)
    ]
    lec_brief = [
        {"index": l["index"], "stem": l["stem"], "topic_hint": l["topic_hint"]}
        for l in lectures
    ]

    pairings_by_idx: dict[int, dict[str, Any]] = {}

    # Pair batches concurrently with short per-request timeout so /api/studio/scan finishes in seconds
    def _pair_batch(start: int) -> dict[int, dict[str, Any]]:
        batch = lec_brief[start : start + 8]
        prompt = f"""Match each CivilsTap lecture to its relevant Handout PDFs and MCQ Bank sections for the subject **{scan_result['subject_name']}**.

HANDOUT PDFs (pick by `name`, 1-2 best matches per lecture; empty list if none apply):
{json.dumps(ho_brief, indent=2, ensure_ascii=False)}

MCQ BANK SECTIONS ({(mcq_bank or {}).get('name', 'None')}):
{json.dumps(mcq_brief, indent=2, ensure_ascii=False)}

LECTURES TO PAIR:
{json.dumps(batch, indent=2, ensure_ascii=False)}

Return ONLY a valid JSON array with one object per lecture having exact keys: "index" (int), "handout_names" (array of strings), "mcq_section_ids" (array of strings), "scope_note" (single concise sentence without double quotes)."""
        out_map: dict[int, dict[str, Any]] = {}
        try:
            raw = _author_gemini(
                system="You are an expert UPSC courseware indexer. Output ONLY a valid RFC-8259 JSON array.",
                user=prompt,
                max_tokens=4096,
                key_offset=start,
                response_mime_type="application/json",
                timeout_sec=20,
            )
            m = re.search(r"\[.*\]", raw, re.DOTALL)
            arr = json.loads(m.group(0) if m else raw, strict=False)
            valid_ho = {h["name"] for h in handouts}
            valid_mcq = {s["id"]: s for s in mcq_sections}
            for obj in arr:
                idx = int(obj["index"])
                ho_names = [n for n in obj.get("handout_names", []) if n in valid_ho]
                mcq_ids = [mid for mid in obj.get("mcq_section_ids", []) if mid in valid_mcq]
                out_map[idx] = {
                    "handout_names": ho_names,
                    "mcq_section_ids": mcq_ids,
                    "scope_note": str(obj.get("scope_note") or "").strip(),
                }
        except Exception as exc:
            print(f"[AutoPair] Note: AI pairing fallback for batch {start}: {exc}")
        return out_map

    starts = list(range(0, len(lec_brief), 8))
    with ThreadPoolExecutor(max_workers=min(4, max(1, len(starts)))) as pool:
        for res_map in pool.map(_pair_batch, starts):
            pairings_by_idx.update(res_map)

    # Fill any missing entries with clean keyword overlap matching
    ho_by_name = {h["name"]: h["path"] for h in handouts}
    mcq_by_id = {s["id"]: s for s in mcq_sections}

    paired: list[dict[str, Any]] = []
    for lec in lectures:
        idx = lec["index"]
        ai = pairings_by_idx.get(idx)
        if not ai:
            # Fuzzy keyword match fallback
            ltoks = set(re.findall(r"[a-z0-9]+", (lec["stem"] + " " + lec["topic_hint"]).lower()))
            scored_ho = sorted(
                handouts,
                key=lambda h: len(ltoks & set(re.findall(r"[a-z0-9]+", (h["name"] + " " + h["snippet"]).lower()))),
                reverse=True,
            )
            ho_names = [h["name"] for h in scored_ho[:2]] if scored_ho else []
            mcq_ids = [mcq_sections[0]["id"]] if mcq_sections else []
            ai = {"handout_names": ho_names, "mcq_section_ids": mcq_ids, "scope_note": lec["topic_hint"] or lec["stem"]}

        mcq_ranges = []
        for mid in ai["mcq_section_ids"]:
            s = mcq_by_id.get(mid)
            if s:
                mcq_ranges.append(f"{s['start_page']}-{s['end_page']}")

        paired.append({
            **lec,
            "handout_names": ai["handout_names"],
            "handout_paths": [ho_by_name[n] for n in ai["handout_names"] if n in ho_by_name],
            "mcq_section_ids": ai["mcq_section_ids"],
            "mcq_page_ranges": ", ".join(mcq_ranges),
            "scope_note": ai["scope_note"],
        })
    return paired


def _parse_page_ranges(spec: str, max_page: int) -> list[tuple[int, int]]:
    if not spec or not spec.strip():
        return [(1, max_page)]
    out: list[tuple[int, int]] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            try:
                lo, hi = max(1, int(a.strip())), min(max_page, int(b.strip()))
                if lo <= hi:
                    out.append((lo, hi))
            except ValueError:
                pass
        else:
            try:
                p = max(1, min(max_page, int(part)))
                out.append((p, p))
            except ValueError:
                pass
    return out or [(1, max_page)]


def _sanitize_for_helvetica(md_text: str) -> str:
    txt = md_text.strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:markdown|md)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt)
    # Strip Devanagari / Arabic / non-Helvetica script segments if any leaked, replacing box glyphs
    txt = txt.replace("■", "-").replace("√", "sqrt")
    txt = re.sub(r"[\u0900-\u097F]+", "", txt)
    return txt.strip()


def validate_elaborated_md(md_text: str, stem: str, min_bytes: int = 16000) -> list[str]:
    errs: list[str] = []
    b = len(md_text.encode("utf-8"))
    if b < min_bytes:
        errs.append(f"Content too short ({b} B < {min_bytes} B); expand conceptual elaboration & details")
    lines = [ln for ln in md_text.splitlines() if ln.strip()]
    if not lines or not lines[0].startswith("# "):
        errs.append("First non-empty line must be an H1 '# ...' title")
    if re.search(r"^#+\s*General(\s+Studies)?\b", md_text, re.M | re.I):
        errs.append("Contains forbidden '# General' / '# General Studies' heading")
    h2s = [ln for ln in lines if ln.startswith("## ")]
    if len(h2s) < 4:
        errs.append(f"Too few '## ' sections ({len(h2s)} < 4)")

    # Validate Markdown table column consistency
    in_tbl = False
    exp_cols = 0
    for idx, ln in enumerate(md_text.splitlines(), 1):
        s = ln.strip()
        if s.startswith("|") and s.endswith("|"):
            cols = [c.strip() for c in s[1:-1].split("|")]
            if not in_tbl:
                in_tbl = True
                exp_cols = len(cols)
            elif len(cols) != exp_cols:
                errs.append(f"Table column mismatch at line {idx}: {len(cols)} != {exp_cols}")
                break
        else:
            in_tbl = False

    if re.search(r"\\frac\{|\\text\{|\\sqrt\{", md_text):
        errs.append("Contains raw LaTeX command (use plain readable expressions)")
    if md_text.count("$$") % 2 != 0:
        errs.append("Unbalanced '$$' math delimiters")
    return errs


def elaborate_single_lecture(
    *,
    stem: str,
    subject_name: str,
    output_md_path: Path,
    output_pdf_path: Path,
    mirror_pdf_path: Optional[Path] = None,
    video_path: Optional[Path] = None,
    transcript_path: Optional[Path] = None,
    base_md_path: Optional[Path] = None,
    handout_paths: list[Path] = (),
    mcq_bank_path: Optional[Path] = None,
    mcq_page_ranges: str = "",
    scope_note: str = "",
    pdf_kind: str = "cheatsheet",
    exam_target: str = "UPSC CSE / EPFO / APFC",
    key_offset: int = 0,
    on_progress: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Run full multi-source fusion, 2-pass authoring, validation, and PDF build for one lecture."""
    def prog(msg: str) -> None:
        if on_progress:
            on_progress(msg)

    # 1. Load or generate spoken transcript
    transcript_text = ""
    dur_secs = 0.0
    if transcript_path and transcript_path.exists():
        prog("Using cached lecture transcript...")
        transcript_text = transcript_path.read_text(encoding="utf-8", errors="replace")
        mp3 = transcript_path.parent / "session_full.mp3"
        if mp3.exists():
            dur_secs = probe_duration(mp3)
    elif video_path and video_path.exists():
        transcript_text, dur_secs = ensure_transcript(video_path, stem, on_progress=on_progress)

    # 2. Load optional existing base cheatsheet
    base_md_text = ""
    if base_md_path and base_md_path.exists():
        base_md_text = base_md_path.read_text(encoding="utf-8", errors="replace")

    # 3. Extract handout PDFs (with Gemini Vision OCR fallback for image/scanned slides)
    handout_blocks: list[str] = []
    for idx, hp in enumerate(handout_paths, 1):
        if not hp.exists():
            continue
        prog(f"Extracting handout ({idx}/{len(handout_paths)}): {hp.name}...")
        pmap = extract_pdf_pages_cached(hp, ocr_scanned=True)
        joined = "\n\n".join(f"[{hp.name} p.{p}]\n{txt}" for p, txt in sorted(pmap.items()) if txt.strip())
        if joined:
            handout_blocks.append(joined[:90000])

    # 4. Extract matched MCQ Bank pages + solutions
    mcq_block = ""
    if mcq_bank_path and mcq_bank_path.exists():
        prog(f"Extracting MCQs & solutions from {mcq_bank_path.name}...")
        mpmap = extract_pdf_pages_cached(mcq_bank_path, ocr_scanned=False)
        max_p = len(mpmap)
        ranges = _parse_page_ranges(mcq_page_ranges, max_p)
        # Also auto-include SOLUTIONS pages immediately following requested question pages
        m_parts: list[str] = []
        included_pages: set[int] = set()
        for lo, hi in ranges:
            chunk_parts: list[str] = []
            for p in range(lo, hi + 1):
                if p not in included_pages and mpmap.get(p):
                    included_pages.add(p)
                    chunk_parts.append(f"[{mcq_bank_path.name} p.{p}]\n{mpmap[p]}")
            m_parts.extend(chunk_parts)
            # If this question span didn't contain inline answers, look forward for its SOLUTIONS block
            has_inline_ans = any(re.search(r"\bAnswer\s*:", x, re.I) for x in chunk_parts)
            if not has_inline_ans:
                in_sol = False
                sol_pages_added = 0
                for p in range(hi + 1, min(max_p, hi + 65) + 1):
                    ptxt = mpmap.get(p, "")
                    has_sol_hdr = "SOLUTION" in ptxt.upper()
                    has_ans_line = bool(re.search(r"^\s*\d+\.\s*Answer\s*:", ptxt, re.M | re.I))
                    if not in_sol:
                        if has_sol_hdr:
                            in_sol = True
                        else:
                            continue
                    if has_sol_hdr or has_ans_line:
                        if p not in included_pages and ptxt:
                            included_pages.add(p)
                            m_parts.append(f"[{mcq_bank_path.name} p.{p}]\n{ptxt}")
                            sol_pages_added += 1
                            if sol_pages_added >= 16:
                                break
                    elif in_sol:
                        break
        mcq_block = "\n\n".join(m_parts)[:75000]

    if not any([transcript_text.strip(), base_md_text.strip(), handout_blocks]):
        raise RuntimeError(f"No readable transcript, base cheatsheet, or handouts found for {stem}.")

    # Build source context payload cleanly (within Gemini Flash 1M context window)
    tr_slice = transcript_text[:110000]
    ho_slice = "\n\n====================\n\n".join(handout_blocks)[:120000]
    base_slice = base_md_text[:45000]

    # 5. Pass 1: Author Comprehensive Elaborated Theory + Handout Fusion
    prog("Authoring elaborated theory, tables & exam traps (Pass 1/2)...")
    theory_system = (
        f"You are an elite {exam_target} academic author creating an exhaustive, publication-ready lecture cheatsheet "
        "in the exact style of CivilsTap's elaborated General Accounting Principles & Indian Polity PDFs."
    )
    theory_prompt = f"""Create the COMPLETE core study notes (Theory, Chronology, Matrices, Class Insights, Exam Traps) for:
**Subject**: {subject_name}
**Lecture**: {stem}
**Module Scope Hint**: {scope_note or stem}

REQUIREMENTS:
1. First line MUST be a clear H1 title: `# {stem.replace('_', ':')}` (or an even clearer accurate topic title if needed).
2. Immediately follow with:
   `> **Module Scope**: <concise 2-line summary of topics, handouts fused, landmark events/articles/rules, and class insights>`
3. Divide into **6–9 numbered `## ` sections** separated by `---`, with concise `### ` subsections.
4. **100% Concept Fusion + Deep Elaboration**:
   - Fuse **all concepts, anecdotes, analogies, solved questions, and student doubts** from the spoken Transcript with **all facts, dates, personalities, Acts, articles, provisions, tables, and classifications** from the Handout PDF(s) and Base Cheatsheet.
   - Fix Whisper Hinglish ASR misspellings into accurate academic terms.
   - Include **at least 3 comparative Markdown tables** (concise Column 1 cells <= 22 chars so PDF cells never break awkwardly; exact matching column count on every row).
   - Include **3–5 `> [!warning] Common Pitfall: ...` exam trap callouts**.
   - Strict ReportLab Helvetica compatibility: clean **English + Romanized terminology only** — ZERO Devanagari/Hindi Unicode, ZERO `\\frac` / `\\text` / `\\sqrt` raw LaTeX commands, ZERO `■` boxes.
5. Target **28,000–45,000 characters** of dense, crystal-clear revision notes (do NOT truncate or summarize away details; DO NOT emit the final Practice MCQs section yet—that comes in Pass 2).

--- SPOKEN TRANSCRIPT ---
{tr_slice or '(No transcript provided; author from handouts & base notes)'}

--- BASE CHEATSHEET (EXISTING DRAFT IF ANY) ---
{base_slice or '(None)'}

--- HANDOUT PDFs ---
{ho_slice or '(No handout PDFs attached)'}"""

    theory_md = _sanitize_for_helvetica(
        _author(theory_system, theory_prompt, max_tokens=24000, key_offset=key_offset)
    )

    # 6. Pass 2: Author Practice MCQs & Detailed Explanations
    mcq_md = ""
    if mcq_block or handout_blocks or transcript_text:
        prog("Extracting & solving Practice MCQs + Explanations (Pass 2/2)...")
        mcq_system = (
            f"You are an expert {exam_target} MCQ curator. Write clean Markdown multiple-choice practice questions "
            "with verified answers and concise explanations. Clean English/Romanized text only (no Devanagari or raw LaTeX)."
        )
        mcq_prompt = f"""Produce the final dedicated section **`## Practice MCQs & Detailed Explanations`** for **{subject_name} — {stem}** ({scope_note or ''}).

RULES:
- Extract ALL relevant topic MCQs & explanations present inside the attached Handout PDF(s) AND pick **12–20 high-yield topic-matched MCQs** from the MCQ Bank below (matching the exact topics covered in this lecture!).
- If the MCQ Bank provides an Answer/Solutions section, use those exact verified answers and enrich the explanation concisely.
- Format EVERY question strictly as:
  **Q1. <Question stem>**
  * (a) ...
  * (b) ...
  * (c) ...
  * (d) ...

  > **Answer**: **(x) ...**
  > **Explanation**: ...

  ---
- Never output raw Devanagari or `\\frac`/`\\text`. Output ONLY the `## Practice MCQs & Detailed Explanations` section and its questions.

--- MATCHED MCQ BANK (WITH SOLUTIONS) ---
{mcq_block or '(None provided)'}

--- HANDOUT TEXT (CHECK FOR EMBEDDED MCQs) ---
{ho_slice[:50000] or '(None)'}"""
        mcq_raw = _sanitize_for_helvetica(
            _author(mcq_system, mcq_prompt, max_tokens=16000, key_offset=key_offset + 1)
        )
        if not mcq_raw.lstrip().startswith("## "):
            mcq_raw = "## Practice MCQs & Detailed Explanations\n\n" + mcq_raw
        mcq_md = mcq_raw

    full_md = theory_md.rstrip() + ("\n\n---\n\n" + mcq_md.strip() if mcq_md else "") + "\n"

    # 7. Validate & auto-repair once if needed
    errs = validate_elaborated_md(full_md, stem, min_bytes=16000)
    if errs:
        prog(f"Refining formatting ({', '.join(errs[:2])})...")
        repair_prompt = (
            f"Fix these exact Markdown/typography issues in the document below without shortening or losing facts:\n"
            + "\n".join(f"- {e}" for e in errs)
            + "\n\nReturn ONLY the complete corrected Markdown document starting with `# `.\n\n"
            + full_md
        )
        repaired = _sanitize_for_helvetica(
            _author(theory_system, repair_prompt, max_tokens=28000, key_offset=key_offset + 2)
        )
        if len(repaired) >= len(full_md) * 0.7:
            full_md = repaired + "\n"

    # 8. Save Markdown & compile PDF via rebuild_pdf
    output_md_path.parent.mkdir(parents=True, exist_ok=True)
    output_md_path.write_text(full_md, encoding="utf-8")

    prog("Compiling ReportLab PDF...")
    render_md_file(output_md_path, output_pdf_path, kind=pdf_kind)
    if not output_pdf_path.exists():
        raise RuntimeError(f"PDF build did not produce {output_pdf_path}")

    if mirror_pdf_path:
        mirror_pdf_path.parent.mkdir(parents=True, exist_ok=True)
        if mirror_pdf_path.resolve() != output_pdf_path.resolve():
            shutil.copy2(output_pdf_path, mirror_pdf_path)

    doc = fitz.open(output_pdf_path)
    pages = len(doc)
    doc.close()

    return {
        "stem": stem,
        "md_path": str(output_md_path),
        "pdf_path": str(output_pdf_path),
        "mirror_pdf_path": str(mirror_pdf_path) if mirror_pdf_path else None,
        "md_bytes": len(full_md.encode("utf-8")),
        "pdf_bytes": output_pdf_path.stat().st_size,
        "pages": pages,
        "duration_secs": dur_secs,
    }


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Scan or elaborate lecture folders with handouts & MCQs.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="Scan a subject folder and run AI auto-pairing")
    p_scan.add_argument("subject_dir", type=Path)

    p_run = sub.add_parser("run-one", help="Run elaboration on one paired item from scan JSON")
    p_run.add_argument("--subject-dir", type=Path, required=True)
    p_run.add_argument("--lecture-index", type=int, default=1)
    p_run.add_argument("--kind", default="cheatsheet", choices=["cheatsheet", "cheatsheet_refined", "book"])

    args = parser.parse_args()
    if args.cmd == "scan":
        scan = discover_related_sources(args.subject_dir)
        paired = auto_pair_lectures(scan)
        print(json.dumps({"scan": {k: v for k, v in scan.items() if k != "lectures"}, "paired": paired}, indent=2, ensure_ascii=False))
    elif args.cmd == "run-one":
        scan = discover_related_sources(args.subject_dir)
        paired = auto_pair_lectures(scan)
        target = next((p for p in paired if p["index"] == args.lecture_index), None)
        if not target:
            raise SystemExit(f"Lecture index {args.lecture_index} not found")
        res = elaborate_single_lecture(
            stem=target["stem"],
            subject_name=scan["subject_name"],
            output_md_path=Path(target["md_path"]),
            output_pdf_path=args.subject_dir / f"{target['stem']}.pdf",
            mirror_pdf_path=Path(scan["output_pdf_dir"]) / f"{target['stem']}.pdf",
            video_path=Path(target["video_path"]) if target.get("video_path") else None,
            transcript_path=Path(target["transcript_path"]) if target.get("transcript_path") else None,
            base_md_path=Path(target["md_path"]) if target.get("has_base_md") else None,
            handout_paths=[Path(p) for p in target.get("handout_paths", [])],
            mcq_bank_path=Path(scan["mcq_bank"]["path"]) if scan.get("mcq_bank") else None,
            mcq_page_ranges=target.get("mcq_page_ranges", ""),
            scope_note=target.get("scope_note", ""),
            pdf_kind=args.kind,
            on_progress=lambda m: print(f"  [{target['stem']}] {m}", flush=True),
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
