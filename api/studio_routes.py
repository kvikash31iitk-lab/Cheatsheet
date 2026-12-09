"""Lecture Elaborator Studio API Routes.

Combines Lecture Videos / Cached Transcripts + Base Cheatsheets + Handout PDFs + MCQ Banks
with automatic AI pairing, editable review table, concurrent batch execution, and ZIP export.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import threading
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from api.deps import current_user
from api.models import User
from scripts.elaborate_lecture import (
    STUDIO_WORK_ROOT,
    auto_pair_lectures,
    clean_filename,
    discover_related_sources,
    elaborate_single_lecture,
    index_mcq_bank,
    inspect_handout_summary,
)

studio_router = APIRouter(prefix="/api/studio", tags=["studio"])

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CIVILSTAP_DESKTOP = Path.home() / "Desktop" / "Civils Tap"
STUDIO_UPLOADS = PROJECT_ROOT / "data" / "uploads" / "studio"
STUDIO_JOBS_ROOT = STUDIO_WORK_ROOT / "_jobs"
STUDIO_UPLOADS.mkdir(parents=True, exist_ok=True)
STUDIO_JOBS_ROOT.mkdir(parents=True, exist_ok=True)

_job_controls: dict[str, dict[str, Any]] = {}
_job_locks: dict[str, threading.Lock] = {}


def _get_lock(job_id: str) -> threading.Lock:
    if job_id not in _job_locks:
        _job_locks[job_id] = threading.Lock()
    return _job_locks[job_id]


def _manifest_path(job_id: str) -> Path:
    return STUDIO_JOBS_ROOT / job_id / "manifest.json"


def _load_manifest(job_id: str) -> Optional[dict[str, Any]]:
    mp = _manifest_path(job_id)
    if not mp.exists():
        return None
    try:
        return json.loads(mp.read_text(encoding="utf-8"))
    except Exception:
        return None


def _save_manifest(job_id: str, data: dict[str, Any]) -> None:
    mp = _manifest_path(job_id)
    mp.parent.mkdir(parents=True, exist_ok=True)
    with _get_lock(job_id):
        mp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


class ScanRequest(BaseModel):
    subject_dir: str
    handouts_dir: Optional[str] = None
    mcq_bank_path: Optional[str] = None
    auto_pair: bool = True


class StudioPairedLecture(BaseModel):
    index: int
    stem: str
    video_path: Optional[str] = None
    transcript_path: Optional[str] = None
    md_path: str
    has_base_md: bool = False
    handout_paths: list[str] = Field(default_factory=list)
    handout_names: list[str] = Field(default_factory=list)
    mcq_page_ranges: str = ""
    scope_note: str = ""
    selected: bool = True


class StudioRunRequest(BaseModel):
    subject_name: str
    subject_dir: str
    output_pdf_dir: Optional[str] = None
    mcq_bank_path: Optional[str] = None
    lectures: list[StudioPairedLecture]
    pdf_kind: Literal["cheatsheet", "cheatsheet_refined", "book"] = "cheatsheet"
    include_base_cheatsheet: bool = True
    concurrency: int = Field(default=2, ge=1, le=4)
    exam_target: str = "UPSC CSE / EPFO / APFC"


@studio_router.get("/presets")
async def list_studio_presets(user: User = Depends(current_user)) -> dict[str, Any]:
    """List detected subject folders inside Desktop\\Civils Tap plus shared CT pdf / MCQs folders."""
    subjects: list[dict[str, Any]] = []
    if CIVILSTAP_DESKTOP.is_dir():
        skip = {"MCQs", "CT pdf", "GS1_PI_India_Since_Independence__Bipan_Chandra___spanneru"}
        for d in sorted(CIVILSTAP_DESKTOP.iterdir(), key=lambda x: x.name.lower()):
            if not d.is_dir() or d.name in skip:
                continue
            mp4_cnt = len(list(d.glob("*.mp4"))) + len(list(d.glob("*video*/*.mp4")))
            md_cnt = len(list(d.glob("*.md")))
            pdf_cnt = len(list(d.glob("*.pdf")))
            if mp4_cnt > 0 or md_cnt > 0:
                subjects.append({
                    "name": d.name,
                    "path": str(d),
                    "videos": mp4_cnt,
                    "cheatsheets": md_cnt,
                    "pdfs": pdf_cnt,
                })

    mcq_banks: list[dict[str, str]] = []
    mcq_dir = CIVILSTAP_DESKTOP / "MCQs"
    if mcq_dir.is_dir():
        for mp in sorted(mcq_dir.glob("*.pdf")):
            mcq_banks.append({"name": mp.name, "path": str(mp)})

    return {
        "desktop_root": str(CIVILSTAP_DESKTOP),
        "subjects": subjects,
        "mcq_banks": mcq_banks,
    }


@studio_router.post("/scan")
async def scan_subject_folder(
    req: ScanRequest,
    user: User = Depends(current_user),
) -> dict[str, Any]:
    """Scan local subject folder, detect cached transcripts, handouts & MCQ chapters, and AI auto-pair."""
    subject_dir = Path(req.subject_dir.strip().strip('"'))
    if not subject_dir.is_dir():
        raise HTTPException(404, f"Subject folder not found: {subject_dir}")

    def _do_scan() -> dict[str, Any]:
        scan = discover_related_sources(subject_dir)

        # Apply optional custom handouts dir override/addition
        if req.handouts_dir and req.handouts_dir.strip():
            hdir = Path(req.handouts_dir.strip().strip('"'))
            if hdir.is_dir():
                existing = {h["path"] for h in scan["handouts"]}
                for p in sorted(hdir.rglob("*.pdf")):
                    if str(p) not in existing:
                        scan["handouts"].append(inspect_handout_summary(p))

        # Apply optional custom MCQ Bank PDF override
        if req.mcq_bank_path and req.mcq_bank_path.strip():
            mpath = Path(req.mcq_bank_path.strip().strip('"'))
            if mpath.is_file():
                scan["mcq_bank"] = {
                    "path": str(mpath),
                    "name": mpath.name,
                    "sections": index_mcq_bank(mpath),
                }

        if req.auto_pair:
            paired = auto_pair_lectures(scan)
        else:
            paired = [
                {
                    **l,
                    "handout_names": [],
                    "handout_paths": [],
                    "mcq_section_ids": [],
                    "mcq_page_ranges": "",
                    "scope_note": l.get("topic_hint", ""),
                }
                for l in scan["lectures"]
            ]

        for p in paired:
            p["selected"] = True
        return {"scan": scan, "paired": paired}

    return await asyncio.to_thread(_do_scan)


@studio_router.post("/upload-inspect")
async def upload_and_pair(
    subject_name: str = Form("Custom Subject"),
    videos: list[UploadFile] = File(default=[]),
    cheatsheets: list[UploadFile] = File(default=[]),
    handouts: list[UploadFile] = File(default=[]),
    mcq_bank: Optional[UploadFile] = File(default=None),
    user: User = Depends(current_user),
) -> dict[str, Any]:
    """Upload arbitrary lecture videos/cheatsheets + handouts + MCQ bank, inspect & auto-pair them."""
    bundle_id = uuid.uuid4().hex[:10]
    root = STUDIO_UPLOADS / f"{bundle_id}_{clean_filename(subject_name)}"
    ho_dir = root / "handouts"
    ho_dir.mkdir(parents=True, exist_ok=True)

    for vf in videos:
        if vf.filename:
            (root / clean_filename(Path(vf.filename).name)).write_bytes(await vf.read())
    for cf in cheatsheets:
        if cf.filename:
            (root / clean_filename(Path(cf.filename).name)).write_bytes(await cf.read())
    for hf in handouts:
        if hf.filename:
            (ho_dir / clean_filename(Path(hf.filename).name)).write_bytes(await hf.read())

    mcq_path: Optional[Path] = None
    if mcq_bank and mcq_bank.filename:
        mcq_path = root / f"MCQ_{clean_filename(Path(mcq_bank.filename).name)}"
        mcq_path.write_bytes(await mcq_bank.read())

    def _do_scan() -> dict[str, Any]:
        scan = discover_related_sources(root)
        scan["subject_name"] = subject_name
        scan["output_pdf_dir"] = str(root / f"{clean_filename(subject_name)} pdf")
        if mcq_path and mcq_path.exists():
            scan["mcq_bank"] = {
                "path": str(mcq_path),
                "name": mcq_path.name,
                "sections": index_mcq_bank(mcq_path),
            }
        paired = auto_pair_lectures(scan)
        for p in paired:
            p["selected"] = True
        return {"scan": scan, "paired": paired}

    return await asyncio.to_thread(_do_scan)


def _run_studio_batch(job_id: str, req: StudioRunRequest) -> None:
    subject_dir = Path(req.subject_dir)
    out_pdf_dir = Path(req.output_pdf_dir) if req.output_pdf_dir else (subject_dir / f"{clean_filename(req.subject_name)} pdf")
    out_pdf_dir.mkdir(parents=True, exist_ok=True)
    mcq_bank = Path(req.mcq_bank_path) if req.mcq_bank_path else None

    selected = [l for l in req.lectures if l.selected]
    manifest = _load_manifest(job_id)
    if not manifest:
        return

    def run_one(lec: StudioPairedLecture) -> None:
        k = str(lec.index)
        if _job_controls.get(job_id, {}).get("stopped"):
            with _get_lock(job_id):
                manifest["items"][k]["status"] = "stopped"
                manifest["items"][k]["step"] = "Stopped"
            _save_manifest(job_id, manifest)
            return

        def set_step(msg: str) -> None:
            with _get_lock(job_id):
                manifest["items"][k]["status"] = "running"
                manifest["items"][k]["step"] = msg
            _save_manifest(job_id, manifest)

        try:
            set_step("Preparing sources...")
            res = elaborate_single_lecture(
                stem=lec.stem,
                subject_name=req.subject_name,
                output_md_path=Path(lec.md_path),
                output_pdf_path=subject_dir / f"{lec.stem}.pdf",
                mirror_pdf_path=out_pdf_dir / f"{lec.stem}.pdf",
                video_path=Path(lec.video_path) if lec.video_path else None,
                transcript_path=Path(lec.transcript_path) if lec.transcript_path else None,
                base_md_path=Path(lec.md_path) if (req.include_base_cheatsheet and lec.has_base_md) else None,
                handout_paths=[Path(p) for p in lec.handout_paths],
                mcq_bank_path=mcq_bank,
                mcq_page_ranges=lec.mcq_page_ranges,
                scope_note=lec.scope_note,
                pdf_kind=req.pdf_kind,
                exam_target=req.exam_target,
                key_offset=lec.index,
                on_progress=set_step,
            )
            with _get_lock(job_id):
                manifest["items"][k].update({
                    "status": "complete",
                    "step": f"Done ({res['pages']}p, {round(res['pdf_bytes']/1024, 1)} KB)",
                    "pages": res["pages"],
                    "pdf_bytes": res["pdf_bytes"],
                    "md_bytes": res["md_bytes"],
                    "pdf_path": res["mirror_pdf_path"] or res["pdf_path"],
                    "md_path": res["md_path"],
                    "pdf_url": f"/api/studio/jobs/{job_id}/pdf/{lec.index}",
                    "error": None,
                })
                manifest["completed_count"] = sum(
                    1 for v in manifest["items"].values() if v["status"] == "complete"
                )
                manifest["failed_count"] = sum(
                    1 for v in manifest["items"].values() if v["status"] == "failed"
                )
            _save_manifest(job_id, manifest)
        except Exception as exc:
            with _get_lock(job_id):
                manifest["items"][k].update({
                    "status": "failed",
                    "step": "Failed",
                    "error": str(exc),
                })
                manifest["failed_count"] = sum(
                    1 for v in manifest["items"].values() if v["status"] == "failed"
                )
            _save_manifest(job_id, manifest)

    with ThreadPoolExecutor(max_workers=req.concurrency) as pool:
        futs = [pool.submit(run_one, lec) for lec in selected]
        for f in futs:
            try:
                f.result()
            except Exception:
                pass

    with _get_lock(job_id):
        manifest["status"] = "stopped" if _job_controls.get(job_id, {}).get("stopped") else "complete"
        manifest["completed_at"] = datetime.now(timezone.utc).isoformat()
    _save_manifest(job_id, manifest)


@studio_router.post("/jobs")
async def start_studio_job(
    req: StudioRunRequest,
    bg: BackgroundTasks,
    user: User = Depends(current_user),
) -> dict[str, Any]:
    """Start an elaboration batch job from the reviewed lecture pairings."""
    selected = [l for l in req.lectures if l.selected]
    if not selected:
        raise HTTPException(400, "Select at least one lecture to process.")

    job_id = uuid.uuid4().hex[:12]
    _job_controls[job_id] = {"stopped": False}
    out_pdf_dir = Path(req.output_pdf_dir) if req.output_pdf_dir else (Path(req.subject_dir) / f"{clean_filename(req.subject_name)} pdf")

    items = {
        str(l.index): {
            "index": l.index,
            "stem": l.stem,
            "handout_names": l.handout_names,
            "mcq_page_ranges": l.mcq_page_ranges,
            "scope_note": l.scope_note,
            "status": "pending",
            "step": "Queued",
            "pages": 0,
            "pdf_bytes": 0,
            "pdf_url": None,
            "error": None,
        }
        for l in selected
    }

    manifest = {
        "id": job_id,
        "subject_name": req.subject_name,
        "subject_dir": req.subject_dir,
        "output_pdf_dir": str(out_pdf_dir),
        "pdf_kind": req.pdf_kind,
        "include_base_cheatsheet": req.include_base_cheatsheet,
        "concurrency": req.concurrency,
        "exam_target": req.exam_target,
        "mcq_bank_path": req.mcq_bank_path,
        "request_payload": req.model_dump(),
        "status": "running",
        "total": len(selected),
        "completed_count": 0,
        "failed_count": 0,
        "items": items,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _save_manifest(job_id, manifest)
    bg.add_task(_run_studio_batch, job_id, req)
    return {"job_id": job_id, "total": len(selected), "status": "running"}


@studio_router.get("/jobs")
async def list_studio_jobs(user: User = Depends(current_user)) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    if STUDIO_JOBS_ROOT.is_dir():
        for d in sorted(STUDIO_JOBS_ROOT.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:15]:
            mp = d / "manifest.json"
            if mp.exists():
                try:
                    data = json.loads(mp.read_text(encoding="utf-8"))
                    data.pop("request_payload", None)
                    jobs.append(data)
                except Exception:
                    pass
    return jobs


@studio_router.get("/jobs/{job_id}")
async def get_studio_job(job_id: str, user: User = Depends(current_user)) -> dict[str, Any]:
    data = _load_manifest(job_id)
    if not data:
        raise HTTPException(404, "Studio job not found")
    data = dict(data)
    data.pop("request_payload", None)
    return data


@studio_router.post("/jobs/{job_id}/stop")
async def stop_studio_job(job_id: str, user: User = Depends(current_user)) -> dict[str, Any]:
    if job_id not in _job_controls:
        _job_controls[job_id] = {}
    _job_controls[job_id]["stopped"] = True
    data = _load_manifest(job_id)
    if data:
        data["status"] = "stopped"
        _save_manifest(job_id, data)
    return {"id": job_id, "status": "stopping"}


@studio_router.post("/jobs/{job_id}/retry-failed")
async def retry_failed_studio_items(
    job_id: str,
    bg: BackgroundTasks,
    user: User = Depends(current_user),
) -> dict[str, Any]:
    data = _load_manifest(job_id)
    if not data or "request_payload" not in data:
        raise HTTPException(404, "Studio job or original request payload not found")
    failed_indices = {int(k) for k, v in data["items"].items() if v.get("status") in ("failed", "stopped")}
    if not failed_indices:
        return {"job_id": job_id, "retried": 0}

    req = StudioRunRequest(**data["request_payload"])
    for lec in req.lectures:
        lec.selected = lec.index in failed_indices
        if lec.selected:
            data["items"][str(lec.index)]["status"] = "pending"
            data["items"][str(lec.index)]["step"] = "Queued for retry"
            data["items"][str(lec.index)]["error"] = None
    _job_controls[job_id] = {"stopped": False}
    data["status"] = "running"
    _save_manifest(job_id, data)
    bg.add_task(_run_studio_batch, job_id, req)
    return {"job_id": job_id, "retried": len(failed_indices)}


@studio_router.get("/jobs/{job_id}/pdf/{index}")
async def download_studio_pdf(job_id: str, index: int, user: User = Depends(current_user)) -> FileResponse:
    data = _load_manifest(job_id)
    if not data:
        raise HTTPException(404, "Studio job not found")
    item = data.get("items", {}).get(str(index))
    if not item or not item.get("pdf_path"):
        raise HTTPException(404, "PDF not ready")
    p = Path(item["pdf_path"])
    if not p.is_file():
        raise HTTPException(404, f"File not found: {p}")
    return FileResponse(p, media_type="application/pdf", filename=p.name)


@studio_router.get("/jobs/{job_id}/zip")
async def download_studio_zip(job_id: str, user: User = Depends(current_user)) -> FileResponse:
    data = _load_manifest(job_id)
    if not data:
        raise HTTPException(404, "Studio job not found")
    pdfs = [
        Path(v["pdf_path"])
        for v in data.get("items", {}).values()
        if v.get("status") == "complete" and v.get("pdf_path") and Path(v["pdf_path"]).is_file()
    ]
    if not pdfs:
        raise HTTPException(400, "No completed PDFs available yet")
    zip_path = STUDIO_JOBS_ROOT / job_id / f"{clean_filename(data['subject_name'])}_Elaborated_PDFs.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for fp in pdfs:
            zf.write(fp, fp.name)
    return FileResponse(zip_path, media_type="application/zip", filename=zip_path.name)
