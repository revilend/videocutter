"""AI Video Cutter — FastAPI backend.

Ishga tushirish:
    uvicorn main:app --reload --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import FileResponse, HTMLResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from fastapi.templating import Jinja2Templates  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from ai_parser import AIConfigError, AIParseError, parse_removal_ranges  # noqa: E402
from video_processor import (  # noqa: E402
    FFmpegError,
    ProbeError,
    VideoError,
    build_keep_ranges,
    cut_video,
    probe_video,
)

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "outputs"
JOBS_DIR = BASE_DIR / "jobs"
TEMPLATES_DIR = BASE_DIR / "templates"

UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
JOBS_DIR.mkdir(parents=True, exist_ok=True)

# 0 (yoki bo'sh) = yuklash hajmiga cheklov yo'q. >0 bo'lsa, shu MB chegarasi qo'llanadi.
MAX_UPLOAD_MB = int(float(os.getenv("MAX_UPLOAD_MB", "0") or "0"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024 if MAX_UPLOAD_MB > 0 else 0
TEMP_TTL_SECONDS = int(float(os.getenv("TEMP_TTL_MINUTES", "120"))) * 60
CLEANUP_INTERVAL_SECONDS = 300
CHUNK_SIZE = 1024 * 1024
MIN_KEEP_SECONDS = 0.3

ALLOWED_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".mkv",
    ".avi",
    ".webm",
    ".m4v",
    ".flv",
    ".wmv",
    ".mpeg",
    ".mpg",
    ".ts",
}

VIDEO_ID_RE = re.compile(r"^[a-f0-9]{32}$")

PLACEHOLDER_KEYS = {"", "your_groq_api_key_here", "your-key-here", "changeme"}

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# ---------------------------------------------------------------------------
# Job holati (xotirada) — frontend shu yerdan jarayonni kuzatib boradi
# ---------------------------------------------------------------------------

_jobs: Dict[str, Dict[str, Any]] = {}
# RLock: /api/process ichida _new_job() ni ham shu lock ostida chaqiramiz.
_jobs_lock = threading.RLock()
# video_id -> ishlab turgan job_id (bir video uchun bir vaqtda bitta jarayon).
_active_videos: Dict[str, str] = {}
# Shu vaqt davomida holati yangilanmagan jarayon "osilib qolgan" deb hisoblanadi.
ACTIVE_STALE_SECONDS = int(float(os.getenv("JOB_STALE_MINUTES", "15")) * 60)


def _new_job(job_id: str, video_id: str) -> None:
    with _jobs_lock:
        _jobs[job_id] = {
            "job_id": job_id,
            "video_id": video_id,
            "status": "running",
            "stage": "Navbatda...",
            "progress": 0,
            "result": None,
            "error": None,
            "created_at": time.time(),
            "updated_at": time.time(),
        }


def _job_file(job_id: str) -> Path:
    return JOBS_DIR / f"{job_id}.json"


def _persist_job(job: Dict[str, Any]) -> None:
    """Tugagan/tugallangan jarayon natijasini diskda saqlaydi.

    Shu tariqa server qayta ishga tushsa ham tayyor natijani olish mumkin.
    """
    if job.get("status") not in ("done", "error"):
        return
    try:
        _job_file(str(job["job_id"])).write_text(
            json.dumps(job, ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        pass


def _update_job(job_id: str, **fields: Any) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is not None:
            job.update(fields)
            job["updated_at"] = time.time()
            _persist_job(job)


def _job_snapshot(job_id: str) -> Optional[Dict[str, Any]]:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is not None:
            return dict(job)
    # Server qayta ishga tushgan bo'lsa, natija diskdan o'qiladi.
    saved = _job_file(job_id)
    if saved.exists():
        try:
            data = json.loads(saved.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            return None
    return None


def _prune_jobs() -> None:
    """Juda eski job yozuvlarini xotiradan tozalaydi."""
    cutoff = time.time() - max(TEMP_TTL_SECONDS, 3600)
    with _jobs_lock:
        stale = [job_id for job_id, job in _jobs.items() if job.get("created_at", 0) < cutoff]
        for job_id in stale:
            _jobs.pop(job_id, None)


# ---------------------------------------------------------------------------
# Vaqtinchalik fayllarni tozalash
# ---------------------------------------------------------------------------


def _video_id_from_filename(name: str) -> str:
    return name.split("_cut")[0].split(".")[0]


def cleanup_temp_files(force: bool = False) -> int:
    """uploads/ va outputs/ dagi eski fayllarni o'chiradi (ishlayotgan videolarga tegmaydi)."""
    now = time.time()
    removed = 0
    with _jobs_lock:
        active = set(_active_videos)

    for directory in (UPLOAD_DIR, OUTPUT_DIR):
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for path in entries:
            if not path.is_file() or path.name.startswith("."):
                continue
            if _video_id_from_filename(path.name) in active:
                continue
            try:
                age = now - path.stat().st_mtime
            except OSError:
                continue
            if force or age > TEMP_TTL_SECONDS:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    continue

    # Tugagan jarayon yozuvlari ham muddat bo'yicha o'chiriladi.
    try:
        job_entries = list(JOBS_DIR.iterdir())
    except OSError:
        job_entries = []
    for path in job_entries:
        if not path.is_file():
            continue
        try:
            age = now - path.stat().st_mtime
        except OSError:
            continue
        if force or age > TEMP_TTL_SECONDS:
            try:
                path.unlink()
                removed += 1
            except OSError:
                continue
    return removed


