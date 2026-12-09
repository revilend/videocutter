"""FFprobe va FFmpeg bilan videoni tahlil qilish, oraliqlarni hisoblash va kesish moduli."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg")
FFPROBE_BIN = os.getenv("FFPROBE_BIN", "ffprobe")
FFMPEG_TIMEOUT = int(float(os.getenv("FFMPEG_TIMEOUT", "3600")))

# Tez rejim (stream copy) uchun MP4 konteyneriga xavfsiz kodlar.
# Ro'yxatda yo'q kod ham sinaladi; xato bo'lsa, avtomatik qayta kodlashga o'tiladi.
COPY_SAFE_VIDEO_CODECS = {"h264", "hevc", "av1", "mpeg4", "vp9", "mpeg2video"}
COPY_SAFE_AUDIO_CODECS = {"aac", "mp3", "ac3", "eac3", "opus", "alac", "pcm_s16le", "pcm_s24le"}

# Bundan qisqa bo'laklarni videoga qo'shish mantiqsiz (kadr bo'lmay qolishi mumkin).
MIN_SEGMENT_SECONDS = 0.03
# Ustma-ust tushgan / bir-biriga juda yaqin oraliqlarni birlashtirish chegarasi.
MERGE_EPSILON = 0.001

ProgressCallback = Callable[[float], None]


class VideoError(Exception):
    """Video bilan ishlashdagi umumiy xatolik."""


class ProbeError(VideoError):
    """ffprobe video faylni o'qiy olmadi."""


class FFmpegError(VideoError):
    """ffmpeg kesish/ulash jarayonida xato berdi."""


@dataclass
class VideoInfo:
    duration: float
    has_audio: bool
    has_video: bool
    width: int = 0
    height: int = 0
    fps: float = 0.0
    video_codec: str = ""
    audio_codec: str = ""

    def to_dict(self) -> dict:
        return {
            "duration": round(self.duration, 3),
            "has_audio": self.has_audio,
            "has_video": self.has_video,
            "width": self.width,
            "height": self.height,
            "fps": round(self.fps, 3),
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
        }


def _parse_fraction(value: Optional[str]) -> float:
    if not value:
        return 0.0
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            den_f = float(den)
            if den_f == 0:
                return 0.0
            return float(num) / den_f
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _stderr_tail(text: str, lines: int = 12) -> str:
    if not text:
        return ""
    cleaned = [line.strip() for line in text.strip().splitlines() if line.strip()]
    return "\n".join(cleaned[-lines:])


