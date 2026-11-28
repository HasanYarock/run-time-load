# -*- coding: utf-8 -*-
"""
MediaGrabber Pro — Render.com ucretsiz katman (512 MB RAM / 0.1 CPU) icin
dusuk bellek korumali FastAPI medya indirme sunucusu.

Uc noktalar:
  GET  /health    -> Sunucu durumu + kurulu 7 aracin surum durumu
  POST /analyze   -> yt-dlp -J --impersonate chrome (gerekirse ffprobe/mediainfo)
                     ile cozunurluk, dosya boyutu, kodek ve ses akis listesi
  POST /download  -> N_m3u8DL-RE / yt-dlp / aria2c ile indirme, ffmpeg -c copy
                     remux, ses donusturme, FileResponse ile tarayiciya gonderim,
                     BackgroundTasks ile /tmp/<uuid> temizligi

512 MB RAM kurallari:
  * Dosyalar ASLA RAM'de tutulmaz; isler /tmp/<uuid> klasorunde yurutulur.
  * Birlestirme/remux yalnizca "-c copy" ile yapilir; yeniden kodlama yoktur
    (ses formati donusumu haric, kullanici secimlidir).
  * aria2c ve N_m3u8DL-RE thread/baglanti sayisi en fazla 4'tur.
  * Eser zamanli indirme sayisi Semaphore ile 2 ile sinirlidir.
"""

import asyncio
import json
import os
import pty
import re
import shutil
import signal
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Sabitler ve ortam
# ---------------------------------------------------------------------------

SERVIS_AD = "MediaGrabber Pro"
SERVIS_SURUM = "1.0.0"

TMP_KOK = Path("/tmp")
ESKI_IS_YASI_SN = int(os.environ.get("MG_ESKI_IS_YASI_SN", "3600"))
MAKS_IS_SURESI_SN = int(os.environ.get("MG_MAKS_IS_SURESI_SN", "1800"))
MIN_BOS_DISK_MB = int(os.environ.get("MG_MIN_BOS_DISK_MB", "400"))
MAKS_ES_ZAMANLI = int(os.environ.get("MG_MAKS_ES_ZAMANLI", "2"))
CANLI_KAYIT_LIMITI_SN = int(os.environ.get("MG_CANLI_KAYIT_LIMITI_SN", "600"))
FASTSTART = os.environ.get("MG_FASTSTART", "1") == "1"

MP4_UZANLI = {".mp4", ".m4v", ".mov", ".m4a"}
MEDYA_UZANILARI = {
    ".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi", ".ts", ".m4s", ".3gp",
    ".m4a", ".mp3", ".flac", ".opus", ".ogg", ".aac", ".wav",
}

# mp4 kapsayicine kopyalama ile tasinabilecek kodekler (yeniden kodlama yok)
MP4_VIDEO_KODEKLERI = {"h264", "avc1", "hevc", "hvc1", "hev1", "av1", "av01", "mp4v"}
MP4_SES_KODEKLERI = {"aac", "mp3", "ac3", "eac3", "alac"}
WEBM_VIDEO_KODEKLERI = {"vp8", "vp9", "vp09", "av1", "av01"}
WEBM_SES_KODEKLERI = {"opus", "vorbis"}

# Health kontrolunde raporlanan 7 arac
HEALTH_ARACLARI = [
    ("ffmpeg", ["ffmpeg", "-version"]),
    ("aria2c", ["aria2c", "--version"]),
    ("mediainfo", ["mediainfo", "--version"]),
    ("yt-dlp", ["yt-dlp", "--version"]),
    ("N_m3u8DL-RE", ["N_m3u8DL-RE", "--version"]),
    ("mp4decrypt", ["mp4decrypt"]),  # kullanim metnini bastirir, rc!=0 normal
    ("shaka-packager", ["shaka-packager", "--version"]),
]

_KILIT = asyncio.Semaphore(MAKS_ES_ZAMANLI)
_AKTIF_IS = 0


class IndirmeHatasi(Exception):
    """Indirme is akisi kontrollu basarisizlik."""


# ---------------------------------------------------------------------------
# Istek modelleri
# ---------------------------------------------------------------------------

class AnalizIstegi(BaseModel):
    url: str
    cookies: Optional[str] = None
    referer: Optional[str] = None
    user_agent: Optional[str] = None


class IndirmeIstegi(BaseModel):
    url: str
    format_id: Optional[str] = None          # yt-dlp format secimi (genel siteler)
    yukseklik: Optional[int] = None          # HLS/DASH icin hedef cozunurluk (N_m3u8DL-RE)
    stream_tipi: Optional[str] = None        # hls | dash | direct | genel (bos ise otomatik)
    sadece_ses: bool = False
    ses_formati: Optional[str] = None        # mp3 | m4a | opus | flac | kaynak
    kapsayici: Optional[str] = None          # mp4 | mkv | webm (bos ise akilli secim)
    baslik: Optional[str] = None
    cookies: Optional[str] = None
    referer: Optional[str] = None
    user_agent: Optional[str] = None
    keys: Optional[List[str]] = None         # "KID:KEY" listesi (CENC/CBCS desifre)
    canli: bool = False                      # canli yayin kaydi


# ---------------------------------------------------------------------------
# Kucuk yardimcilar
# ---------------------------------------------------------------------------

def _kuyruk(metin: str, uzunluk: int = 1200) -> str:
    metin = (metin or "").strip()
    if len(metin) <= uzunluk:
        return metin
    return "... " + metin[-uzunluk:]


def _temiz_ad(ad: Optional[str]) -> str:
    """Dosya adini guvenli hale getirir (unicode Turkce karakterler korunur)."""
    ad = ad or ""
    ad = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", " ", ad)
    ad = re.sub(r"\s+", " ", ad).strip(" .")
    ad = ad[:110].strip(" .")
    return ad or "mediagrabber"


