# =============================================================================
#  MediaGrabber Pro — Render.com Ucretsiz Katman (512 MB RAM / 0.1 CPU)
#  -----------------------------------------------------------------------------
#  Render, depo KOK dizinindeki bu Dockerfile'i otomatik olarak algilar.
#  Gereksinimler:
#    * python:3.11-slim-bookworm (hafif imaj)
#    * Tek RUN katmani: apt + pip + GitHub binary'leri + onbellek temizligi
#    * $PORT dinleme (Render varsayilani 10000)
#    * 512 MB RAM uyumu: 1 uvicorn worker, MALLOC_ARENA_MAX=2,
#      indirilen dosyalar yalnizca /tmp altinda tutulur (RAM'de degil).
#  Render Dashboard: New + > Web Service > Docker > Start Command bos birakin
#  (CMD asagida tanimli). Health Check Path: /health
# =============================================================================

FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MALLOC_ARENA_MAX=2 \
    DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1 \
    PORT=10000

WORKDIR /app

# --- Tek RUN katmani ---------------------------------------------------------
# 1) Sistem araclari: ffmpeg (remux/ses donusturme + ffprobe), aria2 (4 baglanti
#    sinirli indirme), mediainfo, curl, unzip, ca-certificates.
# 2) pip: fastapi, uvicorn[standard], yt-dlp, curl_cffi (--no-cache-dir).
# 3) GitHub uzerinden guncel Linux x64 binary'ler /usr/local/bin altina:
#      - N_m3u8DL-RE    (nilaoda/N_m3u8DL-RE, son surum, linux-x64 tar.gz)
#      - mp4decrypt     (Bento4 SDK Linux zip icinden yalnizca mp4decrypt)
#      - shaka-packager (shaka-project/shaka-packager, packager-linux-x64)
#  Not: Bento4, GitHub release'lerinde binary yayinlamaz; resmi dagitim CDN'i
#  www.bok.net kullanilir (adres bento4.com/downloads sayfasindan cozulur,
#  erisilemezse pinlenmis surume dusulur).
#  Not: Render ucretsiz katmani x86_64 (amd64) mimarisidir; linux-x64
#  binary'leri bu mimari icindir.
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        ffmpeg \
        aria2 \
        mediainfo \
        curl \
        unzip \
        ca-certificates; \
    rm -rf /var/lib/apt/lists/*; \
    pip install --no-cache-dir fastapi "uvicorn[standard]" yt-dlp curl_cffi; \
    mkdir -p /tmp/mg-bin/re /tmp/mg-bin/b4; \
    NRE_TAG="$(curl -fsSL -o /dev/null -w '%{url_effective}' https://github.com/nilaoda/N_m3u8DL-RE/releases/latest | sed 's#.*/tag/##')"; \
    NRE_YOL="$(curl -fsSL "https://github.com/nilaoda/N_m3u8DL-RE/releases/expanded_assets/${NRE_TAG}" | grep -oE '/nilaoda/N_m3u8DL-RE/releases/download/[^"[:space:]]*linux-x?64[^"[:space:]]*\.tar\.gz' | head -n1 || true)"; \
    if [ -z "${NRE_YOL}" ]; then NRE_YOL="/nilaoda/N_m3u8DL-RE/releases/download/v0.6.0-beta/N_m3u8DL-RE_v0.6.0-beta_linux-x64_20260629.tar.gz"; fi; \
    echo "N_m3u8DL-RE indiriliyor: ${NRE_YOL}"; \
    curl -fsSL "https://github.com${NRE_YOL}" -o /tmp/mg-bin/re.tar.gz; \
    tar -xzf /tmp/mg-bin/re.tar.gz -C /tmp/mg-bin/re; \
    install -m 0755 "$(find /tmp/mg-bin/re -type f -name 'N_m3u8DL-RE' | head -n1)" /usr/local/bin/N_m3u8DL-RE; \
    B4_URL="$(curl -fsSL https://www.bento4.com/downloads/ | grep -oE 'https://www\.bok\.net/Bento4/binaries/Bento4-SDK-[^"[:space:]]*x86_64-unknown-linux\.zip' | head -n1 || true)"; \
    if [ -z "${B4_URL}" ]; then B4_URL="https://www.bok.net/Bento4/binaries/Bento4-SDK-1-6-0-641.x86_64-unknown-linux.zip"; fi; \
    echo "mp4decrypt (Bento4) indiriliyor: ${B4_URL}"; \
    curl -fsSL "${B4_URL}" -o /tmp/mg-bin/bento4.zip; \
    unzip -q /tmp/mg-bin/bento4.zip -d /tmp/mg-bin/b4; \
    install -m 0755 "$(find /tmp/mg-bin/b4 -type f -name 'mp4decrypt' | head -n1)" /usr/local/bin/mp4decrypt; \
    echo "shaka-packager indiriliyor: releases/latest/download/packager-linux-x64"; \
    curl -fsSL -o /usr/local/bin/shaka-packager "https://github.com/shaka-project/shaka-packager/releases/latest/download/packager-linux-x64"; \
    chmod 0755 /usr/local/bin/N_m3u8DL-RE /usr/local/bin/mp4decrypt /usr/local/bin/shaka-packager; \
    rm -rf /tmp/mg-bin; \
    ffmpeg -version > /dev/null; \
    aria2c --version > /dev/null; \
    mediainfo --version > /dev/null; \
    yt-dlp --version > /dev/null; \
    N_m3u8DL-RE --version > /dev/null; \
    shaka-packager --version > /dev/null; \
    test -x /usr/local/bin/mp4decrypt

COPY server.py requirements.txt ./

EXPOSE 10000

# Shell formu: $PORT Render tarafindan enjekte edilir. Tek worker = 512 MB RAM
# uyumu; --timeout-keep-alive tarayici uzun indirmeler icin artirilmistir.
CMD exec uvicorn server:app --host 0.0.0.0 --port ${PORT:-10000} --workers 1 --timeout-keep-alive 65
