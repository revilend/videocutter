"""Groq (openai/gpt-oss-120b) yordamida erkin matnli buyruqni vaqt oraliqlariga aylantiruvchi modul.

Foydalanuvchi "03:20 dan 04:30 gacha kesib tashla, oxirgi 15 soniyani ham olib tashla"
kabi yozadi. Bu modul shu matnni videoning aniq sekundlaridagi olib tashlanadigan
oraliqlar ro'yxatiga aylantiradi.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List

from dotenv import load_dotenv
from groq import Groq

load_dotenv()

# Groq 2026-08-16 da llama-3.3-70b-versatile modelini o'chirgan, shuning uchun yangi default.
DEFAULT_MODEL = "openai/gpt-oss-120b"
# Agar tanlangan model o'chirilgan bo'lsa, shu modellar navbat bilan sinaladi.
FALLBACK_MODELS = ("openai/gpt-oss-20b", "qwen/qwen3.8-27b")
MAX_RANGES = 200
MIN_RANGE_SECONDS = 0.05

PLACEHOLDER_KEYS = {"", "your_groq_api_key_here", "your-key-here", "changeme"}


def _model_candidates() -> List[str]:
    """GROQ_MODEL (bo'lsa) + default + zaxira modellar, takrorlanmasdan."""
    configured = (os.getenv("GROQ_MODEL") or "").strip()
    candidates: List[str] = []
    for name in (configured, DEFAULT_MODEL, *FALLBACK_MODELS):
        if name and name not in candidates:
            candidates.append(name)
    return candidates


def _is_model_unavailable(message: str, lowered: str) -> bool:
    """Xato model o'chirilgani yoki hisob uchun mavjud emasligi sababli bo'lganini aniqlaydi."""
    return (
        "model_not_found" in lowered
        or "does not exist" in lowered
        or "do not have access to it" in lowered
        or "decommissioned" in lowered
        or "has been deprecated" in lowered
        or ("404" in message and "model" in lowered)
    )


def _map_groq_error(exc: Exception) -> "AIParseError":
    """Groq xatosini foydalanuvchiga tushunarli xabar bilan almashtiradi."""
    message = str(exc)
    lowered = message.lower()
    if "401" in message or "authentication" in lowered or "invalid api key" in lowered:
        return AIConfigError(
            "Groq API kaliti qabul qilinmadi. .env faylidagi GROQ_API_KEY ni "
            "tekshiring (https://console.groq.com/keys)."
        )
    if "429" in message or "rate limit" in lowered:
        return AIParseError(
            "Groq API da so'rovlar chegarasi tugadi. Bir necha soniyadan keyin "
            "qayta urinib ko'ring."
        )
    if "timeout" in lowered or "timed out" in lowered:
        return AIParseError(
            "AI xizmati javob bermadi (timeout). Internet aloqasini tekshirib, "
            "qayta urinib ko'ring."
        )
    return AIParseError(f"AI xizmatida xatolik yuz berdi: {message[:300]}")


class AIParseError(Exception):
    """Buyruqni tushunishda yuzaga kelgan tushunarli xatolik."""


class AIConfigError(AIParseError):
    """GROQ_API_KEY sozlanmagan yoki noto'g'ri."""


SYSTEM_PROMPT_TEMPLATE = """You are the planning engine of an "AI Video Cutter" application.
Your job: convert a human editing instruction into EXACT time ranges, in seconds, of the
video that must be REMOVED (cut out).

VIDEO TOTAL DURATION: {duration:.3f} seconds ({duration_hms}).

The user may write in any language (Uzbek, Russian, English, Turkish, ...) and in very
informal wording. Understand everything they mean.

RULES (follow strictly):
1. Allowed timestamps: "03:20", "3:20", "1:02:03", "200", "200s", "200 sec", "3 min 20 soniya",
   "1.5 daqiqa", "from 1:05 to 1:25", "05:10 gacha", "10-dan 25-soniyagacha", etc.
   Convert every one of them to seconds as a floating point number.
2. "The first / boshidan / с начала N seconds|minutes" -> range 0 .. N.
   "The last / oxirgi / в конце N seconds|minutes" -> range (duration - N) .. duration.
   "oxirgi 15 soniya" with duration 540.5 -> 525.5 .. 540.5.
3. Every range must satisfy: 0 <= start < end <= {duration:.3f}. Never go beyond the video.
4. Merge overlapping or touching ranges into one range. Sort by start time.
5. If the instruction also says what to KEEP ("keep only ..."), then remove everything else:
   compute the complement ranges inside 0 .. {duration:.3f}.
6. If a phrase is vague and has no measurable length ("the boring part", "reklamani olib tashla"
   without a timestamp), do NOT invent numbers and do NOT return a range for it.
7. If nothing has to be removed, return an empty list: {{"remove": []}}.
8. Never remove the whole video: at least a part of it must stay.
9. Numbers must be rounded to 3 decimal places (millisecond precision).

OUTPUT FORMAT: a single JSON object and nothing else — no markdown, no comments, no prose:
{{"remove": [{{"start": 200.0, "end": 270.0}}, {{"start": 490.0, "end": 505.0}}]}}

EXAMPLES (duration 540.5 s):
- "03:20 dan 04:30 gacha kesib tashla" -> {{"remove": [{{"start": 200.0, "end": 270.0}}]}}
- "boshidan 10 sekund va oxirgi 1 daqiqani olib tashla" ->
  {{"remove": [{{"start": 0.0, "end": 10.0}}, {{"start": 480.5, "end": 540.5}}]}}
- "08:10 dan 08:25 gacha, keyin oxirgi 15 soniya" ->
  {{"remove": [{{"start": 490.0, "end": 505.0}}, {{"start": 525.5, "end": 540.5}}]}}
- "hech narsani kesma, hammasi yaxshi" -> {{"remove": []}}
"""


def _format_hms(seconds: float) -> str:
    """540.5 -> '00:09:00.500'"""
    total_ms = int(round(max(0.0, float(seconds)) * 1000))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"


def _get_api_key() -> str:
    api_key = (os.getenv("GROQ_API_KEY") or "").strip().strip('"').strip("'")
    if api_key.lower() in PLACEHOLDER_KEYS:
        raise AIConfigError(
            "GROQ_API_KEY sozlanmagan. Loyiha papkasidagi .env faylini ochib, "
            "GROQ_API_KEY=... qatoriga https://console.groq.com/keys dan olingan "
            "haqiqiy kalitni yozing va serverni qayta ishga tushiring."
        )
    if not api_key.startswith("gsk_"):
        raise AIConfigError(
            "GROQ_API_KEY noto'g'ri ko'rinishda. Groq kalitlari odatda 'gsk_' bilan "
            "boshlanadi. Kalitni https://console.groq.com/keys dan qayta oling."
        )
    return api_key


def _extract_json_object(text: str) -> Dict[str, Any]:
    """Model javobidan JSON obyektini ishonchli ajratib oladi."""
    text = (text or "").strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # Ba'zi holatlarda model JSON atrofida qo'shimcha matn qoldirishi mumkin.
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise AIParseError(
                "AI javobini o'qib bo'lmadi (JSON topilmadi). Buyruqni soddaroq "
                "shaklda, aniq vaqtlar bilan qayta yozib ko'ring."
            )
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            raise AIParseError(
                "AI javobi buzilgan JSON formatida qaytdi. Iltimos, buyruqni qayta yuboring."
            )
    if isinstance(data, list):
        data = {"remove": data}
    if not isinstance(data, dict):
        raise AIParseError("AI javobi kutilgan formatda emas.")
    return data


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        raw = value.strip().replace(",", ".")
        match = re.fullmatch(r"-?\d+(?:\.\d+)?", raw)
        if match:
            return float(raw)
    return None


def _normalize_ranges(raw_ranges: Any, duration: float) -> List[Dict[str, float]]:
    """AI qaytargan oraliqlarni tekshiradi, chegaralaydi va tartiblaydi."""
    if raw_ranges is None:
        return []
    if not isinstance(raw_ranges, list):
        raise AIParseError("AI javobidagi 'remove' maydoni ro'yxat bo'lishi kerak.")

    cleaned: List[tuple[float, float]] = []
    for item in raw_ranges[:MAX_RANGES]:
        if isinstance(item, dict):
            start = _as_number(item.get("start"))
            end = _as_number(item.get("end"))
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            start = _as_number(item[0])
            end = _as_number(item[1])
        else:
            continue
        if start is None or end is None:
            continue
        if end < start:
            start, end = end, start
        start = max(0.0, min(start, duration))
        end = max(0.0, min(end, duration))
        if end - start < MIN_RANGE_SECONDS:
            continue
        cleaned.append((round(start, 3), round(end, 3)))

    # Ustma-ust tushgan va bir-biriga tegib turgan oraliqlarni birlashtiramiz.
    cleaned.sort(key=lambda pair: (pair[0], pair[1]))
    merged: List[List[float]] = []
    for start, end in cleaned:
        if merged and start <= merged[-1][1] + 0.001:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])

    return [{"start": round(s, 3), "end": round(e, 3)} for s, e in merged if e - s >= MIN_RANGE_SECONDS]