def probe_video(path: str | Path) -> VideoInfo:
    """ffprobe orqali videoning davomiyligini (sekundlarda) va audio bor-yo'qligini aniqlaydi."""
    video_path = Path(path)
    if not video_path.exists():
        raise ProbeError("Video fayl topilmadi.")

    cmd = [
        FFPROBE_BIN,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except FileNotFoundError as exc:
        raise ProbeError(
            "ffprobe topilmadi. FFmpeg o'rnatilganini tekshiring (README.md ga qarang)."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise ProbeError("ffprobe video faylni o'qishda juda uzoq kutildi.") from exc

    if result.returncode != 0:
        detail = _stderr_tail(result.stderr)
        raise ProbeError(
            "Video faylni o'qib bo'lmadi. Fayl buzilgan yoki qo'llab-quvvatlanmaydigan "
            f"formatda bo'lishi mumkin.{(' ' + detail) if detail else ''}"
        )

    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ProbeError("ffprobe javobini o'qib bo'lmadi.") from exc

    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    video_stream = None
    audio_stream = None
    for stream in streams:
        codec_type = stream.get("codec_type")
        if codec_type == "video" and video_stream is None:
            # Muqova rasmlarini (album art) haqiqiy video deb hisoblamaymiz.
            if (stream.get("disposition") or {}).get("attached_pic") == 1:
                continue
            video_stream = stream
        elif codec_type == "audio" and audio_stream is None:
            audio_stream = stream

    duration = 0.0
    for candidate in (
        fmt.get("duration"),
        (video_stream or {}).get("duration"),
        (audio_stream or {}).get("duration"),
    ):
        try:
            value = float(candidate)
        except (TypeError, ValueError):
            continue
        if value > 0:
            duration = value
            break

    if duration <= 0:
        raise ProbeError(
            "Videoning davomiyligini aniqlab bo'lmadi. Fayl to'liq yuklanmagan yoki "
            "buzilgan bo'lishi mumkin."
        )

    width = 0
    height = 0
    fps = 0.0
    video_codec = ""
    if video_stream:
        width = int(video_stream.get("width") or 0)
        height = int(video_stream.get("height") or 0)
        fps = _parse_fraction(video_stream.get("avg_frame_rate")) or _parse_fraction(
            video_stream.get("r_frame_rate")
        )
        video_codec = str(video_stream.get("codec_name") or "")

    return VideoInfo(
        duration=round(duration, 3),
        has_audio=audio_stream is not None,
        has_video=video_stream is not None,
        width=width,
        height=height,
        fps=round(fps, 3),
        video_codec=video_codec,
        audio_codec=str((audio_stream or {}).get("codec_name") or ""),
    )


def merge_ranges(ranges: Sequence[Tuple[float, float]]) -> List[Tuple[float, float]]:
    """Oraliqlarni tartiblaydi va ustma-ust tushganlarini birlashtiradi."""
    items: List[Tuple[float, float]] = []
    for raw_start, raw_end in ranges:
        start = float(raw_start)
        end = float(raw_end)
        if end < start:
            start, end = end, start
        if end - start <= 0:
            continue
        items.append((start, end))

    items.sort(key=lambda pair: (pair[0], pair[1]))
    merged: List[Tuple[float, float]] = []
    for start, end in items:
        if merged and start <= merged[-1][1] + MERGE_EPSILON:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def build_keep_ranges(
    remove_ranges: Sequence[Tuple[float, float] | dict],
    duration: float,
) -> List[Tuple[float, float]]:
    """Olib tashlanadigan oraliqlardan SAQLANISHI KERAK bo'lgan oraliqlarni hisoblaydi.

    Masalan: remove=[(200, 270), (490, 505)], duration=540.5
    -> keep=[(0, 200.0), (270.0, 490.0), (505.0, 540.5)]
    """
    duration = float(duration)
    if duration <= 0:
        raise VideoError("Videoning davomiyligi noto'g'ri (0).")

    normalized: List[Tuple[float, float]] = []
    for item in remove_ranges:
        if isinstance(item, dict):
            start = item.get("start")
            end = item.get("end")
        else:
            try:
                start, end = item  # type: ignore[misc]
            except (TypeError, ValueError):
                continue
        try:
            start_f = float(start)
            end_f = float(end)
        except (TypeError, ValueError):
            continue
        start_f = max(0.0, min(start_f, duration))
        end_f = max(0.0, min(end_f, duration))
        if end_f - start_f <= 0:
            continue
        normalized.append((start_f, end_f))

    merged = merge_ranges(normalized)

    keep: List[Tuple[float, float]] = []
    cursor = 0.0
    for start, end in merged:
        if start - cursor >= MIN_SEGMENT_SECONDS:
            keep.append((round(cursor, 3), round(start, 3)))
        cursor = max(cursor, end)
    if duration - cursor >= MIN_SEGMENT_SECONDS:
        keep.append((round(cursor, 3), round(duration, 3)))

    return keep


def _drain(stream, sink: List[str]) -> None:
    try:
        for line in stream:
            sink.append(line)
    except (ValueError, OSError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _run_ffmpeg(cmd: List[str], timeout: int) -> None:
    """Qisqa FFmpeg buyrug'ini ishga tushiradi va xatosini tushunarli qiladi."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise FFmpegError(
            "ffmpeg topilmadi. FFmpeg o'rnatilganini tekshiring (README.md ga qarang)."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise FFmpegError(f"FFmpeg belgilangan vaqt ichida ({timeout} s) tugamadi.") from exc
    if result.returncode != 0:
        detail = _stderr_tail(result.stderr or "")
        raise FFmpegError(
            "FFmpeg xato berdi. " + detail if detail else "FFmpeg xato berdi."
        )


def _copy_mode_possible(has_audio: bool, video_codec: str, audio_codec: str) -> bool:
    """Stream copy (qayta kodlashsiz) MP4 uchun xavfsizmi — taxminiy tekshiruv."""
    if video_codec and video_codec not in COPY_SAFE_VIDEO_CODECS:
        return False
    if has_audio and audio_codec and audio_codec not in COPY_SAFE_AUDIO_CODECS:
        return False
    return True


def _cut_and_concat_copy(
    input_path: Path,
    output_path: Path,
    segments: Sequence[Tuple[float, float]],
    has_audio: bool,
    on_progress: Optional[ProgressCallback],
) -> Path:
    """Tez rejim: bo'laklarni kalit kadrlardan kesib, qayta kodlashsiz ulaydi.

    Video va ovoz oqimi bit-ma-bit saqlanadi, hajm esa faqat kamayadi.
    """
    tmp_dir = Path(tempfile.mkdtemp(prefix="cut_", dir=str(output_path.parent)))
    try:
        segment_paths: List[Path] = []
        count = len(segments)
        for index, (start, end) in enumerate(segments):
            segment_path = tmp_dir / f"seg_{index:05d}.mp4"
            cmd = [
                FFMPEG_BIN,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-ss",
                f"{start:.3f}",
                "-t",
                f"{end - start:.3f}",
                "-i",
                str(input_path),
                "-map",
                "0:v:0",
            ]
            if has_audio:
                cmd += ["-map", "0:a:0?"]
            else:
                cmd += ["-an"]
            cmd += [
                "-c",
                "copy",
                "-avoid_negative_ts",
                "make_zero",
                "-dn",
                "-sn",
                "-f",
                "mp4",
                str(segment_path),
            ]
            _run_ffmpeg(cmd, max(300, int((end - start) * 20)))
            if not segment_path.exists() or segment_path.stat().st_size == 0:
                raise FFmpegError("Tez rejimda bo'lak yaratilmadi.")
            segment_paths.append(segment_path)
            if on_progress:
                on_progress(min(95.0, (index + 1) / count * 90.0))

        if len(segment_paths) == 1:
            shutil.move(str(segment_paths[0]), str(output_path))
        else:
            list_file = tmp_dir / "concat.txt"
            list_file.write_text(
                "".join(f"file '{path.as_posix()}'\n" for path in segment_paths),
                encoding="utf-8",
            )
            cmd = [
                FFMPEG_BIN,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_file),
                "-c",
                "copy",
                "-fflags",
                "+genpts",
                "-avoid_negative_ts",
                "make_zero",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                str(output_path),
            ]
            _run_ffmpeg(cmd, FFMPEG_TIMEOUT)

        if not output_path.exists() or output_path.stat().st_size == 0:
            raise FFmpegError("Tez rejimda chiqish fayli yaratilmadi.")
        if on_progress:
            on_progress(100.0)
        return output_path
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def cut_video(
    input_path: str | Path,
    output_path: str | Path,
    keep_ranges: Sequence[Tuple[float, float]],
    has_audio: bool,
    on_progress: Optional[ProgressCallback] = None,
    prefer_copy: bool = True,
    video_codec: str = "",
    audio_codec: str = "",
) -> Path:
    """Saqlanadigan bo'laklarni bitta videoga ulaydi.

    Avval tez va sifatni aynan saqlaydigan stream copy rejimi sinaladi.
    U ishlamasa (masalan, MP4'ga sig'maydigan kod), qayta kodlashga o'tiladi.
    """
    input_path = Path(input_path)
    output_path = Path(output_path)
    segments = [(float(s), float(e)) for s, e in keep_ranges if float(e) - float(s) > 0]
    if not segments:
        raise FFmpegError("Saqlanadigan qism qolmadi — butun video olib tashlanmoqda.")

    if not input_path.exists():
        raise FFmpegError("Manba video fayl topilmadi.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        try:
            output_path.unlink()
        except OSError as exc:
            raise FFmpegError("Eski chiqish faylini o'chirib bo'lmadi.") from exc

    if prefer_copy and _copy_mode_possible(has_audio, video_codec, audio_codec):
        try:
            result = _cut_and_concat_copy(
                input_path, output_path, segments, has_audio, on_progress
            )
            # Kamdan-kam holat: kalit kadrlar juda siyrak bo'lsa, hech narsa
            # qisqarmaydi va fayl originaldan katta bo'lib qoladi. Unda aniq
            # qayta kodlashga o'tamiz (hajm va natija to'g'ri bo'lishi uchun).
            if result.stat().st_size < input_path.stat().st_size:
                return result
            _safe_unlink(output_path)
            if on_progress:
                on_progress(0.0)
        except FFmpegError:
            _safe_unlink(output_path)
            if on_progress:
                on_progress(0.0)

    return _cut_video_reencode(
        input_path, output_path, segments, has_audio, on_progress
    )


def _cut_video_reencode(
    input_path: Path,
    output_path: Path,
    segments: Sequence[Tuple[float, float]],
    has_audio: bool,
    on_progress: Optional[ProgressCallback] = None,
) -> Path:
    """Zaxira rejim: trim/atrim + concat filtrlari bilan qayta kodlaydi."""
    filters: List[str] = []
    for index, (start, end) in enumerate(segments):
        filters.append(
            f"[0:v]trim=start={start:.3f}:end={end:.3f},"
            f"setpts=PTS-STARTPTS,"
            f"scale=trunc(iw/2)*2:trunc(ih/2)*2,"
            f"setsar=1[v{index}]"
        )
        if has_audio:
            filters.append(
                f"[0:a]atrim=start={start:.3f}:end={end:.3f},"
                f"asetpts=PTS-STARTPTS,"
                f"aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[a{index}]"
            )

    count = len(segments)
    if has_audio:
        inputs = "".join(f"[v{i}][a{i}]" for i in range(count))
        filters.append(f"{inputs}concat=n={count}:v=1:a=1[vout][aout]")
    else:
        inputs = "".join(f"[v{i}]" for i in range(count))
        filters.append(f"{inputs}concat=n={count}:v=1:a=0[vout]")

    filter_complex = ";".join(filters)

    cmd: List[str] = [
        FFMPEG_BIN,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(input_path),
        "-filter_complex",
        filter_complex,
        "-map",
        "[vout]",
    ]
    if has_audio:
        cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
    else:
        cmd += ["-an"]
    cmd += [
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-threads",
        "2",
        "-crf",
        "23",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        "-progress",
        "pipe:1",
        "-nostats",
        str(output_path),
    ]

    total_kept = sum(end - start for start, end in segments) or 1.0
    stderr_lines: List[str] = []

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError as exc:
        raise FFmpegError(
            "ffmpeg topilmadi. FFmpeg o'rnatilganini tekshiring (README.md ga qarang)."
        ) from exc

    assert proc.stdout is not None and proc.stderr is not None
    stderr_thread = threading.Thread(target=_drain, args=(proc.stderr, stderr_lines), daemon=True)
    stderr_thread.start()

    started = time.time()
    timed_out = False
    last_progress = -1
    try:
        for line in proc.stdout:
            line = line.strip()
            if line.startswith(("out_time_us=", "out_time_ms=")):
                raw_value = line.split("=", 1)[1]
                try:
                    microseconds = float(raw_value)
                except ValueError:
                    continue
                if microseconds < 0:
                    continue
                percent = min(99.0, (microseconds / 1_000_000.0) / total_kept * 100.0)
                if on_progress and int(percent) > last_progress:
                    last_progress = int(percent)
                    on_progress(max(0.0, min(100.0, percent)))
            elif line == "progress=end" and on_progress:
                on_progress(100.0)
            if time.time() - started > FFMPEG_TIMEOUT:
                timed_out = True
                proc.kill()
                break
        proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        proc.wait()
    except Exception as exc:  # noqa: BLE001 - xom xatoni tushunarli xabarga aylantiramiz
        proc.kill()
        raise FFmpegError(f"FFmpeg ishida kutilmagan xatolik: {exc}") from exc
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
        stderr_thread.join(timeout=5)

    if timed_out:
        _safe_unlink(output_path)
        raise FFmpegError(
            f"FFmpeg belgilangan vaqt ichida ({FFMPEG_TIMEOUT} s) tugamadi. "
            "Video juda katta yoki juda ko'p bo'laklarga bo'lingan bo'lishi mumkin."
        )

    if proc.returncode != 0:
        _safe_unlink(output_path)
        detail = _stderr_tail("".join(stderr_lines))
        raise FFmpegError(
            "FFmpeg videoni kesishda xato berdi. "
            f"{detail}" if detail else "FFmpeg videoni kesishda xato berdi."
        )

    if not output_path.exists() or output_path.stat().st_size == 0:
        _safe_unlink(output_path)
        raise FFmpegError("FFmpeg chiqish faylini yaratmadi. Qayta urinib ko'ring.")

    if on_progress:
        on_progress(100.0)
    return output_path


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