def _insan_boyutu(bayt: float) -> str:
    if bayt >= 1024 ** 3:
        return f"{bayt / 1024 ** 3:.2f} GB"
    if bayt >= 1024 ** 2:
        return f"{bayt / 1024 ** 2:.1f} MB"
    if bayt >= 1024:
        return f"{bayt / 1024:.0f} KB"
    return f"{bayt:.0f} B"


def _kisa_kodek(kodek: Optional[str]) -> Optional[str]:
    if not kodek or kodek == "none":
        return None
    k = kodek.split(".")[0].lower()
    harita = {
        "avc1": "H.264", "h264": "H.264", "hev1": "H.265", "hvc1": "H.265",
        "hevc": "H.265", "av01": "AV1", "av1": "AV1", "vp09": "VP9",
        "vp9": "VP9", "vp8": "VP8", "mp4v": "MPEG-4", "mp4a": "AAC",
        "aac": "AAC", "opus": "Opus", "vorbis": "Vorbis", "flac": "FLAC",
        "mp3": "MP3", "ac-3": "AC3", "ec-3": "EAC3", "alac": "ALAC",
    }
    return harita.get(k, kodek)


def _medya_tipi(uzanti: str) -> str:
    harita = {
        ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
        ".mkv": "video/x-matroska", ".webm": "video/webm", ".ts": "video/mp2t",
        ".avi": "video/x-msvideo", ".m4a": "audio/mp4", ".mp3": "audio/mpeg",
        ".flac": "audio/flac", ".opus": "audio/ogg", ".ogg": "audio/ogg",
        ".aac": "audio/aac", ".wav": "audio/wav",
    }
    return harita.get(uzanti.lower(), "application/octet-stream")


def _tip_bul(url: str) -> str:
    yol = url.split("?", 1)[0].split("#", 1)[0].lower()
    if ".m3u8" in yol:
        return "hls"
    if ".mpd" in yol:
        return "dash"
    if any(yol.endswith(u) for u in MEDYA_UZANILARI):
        return "direct"
    return "genel"


def _bos_disk_mb() -> int:
    try:
        return int(shutil.disk_usage(TMP_KOK).free / (1024 * 1024))
    except Exception:
        return -1


def _bellek_limiti_mb() -> Optional[int]:
    for yol in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            metin = Path(yol).read_text().strip()
            if metin.isdigit():
                deger = int(metin)
                if deger < (1 << 60):  # "max" durumunu ele
                    return deger // (1024 * 1024)
        except Exception:
            continue
    return None


def _temizle(dizin: Path) -> None:
    shutil.rmtree(dizin, ignore_errors=True)


def _eski_is_dizinlerini_sil() -> None:
    """Baslangicta 1 saatten eski ve sahipsiz /tmp/<uuid> klasorlerini temizler."""
    simdiki = datetime.now(timezone.utc).timestamp()
    desen = re.compile(r"^[0-9a-f]{32}$")
    for p in TMP_KOK.iterdir():
        if p.is_dir() and desen.match(p.name):
            try:
                if simdiki - p.stat().st_mtime > ESKI_IS_YASI_SN:
                    _temizle(p)
            except Exception:
                continue


async def _calistir(cmd: List[str], sure_siniri: float = 120.0, tty: bool = False) -> tuple:
    """Alt sureci calistirir, ciktilari metin olarak dondurur.
    Zaman asiminda tum surec grubunu oldurur (N_m3u8DL-RE/ffmpeg cocuklari dahil).
    Araç bulunamazsa IndirmeHatasi firlatir (FastAPI 500 yerine anlamlı hata).

    tty=True: N_m3u8DL-RE'nin Spectre.Console ilerleme cizicisi boruya yonlendirilmis
    ciktida cokertigi (SIGABRT) icin surece sanal terminal (pty) verilir; cikti
    bosaltilarak tutulur (RAM sabit boyutta tutulur, sadece son ~32 KB saklanir).
    """
    if shutil.which(cmd[0]) is None and not os.path.isfile(cmd[0]):
        raise IndirmeHatasi(f"Gerekli arac bulunamadi: {Path(cmd[0]).name}")

    dongu = asyncio.get_running_loop()
    ana_fd = None
    tutulan = bytearray()

    if tty:
        ana_fd, cocuk_fd = pty.openpty()
        os.set_blocking(ana_fd, False)
        cikis_hedef = cocuk_fd
        hata_hedef = cocuk_fd

        def _oku() -> None:
            try:
                veri = os.read(ana_fd, 65536)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                dongu.remove_reader(ana_fd)
                return
            if veri:
                tutulan.extend(veri)
                if len(tutulan) > 65536:
                    del tutulan[:-32768]  # yalnizca son 32 KB tutulur (RAM korumasi)
            else:
                dongu.remove_reader(ana_fd)

        dongu.add_reader(ana_fd, _oku)
        cikis_hedef = cocuk_fd
    else:
        cikis_hedef = asyncio.subprocess.PIPE
        hata_hedef = asyncio.subprocess.PIPE

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=cikis_hedef,
            stderr=hata_hedef if not tty else cikis_hedef,
            start_new_session=True,
        )
    except FileNotFoundError as e:
        if ana_fd is not None:
            dongu.remove_reader(ana_fd)
            os.close(ana_fd)
        raise IndirmeHatasi(f"Gerekli arac baslatilamadi: {Path(cmd[0]).name} ({e})")

    if tty:
        # cocugun pty kopyasini kapat; yalnizca master ucunu bosaltarak okumaya devam et
        os.close(cocuk_fd)

    try:
        if tty:
            await asyncio.wait_for(proc.wait(), timeout=sure_siniri)
            cikis_b, hata_b = bytes(tutulan), b""
        else:
            cikis_b, hata_b = await asyncio.wait_for(proc.communicate(), timeout=sure_siniri)
    except asyncio.TimeoutError:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        raise IndirmeHatasi(f"Surec zaman asimina ugradi ({int(sure_siniri)} sn): {Path(cmd[0]).name}")
    finally:
        if ana_fd is not None:
            try:
                dongu.remove_reader(ana_fd)
            except Exception:
                pass
            try:
                os.close(ana_fd)
            except Exception:
                pass

    return (
        proc.returncode if proc.returncode is not None else -1,
        cikis_b.decode("utf-8", errors="replace"),
        hata_b.decode("utf-8", errors="replace"),
    )