def parse_removal_ranges(user_text: str, duration: float) -> List[Dict[str, float]]:
    """Foydalanuvchi matnini olib tashlanadigan vaqt oraliqlariga aylantiradi.

    Qaytaradi: [{"start": 200.0, "end": 270.0}, ...] (sekundlarda, tartiblangan).
    Xatolik yuz berganda AIParseError (yoki uning avlodi) ko'tariladi.
    """
    prompt = (user_text or "").strip()
    if not prompt:
        raise AIParseError("Buyruq matni bo'sh. Qaysi qismlarni olib tashlashni yozing.")

    duration = float(duration)
    if duration <= 0:
        raise AIParseError("Videoning davomiyligi aniqlanmadi, uni qayta yuklab ko'ring.")

    api_key = _get_api_key()
    system_prompt = SYSTEM_PROMPT_TEMPLATE.format(
        duration=duration,
        duration_hms=_format_hms(duration),
    )

    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                f"Video duration: {duration:.3f} seconds.\n"
                f"User instruction (may be in any language): {prompt}\n"
                "Return only the JSON object with the 'remove' array."
            ),
        },
    ]

    client = Groq(api_key=api_key, timeout=90.0, max_retries=1)
    response = None
    attempted_models = _model_candidates()
    for model in attempted_models:
        json_mode = True
        while True:
            try:
                response = client.chat.completions.create(
                    model=model,
                    temperature=0,
                    max_tokens=2048,
                    top_p=1,
                    messages=messages,
                    **(
                        {"response_format": {"type": "json_object"}}
                        if json_mode
                        else {}
                    ),
                )
                break
            except Exception as exc:  # groq kutubxonasining barcha xatolari shu yerda
                lowered = str(exc).lower()
                # Ba'zi modellar JSON rejimini qo'llab-quvvatlamaydi — usiz qayta urinamiz.
                if json_mode and (
                    "response_format" in lowered or "json_object" in lowered
                ):
                    json_mode = False
                    continue
                # Model o'chirilgan/mavjud emas — keyingi modelga o'tamiz.
                if _is_model_unavailable(str(exc), lowered):
                    break
                raise _map_groq_error(exc) from exc
        if response is not None:
            break

    if response is None:
        raise AIParseError(
            "Groq'da ishlatilgan AI model topilmadi ("
            + ", ".join(attempted_models)
            + "). Groq Console'da mavjud modelni tanlab, Render'dagi GROQ_MODEL "
            "muhit o'zgaruvchisiga yozing yoki deploy'ni yangilang."
        )

    try:
        content = response.choices[0].message.content or ""
    except (AttributeError, IndexError) as exc:
        raise AIParseError("AI dan bo'sh javob keldi. Qayta urinib ko'ring.") from exc

    data = _extract_json_object(content)
    ranges = _normalize_ranges(data.get("remove"), duration)

    if not ranges:
        raise AIParseError(
            "Buyruqdan olib tashlanadigan aniq vaqt oralig'i aniqlanmadi. "
            "Vaqtlarni aniqroq yozing, masalan: \"03:20 dan 04:30 gacha kesib tashla\"."
        )
    return ranges