async def _cleanup_loop() -> None:
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
        try:
            await asyncio.to_thread(cleanup_temp_files)
            await asyncio.to_thread(_prune_jobs)
        except Exception:  # noqa: BLE001 - fon vazifasi hech qachon yiqilmasligi kerak
            continue


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="AI Video Cutter", version="1.0.0", lifespan=lifespan)

# Mobil ilova (Capacitor WebView, https://localhost) va boshqa har qanday manzildan
# so'rov yuborilishiga ruxsat beramiz. Bu API'da autentifikatsiya yo'q.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)


# ---------------------------------------------------------------------------
# Yordamchi funksiyalar
# ---------------------------------------------------------------------------


def format_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    total_ms = int(round(seconds * 1000))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis // 100:01d}"
    return f"{minutes:02d}:{secs:02d}.{millis // 100:01d}"


def _meta_path(video_id: str) -> Path:
    return UPLOAD_DIR / f"{video_id}.json"


def _load_meta(video_id: str) -> Dict[str, Any]:
    meta_file = _meta_path(video_id)
    if not meta_file.exists():
        raise HTTPException(
            status_code=404,
            detail="Video topilmadi yoki vaqtinchalik fayllar tozalangan. Iltimos, videoni qayta yuklang.",
        )
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=500,
            detail="Video ma'lumotlarini o'qib bo'lmadi. Videoni qayta yuklang.",
        ) from exc
    if not meta.get("path") or not Path(meta["path"]).exists():
        raise HTTPException(
            status_code=404,
            detail="Yuklangan video fayl topilmadi (muddati o'tgan bo'lishi mumkin). Qayta yuklang.",
        )
    return meta


def _safe_stem(name: str, fallback: str = "video") -> str:
    stem = Path(name or "").stem
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    return stem[:80] or fallback


def _groq_configured() -> bool:
    key = (os.getenv("GROQ_API_KEY") or "").strip().strip('"').strip("'")
    return key.lower() not in PLACEHOLDER_KEYS


# ---------------------------------------------------------------------------
# API modellari
# ---------------------------------------------------------------------------


class ProcessRequest(BaseModel):
    video_id: str = Field(..., min_length=1, max_length=64)
    prompt: str = Field(..., min_length=1, max_length=2000)


class UploadInitRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=260)
    size_bytes: int = Field(..., ge=1)


class UploadCompleteRequest(BaseModel):
    video_id: str = Field(..., min_length=1, max_length=64)


class ParseRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=2000)
    duration: float = Field(..., gt=0)


# ---------------------------------------------------------------------------
# Sahifalar
# ---------------------------------------------------------------------------


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "max_upload_mb": MAX_UPLOAD_MB,
            "groq_configured": _groq_configured(),
        },
    )


@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "groq_configured": _groq_configured(),
        "max_upload_mb": MAX_UPLOAD_MB,
    }


# ---------------------------------------------------------------------------
# 1-qadam: video yuklash va tahlil qilish
# ---------------------------------------------------------------------------