def _medya_dosyalari(dizin: Path) -> List[Path]:
    """Is klasorundeki medya dosyalarini buyukten kucuge dondurur."""
    return sorted(
        (p for p in dizin.rglob("*")
         if p.is_file() and p.suffix.lower() in MEDYA_UZANILARI
         and not p.name.endswith(".part")),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )


async def _ffprobe_akanlar(dosya: Path) -> dict:
    rc, cikis, _ = await _calistir(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(dosya)], 30)
    if rc != 0:
        return {}
    try:
        return json.loads(cikis)
    except Exception:
        return {}


async def _tek_kodek(dosya: Path, secim: str = "a:0") -> Optional[str]:
    rc, cikis, _ = await _calistir(
        ["ffprobe", "-v", "error", "-select_streams", secim,
         "-show_entries", "stream=codec_name", "-of", "default=nw=1:nk=1", str(dosya)], 20)
    metin = (cikis or "").strip().splitlines()
    return metin[0].strip() or None if metin else None


# ---------------------------------------------------------------------------
# ffmpeg remux / ses donusumu / desifre
# ---------------------------------------------------------------------------

async def _ffmpeg_remux(kaynak: Path, hedef: Path, faststart: bool = False) -> Path:
    cmd = ["ffmpeg", "-nostdin", "-nostats", "-loglevel", "error", "-y",
           "-fflags", "+genpts", "-i", str(kaynak),
           "-map", "0:v:0?", "-map", "0:a?", "-c", "copy"]
    if faststart:
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(hedef))
    rc, _, hata = await _calistir(cmd, 600)
    if rc != 0:
        raise IndirmeHatasi(f"ffmpeg remux basarisiz: {_kuyruk(hata, 400)}")
    return hedef


async def _ffmpeg_ses_dondur(kaynak: Path, hedef: Path, bicim: str) -> Path:
    """Sadece ses akisini ayiklar ve istenen bicime donusturur (-c copy mumkunse)."""
    if shutil.which("ffmpeg") is None:
        raise IndirmeHatasi("ffmpeg bulunamadi; ses donusumu yapilamadi.")
    ses_izi = await _tek_kodek(kaynak)
    if not ses_izi:
        raise IndirmeHatasi("Kaynakta ses izi bulunamadi; 'Sadece Ses' secimi bu kaynak icin yapilamaz.")
    cmd = ["ffmpeg", "-nostdin", "-nostats", "-loglevel", "error", "-y", "-i", str(kaynak), "-vn"]
    if bicim == "mp3":
        if await _tek_kodek(kaynak) == "mp3":
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "libmp3lame", "-b:a", "320k"]
    elif bicim == "m4a":
        if await _tek_kodek(kaynak) == "aac":
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-b:a", "256k"]
    elif bicim == "opus":
        if await _tek_kodek(kaynak) == "opus":
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "libopus", "-b:a", "160k"]
        cmd += ["-f", "ogg"]
    elif bicim == "flac":
        cmd += ["-c:a", "flac"]
    else:  # kaynak: donusumsuz ayiklama
        cmd += ["-c:a", "copy"]
    cmd.append(str(hedef))
    rc, _, hata = await _calistir(cmd, 900)
    if rc != 0:
        raise IndirmeHatasi(f"Ses donusumu basarisiz: {_kuyruk(hata, 400)}")
    return hedef


async def _mp4decrypt_desifre(kaynak: Path, hedef: Path, keys: List[str]) -> Path:
    cmd = [BIN_MP4DECRYPT]
    for k in keys[:8]:
        cmd += ["--key", k]
    cmd += [str(kaynak), str(hedef)]
    rc, _, hata = await _calistir(cmd, 900)
    if rc != 0 or not hedef.exists():
        raise IndirmeHatasi(f"mp4decrypt desifre basarisiz: {_kuyruk(hata, 400)}")
    return hedef


def _hedef_kapsayici_bul(vkodek: Optional[str], skodek: Optional[str], istenen: Optional[str]) -> str:
    """Kodek uyumluluguna gore kopyalama (copy) ile tasinabilecek kapsayiciyi secer."""
    istenen = (istenen or "").lower()
    v = (vkodek or "").split(".")[0].lower()
    a = (skodek or "").split(".")[0].lower()
    def uyumlu(hedef: str) -> bool:
        if hedef == "mp4":
            return (not v or v in MP4_VIDEO_KODEKLERI) and (not a or a in MP4_SES_KODEKLERI)
        if hedef == "webm":
            return (not v or v in WEBM_VIDEO_KODEKLERI) and (not a or a in WEBM_SES_KODEKLERI)
        return True  # mkv her seyi alir
    if istenen in ("mp4", "mkv", "webm") and uyumlu(istenen):
        return istenen
    for aday in ("mp4", "webm", "mkv"):
        if uyumlu(aday):
            return aday
    return "mkv"


