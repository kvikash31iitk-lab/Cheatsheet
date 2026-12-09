import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / "version.json"

if VERSION_FILE.exists():
    v_info = json.loads(VERSION_FILE.read_text(encoding="utf-8"))
    version = v_info.get("version", "2.1.0")
else:
    version = "2.1.0"

print(f"=== Packaging Cheatsheet Desktop Release v{version} ===")

PUBLIC_DOWNLOADS = ROOT / "web" / "public" / "downloads"
PUBLIC_DOWNLOADS.mkdir(parents=True, exist_ok=True)

OUT_ZIP_LATEST = PUBLIC_DOWNLOADS / "Cheatsheet_Desktop_Latest.zip"
OUT_ZIP_VERSIONED = PUBLIC_DOWNLOADS / f"Cheatsheet_Desktop_v{version}.zip"

SECRET_PATTERNS = [
    re.compile(r"AQ\.Ab8[A-Za-z0-9_-]{20,}"),
    re.compile(r"AIzaSy[A-Za-z0-9_-]{20,}"),
    re.compile(r"gsk_[A-Za-z0-9]{20,}"),
    re.compile(r"sk-(?:proj|ant)-[A-Za-z0-9_-]{20,}"),
]

EXCLUDE_FILES = {
    ".env", ".env.local", ".auth_secret", ".dbpass", ".internal_token",
    "app.db", "app.db-shm", "app.db-wal",
}

EXCLUDE_EXTENSIONS = {
    ".pyc", ".pyo", ".pyd", ".log", ".ds_store", ".mp4", ".mp3", ".m4a", ".webm", ".wav", ".zip",
}

TEXT_EXTENSIONS = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".json", ".md", ".txt", ".sh", ".bat", ".ps1",
    ".yml", ".yaml", ".toml", ".css", ".html", ".example",
}


def _collect_tracked_files() -> list[Path]:
    out = subprocess.check_output(
        ["git", "-C", str(ROOT), "ls-files", "-z"],
        stderr=subprocess.STDOUT,
    )
    files: list[Path] = []
    for raw in out.split(b"\x00"):
        if not raw:
            continue
        rel = Path(raw.decode("utf-8", errors="replace"))
        if rel.parts and rel.parts[0] == "scratch":
            continue
        if len(rel.parts) >= 3 and rel.parts[:3] == ("web", "public", "downloads"):
            continue
        p = ROOT / rel
        if not p.is_file():
            continue
        if p.name in EXCLUDE_FILES or p.suffix.lower() in EXCLUDE_EXTENSIONS:
            continue
        files.append(p)
    return files


def _assert_no_secrets(files: list[Path]) -> None:
    leaks: list[str] = []
    for p in files:
        if p.suffix.lower() not in TEXT_EXTENSIONS and p.name != ".env.example":
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for pat in SECRET_PATTERNS:
            if pat.search(text):
                leaks.append(str(p.relative_to(ROOT)))
                break
    if leaks:
        raise RuntimeError(
            "Refusing to package release zip: hardcoded API key pattern found in:\n  - "
            + "\n  - ".join(leaks)
        )


files_to_pack = _collect_tracked_files()
_assert_no_secrets(files_to_pack)

temp_zip = ROOT / "Cheatsheet_temp.zip"
if temp_zip.exists():
    temp_zip.unlink()

with zipfile.ZipFile(temp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
    for p in files_to_pack:
        rel_path = p.relative_to(ROOT)
        zf.write(p, arcname=str(rel_path))

shutil.copy(temp_zip, OUT_ZIP_LATEST)
shutil.copy(temp_zip, OUT_ZIP_VERSIONED)
temp_zip.unlink()

size_mb = OUT_ZIP_LATEST.stat().st_size / (1024 * 1024)
print(f"[SUCCESS] Created {OUT_ZIP_LATEST.name} ({size_mb:.2f} MB, {len(files_to_pack)} tracked files)")
print(f"[SUCCESS] Created {OUT_ZIP_VERSIONED.name}")
