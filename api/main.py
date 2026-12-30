"""FastAPI service that wraps the bot pipeline.

Generations are persisted to a SQL DB (SQLite locally, Postgres in prod).
User identity is read from the ``X-User-ID`` header injected by the
Next.js middleware after a NextAuth Google session is established. During
development the header is allowed to be missing — the API falls back to
a hardcoded "anonymous" user so the pipeline can still be smoke-tested
without going through the OAuth flow.

Free-tier quota, pricing, maintenance mode, and other knobs are pulled
from the ``app_settings`` table via ``api.settings`` (cached). Admin
endpoints live on ``api.admin`` and are mounted below.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, Optional

logger = logging.getLogger(__name__)

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

# Make the existing bot modules importable.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# --- PATH augmentation (Windows dev convenience) ---------------------------

def _augment_path() -> None:
    extra: list[str] = []
    if sys.platform == "win32":
        appdata_scripts = Path(os.environ.get("APPDATA", "")) / "Python"
        for sub in appdata_scripts.glob("Python*/Scripts"):
            extra.append(str(sub))
        for cand in [
            r"C:\ffmpeg\bin",
            r"C:\Program Files\ffmpeg\bin",
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links"),
        ]:
            if Path(cand).exists():
                extra.append(cand)
        winget_pkgs = Path(
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages")
        )
        for bin_dir in winget_pkgs.glob("Gyan.FFmpeg_*/ffmpeg-*/bin"):
            extra.append(str(bin_dir))
        for deno_pkg in winget_pkgs.glob("DenoLand.Deno_*"):
            if (deno_pkg / "deno.exe").exists():
                extra.append(str(deno_pkg))
    if extra:
        os.environ["PATH"] = (
            os.pathsep.join(extra) + os.pathsep + os.environ.get("PATH", "")
        )


_augment_path()

# Wire the project's cookies.txt to yt-dlp.
_local_cookies = PROJECT_ROOT / "cookies.txt"
if _local_cookies.exists() and "YT_COOKIES_PATH" not in os.environ:
    os.environ["YT_COOKIES_PATH"] = str(_local_cookies)

# Load the project .env and .env.local so the existing pipeline picks up keys.
try:
    from dotenv import load_dotenv  # type: ignore

    load_dotenv(PROJECT_ROOT / ".env")
    load_dotenv(PROJECT_ROOT / ".env.local", override=True)
    load_dotenv(PROJECT_ROOT / "web" / ".env.local", override=True)
except ImportError:
    pass


# --- pipeline imports (after PATH/env setup) -------------------------------

from scripts.transcribe_with_frames import (  # noqa: E402
    extract_video_id,
    fetch_metadata,
    run_pipeline,
)
from scripts.ytdlp_client import YtDlpError  # noqa: E402
from scripts.build_cheatsheet import build as build_cheatsheet  # noqa: E402
from scripts.build_cheatsheet_refined import build as build_cheatsheet_refined  # noqa: E402
from scripts.build_illustrated_book import build as build_book  # noqa: E402
from scripts.build_mcq_handbook import build as build_mcq  # noqa: E402
from scripts.build_structured_notes import build as build_structured_notes  # noqa: E402
from scripts.run_local_job import run_url_job  # noqa: E402
from bot.author import (  # noqa: E402
    GeminiBusy,
    author_book,
    author_cheatsheet,
    author_mcq,
    author_refined_cheatsheet,
    author_structured_notes,
    enrich_and_verify_notes,
)
from bot import cache as bot_cache  # noqa: E402

from api.db import (  # noqa: E402
    AsyncSessionLocal,
    Base,
    SyncSessionLocal,
    async_engine,
    get_session,
)
from api.deps import (  # noqa: E402
    ANON_USER_EMAIL,
    INTERNAL_API_TOKEN,
    current_user,
    is_admin_email,
)
from api.models import (  # noqa: E402
    BlockRule,
    Broadcast,
    Generation,
    PromoCode,
    PromoRedemption,
    ScriptJob,
    Transaction,
    UpscIssue,
    User,
)
from api import settings as app_settings  # noqa: E402
from api.admin import router as admin_router  # noqa: E402
from api.playlist_routes import router as playlist_router  # noqa: E402
from api.upsc_routes import router as upsc_router  # noqa: E402
from api.doc_routes import doc_router  # noqa: E402
from api.studio_routes import studio_router  # noqa: E402
from api.youtube_urls import validate_public_youtube_url  # noqa: E402


WORK_ROOT = PROJECT_ROOT / "web_work"
WORK_ROOT.mkdir(exist_ok=True)

# Razorpay test/live credentials. Live values come from .env / systemd env.
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")


def _ist_day_start_utc() -> datetime:
    """UTC datetime for the start of the current IST calendar day. Used to
    bound the daily-quota query."""
    now_utc = datetime.now(timezone.utc)
    ist = now_utc + timedelta(hours=5, minutes=30)
    ist_day_start = ist.replace(hour=0, minute=0, second=0, microsecond=0)
    return ist_day_start - timedelta(hours=5, minutes=30)


# Canonical feature taxonomy lives in bot.cache so every entry point (web,
# bot, build scripts) reads from the same source. ``_normalize_features`` is
# re-exported as a private alias to avoid touching the existing call sites
# below.
FEATURE_ORDER = bot_cache.FEATURE_ORDER
_normalize_features = bot_cache.normalize_features


def _calc_cost_paise_for(
    duration_seconds: float, kind: str, per_30min: dict[str, int]
) -> int:
    """Cost in paise, rounded up to the next 30-minute slab. Minimum one slab.

    ``per_30min`` is passed in (not read from settings here) so callers can
    fetch the value once per request instead of per-call."""
    slabs = max(1, math.ceil(max(1.0, duration_seconds) / (30 * 60)))
    return slabs * per_30min.get(kind, per_30min.get("cheatsheet", 0))


# What each provider/backend ACTUALLY costs us (paise). These power the cost
# tracker on /admin/generations — not the user's billing (that's the slab rate).
# USD→INR conversion baked at ~₹85/USD; tweak if FX moves materially.
LLM_RATES_PAISE_PER_MTOK = {
    "codex_cli":   {"in": 0, "out": 0},          # ChatGPT/Codex subscription
    "claude_code": {"in": 0, "out": 0},          # subsidized by Max subscription
    "groq":        {"in": 0, "out": 0},          # free tier
    "openai":      {"in": 1275, "out": 5100},    # gpt-4o-mini @ $0.15 / $0.60
    "anthropic":   {"in": 25500, "out": 127500}, # sonnet @ $3 / $15
}
WHISPER_RATES_PAISE_PER_MIN = {
    "local":  0,
    "groq":   0,
    "openai": 51,  # $0.006/min @ ₹85/$
}


def _llm_cost_paise(provider: str, tokens_in: int, tokens_out: int) -> int:
    rates = LLM_RATES_PAISE_PER_MTOK.get(provider, {"in": 0, "out": 0})
    return (tokens_in * rates["in"] + tokens_out * rates["out"]) // 1_000_000


def _whisper_cost_paise(backend: str, duration_seconds: float) -> int:
    rate = WHISPER_RATES_PAISE_PER_MIN.get(backend, 0)
    return int(rate * (duration_seconds / 60))


async def _daily_used(s: AsyncSession, user_id: str) -> tuple[int, int]:
    """Free-tier generations consumed today (cheatsheets, books)."""
    start = _ist_day_start_utc()
    result = await s.execute(
        select(Generation.kind, func.count())
        .where(Generation.user_id == user_id)
        .where(Generation.created_at >= start)
        .where(Generation.was_free.is_(True))
        .where(Generation.status != "error")
        .group_by(Generation.kind)
    )
    counts = {kind: int(c) for kind, c in result.all()}
    return counts.get("cheatsheet", 0), counts.get("book", 0)


async def _free_limits_for(s: AsyncSession, user: User) -> tuple[int, int]:
    """Per-day free quota for ``user`` — honouring admin overrides."""
    if user.is_admin or is_admin_email(user.email):
        return 999999, 999999
    cfg = await app_settings.get_many(
        s, ["free_cheatsheets_per_day", "free_books_per_day"]
    )
    cheats = (
        user.daily_cheatsheets_override
        if user.daily_cheatsheets_override is not None
        else int(cfg["free_cheatsheets_per_day"])
    )
    books = (
        user.daily_books_override
        if user.daily_books_override is not None
        else int(cfg["free_books_per_day"])
    )
    return cheats, books


# --- FastAPI app -----------------------------------------------------------

app = FastAPI(title="Cheatsheet API", version="0.2.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


_MIGRATIONS: list[tuple[str, str, str]] = [
    # (table, column, sql type). Boolean defaults use the placeholder
    # ``__BOOL_FALSE__`` which is swapped per-dialect at apply time
    # (`0` for SQLite, `FALSE` for Postgres) so the ALTER works on both.
    ("users", "daily_cheatsheets_override", "INTEGER"),
    ("users", "daily_books_override", "INTEGER"),
    ("users", "bypass_paid", "BOOLEAN NOT NULL DEFAULT __BOOL_FALSE__"),
    ("users", "is_banned", "BOOLEAN NOT NULL DEFAULT __BOOL_FALSE__"),
    ("users", "custom_prompt_cheatsheet", "TEXT"),
    ("users", "custom_prompt_book", "TEXT"),
    ("users", "referral_code", "VARCHAR(16)"),
    ("users", "referred_by_code", "VARCHAR(16)"),
    ("generations", "llm_tokens_in", "INTEGER NOT NULL DEFAULT 0"),
    ("generations", "llm_tokens_out", "INTEGER NOT NULL DEFAULT 0"),
    ("generations", "llm_cost_paise", "INTEGER NOT NULL DEFAULT 0"),
    ("generations", "transcription_cost_paise", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "telegram_chat_id", "VARCHAR(64)"),
    # Opt-in PDF enhancements selected at submit time. JSON-encoded list of
    # short flag strings (e.g. ["summary","tldr","qna","mermaid","chapters"]).
    # NULL / "[]" / missing = no enhancements (legacy / current default). The
    # cache key includes a hash of this so the same URL with different feature
    # sets stores as separate PDFs.
    ("generations", "features", "TEXT"),
    # Per-stage processing duration for UPSC digest issues. Added so the
    # admin UI can show 'extract 12 min · classify 5 min · ...' breakdowns.
    ("upsc_issues", "extract_seconds", "REAL"),
    ("upsc_issues", "classify_seconds", "REAL"),
    ("upsc_issues", "author_seconds", "REAL"),
    ("upsc_issues", "render_seconds", "REAL"),
    # Narrated-video pipeline columns for UPSC digest issues. All nullable /
    # defaulted so they back-fill on existing rows. ``script_confirmed`` uses
    # the __BOOL_FALSE__ placeholder (0 on SQLite, FALSE on Postgres).
    ("upsc_issues", "video_status", "VARCHAR(16)"),
    ("upsc_issues", "video_progress", "VARCHAR(32)"),
    ("upsc_issues", "video_path", "TEXT"),
    ("upsc_issues", "youtube_id", "VARCHAR(20)"),
    ("upsc_issues", "youtube_url", "TEXT"),
    ("upsc_issues", "narration_script", "TEXT"),
    ("upsc_issues", "script_confirmed", "BOOLEAN NOT NULL DEFAULT __BOOL_FALSE__"),
    ("upsc_issues", "video_config", "TEXT"),
]


# Idempotent index additions. Each entry: (index_name, CREATE statement).
# Wrapped in `IF NOT EXISTS` so re-runs are no-ops on both backends.
_INDEX_MIGRATIONS: list[tuple[str, str]] = [
    (
        "ux_promo_redemptions_promo_user",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_promo_redemptions_promo_user "
        "ON promo_redemptions (promo_id, user_id)",
    ),
]


async def _migrate_columns() -> None:
    """Idempotent ALTER TABLE / CREATE INDEX for schema additions made after
    the initial release.

    Each statement runs in its **own** transaction so one failure doesn't
    poison the rest — Postgres aborts the whole transaction after the first
    error and rejects every subsequent statement otherwise.
    """
    from sqlalchemy import inspect, text

    dialect = async_engine.dialect.name  # "sqlite" or "postgresql"
    bool_false = "FALSE" if dialect == "postgresql" else "0"

    def _check(sync_conn: Any) -> list[tuple[str, str, str]]:
        insp = inspect(sync_conn)
        existing: dict[str, set[str]] = {}
        for table, _col, _spec in _MIGRATIONS:
            if table not in existing:
                try:
                    existing[table] = {c["name"] for c in insp.get_columns(table)}
                except Exception:
                    existing[table] = set()
        return [
            (t, c, s) for (t, c, s) in _MIGRATIONS if c not in existing.get(t, set())
        ]

    async with async_engine.connect() as conn:
        missing = await conn.run_sync(_check)

    for table, col, spec in missing:
        spec = spec.replace("__BOOL_FALSE__", bool_false)
        try:
            async with async_engine.begin() as conn:
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {spec}"))
            print(f"[migrate] added {table}.{col}")
        except Exception as exc:
            print(f"[migrate] skip {table}.{col}: {exc}")

    for name, sql in _INDEX_MIGRATIONS:
        try:
            async with async_engine.begin() as conn:
                await conn.execute(text(sql))
            print(f"[migrate] ensured index {name}")
        except Exception as exc:
            print(f"[migrate] skip index {name}: {exc}")


# Tracks job IDs whose background `_run_job` coroutine is alive in THIS python
# process. Added on `_run_job` entry, removed in its `finally`. Any DB row in
# ``running``/``queued`` whose ID is NOT in this set has lost its task (server
# restart, BackgroundTasks scheduling miss, etc.) and is a zombie that should
# be flipped to ``error``. Without this we used to leave rows stuck at e.g.
# 72% "Writing illustrated book..." indefinitely whenever a deploy restarted
# the API mid-job — the polling browser sees the same stale state forever.
_in_flight_jobs: set[str] = set()


async def _mark_stuck(s: AsyncSession, g: Any, *, reason: str) -> None:
    """Flip a generation row to ``error`` and refund the wallet if paid.
    Caller owns the session and commits."""
    g.status = "error"
    g.error_message = reason
    g.completed_at = datetime.now(timezone.utc)
    if g.cost_paise > 0 and not g.was_free:
        user_row = await s.get(User, g.user_id)
        if user_row:
            user_row.wallet_balance_paise += g.cost_paise
            s.add(
                Transaction(
                    user_id=user_row.id,
                    kind="refund",
                    amount_paise=g.cost_paise,
                    generation_id=g.id,
                    status="success",
                    note=f"Auto-refund: {reason}",
                )
            )


async def _recover_stuck_jobs() -> None:
    """Startup recovery: flip ALL queued/running rows to error.

    By definition, on startup no background tasks are running yet, so every
    such row is a leftover from the previous process. No cutoff — we'd rather
    surface a clean error to the user than leave the row dangling. Refunds
    are issued automatically for paid jobs.
    """
    async with AsyncSessionLocal() as s:
        stuck = (
            await s.execute(
                select(Generation).where(Generation.status.in_(("queued", "running")))
            )
        ).scalars().all()
        if not stuck:
            return
        for g in stuck:
            await _mark_stuck(
                s, g, reason="Server restarted mid-job — re-submit to retry"
            )
        await s.commit()
        print(f"[recovery] startup: reset {len(stuck)} stuck job(s)", flush=True)


async def _periodic_orphan_sweep() -> None:
    """Every 5 min, mark `running`/`queued` rows whose `_run_job` task is not
    alive in this process. Catches the case where a job's coroutine dies
    (uncaught exception in a low-level lib, OOM kill of a subprocess that
    propagated up, etc.) without taking the whole API down — without this
    the row would sit at status='running' until the next full restart.

    Grace window: 60s. New jobs need a moment between the /api/generate
    row-insert and the background task adding itself to _in_flight_jobs; we
    don't want to scoop them up before they've had a chance to register.
    """
    GRACE_SEC = 60
    INTERVAL_SEC = 300
    while True:
        try:
            await asyncio.sleep(INTERVAL_SEC)
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=GRACE_SEC)
            async with AsyncSessionLocal() as s:
                candidates = (
                    await s.execute(
                        select(Generation)
                        .where(Generation.status.in_(("queued", "running")))
                        .where(Generation.created_at < cutoff)
                    )
                ).scalars().all()
                orphans = [g for g in candidates if g.id not in _in_flight_jobs]
                if not orphans:
                    continue
                for g in orphans:
                    await _mark_stuck(
                        s, g,
                        reason="Background task died — re-submit to retry",
                    )
                await s.commit()
                print(
                    f"[recovery] periodic: reset {len(orphans)} orphan job(s)",
                    flush=True,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover — never let the loop die
            print(f"[recovery] periodic sweep error: {exc}", flush=True)


_UPSC_FLIGHT_STATES = ("uploaded", "extracting", "classifying", "authoring", "rendering")


async def _recover_stuck_upsc_issues() -> None:
    """Startup recovery: re-kick UPSC issues that were in-flight when the API
    last restarted.

    On startup no pipeline threads are alive yet, so any issue in an
    intermediate state is a guaranteed orphan. We reset to 'uploaded' and
    re-kick so the admin gets the digest without manual intervention.
    Input PDFs live in web_work/upsc_uploads/<id>/input.pdf — still on disk
    unless the admin deleted the issue.
    """
    from api.upsc_routes import _kick_pipeline as _upsc_kick
    async with AsyncSessionLocal() as s:
        stuck = (
            await s.execute(
                select(UpscIssue).where(UpscIssue.status.in_(_UPSC_FLIGHT_STATES))
            )
        ).scalars().all()
        if not stuck:
            return
        for issue in stuck:
            issue.status = "uploaded"
            issue.error_message = None
        await s.commit()
    for issue in stuck:
        _upsc_kick(issue.id)
        print(f"[recovery] re-kicked UPSC issue {issue.id} ({issue.issue_date})", flush=True)
    print(f"[recovery] startup: re-kicked {len(stuck)} stuck UPSC issue(s)", flush=True)


async def _periodic_upsc_orphan_sweep() -> None:
    """Every 5 min: mark UPSC issues whose pipeline thread has died without
    writing a terminal status (error/preview/published).

    Uses a 90-min grace window — longer than the typical 30-40 min pipeline —
    so we don't prematurely kill a slow-but-running job.
    """
    from api.upsc_routes import _upsc_in_flight
    GRACE_MIN = 90
    INTERVAL_SEC = 300
    while True:
        try:
            await asyncio.sleep(INTERVAL_SEC)
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=GRACE_MIN)
            async with AsyncSessionLocal() as s:
                candidates = (
                    await s.execute(
                        select(UpscIssue)
                        .where(UpscIssue.status.in_(_UPSC_FLIGHT_STATES))
                        .where(UpscIssue.created_at < cutoff)
                    )
                ).scalars().all()
                orphans = [i for i in candidates if i.id not in _upsc_in_flight]
                if not orphans:
                    continue
                for issue in orphans:
                    issue.status = "error"
                    issue.error_message = "Pipeline thread died — click Re-author to retry"
                await s.commit()
                print(
                    f"[recovery] upsc periodic: reset {len(orphans)} orphan issue(s)",
                    flush=True,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[recovery] upsc periodic sweep error: {exc}", flush=True)


async def _recover_stuck_script_jobs() -> None:
    """Startup recovery: no script-worker thread survives a restart, so any
    script_jobs row still 'pending' or 'processing' is an orphan. The worker
    writes narration_script only atomically at the very end, so an interrupted
    job left nothing partial — reset to 'pending' and re-kick so the admin's
    script completes without a manual retry. (A stuck 'processing' row would
    otherwise block POST idempotency forever.)"""
    from api.upsc_routes import _kick_script_job
    async with AsyncSessionLocal() as s:
        stuck = (
            await s.execute(
                select(ScriptJob).where(ScriptJob.status.in_(("pending", "processing")))
            )
        ).scalars().all()
        if not stuck:
            return
        for job in stuck:
            job.status = "pending"
            job.started_at = None
            job.error = None
        await s.commit()
        ids = [j.id for j in stuck]
    for jid in ids:
        _kick_script_job(jid)
    print(f"[recovery] startup: re-kicked {len(ids)} stuck script job(s)", flush=True)


async def _periodic_script_job_sweep() -> None:
    """Every 5 min: fail script_jobs stuck in 'processing' past a 15-min grace
    window (the sequential Groq rewrite is ~1-2 min, so 15 min means the worker
    thread died in-process). Marking them 'failed' frees the ux_script_jobs_active
    partial-unique index so the admin's retry can create a fresh job instead of
    re-adopting a dead one."""
    GRACE_MIN = 15
    PEND_GRACE_MIN = 10  # a 'pending' job is normally claimed within seconds
    INTERVAL_SEC = 300
    while True:
        try:
            await asyncio.sleep(INTERVAL_SEC)
            now = datetime.now(timezone.utc)
            cutoff = now - timedelta(minutes=GRACE_MIN)
            pend_cutoff = now - timedelta(minutes=PEND_GRACE_MIN)
            async with AsyncSessionLocal() as s:
                stuck = list((
                    await s.execute(
                        select(ScriptJob)
                        .where(ScriptJob.status == "processing")
                        .where(ScriptJob.started_at < cutoff)
                    )
                ).scalars().all())
                # Also reap 'pending' jobs never claimed (the kicked worker died
                # before reaching 'processing'); keyed on created_at since
                # started_at is NULL. Otherwise the dead row holds the
                # ux_script_jobs_active slot forever and blocks any new
                # same-(digest, language) job — closes the 'can never dead-end' gap.
                stuck += list((
                    await s.execute(
                        select(ScriptJob)
                        .where(ScriptJob.status == "pending")
                        .where(ScriptJob.created_at < pend_cutoff)
                    )
                ).scalars().all())
                if not stuck:
                    continue
                for job in stuck:
                    job.status = "failed"
                    job.error = "worker timed out or died — please retry"
                    job.completed_at = datetime.now(timezone.utc)
                await s.commit()
                print(
                    f"[recovery] script-job periodic: failed {len(stuck)} stuck job(s)",
                    flush=True,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[recovery] script-job sweep error: {exc}", flush=True)


# Video in-flight states (mirror VIDEO_IN_FLIGHT in the youtube dashboard). A row
# stuck in any of these makes the frontend `videoBusy` true, disabling the whole
# Slides/Voice UI — so an interrupted render must be reaped or controls lock up.
_VIDEO_FLIGHT_STATES = ("queued", "rendering", "uploading")
# The PERIODIC sweep excludes 'queued': admin_make_video commits 'queued' BEFORE
# _kick_video adds the id to _upsc_in_flight (with an `await s.refresh` yield in
# between), so a just-launched build is briefly 'queued' yet not-in-set — sweeping
# it would wrongly reset a live render. The in-thread 'rendering'/'uploading'
# transitions ARE add-before-status protected; a genuinely-stuck 'queued' (kick
# died before reaching 'rendering') is rare and caught by startup recovery.
_VIDEO_SWEEP_STATES = ("rendering", "uploading")


def _resolve_stuck_video(issue: UpscIssue) -> tuple[str, str, str | None]:
    """Decide how to resolve a stuck video: ->'ready' if the final MP4 actually
    landed on disk (the build finished and only the status write was lost), else
    ->'error' so the admin can re-run. Returns (video_status, video_progress,
    video_path_or_None). Existence-only check, per the recovery design.
    NOTE: video_progress is VARCHAR(32) — both labels below are kept <=32 chars
    (a longer string raises StringDataRightTruncation on Postgres)."""
    from scripts import upsc_pipeline
    mp4 = upsc_pipeline.WORK_ROOT / issue.id / "digest.mp4"
    if (issue.video_path and Path(issue.video_path).exists()) or mp4.exists():
        return "ready", "video ready", (issue.video_path or str(mp4))
    return "error", "render interrupted - retry", None


async def _recover_stuck_videos() -> None:
    """Startup recovery: on boot no video daemon threads are alive, so any issue
    left in a video in-flight state (queued/rendering/uploading) is a guaranteed
    orphan from a build the last restart killed. Reset by MP4 existence
    (ready if the file landed, else error). Without this a stuck video_status
    disables the whole Slides/Voice UI forever. (video_status only — the /script
    route and dual-script logic are untouched.)"""
    async with AsyncSessionLocal() as s:
        stuck = (
            await s.execute(
                select(UpscIssue).where(UpscIssue.video_status.in_(_VIDEO_FLIGHT_STATES))
            )
        ).scalars().all()
        if not stuck:
            return
        for issue in stuck:
            vs, vp, path = _resolve_stuck_video(issue)
            issue.video_status = vs
            issue.video_progress = vp
            if path:
                issue.video_path = path
            print(
                f"[video-recovery] {issue.id}: reset rendering->{vs} "
                f"({'MP4 found' if vs == 'ready' else 'no MP4'})",
                flush=True,
            )
        await s.commit()
        print(f"[video-recovery] startup: reset {len(stuck)} stuck video(s)", flush=True)


async def _periodic_video_sweep() -> None:
    """Every 5 min: reset videos stuck in an in-flight state whose build thread
    died WITHOUT a restart (rare in-process crash). Mirrors
    _periodic_upsc_orphan_sweep — a candidate whose issue_id is NOT in
    _upsc_in_flight (the live-thread registry _kick_video populates) is an
    orphan. We key off _upsc_in_flight rather than a created_at window because a
    video starts long after the issue is created; this also PRECISELY excludes a
    legitimately-long render (a 20-min build stays in the set the whole time, so
    it is never touched). Only 'rendering'/'uploading' are swept (not 'queued' —
    see _VIDEO_SWEEP_STATES). (video_status only — dual-script untouched.)"""
    from api.upsc_routes import _upsc_in_flight
    INTERVAL_SEC = 300
    while True:
        try:
            await asyncio.sleep(INTERVAL_SEC)
            async with AsyncSessionLocal() as s:
                candidates = (
                    await s.execute(
                        select(UpscIssue).where(
                            UpscIssue.video_status.in_(_VIDEO_SWEEP_STATES)
                        )
                    )
                ).scalars().all()
                orphans = [i for i in candidates if i.id not in _upsc_in_flight]
                if not orphans:
                    continue
                for issue in orphans:
                    vs, vp, path = _resolve_stuck_video(issue)
                    issue.video_status = vs
                    issue.video_progress = vp
                    if path:
                        issue.video_path = path
                    print(f"[video-recovery] periodic: {issue.id} reset -> {vs}", flush=True)
                await s.commit()
                print(
                    f"[video-recovery] periodic: reset {len(orphans)} orphan video(s)",
                    flush=True,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[video-recovery] periodic sweep error: {exc}", flush=True)


@app.on_event("startup")
async def startup() -> None:
    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _migrate_columns()
    # Each recovery runs in its own guard: a single bad row (e.g. a DB error)
    # must NOT abort boot — these run on the exact restart that left jobs
    # in-flight, so a crash here would brick the app it exists to heal.
    for _recover in (_recover_stuck_jobs, _recover_stuck_upsc_issues,
                     _recover_stuck_script_jobs, _recover_stuck_videos):
        try:
            await _recover()
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] startup recovery {_recover.__name__} failed: {exc}", flush=True)
    # Periodic orphan sweeps — catch in-process task deaths between restarts.
    asyncio.create_task(_periodic_orphan_sweep())
    asyncio.create_task(_periodic_upsc_orphan_sweep())
    asyncio.create_task(_periodic_script_job_sweep())
    asyncio.create_task(_periodic_video_sweep())
    # Seed the anonymous user for dev so /api/generate works without auth.
    async with AsyncSessionLocal() as s:
        result = await s.execute(select(User).where(User.email == ANON_USER_EMAIL))
        if result.scalar_one_or_none() is None:
            s.add(User(email=ANON_USER_EMAIL, name="Anonymous"))
            await s.commit()


app.include_router(admin_router)
app.include_router(upsc_router)
app.include_router(playlist_router)
app.include_router(doc_router)
app.include_router(studio_router)




# --- routes ----------------------------------------------------------------

@app.get("/api/health")
def health() -> dict[str, str]:
    return {"ok": "yes"}


class UpsertUserRequest(BaseModel):
    email: str
    name: Optional[str] = None
    picture_url: Optional[str] = None
    google_sub: Optional[str] = None
    referral_code: Optional[str] = None


def _gen_referral_code() -> str:
    """Short, URL-safe, human-readable code (no ambiguous chars)."""
    import secrets
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(8))


@app.post("/api/auth/upsert-user")
async def upsert_user(
    req: UpsertUserRequest,
    s: AsyncSession = Depends(get_session),
    x_internal_token: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    """Called by Next.js after a successful OAuth sign-in.

    Trusted via the shared ``INTERNAL_API_TOKEN`` since FastAPI binds to
    127.0.0.1 and only Next.js can reach it. Returns the user row.

    On a *new* user, if ``referral_code`` matches an existing user's code,
    both inviter and invitee receive ``referral_credit_paise`` from settings.
    """
    if not INTERNAL_API_TOKEN or x_internal_token != INTERNAL_API_TOKEN:
        raise HTTPException(401, "missing or invalid internal token")

    result = await s.execute(select(User).where(User.email == req.email))
    user = result.scalar_one_or_none()
    is_new = user is None

    if user is None:
        user = User(
            email=req.email,
            name=req.name,
            picture_url=req.picture_url,
            google_sub=req.google_sub,
            referral_code=_gen_referral_code(),
        )
        # Mirror admin status into the User row so the UI can branch on
        # `me.is_admin` without re-reading the env.
        if is_admin_email(req.email):
            user.is_admin = True
        s.add(user)
        await s.flush()  # so we have user.id before applying referral

        if req.referral_code:
            code = req.referral_code.strip().upper()
            inviter = (
                await s.execute(
                    select(User).where(User.referral_code == code)
                )
            ).scalar_one_or_none()
            if inviter and inviter.id != user.id:
                credit = int(await app_settings.get(s, "referral_credit_paise"))
                if credit > 0:
                    inviter.wallet_balance_paise += credit
                    user.wallet_balance_paise += credit
                    user.referred_by_code = code
                    s.add_all(
                        [
                            Transaction(
                                user_id=inviter.id,
                                kind="topup",
                                amount_paise=credit,
                                status="success",
                                note=f"Referral · invited {user.email}",
                            ),
                            Transaction(
                                user_id=user.id,
                                kind="topup",
                                amount_paise=credit,
                                status="success",
                                note=f"Referral · joined via {inviter.email}",
                            ),
                        ]
                    )
    else:
        if req.name and req.name != user.name:
            user.name = req.name
        if req.picture_url and req.picture_url != user.picture_url:
            user.picture_url = req.picture_url
        if req.google_sub and not user.google_sub:
            user.google_sub = req.google_sub
        if is_admin_email(req.email) and not user.is_admin:
            user.is_admin = True
        if not user.referral_code:
            user.referral_code = _gen_referral_code()
    user.last_seen_at = datetime.now(timezone.utc)
    await s.commit()
    await s.refresh(user)
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "picture_url": user.picture_url,
        "is_new": is_new,
    }


@app.get("/api/me")
async def me(
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    cheats_today, books_today = await _daily_used(s, user.id)
    free_cheats, free_books = await _free_limits_for(s, user)
    cfg = await app_settings.get_many(
        s,
        [
            "maintenance_mode",
            "maintenance_message",
            "cost_paise_per_30min_cheatsheet",
            "cost_paise_per_30min_book",
            "min_topup_paise",
        ],
    )
    # Active banner broadcast.
    now = datetime.now(timezone.utc)
    banner_row = (
        await s.execute(
            select(Broadcast)
            .where(Broadcast.active.is_(True))
            .where(Broadcast.channels.like("%banner%"))
            .where(or_(Broadcast.expires_at.is_(None), Broadcast.expires_at > now))
            .order_by(Broadcast.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    banner = (
        {"id": banner_row.id, "title": banner_row.title, "body": banner_row.body}
        if banner_row
        else None
    )

    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "picture_url": user.picture_url,
        "is_admin": user.is_admin or is_admin_email(user.email),
        "free_cheatsheets_left": 9999,
        "free_books_left": 9999,
        "free_cheatsheets_per_day": 9999,
        "free_books_per_day": 9999,
        "wallet_balance_paise": 999900,

        "referral_code": user.referral_code,
        "bypass_paid": user.bypass_paid,
        "cost_paise_per_30min": {
            "cheatsheet": int(cfg["cost_paise_per_30min_cheatsheet"]),
            "book": int(cfg["cost_paise_per_30min_book"]),
        },
        "min_topup_paise": int(cfg["min_topup_paise"]),
        "maintenance": {
            "active": bool(cfg["maintenance_mode"]),
            "message": str(cfg["maintenance_message"]),
        },
        "banner": banner,
    }


class RedeemPromoRequest(BaseModel):
    code: str = Field(..., min_length=3, max_length=32)


@app.post("/api/promos/redeem")
async def redeem_promo(
    req: RedeemPromoRequest,
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    code = req.code.strip().upper()
    p = (
        await s.execute(select(PromoCode).where(PromoCode.code == code))
    ).scalar_one_or_none()
    if not p or not p.active:
        raise HTTPException(404, "Invalid or inactive code")
    if p.expires_at and p.expires_at < datetime.now(timezone.utc):
        raise HTTPException(400, "This code has expired")
    if p.max_redemptions and p.times_redeemed >= p.max_redemptions:
        raise HTTPException(400, "This code has reached its redemption limit")
    # Race-safe insert: rely on the unique (promo_id, user_id) index to
    # prevent double-redemption when two requests land simultaneously.
    s.add(
        PromoRedemption(
            promo_id=p.id, user_id=user.id, credit_paise=p.credit_paise
        )
    )
    try:
        await s.flush()
    except IntegrityError:
        await s.rollback()
        raise HTTPException(400, "You have already redeemed this code")

    user.wallet_balance_paise += p.credit_paise
    p.times_redeemed += 1
    s.add(
        Transaction(
            user_id=user.id,
            kind="topup",
            amount_paise=p.credit_paise,
            status="success",
            note=f"Promo · {p.code}",
        )
    )
    await s.commit()
    return {
        "ok": True,
        "credited_paise": p.credit_paise,
        "new_balance_paise": user.wallet_balance_paise,
    }


# --- Telegram link + notifications -----------------------------------------

import base64
import hashlib
import hmac

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_BOT_USERNAME = os.environ.get("TELEGRAM_BOT_USERNAME", "")
TELEGRAM_LINK_TTL_SECONDS = 600  # link expires 10 min after generation
WEB_PUBLIC_URL = os.environ.get("WEB_PUBLIC_URL", "https://cheetsheet.tech")


def _sign_link_token(user_id: str, expires_at: int) -> str:
    """Token = base64url(user_id|expires_at|hmac). HMAC uses INTERNAL_API_TOKEN
    as the key so it can't be forged without server-side access."""
    msg = f"{user_id}|{expires_at}".encode()
    sig = hmac.new(INTERNAL_API_TOKEN.encode(), msg, hashlib.sha256).hexdigest()[:24]
    raw = f"{user_id}|{expires_at}|{sig}".encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _verify_link_token(token: str) -> str | None:
    """Returns user_id if valid + unexpired, else None."""
    try:
        padding = "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(token + padding).decode()
        user_id, exp_str, sig = raw.split("|")
        expires_at = int(exp_str)
    except Exception:
        return None
    if expires_at < int(datetime.now(timezone.utc).timestamp()):
        return None
    msg = f"{user_id}|{expires_at}".encode()
    expected = hmac.new(
        INTERNAL_API_TOKEN.encode(), msg, hashlib.sha256
    ).hexdigest()[:24]
    if not hmac.compare_digest(expected, sig):
        return None
    return user_id