@app.post("/api/upload")
async def upload_video(file: UploadFile = File(...)):
    original_name = (file.filename or "").strip()
    if not original_name:
        raise HTTPException(status_code=400, detail="Fayl nomi aniqlanmadi.")

    extension = Path(original_name).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"'{extension or 'nomsiz'}' formati qo'llab-quvvatlanmaydi. "
                "MP4, MOV, MKV, AVI, WEBM, M4V, FLV, WMV, MPEG yoki TS yuklang."
            ),
        )

    video_id = uuid.uuid4().hex
    destination = UPLOAD_DIR / f"{video_id}{extension}"
    size = 0
    too_large = False

    try:
        with destination.open("wb") as target:
            while True:
                chunk = await file.read(CHUNK_SIZE)
                if not chunk:
                    break
                size += len(chunk)
                if MAX_UPLOAD_BYTES and size > MAX_UPLOAD_BYTES:
                    too_large = True
                    break
                target.write(chunk)
    except OSError as exc:
        destination.unlink(missing_ok=True)
        raise HTTPException(
            status_code=500, detail=f"Faylni saqlashda xatolik: {exc}"
        ) from exc
    finally:
        await file.close()

    if too_large:
        destination.unlink(missing_ok=True)
        raise HTTPException(
            status_code=413,
            detail=f"Fayl juda katta. Maksimal hajm — {MAX_UPLOAD_MB} MB.",
        )

    if size == 0:
        destination.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Bo'sh fayl yuklandi. Boshqa fayl tanlang.")

    try:
        info = await asyncio.to_thread(probe_video, destination)
    except ProbeError as exc:
        destination.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except VideoError as exc:
        destination.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not info.has_video:
        destination.unlink(missing_ok=True)
        raise HTTPException(
            status_code=400,
            detail="Yuklangan faylda video oqimi topilmadi. Faqat video fayl yuklang.",
        )

    meta = {
        "video_id": video_id,
        "original_name": original_name,
        "path": str(destination),
        "filename": destination.name,
        "extension": extension,
        "size_bytes": size,
        "duration": info.duration,
        "has_audio": info.has_audio,
        "width": info.width,
        "height": info.height,
        "fps": info.fps,
        "video_codec": info.video_codec,
        "uploaded_at": time.time(),
    }
    try:
        _meta_path(video_id).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        destination.unlink(missing_ok=True)
        raise HTTPException(
            status_code=500, detail="Video ma'lumotlarini saqlashda xatolik."
        ) from exc

    await asyncio.to_thread(cleanup_temp_files)

    return {
        "video_id": video_id,
        "filename": original_name,
        "size_bytes": size,
        "duration": round(info.duration, 3),
        "duration_label": format_time(info.duration),
        "has_audio": info.has_audio,
        "width": info.width,
        "height": info.height,
        "video_url": f"/files/uploads/{destination.name}",
    }


async def _finalize_uploaded_video(
    video_id: str,
    original_name: str,
    extension: str,
    destination: Path,
    size: int,
) -> Dict[str, Any]:
    if size <= 0 or not destination.exists():
        destination.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Bo'sh fayl yuklandi. Boshqa fayl tanlang.")

    try:
        info = await asyncio.to_thread(probe_video, destination)
    except ProbeError as exc:
        destination.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except VideoError as exc:
        destination.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not info.has_video:
        destination.unlink(missing_ok=True)
        raise HTTPException(
            status_code=400,
            detail="Yuklangan faylda video oqimi topilmadi. Faqat video fayl yuklang.",
        )

    meta = {
        "video_id": video_id,
        "original_name": original_name,
        "path": str(destination),
        "filename": destination.name,
        "extension": extension,
        "size_bytes": size,
        "duration": info.duration,
        "has_audio": info.has_audio,
        "width": info.width,
        "height": info.height,
        "fps": info.fps,
        "video_codec": info.video_codec,
        "audio_codec": info.audio_codec,
        "uploaded_at": time.time(),
    }
    try:
        _meta_path(video_id).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        destination.unlink(missing_ok=True)
        raise HTTPException(
            status_code=500, detail="Video ma'lumotlarini saqlashda xatolik."
        ) from exc

    await asyncio.to_thread(cleanup_temp_files)

    return {
        "video_id": video_id,
        "filename": original_name,
        "size_bytes": size,
        "duration": round(info.duration, 3),
        "duration_label": format_time(info.duration),
        "has_audio": info.has_audio,
        "width": info.width,
        "height": info.height,
        "video_url": f"/files/uploads/{destination.name}",
    }


