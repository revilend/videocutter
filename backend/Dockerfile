# AI Video Cutter backend — Render.com / Railway uchun tayyor Docker image.
# FFmpeg va ffprobe image ichida o'rnatiladi, shuning uchun host'da hech narsa kerak emas.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

# FFmpeg (ffprobe ham shu paket bilan keladi) + kerakli shrift/kodek kutubxonalari
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Ishchi papkalar (konteyner ichida vaqtinchalik)
RUN mkdir -p /app/uploads /app/outputs

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT}/api/health" || exit 1

# Render PORT muhit o'zgaruvchisini beradi; lokalda 8000 bo'ladi.
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