async def _kapsayiciya_getir(dosya: Path, dizin: Path, hedef: Optional[str]) -> Path:
    """Indirilen dosyayi istenen kapsayiciya KOPYALAMA (copy) ile tasiyabilirse tasir."""
    if shutil.which("ffprobe") is None or shutil.which("ffmpeg") is None:
        return dosya
    akanlar = await _ffprobe_akanlar(dosya)
    vkodek = skodek = None
    for s in akanlar.get("streams", []):
        if s.get("codec_type") == "video" and vkodek is None:
            vkodek = s.get("codec_name")
        elif s.get("codec_type") == "audio" and skodek is None:
            skodek = s.get("codec_name")
    hedef = _hedef_kapsayici_bul(vkodek, skodek, hedef)
    if dosya.suffix.lower() == f".{hedef}":
        # zaten dogru kapsayici; mp4 ise faststart uygula
        if hedef == "mp4" and FASTSTART:
            try:
                gecici = dizin / (dosya.stem + "_fs.mp4")
                await _ffmpeg_remux(dosya, gecici, faststart=True)
                gecici.replace(dosya)
            except IndirmeHatasi:
                pass
        return dosya
    cikti = dizin / f"{dosya.stem}_cikti.{hedef}"
    try:
        await _ffmpeg_remux(dosya, cikti, faststart=(hedef == "mp4" and FASTSTART))
        return cikti
    except IndirmeHatasi:
        return dosya


# ---------------------------------------------------------------------------
# yt-dlp
# ---------------------------------------------------------------------------

def _ytdlp_baslik_args(cookies: Optional[str], referer: Optional[str], user_agent: Optional[str]) -> List[str]:
    args: List[str] = []
    if user_agent:
        args += ["--user-agent", user_agent]
    if referer:
        args += ["--referer", referer]
    if cookies:
        args += ["--add-headers", f"Cookie: {cookies[:6000]}"]
    return args


async def _ytdlp_indir(istek: IndirmeIstegi, dizin: Path) -> Path:
    """Genel siteler + dogrudan dosya adresleri: yt-dlp (curl_cffi kimlik taklidi,
    http akislari aria2c ile en fazla 4 baglanti)."""
    cmd = ["yt-dlp", "--ignore-config", "--no-playlist", "--no-warnings",
           "--socket-timeout", "20", "--retries", "3", "--fragment-retries", "5",
           "--concurrent-fragments", "4"]
    cmd += _ytdlp_baslik_args(istek.cookies, istek.referer, istek.user_agent)

    if istek.sadece_ses:
        # ba yoksa (dogrudan dosya, ses izi karisik) en iyi genel formata dus
        cmd += ["-f", "ba/b"]
    elif istek.format_id:
        cmd += ["-f", f"{istek.format_id}+ba/{istek.format_id}/b"]
    else:
        cmd += ["-f", "bv*+ba/b"]

    if not istek.sadece_ses and istek.kapsayici in ("mp4", "mkv", "webm"):
        cmd += ["--merge-output-format", istek.kapsayici]

    if shutil.which("aria2c"):
        # "http" oneki https'yi de kapsar (yt-dlp shorten_protocol_name); 4 baglanti siniri
        cmd += [
            "--downloader", "http:aria2c",
            "--downloader-args",
            "aria2c:--max-connection-per-server=4 --split=4 --min-split-size=1M "
            "--file-allocation=none --summary-interval=0 --console-log-level=warn --retry-wait=2",
        ]

    cmd += ["--impersonate", "chrome", "-o", str(dizin / "media.%(ext)s"), istek.url]

    rc, cikis, hata = await _calistir(cmd, MAKS_IS_SURESI_SN)
    if rc != 0 and "impersonat" in (hata + cikis).lower():
        # curl_cffi kimlik taklidi desteklenmiyorsa taklitsiz tekrar dene
        cmd = [c for i, c in enumerate(cmd) if not (c == "--impersonate" or (i > 0 and cmd[i - 1] == "--impersonate"))]
        rc, cikis, hata = await _calistir(cmd, MAKS_IS_SURESI_SN)
    if rc != 0:
        raise IndirmeHatasi(f"yt-dlp indirme basarisiz: {_kuyruk(hata or cikis)}")

    if istek.keys:
        # yt-dlp rotasinda anahtar verilmisse manuel desifre dene
        for medya in _medya_dosyalari(dizin):
            if medya.suffix.lower() in MP4_UZANLI and shutil.which("mp4decrypt"):
                cikti = dizin / f"{medya.stem}_desifre.mp4"
                try:
                    await _mp4decrypt_desifre(medya, cikti, istek.keys)
                    medya.unlink(missing_ok=True)
                except IndirmeHatasi:
                    pass

    dosyalar = _medya_dosyalari(dizin)
    if not dosyalar:
        raise IndirmeHatasi("yt-dlp indirme tamamlandi ama cikti dosyasi bulunamadi.")
    # ffmpeg birlesmesi gerceklesmediyse (video+ses ayri kaldıysa) burada birlestir
    if len(dosyalar) >= 2 and not istek.sadece_ses:
        video = next((d for d in dosyalar if d.suffix.lower() not in {".m4a", ".mp3", ".opus", ".ogg", ".aac", ".flac", ".wav"}), dosyalar[0])
        ses = next((d for d in dosyalar if d != video), None)
        if ses is not None:
            birlesik = dizin / "media_birlesik.mp4"
            try:
                await _ffmpeg_remux_hazir(video, ses, birlesik)
                return birlesik
            except IndirmeHatasi:
                pass
    return dosyalar[0]


async def _ffmpeg_remux_hazir(video: Path, ses: Path, hedef: Path) -> Path:
    cmd = ["ffmpeg", "-nostdin", "-nostats", "-loglevel", "error", "-y",
           "-i", str(video), "-i", str(ses), "-map", "0:v:0", "-map", "1:a:0",
           "-c", "copy", "-movflags", "+faststart", str(hedef)]
    rc, _, hata = await _calistir(cmd, 600)
    if rc != 0:
        raise IndirmeHatasi(f"ffmpeg birlestirme basarisiz: {_kuyruk(hata, 400)}")
    return hedef


# ---------------------------------------------------------------------------
# N_m3u8DL-RE (HLS / DASH)
# ---------------------------------------------------------------------------