def _upload_state_path(video_id: str) -> Path:
    return UPLOAD_DIR / f"{video_id}.upload.json"


@app.post("/api/upload/init")
async def upload_init(payload: UploadInitRequest):
    original_name = (payload.filename or "").strip()
    if not original_name:
        raise HTTPException(status_code=400, detail="Fayl nomi aniqlanmadi.")

    extension = Path(original_name).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"'{extension or 'nomsiz'}' formati qo'llab-quvvatlanmaydi. "
                "MP4, MOV, MKV, AVI, WEBM, M4V, FLV, WMV, MPEG yoki TS yuklang."
            ),
        )

    if MAX_UPLOAD_BYTES and payload.size_bytes > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Fayl juda katta. Maksimal hajm — {MAX_UPLOAD_MB} MB.",
        )

    video_id = uuid.uuid4().hex
    part_path = UPLOAD_DIR / f"{video_id}{extension}.part"
    part_path.touch()
    state = {
        "video_id": video_id,
        "original_name": original_name,
        "extension": extension,
        "size_bytes": payload.size_bytes,
        "part_path": str(part_path),
    }
    _upload_state_path(video_id).write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return {"video_id": video_id, "chunk_size": 2 * 1024 * 1024}


@app.post("/api/upload/chunk")
async def upload_chunk(
    video_id: str = Form(...),
    offset: int = Form(...),
    file: UploadFile = File(...),
):
    video_id = video_id.strip()
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(status_code=400, detail="Video identifikatori noto'g'ri.")
    if offset < 0:
        raise HTTPException(status_code=400, detail="Noto'g'ri offset.")

    state_file = _upload_state_path(video_id)
    if not state_file.exists():
        raise HTTPException(status_code=404, detail="Yuklash sessiyasi topilmadi. Qayta boshlang.")

    state = json.loads(state_file.read_text(encoding="utf-8"))
    part_path = Path(state["part_path"])
    if not part_path.exists():
        raise HTTPException(status_code=404, detail="Vaqtinchalik fayl topilmadi. Qayta boshlang.")

    data = await file.read()
    await file.close()
    if MAX_UPLOAD_BYTES and offset + len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Fayl juda katta. Maksimal hajm — {MAX_UPLOAD_MB} MB.",
        )

    with part_path.open("r+b") as target:
        target.seek(offset)
        target.write(data)

    return {"ok": True, "written": len(data), "end_offset": offset + len(data)}


@app.post("/api/upload/complete")
async def upload_complete(payload: UploadCompleteRequest):
    video_id = payload.video_id.strip()
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(status_code=400, detail="Video identifikatori noto'g'ri.")

    state_file = _upload_state_path(video_id)
    if not state_file.exists():
        raise HTTPException(status_code=404, detail="Yuklash sessiyasi topilmadi.")

    state = json.loads(state_file.read_text(encoding="utf-8"))
    part_path = Path(state["part_path"])
    extension = state["extension"]
    original_name = state["original_name"]
    destination = UPLOAD_DIR / f"{video_id}{extension}"

    if not part_path.exists():
        state_file.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Yuklangan qismlar topilmadi.")

    part_path.replace(destination)
    state_file.unlink(missing_ok=True)
    size = destination.stat().st_size
    return await _finalize_uploaded_video(video_id, original_name, extension, destination, size)


# ---------------------------------------------------------------------------
# 2-qadam: AI tahlil + kesish (fon vazifasi)
# ---------------------------------------------------------------------------