@app.get("/api/telegram/link-url")
async def telegram_link_url(
    user: User = Depends(current_user),
) -> dict[str, Any]:
    """Return a t.me deep-link the user can click to bind their Telegram chat
    to this account. Signed and expires in 10 min."""
    if not TELEGRAM_BOT_USERNAME:
        raise HTTPException(503, "Telegram link not configured on server")
    expires_at = int(datetime.now(timezone.utc).timestamp()) + TELEGRAM_LINK_TTL_SECONDS
    token = _sign_link_token(user.id, expires_at)
    url = f"https://t.me/{TELEGRAM_BOT_USERNAME}?start=link_{token}"
    return {
        "url": url,
        "expires_in_seconds": TELEGRAM_LINK_TTL_SECONDS,
        "currently_linked": bool(user.telegram_chat_id),
    }


class TelegramLinkRequest(BaseModel):
    token: str
    chat_id: str


@app.post("/api/telegram/link")
async def telegram_link(
    req: TelegramLinkRequest,
    s: AsyncSession = Depends(get_session),
    x_internal_token: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    """Called by the bot when a user runs ``/start link_<token>``. Verifies
    the signed token and binds the chat to the user."""
    if not INTERNAL_API_TOKEN or x_internal_token != INTERNAL_API_TOKEN:
        raise HTTPException(401, "missing or invalid internal token")

    raw_token = req.token
    if raw_token.startswith("link_"):
        raw_token = raw_token[5:]
    user_id = _verify_link_token(raw_token)
    if not user_id:
        raise HTTPException(400, "Invalid or expired link token")

    u = await s.get(User, user_id)
    if not u:
        raise HTTPException(404, "User not found")
    u.telegram_chat_id = str(req.chat_id)
    await s.commit()
    return {"ok": True, "email": u.email, "name": u.name}


@app.post("/api/telegram/unlink")
async def telegram_unlink(
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Let the user remove the Telegram link from the web app."""
    user.telegram_chat_id = None
    await s.commit()
    return {"ok": True}


def _send_telegram_message(chat_id: str, text: str) -> None:
    """Fire-and-forget Telegram notification. Logs and swallows errors so the
    notification can never break a generation."""
    if not (TELEGRAM_BOT_TOKEN and chat_id):
        return
    import httpx as _httpx
    try:
        r = _httpx.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "Markdown",
                "disable_web_page_preview": False,
            },
            timeout=10.0,
        )
        if r.status_code != 200:
            print(f"[telegram] notify failed: {r.status_code} {r.text[:200]}",
                  flush=True)
    except Exception as exc:
        print(f"[telegram] notify exception: {exc}", flush=True)


@app.get("/api/library")
async def library(
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    result = await s.execute(
        select(Generation)
        .where(Generation.user_id == user.id)
        .order_by(Generation.created_at.desc())
        .limit(100)
    )
    rows = result.scalars().all()
    return [_serialize(g) for g in rows]


class CreateRequest(BaseModel):
    url: str = Field(..., min_length=10)
    kind: Literal["cheatsheet", "cheatsheet_refined", "book", "mcq", "structured_notes"] = "cheatsheet_refined"
    # Opt-in PDF enhancements. Each string is a short flag; unknown values
    # are silently dropped server-side (forward-compat with newer clients).
    # Empty list = the legacy/default PDF (no enhancements). See author.py
    # and the build_* scripts for what each flag does.
    features: list[Literal[
        "summary", "tldr", "qna", "mermaid", "chapters"
    ]] = Field(default_factory=list)


class PreviewRequest(BaseModel):
    url: str = Field(..., min_length=10)


class NewEngineRequest(BaseModel):
    """One-input contract for the quality-gated `/new` workflow."""

    url: str = Field(..., min_length=10)


# `/new` intentionally removes configuration decisions from the form. These
# features produce the reviewed, study-ready layout established by the local
# engine while avoiding Mermaid/Chromium as an unnecessary failure surface.
NEW_ENGINE_FEATURES = ["summary", "tldr", "qna", "chapters"]


# Tiny in-memory cache so refreshing the page or trying multiple kinds for the
# same URL doesn't re-spawn yt-dlp every time. Keyed by URL, capped at 256.
_PREVIEW_CACHE: dict[str, dict[str, Any]] = {}


async def _check_block_rules(
    s: AsyncSession, title: str | None, channel: str | None
) -> None:
    """Raise 403 if the video matches an active block rule. Channel matching
    is case-insensitive exact; keyword matching is case-insensitive substring."""
    rules = (await s.execute(select(BlockRule))).scalars().all()
    title_l = (title or "").lower()
    channel_l = (channel or "").lower()
    for r in rules:
        pat = (r.pattern or "").lower().strip()
        if not pat:
            continue
        if r.kind == "channel" and channel_l and pat == channel_l:
            raise HTTPException(403, f"Channel is blocked: {r.reason or 'policy'}")
        if r.kind == "keyword" and pat in title_l:
            raise HTTPException(
                403, f"Title matches a blocked keyword: {r.reason or 'policy'}"
            )


async def _cost_table(s: AsyncSession) -> dict[str, int]:
    cfg = await app_settings.get_many(
        s, ["cost_paise_per_30min_cheatsheet", "cost_paise_per_30min_book"]
    )
    return {
        "cheatsheet": int(cfg["cost_paise_per_30min_cheatsheet"]),
        "book": int(cfg["cost_paise_per_30min_book"]),
    }


@app.post("/api/preview")
async def preview(
    req: PreviewRequest,
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Cheap metadata lookup for a YouTube URL — used by the generate UI to
    show a thumbnail + title + duration + cost preview BEFORE the user
    commits to a generation."""
    try:
        url = validate_public_youtube_url(req.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

    if url in _PREVIEW_CACHE:
        out = dict(_PREVIEW_CACHE[url])
    else:
        try:
            meta = await asyncio.to_thread(fetch_metadata, url, allow_ytdlp=False)
        except YtDlpError as exc:
            raise HTTPException(502, exc.public_message) from None
        except Exception:
            raise HTTPException(
                502, "Could not read this YouTube video. Please try again."
            ) from None
        out = {
            "video_id": meta["id"],
            "title": meta["title"],
            "duration_seconds": meta["duration"],
            "channel": meta.get("channel") or meta.get("uploader") or "",
            "thumbnail_url": f"https://i.ytimg.com/vi/{meta['id']}/hqdefault.jpg",
        }
        if len(_PREVIEW_CACHE) > 256:
            _PREVIEW_CACHE.clear()
        _PREVIEW_CACHE[url] = out

    await _check_block_rules(s, out.get("title"), out.get("channel"))

    table = await _cost_table(s)
    out["cost_paise"] = {
        "cheatsheet": _calc_cost_paise_for(out["duration_seconds"], "cheatsheet", table),
        "book": _calc_cost_paise_for(out["duration_seconds"], "book", table),
    }
    return out


@app.post("/api/generate")
async def create_generation(
    req: CreateRequest,
    bg: BackgroundTasks,
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    """Accept a job in <50ms and return the id immediately.

    All slow work — metadata fetch, block-rule check, cost calc, atomic wallet
    debit — is deferred to the background worker (``_run_job``). The frontend
    polls ``/api/jobs/{id}`` for status; if pricing or block-rule fails, the
    job lands in ``error`` state with a helpful message instead of blocking
    the user on a spinning POST.
    """
    # Maintenance mode — admins are allowed through.
    if not (user.is_admin or is_admin_email(user.email)):
        if bool(await app_settings.get(s, "maintenance_mode")):
            msg = await app_settings.get(s, "maintenance_message")
            raise HTTPException(503, str(msg))

    # Per-user rate limit (last 1 hour).
    hourly_cap = int(await app_settings.get(s, "max_generations_per_hour_per_user"))
    if hourly_cap > 0:
        hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
        recent = (
            await s.execute(
                select(func.count(Generation.id))
                .where(Generation.user_id == user.id)
                .where(Generation.created_at >= hour_ago)
            )
        ).scalar_one()
        if int(recent) >= hourly_cap:
            raise HTTPException(
                429,
                f"Rate limit: max {hourly_cap} generations per hour. Try later.",
            )

    try:
        url = validate_public_youtube_url(req.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

    # Normalize features: dedupe, drop unknowns, keep canonical order. We
    # store the canonical list as JSON text so the cache hash is stable across
    # clients that submit features in different orders.
    norm_features = _normalize_features(req.features)

    # Cheatsheet Refined is now the mandatory default
    resolved_kind = "cheatsheet_refined" if req.kind in ("cheatsheet", "cheatsheet_refined", "") else req.kind
    gen = Generation(
        id=uuid.uuid4().hex,
        user_id=user.id,
        kind=resolved_kind,
        url=url,
        status="queued",
        progress=0.0,
        was_free=False,   # placeholder — re-evaluated inside _run_job
        cost_paise=0,     # placeholder — atomic debit happens in _run_job
        features=json.dumps(norm_features) if norm_features else None,
    )
    s.add(gen)
    await s.commit()
    await s.refresh(gen)

    bg.add_task(_run_job, gen.id)
    return {"id": gen.id}


@app.post("/api/new/generate")
async def create_new_engine_generation(
    req: NewEngineRequest,
    bg: BackgroundTasks,
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    """Queue a professional cheatsheet through the resumable v2 engine.

    Unlike `/api/preview`, this route does not perform an yt-dlp metadata
    preflight. The job goes straight to the caption-first pipeline; source
    policy and wallet checks run at the post-ingest boundary, before
    authoring. This removes one fragile YouTube request without weakening the
    existing account, quota, block-rule, or billing controls.
    """
    if not (user.is_admin or is_admin_email(user.email)):
        if bool(await app_settings.get(s, "maintenance_mode")):
            msg = await app_settings.get(s, "maintenance_message")
            raise HTTPException(503, str(msg))

    hourly_cap = int(await app_settings.get(s, "max_generations_per_hour_per_user"))
    if hourly_cap > 0:
        hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
        recent = (
            await s.execute(
                select(func.count(Generation.id))
                .where(Generation.user_id == user.id)
                .where(Generation.created_at >= hour_ago)
            )
        ).scalar_one()
        if int(recent) >= hourly_cap:
            raise HTTPException(
                429,
                f"Rate limit: max {hourly_cap} generations per hour. Try later.",
            )

    try:
        url = validate_public_youtube_url(req.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

    gen = Generation(
        id=uuid.uuid4().hex,
        user_id=user.id,
        kind="cheatsheet",
        url=url,
        status="queued",
        step="Waiting for the new engine",
        progress=0.0,
        was_free=False,
        cost_paise=0,
        features=json.dumps(NEW_ENGINE_FEATURES),
    )
    s.add(gen)
    await s.commit()
    await s.refresh(gen)

    bg.add_task(_run_new_engine_job, gen.id)
    return {"id": gen.id}


class ArticleGenerateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=500)
    url: str = Field("", max_length=2000)
    content: str = Field(..., min_length=20)
    kind: str = "cheatsheet_refined"
    features: list[str] = Field(default_factory=list)


@app.post("/api/article/generate")
async def create_article_generation(
    req: ArticleGenerateRequest,
    bg: BackgroundTasks,
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    """Queue a cheatsheet generation job from webpage article or selected text."""
    gen = Generation(
        id=uuid.uuid4().hex,
        user_id=user.id,
        kind="cheatsheet_refined",
        url=req.url or "https://web.article/local",
        title=req.title,
        status="queued",
        step="Queued for AI summarization",
        progress=0.0,
        was_free=True,
        cost_paise=0,
    )
    s.add(gen)
    await s.commit()
    await s.refresh(gen)

    bg.add_task(_run_article_job, gen.id, req.content, req.title, req.url or "", req.kind)
    return {"id": gen.id}


@app.get("/api/jobs/{job_id}")
async def get_job(
    job_id: str,
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    result = await s.execute(select(Generation).where(Generation.id == job_id))
    gen = result.scalar_one_or_none()
    if not gen:
        raise HTTPException(404, "job not found")
    if gen.user_id != user.id and not user.is_admin:
        raise HTTPException(403, "not your job")
    return _serialize(gen)


# --- wallet -----------------------------------------------------------------

class TopupOrderRequest(BaseModel):
    amount_paise: int = Field(..., ge=100)  # absolute floor; real min in settings


def _razorpay_client():
    if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
        raise HTTPException(503, "Wallet payments are not configured yet.")
    import razorpay  # type: ignore
    return razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))


@app.post("/api/wallet/order")
async def wallet_create_order(
    req: TopupOrderRequest,
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    min_topup = int(await app_settings.get(s, "min_topup_paise"))
    if req.amount_paise < min_topup:
        raise HTTPException(
            400, f"Minimum top-up is ₹{min_topup / 100:.0f}"
        )
    client = _razorpay_client()
    order = await asyncio.to_thread(
        client.order.create,
        {
            "amount": req.amount_paise,
            "currency": "INR",
            "notes": {"user_id": user.id, "user_email": user.email},
        },
    )
    s.add(
        Transaction(
            user_id=user.id,
            kind="topup",
            amount_paise=req.amount_paise,
            razorpay_order_id=order["id"],
            status="pending",
        )
    )
    await s.commit()
    return {
        "order_id": order["id"],
        "amount_paise": req.amount_paise,
        "key_id": RAZORPAY_KEY_ID,
        "currency": "INR",
    }


class VerifyRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


@app.post("/api/wallet/verify")
async def wallet_verify(
    req: VerifyRequest,
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    client = _razorpay_client()
    try:
        await asyncio.to_thread(
            client.utility.verify_payment_signature,
            {
                "razorpay_order_id": req.razorpay_order_id,
                "razorpay_payment_id": req.razorpay_payment_id,
                "razorpay_signature": req.razorpay_signature,
            },
        )
    except Exception:
        raise HTTPException(400, "Invalid payment signature")

    result = await s.execute(
        select(Transaction).where(
            Transaction.razorpay_order_id == req.razorpay_order_id,
            Transaction.user_id == user.id,
        )
    )
    tx = result.scalar_one_or_none()
    if not tx:
        raise HTTPException(404, "Order not found")
    if tx.status == "success":
        return {"balance_paise": user.wallet_balance_paise, "already": True}

    tx.razorpay_payment_id = req.razorpay_payment_id
    tx.status = "success"
    user.wallet_balance_paise += tx.amount_paise
    await s.commit()
    return {"balance_paise": user.wallet_balance_paise, "credited": tx.amount_paise}


@app.get("/api/wallet/transactions")
async def wallet_transactions(
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    result = await s.execute(
        select(Transaction)
        .where(Transaction.user_id == user.id)
        .order_by(Transaction.created_at.desc())
        .limit(100)
    )
    rows = result.scalars().all()
    return [
        {
            "id": tx.id,
            "kind": tx.kind,
            "amount_paise": tx.amount_paise,
            "status": tx.status,
            "note": tx.note,
            "generation_id": tx.generation_id,
            "created_at": tx.created_at.isoformat() if tx.created_at else None,
        }
        for tx in rows
    ]


@app.get("/api/files/{job_id}/pdf")
async def get_pdf(
    job_id: str,
    inline: bool = False,
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> FileResponse:
    result = await s.execute(select(Generation).where(Generation.id == job_id))
    gen = result.scalar_one_or_none()
    if not gen:
        raise HTTPException(404, "job not found")
    if gen.user_id != user.id and not user.is_admin:
        raise HTTPException(403, "not your job")
    if not gen.pdf_path or not Path(gen.pdf_path).exists():
        raise HTTPException(404, "pdf not ready")
    safe = "".join(c if c.isalnum() or c in " ._-" else "_" for c in (gen.title or ""))
    safe = safe.strip()[:80] or "cheatsheet"
    disposition = "inline" if inline else "attachment"
    return FileResponse(
        gen.pdf_path,
        media_type="application/pdf",
        filename=f"{safe}.pdf",
        content_disposition_type=disposition,
    )


@app.get("/api/jobs/{job_id}/download")
async def download_job_pdf(
    job_id: str,
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> FileResponse:
    """Download alias for generated job PDF."""
    return await get_pdf(job_id=job_id, inline=False, user=user, s=s)


@app.get("/api/jobs/{job_id}/docx")
async def download_job_docx(
    job_id: str,
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> FileResponse:
    """Download editable Word DOCX for the generated notes."""
    result = await s.execute(select(Generation).where(Generation.id == job_id))
    gen = result.scalar_one_or_none()
    if not gen:
        raise HTTPException(404, "job not found")
    if gen.user_id != user.id and not user.is_admin:
        raise HTTPException(403, "not your job")

    work_dir = WORK_ROOT / job_id
    docx_path = work_dir / "output.docx"

    if not docx_path.exists():
        md_path = work_dir / "output.md"
        if not md_path.exists() and gen.markdown:
            work_dir.mkdir(parents=True, exist_ok=True)
            md_path.write_text(gen.markdown, encoding="utf-8")
        if md_path.exists():
            from scripts.convert_markdown_to_docx import markdown_to_docx
            await asyncio.to_thread(markdown_to_docx, md_path, docx_path, gen.title or "Cheatsheet")
        else:
            raise HTTPException(404, "Document notes not found")

    safe = "".join(c if c.isalnum() or c in " ._-" else "_" for c in (gen.title or ""))
    safe = safe.strip()[:80] or "notes"
    return FileResponse(
        str(docx_path),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=f"{safe}.docx",
        content_disposition_type="attachment",
    )


_ENRICHING_JOBS: set[str] = set()


async def _bg_run_enrichment(job_id: str, work_dir: Path, title: str, style: str = "marked"):
    """Background execution of veracity and enrichment pass to prevent proxy timeouts."""
    try:
        md_path = work_dir / "output.md"
        if not md_path.is_file():
            return
        md_text = md_path.read_text(encoding="utf-8")
        tr_path = work_dir / "transcript.txt"
        tr_text = tr_path.read_text(encoding="utf-8") if tr_path.is_file() else ""

        cost_sink: dict[str, int] = {"tokens_in": 0, "tokens_out": 0}
        enrich_result = await asyncio.to_thread(
            enrich_and_verify_notes, md_text, tr_text, style, cost_sink
        )

        enriched_md_text = enrich_result.get("enriched_markdown", md_text)
        veracity_report = enrich_result.get("veracity_report", {})

        enriched_md_path = work_dir / "output_enriched.md"
        enriched_md_path.write_text(enriched_md_text, encoding="utf-8")

        report_path = work_dir / "veracity_report.json"
        report_path.write_text(json.dumps(veracity_report, indent=2), encoding="utf-8")

        style_path = work_dir / "enrichment_style.txt"
        style_path.write_text(style, encoding="utf-8")

        enriched_pdf_path = work_dir / "output_enriched.pdf"
        await asyncio.to_thread(
            build_cheatsheet_refined,
            enriched_md_path,
            enriched_pdf_path,
            title or "High-Yield Enriched Notes",
        )
    except Exception as exc:
        logger.exception("Enrichment background task failed for job %s: %s", job_id, exc)
    finally:
        _ENRICHING_JOBS.discard(job_id)


@app.post("/api/jobs/{job_id}/enrich")
async def enrich_job(
    job_id: str,
    style: str = "marked",
    force: bool = False,
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Trial Grounded Veracity & Knowledge Enrichment Pass (NotebookLM Critic)."""
    result = await s.execute(select(Generation).where(Generation.id == job_id))
    gen = result.scalar_one_or_none()
    if not gen:
        raise HTTPException(404, "Job not found")
    if gen.user_id != user.id and not user.is_admin:
        raise HTTPException(403, "Not your job")

    # Locate work directory
    work_dir = WORK_ROOT / job_id
    if not work_dir.exists():
        work_dir = WORK_ROOT / "new" / job_id
    if not work_dir.exists():
        raise HTTPException(404, "Job work directory not found")

    md_path = work_dir / "output.md"
    if not md_path.is_file():
        raise HTTPException(404, "Original markdown output not found")

    report_path = work_dir / "veracity_report.json"
    enriched_pdf_path = work_dir / "output_enriched.pdf"
    style_path = work_dir / "enrichment_style.txt"
    cached_style = style_path.read_text(encoding="utf-8").strip() if style_path.is_file() else "marked"

    if not force and cached_style == style and report_path.is_file() and enriched_pdf_path.is_file():
        try:
            veracity_report = json.loads(report_path.read_text(encoding="utf-8"))
            return {
                "ok": True,
                "status": "done",
                "job_id": job_id,
                "style": cached_style,
                "enriched_pdf_url": f"/api/files/{job_id}/enriched_pdf",
                "veracity_report": veracity_report,
            }
        except Exception:
            pass

    if job_id in _ENRICHING_JOBS:
        return {
            "ok": True,
            "status": "running",
            "job_id": job_id,
            "style": style,
        }

    _ENRICHING_JOBS.add(job_id)
    asyncio.create_task(_bg_run_enrichment(job_id, work_dir, gen.title or "", style=style))
    return {
        "ok": True,
        "status": "started",
        "job_id": job_id,
        "style": style,
    }


@app.get("/api/files/{job_id}/enriched_pdf")
async def get_enriched_pdf(
    job_id: str,
    user: User = Depends(current_user),
    s: AsyncSession = Depends(get_session),
) -> FileResponse:
    """Serve the trial enriched & verified PDF."""
    result = await s.execute(select(Generation).where(Generation.id == job_id))
    gen = result.scalar_one_or_none()
    if not gen:
        raise HTTPException(404, "Job not found")
    if gen.user_id != user.id and not user.is_admin:
        raise HTTPException(403, "Not your job")

    work_dir = WORK_ROOT / job_id
    if not work_dir.exists():
        work_dir = WORK_ROOT / "new" / job_id
    pdf_path = work_dir / "output_enriched.pdf"

    if not pdf_path.is_file():
        raise HTTPException(404, "Enriched PDF not generated yet")

    safe = "".join(c if c.isalnum() or c in " ._-" else "_" for c in (gen.title or ""))
    safe = safe.strip()[:80] or "enriched_notes"
    return FileResponse(
        str(pdf_path),
        media_type="application/pdf",
        filename=f"{safe}_Enriched_Verified.pdf",
    )


# --- background runner -----------------------------------------------------

def _serialize(gen: Generation) -> dict[str, Any]:
    """Shape a Generation row into the JSON the frontend expects."""
    # Decode features once; safe-default to [] for legacy rows / corrupt JSON.
    feats: list[str] = []
    if gen.features:
        try:
            raw = json.loads(gen.features)
            if isinstance(raw, list):
                feats = [str(x) for x in raw]
        except (ValueError, TypeError):
            pass
    base = {
        "id": gen.id,
        "kind": gen.kind,
        "url": gen.url,
        "features": feats,
        "created_at": gen.created_at.isoformat() if gen.created_at else None,
        "meta": {
            "video_id": gen.video_id or "",
            "title": gen.title or "",
            "duration_seconds": gen.duration_seconds or 0,
            "channel": gen.channel or "Web Article",
            "thumbnail_url": gen.thumbnail_url or "",
        }
        if (gen.video_id or gen.title)
        else None,
    }
    st = (gen.status or "").lower()
    if st in ("done", "completed", "complete", "success"):
        enriched_url = None
        work_dir = WORK_ROOT / gen.id
        if not work_dir.exists():
            work_dir = WORK_ROOT / "new" / gen.id
        if (work_dir / "output_enriched.pdf").is_file():
            enriched_url = f"/api/files/{gen.id}/enriched_pdf"

        base["status"] = {
            "state": "done",
            "pdf_url": f"/api/files/{gen.id}/pdf",
            "enriched_pdf_url": enriched_url,
            "markdown": gen.markdown or "",
            "meta": base["meta"] or {},
        }
    elif st in ("error", "failed", "failure"):
        base["status"] = {"state": "error", "message": gen.error_message or "unknown"}
    elif st in ("queued", "pending"):
        base["status"] = {
            "state": "queued",
            "step": gen.step or "Queued",
            "progress": gen.progress or 0.0,
        }
    else:
        base["status"] = {
            "state": "running",
            "step": gen.step or "Processing...",
            "progress": gen.progress or 0.0,
        }
    return base


def _update_sync(job_id: str, **fields: Any) -> None:
    """Apply a partial update to a Generation row from a worker thread."""
    with SyncSessionLocal() as s:
        gen = s.get(Generation, job_id)
        if not gen:
            return
        for k, v in fields.items():
            setattr(gen, k, v)
        s.commit()


def _check_block_rules_sync(
    s: Any, title: str | None, channel: str | None
) -> None:
    """Sync equivalent of `_check_block_rules` for the worker thread.

    Raises ``ValueError`` instead of ``HTTPException`` since this runs after
    the request has already returned 200. The exception bubbles up to the
    ``_run_job`` ``except`` block which marks the row as ``error``.
    """
    rules = s.execute(select(BlockRule)).scalars().all()
    title_l = (title or "").lower()
    channel_l = (channel or "").lower()
    for r in rules:
        pat = (r.pattern or "").lower().strip()
        if not pat:
            continue
        if r.kind == "channel" and channel_l and pat == channel_l:
            raise ValueError(f"Channel is blocked: {r.reason or 'policy'}")
        if r.kind == "keyword" and pat in title_l:
            raise ValueError(
                f"Title matches a blocked keyword: {r.reason or 'policy'}"
            )


def _daily_used_sync(s: Any, user_id: str) -> tuple[int, int]:
    """Sync equivalent of `_daily_used`."""
    start = _ist_day_start_utc()
    result = s.execute(
        select(Generation.kind, func.count())
        .where(Generation.user_id == user_id)
        .where(Generation.created_at >= start)
        .where(Generation.was_free.is_(True))
        .where(Generation.status != "error")
        .group_by(Generation.kind)
    )
    counts = {kind: int(c) for kind, c in result.all()}
    return counts.get("cheatsheet", 0), counts.get("book", 0)


def _free_limits_for_sync(user_row: User) -> tuple[int, int]:
    """Sync equivalent of `_free_limits_for`, reading from the cached
    settings module instead of an async DB session."""
    if user_row.is_admin or is_admin_email(user_row.email):
        return 999999, 999999
    cheats = (
        user_row.daily_cheatsheets_override
        if user_row.daily_cheatsheets_override is not None
        else int(app_settings.get_sync("free_cheatsheets_per_day"))
    )
    books = (
        user_row.daily_books_override
        if user_row.daily_books_override is not None
        else int(app_settings.get_sync("free_books_per_day"))
    )
    return cheats, books


def _cost_table_sync() -> dict[str, int]:
    return {
        "cheatsheet": int(app_settings.get_sync("cost_paise_per_30min_cheatsheet")),
        "book": int(app_settings.get_sync("cost_paise_per_30min_book")),
    }


def _price_and_charge(job_id: str, kind: str, duration_seconds: float,
                     title: str | None, channel: str | None) -> None:
    """Run after metadata fetch. Applies block rules, computes cost, and
    performs the atomic wallet debit. On failure, raises an exception so
    `_run_job`'s except block marks the row as error and refunds anything
    we charged (which, on insufficient balance, is nothing)."""
    with SyncSessionLocal() as s:
        _check_block_rules_sync(s, title, channel)

        user_row = s.get(User, _user_id_for_job(s, job_id))
        if user_row is None:
            raise ValueError("user not found")

        # Free mode active for internal preview — all generations cost 0
        cost_paise = 0
        was_free = True


        gen = s.get(Generation, job_id)
        if gen:
            gen.cost_paise = cost_paise
            gen.was_free = was_free
        s.commit()


def _user_id_for_job(s: Any, job_id: str) -> str | None:
    gen = s.get(Generation, job_id)
    return gen.user_id if gen else None


def _fetch_webpage_clean_text(url: str) -> str:
    """Fetch article content directly if client provided only URL/stub."""
    import requests
    from html.parser import HTMLParser

    class SimpleTextExtractor(HTMLParser):
        def __init__(self):
            super().__init__()
            self.pieces = []
            self.ignore = False
        def handle_starttag(self, tag, attrs):
            if tag.lower() in ('script', 'style', 'nav', 'header', 'footer', 'aside', 'noscript'):
                self.ignore = True
        def handle_endtag(self, tag):
            if tag.lower() in ('script', 'style', 'nav', 'header', 'footer', 'aside', 'noscript'):
                self.ignore = False
        def handle_data(self, data):
            if not self.ignore:
                t = data.strip()
                if len(t) > 20:
                    self.pieces.append(t)

    try:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code == 200:
            parser = SimpleTextExtractor()
            parser.feed(resp.text)
            text = "\n\n".join(parser.pieces)
            if len(text) > 150:
                return text[:50000]
    except Exception as e:
        logger.warning(f"Fallback fetch for {url} failed: {e}")
    return ""


async def _run_article_job(job_id: str, content: str, title: str, url: str, kind: str) -> None:
    """Worker for webpage article and text selection cheatsheets."""
    _in_flight_jobs.add(job_id)
    progress_state = {"p": 0.10, "step": "Starting article notes"}

    def emit(step: str, p: float | None = None) -> None:
        if p is not None:
            progress_state["p"] = max(progress_state["p"], min(0.95, p))
        progress_state["step"] = step
        _update_sync(
            job_id,
            status="running",
            step=step,
            progress=round(progress_state["p"], 3),
        )

    try:
        work = WORK_ROOT / job_id
        work.mkdir(parents=True, exist_ok=True)

        # Fallback: If sent text is too short but URL is available, scrape full article
        if len(content.strip()) < 300 and url.startswith("http"):
            emit("Fetching article text from web...", 0.15)
            fetched = await asyncio.to_thread(_fetch_webpage_clean_text, url)
            if len(fetched) > 150:
                content = fetched

        txt_path = work / "article_text.txt"
        txt_path.write_text(content, encoding="utf-8")

        emit("Authoring Refined Revision Cheatsheet", 0.35)
        cost_sink: dict[str, Any] = {}

        md_text = await asyncio.to_thread(
            author_refined_cheatsheet,
            txt_path,
            title_hint=title,
            on_progress=lambda m: emit(m, max(progress_state["p"], 0.50)),
            cost_sink=cost_sink,
        )

        md_path = work / "output.md"
        md_path.write_text(md_text, encoding="utf-8")

        emit("Rendering Refined PDF", 0.85)
        pdf_path = work / "output.pdf"
        await asyncio.to_thread(
            build_cheatsheet_refined,
            md_path,
            pdf_path,
            title,
        )

        with SyncSessionLocal() as s:
            gen = s.get(Generation, job_id)
            if gen:
                gen.status = "done"
                gen.step = "done"
                gen.progress = 1.0
                gen.markdown = md_text
                gen.pdf_path = str(pdf_path)
                gen.completed_at = datetime.now(timezone.utc)
                s.commit()
    except Exception as exc:
        logger.exception("Article cheatsheet generation failed: %s", exc)
        with SyncSessionLocal() as s:
            gen = s.get(Generation, job_id)
            if gen:
                gen.status = "error"
                gen.error_message = str(exc)
                gen.step = f"Failed: {exc}"
                s.commit()
    finally:
        _in_flight_jobs.discard(job_id)


async def _run_new_engine_job(job_id: str) -> None:
    """Run `/new` through the resumable, artifact-validating local engine."""
    _in_flight_jobs.add(job_id)
    progress_state = {"p": 0.03, "step": "Starting the new engine"}

    def emit(step: str, p: float) -> None:
        progress_state["p"] = max(progress_state["p"], min(0.96, p))
        progress_state["step"] = step
        _update_sync(
            job_id,
            status="running",
            step=step,
            progress=round(progress_state["p"], 3),
        )

    def on_progress(message: str) -> None:
        """Map detailed engine logs to short, public-safe UI milestones."""
        lower = message.casefold()
        if "url validated" in lower:
            emit("Validating the YouTube link", 0.08)
        elif "cached" in lower or "cache" in lower:
            emit("Checking reusable captions", 0.18)
        elif "caption" in lower or "transcript" in lower or "ingestion" in lower:
            emit("Getting the transcript", 0.34)
        elif "repair" in lower or "lightweight" in lower or "expanding" in lower:
            emit("Improving note depth", 0.76)
        elif "author" in lower or "draft" in lower or "writing" in lower:
            emit("Writing structured notes", 0.58)
        elif "render" in lower:
            emit("Rendering the PDF", 0.88)
        elif "done" in lower:
            emit("Running final quality checks", 0.96)

    try:
        work = WORK_ROOT / "new" / job_id
        work.mkdir(parents=True, exist_ok=True)

        for env_key, settings_key in (
            ("AUTHORING_PROVIDER", "authoring_provider"),
            ("WHISPER_BACKEND", "whisper_backend"),
        ):
            val = app_settings.get_sync(settings_key)
            if val:
                os.environ[env_key] = str(val)

        with SyncSessionLocal() as s:
            gen = s.get(Generation, job_id)
            if not gen:
                _in_flight_jobs.discard(job_id)
                return
            url = gen.url

        cost_sink: dict[str, int] = {"tokens_in": 0, "tokens_out": 0}
        ingest_meta: dict[str, Any] = {}

        # Instant lightweight metadata lookup via oEmbed so Title & Thumbnail render in 0.5s
        try:
            vid = extract_video_id(url)
            if vid:
                from scripts.transcribe_with_frames import fetch_metadata_resilient
                quick_meta = fetch_metadata_resilient(url)
                if quick_meta.get("title") and not quick_meta.get("title", "").startswith("YouTube video"):
                    _update_sync(
                        job_id,
                        video_id=vid,
                        title=quick_meta["title"],
                        thumbnail_url=f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                    )
        except Exception:
            pass

        def on_ingest(meta: dict[str, Any]) -> None:
            ingest_meta.update(meta)

            title = str(meta.get("title") or "YouTube cheatsheet")
            duration = float(meta.get("duration_seconds") or 0.0)
            video_id = str(meta.get("video_id") or "")
            _update_sync(
                job_id,
                video_id=video_id,
                title=title,
                duration_seconds=duration,
                channel="",
                thumbnail_url=(
                    f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                    if video_id
                    else ""
                ),
            )
            emit("Checking access and reserving credit", 0.46)
            _price_and_charge(job_id, "cheatsheet", duration, title, "")

        emit("Starting the caption-first pipeline", 0.05)
        result = await asyncio.to_thread(
            run_url_job,
            url,
            kind="cheatsheet",
            work_root=work / "pipeline",
            output_md=work / "output.md",
            output_pdf=work / "output.pdf",
            features=NEW_ENGINE_FEATURES,
            use_cached_pipeline=True,
            progress=False,
            on_progress=on_progress,
            on_ingest=on_ingest,
            cost_sink=cost_sink,
        )

        md_path = Path(result["markdown_path"])
        pdf_path = Path(result["pdf_path"])
        md_text = md_path.read_text(encoding="utf-8")
        title = str(result.get("title") or ingest_meta.get("title") or "YouTube cheatsheet")
        duration = float(
            result.get("duration_seconds")
            or ingest_meta.get("duration_seconds")
            or 0.0
        )
        video_id = str(result.get("video_id") or ingest_meta.get("video_id") or "")
        provider = str(app_settings.get_sync("authoring_provider") or "claude_code")
        transcript_provider = str(result.get("transcript_provider") or "")
        backend = str(app_settings.get_sync("whisper_backend") or "local")
        tokens_in = int(cost_sink.get("tokens_in", 0))
        tokens_out = int(cost_sink.get("tokens_out", 0))
        llm_cost = _llm_cost_paise(provider, tokens_in, tokens_out)
        transcription_cost = (
            0
            if transcript_provider in {
                "cache",
                "shared_cache",
                "youtube_transcript_api",
                "youtube_captions",
            }
            else _whisper_cost_paise(backend, duration)
        )

        notify_chat_id: str | None = None
        with SyncSessionLocal() as s:
            gen = s.get(Generation, job_id)
            if gen:
                gen.status = "done"
                gen.step = "done"
                gen.progress = 1.0
                gen.video_id = video_id
                gen.title = title
                gen.duration_seconds = duration
                gen.thumbnail_url = (
                    f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                    if video_id
                    else ""
                )
                gen.markdown = md_text
                gen.pdf_path = str(pdf_path)
                gen.completed_at = datetime.now(timezone.utc)
                gen.llm_tokens_in = tokens_in
                gen.llm_tokens_out = tokens_out
                gen.llm_cost_paise = llm_cost
                gen.transcription_cost_paise = transcription_cost
                s.commit()

                # Automatically save copy to 'saved files' folder
                try:
                    from bot.file_saver import save_generated_artifacts
                    save_generated_artifacts(
                        pdf_path=pdf_path,
                        md_path=md_path,
                        title=title,
                        kind=gen.kind or "cheatsheet",
                    )
                except Exception as save_err:
                    logger.warning("Error saving to 'saved files': %s", save_err)

                user_row = s.get(User, gen.user_id)
                notify_chat_id = user_row.telegram_chat_id if user_row else None

        if notify_chat_id:
            await asyncio.to_thread(
                _send_telegram_message,
                notify_chat_id,
                f"*New-engine cheatsheet ready* ✓\n_{title}_\n\nOpen: {WEB_PUBLIC_URL}/library",
            )
    except Exception as exc:
        logger.exception("Job %s (new engine) execution failed: %s", job_id, exc)
        notify_err = (
            exc.public_message
            if isinstance(exc, YtDlpError)
            else f"{type(exc).__name__}: {exc}"
        )
        notify_chat_id = None
        try:
            with SyncSessionLocal() as s:
                gen = s.get(Generation, job_id)
                if gen:
                    gen.status = "error"
                    gen.error_message = notify_err
                    gen.completed_at = datetime.now(timezone.utc)
                    if gen.cost_paise and not gen.was_free:
                        user_row = s.get(User, gen.user_id)
                        if user_row:
                            user_row.wallet_balance_paise += gen.cost_paise
                            s.add(
                                Transaction(
                                    user_id=user_row.id,
                                    kind="refund",
                                    amount_paise=gen.cost_paise,
                                    generation_id=gen.id,
                                    status="success",
                                    note="Auto-refund: new-engine generation failed",
                                )
                            )
                    s.commit()
                    user_row = s.get(User, gen.user_id)
                    notify_chat_id = user_row.telegram_chat_id if user_row else None
        except Exception as db_err:
            logger.exception("Failed to update error status in DB for %s (new engine): %s", job_id, db_err)

        if notify_chat_id:
            await asyncio.to_thread(
                _send_telegram_message,
                notify_chat_id,
                "*New-engine generation failed* ✗\nWallet auto-refunded if paid.",
            )
    finally:
        _in_flight_jobs.discard(job_id)


async def _run_job(job_id: str) -> None:
    _in_flight_jobs.add(job_id)
    progress_state = {"p": 0.05, "step": "Starting"}

    def emit(step: str, p: float | None = None) -> None:
        if p is not None:
            progress_state["p"] = max(progress_state["p"], min(0.95, p))
        progress_state["step"] = step
        _update_sync(
            job_id,
            status="running",
            step=step,
            progress=round(progress_state["p"], 3),
        )

    def on_pipeline(msg: str) -> None:
        m = msg.lower()
        bumps = [
            ("download", 0.12),
            ("encode", 0.18),
            ("scene", 0.22),
            ("sampling fallback", 0.28),
            ("dedup", 0.32),
            ("splitting", 0.40),
            ("transcrib", 0.45),
        ]
        for kw, p in bumps:
            if kw in m:
                emit(msg, max(progress_state["p"], p))
                return
        if "chunk" in m and "/" in m:
            try:
                ratio = msg.split("chunk")[1].split("...")[0].strip()
                a, b = ratio.split("/")
                p = 0.45 + 0.25 * (int(a) / int(b))
                emit(msg, p)
                return
            except Exception:
                pass
        emit(msg)

    try:
        work = WORK_ROOT / job_id
        work.mkdir(parents=True, exist_ok=True)

        # Sync runtime-tunable tech toggles into process env so the pipeline picks
        # them up. We do this per-job since admins can swap providers via /admin.
        for env_key, settings_key in (
            ("AUTHORING_PROVIDER", "authoring_provider"),
            ("WHISPER_BACKEND", "whisper_backend"),
        ):
            val = app_settings.get_sync(settings_key)
            if val:
                os.environ[env_key] = str(val)

        # Look up the kind/url/user from DB (avoids race where user mutated
        # something). The user lookup also pulls the per-user prompt overrides.
        with SyncSessionLocal() as s:
            gen = s.get(Generation, job_id)
            if not gen:
                return
            kind = gen.kind
            url = gen.url
            # Parse opt-in features. NULL / empty / corrupt JSON = legacy PDF.
            # We re-normalize after json.loads in case the row predates the
            # canonicalising logic (older rows could have been hand-edited).
            features: list[str] = []
            if gen.features:
                try:
                    raw = json.loads(gen.features)
                    if isinstance(raw, list):
                        features = _normalize_features([str(x) for x in raw])
                except (ValueError, TypeError):
                    pass
            user_row = s.get(User, gen.user_id)
            custom_prompt_cheat = (
                user_row.custom_prompt_cheatsheet if user_row else None
            )
            custom_prompt_book = user_row.custom_prompt_book if user_row else None

        cost_sink: dict[str, int] = {"tokens_in": 0, "tokens_out": 0}

        emit("Fetching video metadata", 0.05)
        meta = await asyncio.to_thread(fetch_metadata, url)
        channel = meta.get("channel") or meta.get("uploader") or ""
        _update_sync(
            job_id,
            video_id=meta["id"],
            title=meta["title"],
            duration_seconds=meta["duration"],
            channel=channel,
            thumbnail_url=f"https://i.ytimg.com/vi/{meta['id']}/hqdefault.jpg",
        )

        # Block rules + cost calc + atomic wallet debit. Raises ValueError if
        # the user can't afford or the video is blocked — caught below, marks
        # the row error with the message we set here.
        emit("Reserving wallet credit", 0.08)
        await asyncio.to_thread(
            _price_and_charge,
            job_id,
            kind,
            float(meta["duration"]),
            meta.get("title"),
            channel,
        )

        extract_frames = False

        # ---- resumable pipeline -------------------------------------------
        # The expensive steps (yt-dlp download + ffmpeg frame extraction +
        # Whisper transcription) only depend on the video, so we cache them
        # by YouTube video ID under bot.cache. A re-submission of the same
        # URL after a deploy-restart / network blip / etc. skips straight to
        # authoring and saves ~80% of wall time. The Telegram bot path
        # (bot/worker.py) has done this for ages; the API path had to
        # re-extract everything on every retry, which is what made restarts
        # so painful.
        try:
            video_id = extract_video_id(url)
        except ValueError:
            video_id = None

        result: dict[str, Any] | None = None
        if video_id:
            need_transcript = not bot_cache.has_transcript(video_id)
            need_frames = extract_frames and not bot_cache.has_frames(video_id)
            if not need_transcript and not need_frames:
                emit("Loaded transcript + frames from cache", 0.70)
                slot = bot_cache.slot(video_id)
                twf = slot / "transcript_with_frames.txt"
                result = {
                    "transcript_txt": slot / "transcript.txt",
                    "transcript_json": slot / "transcript.json",
                    "transcript_with_frames": twf if twf.exists() else slot / "transcript.txt",
                    "frames_dir": (slot / "frames") if extract_frames else None,
                    "frames_index": (slot / "frames.json") if extract_frames else None,
                }

        if result is None:
            result = await asyncio.to_thread(
                run_pipeline,
                url,
                work,
                extract_frames=extract_frames,
                on_progress=on_pipeline,
            )
            # Persist for future re-runs. Non-fatal if it fails (e.g. disk
            # full) — the current job already has its outputs in work/.
            if video_id:
                try:
                    await asyncio.to_thread(
                        bot_cache.adopt_pipeline_outputs,
                        video_id,
                        # Augment result with title/duration so cache meta
                        # is populated (run_pipeline itself doesn't return
                        # them; we got them from fetch_metadata earlier).
                        {
                            **result,
                            "title": meta.get("title", ""),
                            "duration_seconds": float(meta.get("duration", 0.0)),
                        },
                    )
                except Exception as exc:
                    print(f"[cache] adopt failed (non-fatal): {exc}", flush=True)

        emit("Authoring notes", 0.72)
        if kind == "cheatsheet_refined":
            # This runner has no external retry queue. Resume only authoring so
            # an overload never repeats source extraction or wallet operations.
            for attempt in range(3):
                try:
                    md_text = await asyncio.to_thread(
                        author_refined_cheatsheet,
                        result["transcript_txt"],
                        resume_dir=work / ".refined_sections",
                        title_hint=meta["title"],
                        duration_seconds=meta["duration"],
                        on_progress=lambda m: emit(m, max(progress_state["p"], 0.72)),
                        cost_sink=cost_sink,
                    )
                    break
                except GeminiBusy as exc:
                    delay = max(60 * (attempt + 1), exc.retry_after_seconds)
                    if attempt == 2 or delay > 300:
                        raise
                    emit(f"Gemini is busy. Resuming saved sections in {delay} seconds.", 0.72)
                    await asyncio.sleep(delay)
        elif kind == "cheatsheet":
            md_text = await asyncio.to_thread(
                author_cheatsheet,
                result["transcript_txt"],
                title_hint=meta["title"],
                duration_seconds=meta["duration"],
                on_progress=lambda m: emit(m, max(progress_state["p"], 0.72)),
                system_override=custom_prompt_cheat,
                cost_sink=cost_sink,
                features=features,
            )
        elif kind == "mcq":
            md_text = await asyncio.to_thread(
                author_mcq,
                result.get("transcript_txt") or result.get("transcript_with_frames"),
                title_hint=meta["title"],
                duration_seconds=meta["duration"],
                on_progress=lambda m: emit(m, max(progress_state["p"], 0.72)),
                cost_sink=cost_sink,
                features=features,
            )
        elif kind == "structured_notes":
            md_text = await asyncio.to_thread(
                author_structured_notes,
                result.get("transcript_txt") or result.get("transcript_with_frames"),
                title_hint=meta["title"],
                duration_seconds=meta["duration"],
                on_progress=lambda m: emit(m, max(progress_state["p"], 0.72)),
                cost_sink=cost_sink,
                features=features,
            )
        else:
            md_text = await asyncio.to_thread(
                author_book,
                result.get("transcript_txt") or result.get("transcript_with_frames"),
                None,
                title_hint=meta["title"],
                duration_seconds=meta["duration"],
                on_progress=lambda m: emit(m, max(progress_state["p"], 0.72)),
                system_override=custom_prompt_book,
                cost_sink=cost_sink,
                features=features,
            )

        md_path = work / "output.md"
        md_path.write_text(md_text, encoding="utf-8")

        emit("Rendering PDF", 0.92)
        pdf_path = work / "output.pdf"
        if kind == "cheatsheet_refined":
            await asyncio.to_thread(
                build_cheatsheet_refined,
                md_path,
                pdf_path,
                meta["title"],
            )
        elif kind == "cheatsheet":
            await asyncio.to_thread(
                build_cheatsheet,
                md_path,
                pdf_path,
                meta["title"],
                features=features,
                source_url=url,
            )
        elif kind == "mcq":
            await asyncio.to_thread(
                build_mcq,
                md_path,
                pdf_path,
                meta["title"],
            )
        elif kind == "structured_notes":
            await asyncio.to_thread(
                build_structured_notes,
                md_path,
                pdf_path,
                meta["title"],
            )
        else:
            frames_dir = result.get("frames_dir")
            img_base = Path(frames_dir).parent if frames_dir else None
            await asyncio.to_thread(
                build_book,
                md_path,
                pdf_path,
                title=meta["title"],
                image_base=img_base,
                subtitle=None,
                features=features,
                source_url=url,
            )

        # Mark done. Daily usage is derived from generations rows so there's
        # no per-user counter to bump here.
        provider = str(app_settings.get_sync("authoring_provider") or "claude_code")
        backend = str(app_settings.get_sync("whisper_backend") or "local")
        tokens_in = int(cost_sink.get("tokens_in", 0))
        tokens_out = int(cost_sink.get("tokens_out", 0))
        llm_cost = _llm_cost_paise(provider, tokens_in, tokens_out)
        transcription_cost = _whisper_cost_paise(backend, float(meta["duration"]))
        notify_chat_id: str | None = None
        notify_title: str = ""
        with SyncSessionLocal() as s:
            gen = s.get(Generation, job_id)
            if gen:
                gen.status = "done"
                gen.step = "done"
                gen.progress = 1.0
                gen.markdown = md_text
                gen.pdf_path = str(pdf_path)
                gen.completed_at = datetime.now(timezone.utc)
                gen.llm_tokens_in = tokens_in
                gen.llm_tokens_out = tokens_out
                gen.llm_cost_paise = llm_cost
                gen.transcription_cost_paise = transcription_cost
                s.commit()

                # Automatically save copy to 'saved files' folder
                try:
                    from bot.file_saver import save_generated_artifacts
                    save_generated_artifacts(
                        pdf_path=pdf_path,
                        md_path=md_path,
                        title=meta.get("title") or gen.title,
                        kind=kind,
                    )
                except Exception as save_err:
                    logger.warning("Error saving to 'saved files': %s", save_err)

                user_row = s.get(User, gen.user_id)
                notify_chat_id = (
                    user_row.telegram_chat_id if user_row else None
                )
                notify_title = gen.title or "your video"

        if notify_chat_id:
            label = "Cheatsheet" if kind == "cheatsheet" else "Book Notes"
            text = (
                f"*{label} ready* ✓\n"
                f"_{notify_title}_\n\n"
                f"Open: {WEB_PUBLIC_URL}/library"
            )
            await asyncio.to_thread(_send_telegram_message, notify_chat_id, text)

    except Exception as exc:
        logger.exception("Job %s execution failed: %s", job_id, exc)
        # Refund the wallet for paid jobs that fail mid-pipeline.
        notify_chat_id = None
        notify_err = (
            exc.public_message
            if isinstance(exc, YtDlpError)
            else f"{type(exc).__name__}: {exc}"
        )
        try:
            with SyncSessionLocal() as s:
                gen = s.get(Generation, job_id)
                if gen:
                    gen.status = "error"
                    gen.error_message = notify_err
                    gen.completed_at = datetime.now(timezone.utc)
                    if gen.cost_paise and not gen.was_free:
                        user_row = s.get(User, gen.user_id)
                        if user_row:
                            user_row.wallet_balance_paise += gen.cost_paise
                            s.add(
                                Transaction(
                                    user_id=user_row.id,
                                    kind="refund",
                                    amount_paise=gen.cost_paise,
                                    generation_id=gen.id,
                                    status="success",
                                    note="Auto-refund: generation failed",
                                )
                            )
                    s.commit()
                    user_row = s.get(User, gen.user_id)
                    notify_chat_id = (
                        user_row.telegram_chat_id if user_row else None
                    )
        except Exception as db_err:
            logger.exception("Failed to update error status in DB for %s: %s", job_id, db_err)

        if notify_chat_id:
            short = notify_err[:200]
            await asyncio.to_thread(
                _send_telegram_message,
                notify_chat_id,
                f"*Generation failed* ✗\n`{short}`\n\nWallet auto-refunded if paid.",
            )
    finally:
        # Always deregister from the live-task set so the periodic orphan
        # sweep knows this job's coroutine is done. Discard (not remove) so
        # we don't blow up if the entry was already gone (e.g., early
        # exception before we reached the try body).
        _in_flight_jobs.discard(job_id)


@app.get("/api/download-desktop")
async def download_desktop(password: str = ""):
    if password.strip().lower() != "sristy":
        raise HTTPException(403, "Invalid download key. Access restricted.")
    import tempfile
    import zipfile
    from fastapi.responses import FileResponse
    from starlette.background import BackgroundTask

    root_dir = Path(__file__).resolve().parent.parent
    zip_path = root_dir / "web" / "public" / "downloads" / "Cheatsheet_Desktop_Latest.zip"
    if not zip_path.exists():
        import subprocess
        subprocess.run([sys.executable, "scripts/package_desktop_release.py"], check=True)

    version_file = root_dir / "version.json"
    ver = "2.1.0"
    if version_file.exists():
        try:
            ver = json.loads(version_file.read_text(encoding="utf-8")).get("version", "2.1.0")
        except Exception:
            pass

    # Build a clean desktop .env from server environment on the fly (never saved in git or static zip)
    desktop_env_keys = [
        "AUTHORING_PROVIDER",
        "AUTHORING_MODEL",
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "YTDLP_PROXY_URL",
        "YTDLP_PROXY_POOL",
    ]
    env_lines = ["# Auto-provisioned for authenticated Cheatsheet Desktop download"]
    for k in desktop_env_keys:
        val = (os.getenv(k) or "").strip()
        if val:
            env_lines.append(f"{k}={val}")

    if len(env_lines) > 1:
        fd, tmp_name = tempfile.mkstemp(prefix="cheatsheet_dl_", suffix=".zip")
        os.close(fd)
        tmp_zip = Path(tmp_name)
        try:
            with zipfile.ZipFile(zip_path, "r") as zin, zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    if item.filename in (".env", ".env.local"):
                        continue
                    zout.writestr(item, zin.read(item.filename))
                zout.writestr(".env", "\n".join(env_lines) + "\n")
        except Exception:
            tmp_zip.unlink(missing_ok=True)
            raise
        return FileResponse(
            str(tmp_zip),
            media_type="application/zip",
            filename=f"Cheatsheet_Desktop_v{ver}.zip",
            background=BackgroundTask(lambda p=tmp_zip: p.unlink(missing_ok=True)),
        )

    return FileResponse(
        str(zip_path),
        media_type="application/zip",
        filename=f"Cheatsheet_Desktop_v{ver}.zip",
    )


@app.get("/api/version")
async def get_version():
    version_file = Path(__file__).resolve().parent.parent / "version.json"
    if version_file.exists():
        try:
            return json.loads(version_file.read_text(encoding="utf-8"))
        except Exception:
            pass
@app.post("/api/civilstap/queue")
async def add_civilstap_queue(item: dict[str, Any]):
    from scripts.process_civilstap_queue import load_queue_file, save_queue
    queue_path, items = await asyncio.to_thread(load_queue_file)
    idx = next((i for i, it in enumerate(items) if it.get("subject") == item.get("subject") and it.get("title") == item.get("title")), -1)
    if idx >= 0:
        items[idx]["stream_url"] = item.get("stream_url", items[idx].get("stream_url"))
        items[idx]["duration"] = item.get("duration", items[idx].get("duration"))
        items[idx]["updated_at"] = datetime.now(timezone.utc).isoformat()
    else:
        item["id"] = item.get("id") or f"civils_{int(time.time())}"
        item["status"] = "pending"
        item["added_at"] = datetime.now(timezone.utc).isoformat()
        items.append(item)
    await asyncio.to_thread(save_queue, queue_path, items)
    return {"ok": True, "count": len(items), "item": item}


@app.get("/api/civilstap/queue")
async def get_civilstap_queue():
    from scripts.process_civilstap_queue import load_queue_file
    _, items = await asyncio.to_thread(load_queue_file)
    return {"ok": True, "count": len(items), "items": items}


if __name__ == "__main__":

    import uvicorn

    uvicorn.run("api.main:app", host="127.0.0.1", port=8000, reload=False)