def _nm3u8dl_komutu(istek: IndirmeIstegi, dizin: Path, video_secici: str) -> List[str]:
    # Not: v0.6.0-beta binary'sinde --no-config yoktur; kapta kullanici yapilandirmasi
    # olmadigindan gerek de yoktur.
    cmd = ["N_m3u8DL-RE", istek.url,
           "--save-dir", str(dizin),
           "--tmp-dir", str(dizin),
           "--save-name", "media",
           "--thread-count", "4",              # 512 MB kurali: en fazla 4 thread
           "--download-retry-count", "5",
           "--no-log",
           "--write-meta-json", "false",
           "--disable-update-check",
           "--no-ansi-color",
           "-ds", "all",                        # tek dosya icin altyazilari dusur
           "-M", "format=mp4"]
    if istek.user_agent:
        cmd += ["-H", f"User-Agent: {istek.user_agent}"]
    if istek.referer:
        cmd += ["-H", f"Referer: {istek.referer}"]
    if istek.cookies:
        cmd += ["-H", f"Cookie: {istek.cookies[:6000]}"]
    if istek.keys and shutil.which("mp4decrypt"):
        for k in istek.keys[:8]:
            cmd += ["--key", k]
        cmd += ["--decryption-binary-path", shutil.which("mp4decrypt")]
    if istek.canli:
        sn = CANLI_KAYIT_LIMITI_SN
        cmd += ["--live-record-limit", f"{sn // 3600:02d}:{(sn % 3600) // 60:02d}:{sn % 60:02d}"]
    cmd += ["-sv", video_secici, "-sa", "best"]
    return cmd


async def _nm3u8dl_indir(istek: IndirmeIstegi, dizin: Path) -> Path:
    """HLS (.m3u8) ve DASH (.mpd) akislari: N_m3u8DL-RE; sifreli icerik icin
    mp4decrypt (anahtarsiz AES-128 yerel desteklidir)."""
    # Secilen yukseklik manifest'te birebir yoksa en iyisine dus (best)
    denemeler = ["best"]
    if istek.yukseklik:
        denemeler = [f'res="x{istek.yukseklik}$":for=best', "best"]

    son_hata = ""
    for secici in denemeler:
        cmd = _nm3u8dl_komutu(istek, dizin, secici)
        # tty=True: Spectre.Console boru ciktisinda coktugu icin sanal terminal ver
        rc, cikis, hata = await _calistir(cmd, MAKS_IS_SURESI_SN, tty=True)
        if rc == 0 and _medya_dosyalari(dizin):
            break
        son_hata = _kuyruk(hata or cikis)
        for p in list(dizin.iterdir()):
            if p.suffix.lower() in MEDYA_UZANILARI:
                p.unlink(missing_ok=True)
    else:
        raise IndirmeHatasi(f"N_m3u8DL-RE indirme basarisiz: {son_hata}")

    dosyalar = _medya_dosyalari(dizin)
    # mux basarisiz kaldıysa (video+ses ayri) ffmpeg ile birlestir
    if len(dosyalar) >= 2:
        video = next((d for d in dosyalar if d.suffix.lower() not in {".m4a", ".mp3", ".opus", ".ogg", ".aac", ".flac", ".wav"}), None)
        ses = next((d for d in dosyalar if d != video), None)
        if video is not None and ses is not None:
            birlesik = dizin / "media.mp4"
            try:
                await _ffmpeg_remux_hazir(video, ses, birlesik)
                return birlesik
            except IndirmeHatasi:
                pass
    return dosyalar[0]


# ---------------------------------------------------------------------------
# aria2c dogrudan indirme (son care)
# ---------------------------------------------------------------------------

async def _aria2_dogrudan(istek: IndirmeIstegi, dizin: Path) -> Path:
    cmd = ["aria2c", istek.url, "-d", str(dizin), "-o", "media.bin",
           "-x", "4", "-s", "4", "-k", "1M", "-j", "1",
           "--file-allocation=none", "--summary-interval=0",
           "--console-log-level=warn", "--retry-wait=2", "--max-tries=5"]
    if istek.user_agent:
        cmd += ["--user-agent", istek.user_agent]
    if istek.referer:
        cmd += ["--referer", istek.referer]
    if istek.cookies:
        cmd += ["--header", f"Cookie: {istek.cookies[:6000]}"]
    rc, _, hata = await _calistir(cmd, MAKS_IS_SURESI_SN)
    kaynak = dizin / "media.bin"
    if rc != 0 or not kaynak.exists():
        raise IndirmeHatasi(f"aria2c dogrudan indirme basarisiz: {_kuyruk(hata)}")
    uzanti = ".mp4"
    akanlar = await _ffprobe_akanlar(kaynak)
    ad = (akanlar.get("format") or {}).get("format_name", "")
    if "matroska" in ad.lower():
        uzanti = ".mkv"
    elif "webm" in ad.lower():
        uzanti = ".webm"
    elif "mp3" in ad.lower():
        uzanti = ".mp3"
    elif "flac" in ad.lower():
        uzanti = ".flac"
    hedef = dizin / f"media{uzanti}"
    kaynak.replace(hedef)
    return hedef


# ---------------------------------------------------------------------------
# /health
# ---------------------------------------------------------------------------

async def _arac_surumu(ad: str, cmd: List[str]) -> dict:
    try:
        rc, cikis, hata = await _calistir(cmd, 12)
        satirlar = [s.strip() for s in (cikis.splitlines() + hata.splitlines()) if s.strip()]
        surum = satirlar[0][:120] if satirlar else ""
        return {"ad": ad, "surum": surum, "durum": "tamam" if surum else "eksik"}
    except Exception as e:
        return {"ad": ad, "surum": "", "durum": "eksik", "hata": str(e)[:120]}


@asynccontextmanager
async def _yasam_dongusu(_app: FastAPI):
    _eski_is_dizinlerini_sil()
    yield