@app.post("/api/parse")
async def parse_only(payload: ParseRequest):
    """Telefonning o'zida kesish uchun faqat matnli buyruqni vaqt oraliqlariga aylantiradi (0 MB video)."""
    prompt = (payload.prompt or "").strip()
    if len(prompt) < 3:
        raise HTTPException(
            status_code=400,
            detail="Buyruq juda qisqa. Qaysi vaqt oralig'ini olib tashlashni yozing.",
        )
    if not _groq_configured():
        raise HTTPException(
            status_code=503,
            detail="GROQ_API_KEY sozlanmagan.",
        )

    duration = float(payload.duration)
    try:
        remove_ranges = await asyncio.to_thread(parse_removal_ranges, prompt, duration)
        keep_ranges = await asyncio.to_thread(build_keep_ranges, remove_ranges, duration)
    except AIConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except AIParseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except VideoError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    kept_seconds = sum(end - start for start, end in keep_ranges)
    if not keep_ranges or kept_seconds < MIN_KEEP_SECONDS:
        raise HTTPException(
            status_code=400,
            detail="Butun video olib tashlanmoqda — saqlanadigan qism qolmadi.",
        )

    return {
        "duration": round(duration, 3),
        "kept_duration": round(kept_seconds, 3),
        "removed_duration": round(duration - kept_seconds, 3),
        "remove": [
            {
                "start": item["start"],
                "end": item["end"],
                "label": f"{format_time(item['start'])} — {format_time(item['end'])}",
            }
            for item in remove_ranges
        ],
        "keep": [{"start": start, "end": end} for start, end in keep_ranges],
    }


@app.post("/api/process")
async def process_video(payload: ProcessRequest):
    video_id = payload.video_id.strip()
    prompt = (payload.prompt or "").strip()

    if not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(status_code=400, detail="Video identifikatori noto'g'ri.")
    if len(prompt) < 3:
        raise HTTPException(
            status_code=400,
            detail="Buyruq juda qisqa. Qaysi vaqt oralig'ini olib tashlashni yozing.",
        )
    meta = _load_meta(video_id)

    if not _groq_configured():
        raise HTTPException(
            status_code=503,
            detail=(
                "GROQ_API_KEY sozlanmagan. Loyihadagi .env fayliga kalitni qo'shing: "
                "GROQ_API_KEY=gsk_...  (https://console.groq.com/keys)"
            ),
        )

    job_id = uuid.uuid4().hex
    with _jobs_lock:
        running_job_id = _active_videos.get(video_id)
        if running_job_id:
            running = _jobs.get(running_job_id)
            still_fresh = (
                running is not None
                and running.get("status") == "running"
                and time.time() - float(running.get("updated_at", 0)) <= ACTIVE_STALE_SECONDS
            )
            if still_fresh:
                # Jarayon haqiqatan ham ketyapti — xato qaytarmaymiz, o'sha jobni
                # kuzatishda davom etamiz (mijoz uzilib qayta yuborgan bo'lishi mumkin).
                return {"job_id": running_job_id, "resumed": True}
            # Osilib qolgan yoki eskirgan yozuvni tozalaymiz.
            _active_videos.pop(video_id, None)

        _active_videos[video_id] = job_id
        _new_job(job_id, video_id)

    asyncio.create_task(_run_job(job_id, video_id, prompt, meta))
    return {"job_id": job_id}


async def _run_job(job_id: str, video_id: str, prompt: str, meta: Dict[str, Any]) -> None:
    output_path: Optional[Path] = None
    try:
        source_path = Path(meta["path"])
        duration = float(meta["duration"])
        has_audio = bool(meta["has_audio"])

        _update_job(job_id, stage="AI buyruqni tahlil qilmoqda...", progress=8)
        remove_ranges = await asyncio.to_thread(parse_removal_ranges, prompt, duration)

        _update_job(job_id, stage="Saqlanadigan oraliqlar hisoblanmoqda...", progress=22)
        keep_ranges = await asyncio.to_thread(build_keep_ranges, remove_ranges, duration)
        kept_seconds = sum(end - start for start, end in keep_ranges)

        if not keep_ranges or kept_seconds < MIN_KEEP_SECONDS:
            raise VideoError(
                "Butun video olib tashlanmoqda — saqlanadigan qism qolmadi. "
                "Iltimos, kamroq vaqt oralig'ini ko'rsating."
            )

        output_path = OUTPUT_DIR / f"{video_id}_cut.mp4"

        def on_progress(percent: float) -> None:
            _update_job(
                job_id,
                stage="FFmpeg videoni tez rejimda kesmoqda (sifat saqlanadi)...",
                progress=min(97, 30 + int(percent * 0.62)),
            )

        _update_job(
            job_id,
            stage="FFmpeg videoni tez rejimda kesmoqda (sifat saqlanadi)...",
            progress=32,
        )
        await asyncio.to_thread(
            cut_video,
            source_path,
            output_path,
            keep_ranges,
            has_audio,
            on_progress,
            True,
            str(meta.get("video_codec") or ""),
            str(meta.get("audio_codec") or ""),
        )

        _update_job(job_id, stage="Yakunlanmoqda...", progress=99)
        if not output_path.exists() or output_path.stat().st_size == 0:
            raise FFmpegError("Chiqish fayli yaratilmadi. Qayta urinib ko'ring.")

        stem = _safe_stem(meta.get("original_name", ""), fallback="video")
        result = {
            "output_url": f"/files/outputs/{output_path.name}",
            "download_url": f"/api/download/{video_id}",
            "download_name": f"{stem}_cut.mp4",
            "source_size_bytes": int(meta.get("size_bytes") or 0),
            "size_bytes": output_path.stat().st_size,
            "source_duration": round(duration, 3),
            "output_duration": round(kept_seconds, 3),
            "removed_duration": round(duration - kept_seconds, 3),
            "has_audio": has_audio,
            "remove": [
                {
                    "start": item["start"],
                    "end": item["end"],
                    "label": f"{format_time(item['start'])} — {format_time(item['end'])}",
                }
                for item in remove_ranges
            ],
            "keep": [
                {
                    "start": start,
                    "end": end,
                    "label": f"{format_time(start)} — {format_time(end)}",
                }
                for start, end in keep_ranges
            ],
        }
        _update_job(
            job_id,
            status="done",
            stage="Tayyor!",
            progress=100,
            result=result,
        )
    except AIConfigError as exc:
        _update_job(job_id, status="error", stage="Xatolik", error=str(exc), progress=0)
    except AIParseError as exc:
        _update_job(job_id, status="error", stage="Xatolik", error=str(exc), progress=0)
    except VideoError as exc:
        _update_job(job_id, status="error", stage="Xatolik", error=str(exc), progress=0)
    except Exception as exc:  # noqa: BLE001 - foydalanuvchiga tushunarli xabar beramiz
        _update_job(
            job_id,
            status="error",
            stage="Xatolik",
            error=f"Kutilmagan xatolik: {exc}",
            progress=0,
        )
    finally:
        with _jobs_lock:
            if _active_videos.get(video_id) == job_id:
                _active_videos.pop(video_id, None)
        try:
            await asyncio.to_thread(cleanup_temp_files)
        except Exception:  # noqa: BLE001
            pass


@app.get("/api/download/{video_id}")
async def download_output(video_id: str):
    """Tayyor videoni "yuklab olish" sifatida qaytaradi (to'g'ri fayl nomi bilan)."""
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(status_code=400, detail="Video identifikatori noto'g'ri.")
    output_path = OUTPUT_DIR / f"{video_id}_cut.mp4"
    if not output_path.exists() or output_path.stat().st_size == 0:
        raise HTTPException(
            status_code=404,
            detail="Tayyor video topilmadi (muddati o'tgan bo'lishi mumkin). Qayta kesing.",
        )
    download_name = f"{video_id}_cut.mp4"
    try:
        meta = json.loads(_meta_path(video_id).read_text(encoding="utf-8"))
        stem = _safe_stem(meta.get("original_name", ""), fallback="video")
        download_name = f"{stem}_cut.mp4"
    except (OSError, json.JSONDecodeError):
        pass
    return FileResponse(
        output_path,
        media_type="video/mp4",
        filename=download_name,
    )


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str):
    if not VIDEO_ID_RE.fullmatch(job_id):
        raise HTTPException(status_code=400, detail="Job identifikatori noto'g'ri.")
    snapshot = _job_snapshot(job_id)
    if snapshot is None:
        raise HTTPException(
            status_code=404,
            detail="Jarayon topilmadi (server qayta ishga tushgan bo'lishi mumkin).",
        )
    return snapshot


# ---------------------------------------------------------------------------
# Statik fayllar (yuklangan video va tayyor natijalar)
# ---------------------------------------------------------------------------

app.mount("/files/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")
app.mount("/files/outputs", StaticFiles(directory=str(OUTPUT_DIR)), name="outputs")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8000")),
        reload=os.getenv("RELOAD", "1") == "1",
    )