app = FastAPI(title=SERVIS_AD, version=SERVIS_SURUM, lifespan=_yasam_dongusu,
              docs_url="/docs", redoc_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],            # tum uzanti isteklerine acik
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Length", "Content-Disposition"],
)


@app.get("/")
async def kok():
    return {"servis": SERVIS_AD, "surum": SERVIS_SURUM,
            "uclar": ["/health", "/analyze", "/download"],
            "durum": "hazir"}


@app.get("/health")
async def saglik():
    global _AKTIF_IS
    sonuclar = await asyncio.gather(*[_arac_surumu(ad, cmd) for ad, cmd in HEALTH_ARACLARI])
    araclar = {s["ad"]: {"surum": s["surum"], "durum": s["durum"], **({"hata": s["hata"]} if s.get("hata") else {})} for s in sonuclar}
    tamam = sum(1 for s in sonuclar if s["durum"] == "tamam")
    if tamam == len(HEALTH_ARACLARI):
        genel = "hazir"
    elif tamam >= 4:
        genel = "kismi"
    else:
        genel = "hazir_degil"
    return {
        "servis": SERVIS_AD,
        "surum": SERVIS_SURUM,
        "durum": genel,
        "arac_sayisi": f"{tamam}/{len(HEALTH_ARACLARI)}",
        "araclar": araclar,
        "bellek_limiti_mb": _bellek_limiti_mb(),
        "disk_bos_mb": _bos_disk_mb(),
        "aktif_indirme": _AKTIF_IS,
        "zaman": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# /analyze
# ---------------------------------------------------------------------------

def _analiz_formati(f: dict, sure_sn: Optional[float]) -> Optional[dict]:
    v = (f.get("vcodec") or "none").lower()
    a = (f.get("acodec") or "none").lower()
    if (f.get("ext") or "").lower() == "mhtml" or "storyboard" in (f.get("format_note") or "").lower():
        return None
    kapsayici_bilinen = ("." + (f.get("ext") or "").lower()) in MEDYA_UZANILARI
    if v == "none" and a == "none":
        # Kodekler bilinmiyor (dogrudan dosya); bilinen bir medya kapsayicisi ise koru
        if not kapsayici_bilinen:
            return None
        tur = "video+ses"
    elif v != "none":
        tur = "video+ses" if a != "none" else "sessiz"
    else:
        tur = "ses"
    yukseklik = f.get("height")
    boyut = f.get("filesize") or f.get("filesize_approx")
    tahmini = False
    if not boyut and f.get("tbr") and sure_sn:
        boyut = float(f["tbr"]) * 1000 / 8 * sure_sn
        tahmini = True
    etiket_parcalari = []
    if tur != "ses" and yukseklik:
        etiket_parcalari.append(f"{yukseklik}p")
    if f.get("fps"):
        etiket_parcalari.append(f"{int(f['fps'])} fps")
    kk = _kisa_kodek(v if v != "none" else a)
    if kk:
        etiket_parcalari.append(kk)
    elif f.get("ext") and v == "none" and a == "none":
        etiket_parcalari.append(str(f["ext"]).upper())
    if boyut:
        etiket_parcalari.append(("~" if tahmini else "") + _insan_boyutu(boyut))
    elif f.get("abr"):
        etiket_parcalari.append(f"{int(f['abr'])} kbps")
    return {
        "id": str(f.get("format_id", "")),
        "tur": tur,
        "etiket": " • ".join(etiket_parcalari) or f.get("format_id", "bilinmeyen"),
        "kapsayici": f.get("ext"),
        "cozunurluk": f"{f.get('width')}x{f.get('height')}" if f.get("width") and f.get("height") else None,
        "genislik": f.get("width"),
        "yukseklik": yukseklik,
        "fps": f.get("fps"),
        "video_kodek": _kisa_kodek(f.get("vcodec")) if v != "none" else None,
        "ses_kodek": _kisa_kodek(f.get("acodec")) if a != "none" else None,
        "boyut": int(boyut) if boyut else None,
        "boyut_tahmini": tahmini,
        "tbr": f.get("tbr"),
        "abr": f.get("abr"),
        "protokol": f.get("protocol"),
    }


def _yt_dlp_sonucunu_duzlestir(info: dict) -> dict:
    sure_sn = info.get("duration")
    formatlar = []
    gorulen = set()
    for f in info.get("formats", []) or []:
        donusum = _analiz_formati(f, sure_sn)
        if not donusum:
            continue
        anahtar = (donusum["id"], donusum["kapsayici"], donusum["yukseklik"], donusum["tur"])
        if anahtar in gorulen:
            continue
        gorulen.add(anahtar)
        formatlar.append(donusum)
    # ust seviyede birlesik format varsa (youtube 18/22 gibi) ekle
    if info.get("format_id") and info.get("vcodec"):
        ust = _analiz_formati(info, sure_sn)
        if ust and ust["tur"] == "video+ses":
            anahtar = (ust["id"], ust["kapsayici"], ust["yukseklik"], ust["tur"])
            if anahtar not in gorulen:
                formatlar.append(ust)
    videolar = [f for f in formatlar if f["tur"] != "ses"]
    sesler = [f for f in formatlar if f["tur"] == "ses"]
    videolar.sort(key=lambda f: (f["yukseklik"] or 0, f.get("tbr") or 0), reverse=True)
    sesler.sort(key=lambda f: (f.get("abr") or f.get("tbr") or 0), reverse=True)
    return {
        "ok": True,
        "kaynak": "yt-dlp",
        "baslik": info.get("title"),
        "kanal": info.get("uploader") or info.get("channel"),
        "sure_sn": sure_sn,
        "canli": bool(info.get("is_live")),
        "kapak": info.get("thumbnail"),
        "web_adres": info.get("webpage_url") or info.get("original_url"),
        "formatlar": (videolar + sesler)[:60],
    }


async def _ffprobe_analiz(istek: AnalizIstegi) -> Optional[dict]:
    """yt-dlp basarisiz olursa dogrudan medya adresleri icin ffprobe ile cozumle."""
    if shutil.which("ffprobe") is None:
        return None
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams"]
    if istek.user_agent:
        cmd += ["-user_agent", istek.user_agent]
    if istek.referer:
        cmd += ["-headers", f"Referer: {istek.referer}\r\n"]
    if istek.cookies:
        cmd += ["-headers", f"Cookie: {istek.cookies[:6000]}\r\n"]
    cmd.append(istek.url)
    rc, cikis, _ = await _calistir(cmd, 45)
    if rc != 0:
        return None
    try:
        veri = json.loads(cikis)
    except Exception:
        return None
    akislar = veri.get("streams", [])
    if not akislar:
        return None
    fmt = veri.get("format") or {}
    sure_sn = float(fmt["duration"]) if fmt.get("duration") else None
    formatlar = []
    for i, s in enumerate(akislar):
        if s.get("codec_type") == "video":
            formatlar.append({
                "id": f"v{i}", "tur": "video+ses" if any(x.get("codec_type") == "audio" for x in akislar) else "sessiz",
                "etiket": f"{s.get('height')}p • {_kisa_kodek(s.get('codec_name'))}" if s.get("height") else _kisa_kodek(s.get("codec_name")) or "video",
                "kapsayici": (fmt.get("format_name") or "").split(",")[0],
                "cozunurluk": f"{s.get('width')}x{s.get('height')}" if s.get("width") else None,
                "genislik": s.get("width"), "yukseklik": s.get("height"),
                "fps": float(s["avg_frame_rate"].split("/")[0]) / float(s["avg_frame_rate"].split("/")[1]) if s.get("avg_frame_rate") not in (None, "0/0", "N/A") else None,
                "video_kodek": _kisa_kodek(s.get("codec_name")), "ses_kodek": None,
                "boyut": int(fmt["size"]) if fmt.get("size") else None, "boyut_tahmini": False,
                "tbr": float(fmt["bit_rate"]) / 1000 if fmt.get("bit_rate") else None,
                "abr": None, "protokol": None,
            })
        elif s.get("codec_type") == "audio":
            formatlar.append({
                "id": f"a{i}", "tur": "ses", "etiket": f"Ses • {_kisa_kodek(s.get('codec_name'))} • {s.get('channels', '?')} kanal",
                "kapsayici": (fmt.get("format_name") or "").split(",")[0],
                "cozunurluk": None, "genislik": None, "yukseklik": None, "fps": None,
                "video_kodek": None, "ses_kodek": _kisa_kodek(s.get("codec_name")),
                "boyut": int(fmt["size"]) if fmt.get("size") else None, "boyut_tahmini": False,
                "tbr": float(s["bit_rate"]) / 1000 if s.get("bit_rate") else None,
                "abr": float(s["bit_rate"]) / 1000 if s.get("bit_rate") else None,
                "protokol": None,
            })
    formatlar.sort(key=lambda f: (f["tur"] != "ses", f["yukseklik"] or 0), reverse=True)
    return {
        "ok": True, "kaynak": "ffprobe",
        "baslik": istek.url.rsplit("/", 1)[-1].split("?")[0] or "medya",
        "kanal": None, "sure_sn": sure_sn, "canli": False, "kapak": None,
        "web_adres": istek.url, "formatlar": formatlar[:60],
    }


async def _mediainfo_analiz(istek: AnalizIstegi) -> Optional[dict]:
    """Son care: mediainfo ile dogrudan dosya incelemesi (HTTP uzerinden)."""
    if shutil.which("mediainfo") is None:
        return None
    rc, cikis, _ = await _calistir(["mediainfo", "--Full", "--Output=JSON", istek.url], 60)
    if rc != 0:
        return None
    try:
        veri = json.loads(cikis)
    except Exception:
        return None
    izler = (veri.get("media") or {}).get("track", [])
    if not izler:
        return None
    genel = next((t for t in izler if t.get("@type") == "General"), {})
    boyut = int(genel["FileSize"]) if genel.get("FileSize") else None
    sure_sn = float(genel["Duration"]) if genel.get("Duration") else None
    formatlar = []
    for i, t in enumerate(izler):
        tip = t.get("@type")
        if tip == "Video":
            formatlar.append({
                "id": f"mv{i}", "tur": "video", "etiket": f"{t.get('Height')}p • {_kisa_kodek(t.get('Format'))}" if t.get("Height") else _kisa_kodek(t.get("Format")) or "video",
                "kapsayici": genel.get("Format"), "cozunurluk": f"{t.get('Width')}x{t.get('Height')}" if t.get("Width") else None,
                "genislik": t.get("Width"), "yukseklik": t.get("Height"), "fps": float(t["FrameRate"]) if t.get("FrameRate") else None,
                "video_kodek": _kisa_kodek(t.get("Format")), "ses_kodek": None,
                "boyut": boyut, "boyut_tahmini": False, "tbr": None, "abr": None, "protokol": None,
            })
        elif tip == "Audio":
            formatlar.append({
                "id": f"ma{i}", "tur": "ses", "etiket": f"Ses • {_kisa_kodek(t.get('Format'))} • {t.get('Channels', '?')} kanal",
                "kapsayici": genel.get("Format"), "cozunurluk": None, "genislik": None, "yukseklik": None, "fps": None,
                "video_kodek": None, "ses_kodek": _kisa_kodek(t.get("Format")),
                "boyut": boyut, "boyut_tahmini": False, "tbr": None,
                "abr": float(t["BitRate"]) / 1000 if t.get("BitRate") else None, "protokol": None,
            })
    if not formatlar:
        return None
    return {
        "ok": True, "kaynak": "mediainfo", "baslik": genel.get("FileName") or "medya",
        "kanal": None, "sure_sn": sure_sn, "canli": False, "kapak": None,
        "web_adres": istek.url, "formatlar": formatlar[:60],
    }


@app.post("/analyze")
async def analiz(istek: AnalizIstegi):
    if not istek.url.startswith(("http://", "https://")):
        raise HTTPException(400, "Gecersiz adres: yalnizca http/https desteklenir.")
    # 1) yt-dlp -J --impersonate chrome
    cmd = ["yt-dlp", "-J", "--no-playlist", "--no-warnings", "--ignore-config",
           "--socket-timeout", "20", "--retries", "2"]
    cmd += _ytdlp_baslik_args(istek.cookies, istek.referer, istek.user_agent)
    cmd += ["--impersonate", "chrome", istek.url]
    rc, cikis, hata = await _calistir(cmd, 120)
    if rc != 0 and "impersonat" in (hata + cikis).lower():
        cmd = [c for i, c in enumerate(cmd) if not (c == "--impersonate" or (i > 0 and cmd[i - 1] == "--impersonate"))]
        rc, cikis, hata = await _calistir(cmd, 120)
    if rc == 0 and cikis.strip():
        try:
            return _yt_dlp_sonucunu_duzlestir(json.loads(cikis))
        except Exception:
            pass
    # 2) ffprobe (dogrudan dosya / manifest)
    sonuc = await _ffprobe_analiz(istek)
    if sonuc and sonuc["formatlar"]:
        return sonuc
    # 3) mediainfo (son care)
    sonuc = await _mediainfo_analiz(istek)
    if sonuc and sonuc["formatlar"]:
        return sonuc
    raise HTTPException(502, f"Analiz basarisiz. yt-dlp ciktisi: {_kuyruk(hata or cikis, 700)}")


# ---------------------------------------------------------------------------
# /download
# ---------------------------------------------------------------------------

def _guvenli_dosya_adi(istek: IndirmeIstegi, dosya: Path) -> str:
    temel = _temiz_ad(istek.baslik)
    return f"{temel}{dosya.suffix.lower()}"


@app.post("/download")
async def indir(istek: IndirmeIstegi, bg: BackgroundTasks):
    global _AKTIF_IS
    if not istek.url.startswith(("http://", "https://")):
        raise HTTPException(400, "Gecersiz adres: yalnizca http/https desteklenir.")
    if len(istek.url) > 2048:
        raise HTTPException(400, "Adres cok uzun.")
    if _bos_disk_mb() >= 0 and _bos_disk_mb() < MIN_BOS_DISK_MB:
        raise HTTPException(507, f"Sunucu disk alani yetersiz ({_bos_disk_mb()} MB). Lutfen daha kucuk bir kalite secin veya sonra tekrar deneyin.")

    dizin = TMP_KOK / uuid.uuid4().hex
    dizin.mkdir(parents=True, exist_ok=False)

    async with _KILIT:
        _AKTIF_IS += 1
        try:
            tip = istek.stream_tipi if istek.stream_tipi in ("hls", "dash", "direct", "genel") else _tip_bul(istek.url)
            dosya: Optional[Path] = None
            try:
                if istek.sadece_ses:
                    dosya = await _ytdlp_indir(istek, dizin)
                    bicim = (istek.ses_formati or "mp3").lower()
                    uzanti = {"mp3": ".mp3", "m4a": ".m4a", "opus": ".opus", "flac": ".flac"}.get(bicim, dosya.suffix.lower())
                    if bicim == "kaynak":
                        # akisi donusumsuz ayikla
                        cikti = dizin / f"media_ses{dosya.suffix.lower()}"
                        await _ffmpeg_ses_dondur(dosya, cikti, "kaynak")
                    elif dosya.suffix.lower() != uzanti or bicim in ("mp3", "m4a", "opus", "flac"):
                        cikti = dizin / f"media_ses{uzanti}"
                        await _ffmpeg_ses_dondur(dosya, cikti, bicim)
                    else:
                        cikti = dosya
                    dosya = cikti
                elif tip in ("hls", "dash"):
                    try:
                        dosya = await _nm3u8dl_indir(istek, dizin)
                    except IndirmeHatasi:
                        dosya = await _ytdlp_indir(istek, dizin)   # yedek rota
                else:
                    try:
                        dosya = await _ytdlp_indir(istek, dizin)
                    except IndirmeHatasi as ilk_hata:
                        # aria2c son care: yalnizca dogrudan medya dosya adreslerinde
                        if tip != "direct":
                            raise
                        try:
                            dosya = await _aria2_dogrudan(istek, dizin)
                        except IndirmeHatasi:
                            raise ilk_hata

                if dosya is None or not dosya.exists():
                    raise IndirmeHatasi("Indirme bir cikti dosyasi uretmedi.")

                # Video icin kapsayici akilli duzenleme (yeniden kodlama YOK)
                if not istek.sadece_ses:
                    dosya = await _kapsayiciya_getir(dosya, dizin, istek.kapsayici)

                boyut = dosya.stat().st_size
                if boyut < 1024:
                    raise IndirmeHatasi(f"Cikti dosyasi cok kucuk ({boyut} bayt); indirme basarisiz sayildi.")
            except IndirmeHatasi as e:
                _temizle(dizin)
                raise HTTPException(502, str(e))
            except asyncio.TimeoutError:
                _temizle(dizin)
                raise HTTPException(504, "Indirme zaman asimina ugradi.")
            except Exception as e:
                _temizle(dizin)
                raise HTTPException(500, f"Beklenmeyen hata: {e}")

            # Tarayiciya akitarak gonder; yanit bitince /tmp/<uuid> silinir.
            bg.add_task(_temizle, dizin)
            return FileResponse(dosya, media_type=_medya_tipi(dosya.suffix),
                                filename=_guvenli_dosya_adi(istek, dosya))
        finally:
            _AKTIF_IS -= 1


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "10000")),
                workers=1, timeout_keep_alive=65, log_level="info")
