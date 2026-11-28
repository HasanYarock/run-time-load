"use strict";

/**
 * MediaGrabber Pro — MV3 arka plan servisi (service worker)
 *
 * Görevler:
 *  - Aktif sekmedeki .m3u8 / .mpd / .mp4 / .webm / .m4a ve
 *    YouTube (googlevideo) / X (twimg) / Bilibili (bilivideo) akışlarını yakalamak
 *  - Her akış için sekmenin Cookie / Referer / User-Agent başlıklarını eşlemek
 *  - Yan panelin durum sorgularına cevap vermek (Otomatik indirme YOKTUR;
 *    her şey kullanıcının manuel onayıyla çalışır)
 */

// ---------------------------------------------------------------------------
// Durum saklama (service worker belleği; sekme kapanınca temizlenir)
// ---------------------------------------------------------------------------
const sekmeAkislari = new Map(); // tabId -> Map(url -> akis bilgisi)
const sekmeSayfasi = new Map();  // tabId -> ana çerçeve (sayfa) URL'si
const sekmeBasliklari = new Map(); // tabId -> { ua, referer }

const MAKS_AKIS = 40;             // sekme başına en fazla akış kaydı
const AKIS_YASI_MS = 45 * 60 * 1000;

const MEDIA_UZANTI = /\.(m3u8|mpd|mp4|webm|m4a|mp3|mkv|mov|flac|opus|aac|ts|m4s|avi|3gp|ogg|wav)$/i;
const OZEL_HOST = /googlevideo\.com\/(videoplayback|api\/manifest|manifest)|video\.twimg\.com|bilivideo\.(com|cn)|tiktokcdn|tiktokv|fbcdn\.net|akamaized\.net|cloudfront\.net/i;

// Yan panel; uzantı simgesine tıklayınca açılsın
try {
  chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true }).catch(() => {});
} catch (e) { /* eski sürümde sessizce yoksay */ }

// ---------------------------------------------------------------------------
// Yardımcılar
// ---------------------------------------------------------------------------

function akisTipi(url) {
  try {
    const u = new URL(url);
    const yol = u.pathname.toLowerCase();
    if (yol.includes(".m3u8")) return "HLS";
    if (yol.includes(".mpd")) return "DASH";
    if (/googlevideo\.com$/.test(u.hostname) && yol.startsWith("/videoplayback")) return "YT";
    if (/\.(m4a|mp3|flac|opus|aac|ogg|wav)$/.test(yol)) return "SES";
    return "DIREKT"; // .mp4, .webm, .mkv vb. doğrudan medya dosyaları
  } catch (e) {
    return "DIREKT";
  }
}

function medyaMi(url) {
  try {
    const u = new URL(url);
    if (u.protocol !== "http:" && u.protocol !== "https:") return false;
    if (MEDIA_UZANTI.test(u.pathname)) return true;
    return OZEL_HOST.test(u.host + u.pathname);
  } catch (e) {
    return false;
  }
}

function budama(m) {
  const simdi = Date.now();
  for (const [k, v] of m) {
    if (simdi - v.ts > AKIS_YASI_MS) m.delete(k);
  }
  if (m.size > MAKS_AKIS) {
    const sirali = [...m.entries()].sort((a, b) => b[1].ts - a[1].ts);
    for (const [k] of sirali.slice(MAKS_AKIS)) m.delete(k);
  }
}

function rozetGuncelle(tabId) {
  const adet = (sekmeAkislari.get(tabId) || new Map()).size;
  try {
    chrome.action.setBadgeText({ tabId, text: adet > 0 ? String(adet) : "" });
    chrome.action.setBadgeBackgroundColor({ tabId, color: "#0891b2" });
  } catch (e) { /* sekme arada kapanmis olabilir */ }
}

// ---------------------------------------------------------------------------
// Akış yakalama: onSendHeaders hem URL'yi hem başlıkları tek seferde verir
// ("extraHeaders" sayesinde Cookie başlığı da görünür).
// Otomatik indirme YOK — yalnızca kayıt ve rozet güncellemesi.
// ---------------------------------------------------------------------------

chrome.webRequest.onSendHeaders.addListener(
  (d) => {
    if (typeof d.tabId !== "number" || d.tabId < 0) return;

    const h = {};
    for (const r of d.requestHeaders || []) h[r.name.toLowerCase()] = r.value;

    const onceki = sekmeBasliklari.get(d.tabId) || { ua: "", referer: "" };
    if (h["user-agent"] || h["referer"]) {
      sekmeBasliklari.set(d.tabId, {
        ua: h["user-agent"] || onceki.ua,
        referer: h["referer"] || onceki.referer,
      });
    }

    // Yeni sayfa gezinmesi: sekmenin eski akış kayıtları temizlenir
    if (d.type === "main_frame") {
      sekmeSayfasi.set(d.tabId, d.url);
      sekmeAkislari.delete(d.tabId);
      rozetGuncelle(d.tabId);
    }

    if (!medyaMi(d.url)) return;

    const m = sekmeAkislari.get(d.tabId) || new Map();
    const kayit = {
      url: d.url,
      tip: akisTipi(d.url),
      host: (() => { try { return new URL(d.url).hostname; } catch (e) { return ""; } })(),
      ts: Date.now(),
      basliklar: {
        ua: h["user-agent"] || "",
        referer: h["referer"] || "",
        cookie: h["cookie"] || "",
      },
    };
    m.set(d.url, kayit);
    budama(m);
    sekmeAkislari.set(d.tabId, m);
    rozetGuncelle(d.tabId);
  },
  { urls: ["<all_urls>"] },
  ["requestHeaders", "extraHeaders"]
);

// Sekme kapandığında belleği temizle
chrome.tabs.onRemoved.addListener((tabId) => {
  sekmeAkislari.delete(tabId);
  sekmeSayfasi.delete(tabId);
  sekmeBasliklari.delete(tabId);
});

// ---------------------------------------------------------------------------
// Yan panel mesajları
// ---------------------------------------------------------------------------

chrome.runtime.onMessage.addListener((mesaj, _gonderen, cevapla) => {
  if (!mesaj || typeof mesaj.tur !== "string") return false;

  if (mesaj.tur === "durum") {
    const tabId = mesaj.sekmeId;
    const harita = sekmeAkislari.get(tabId) || new Map();
    const akislar = [...harita.values()].sort((a, b) => b.ts - a.ts);
    const sayfa = sekmeBasliklari.get(tabId) || { ua: "", referer: "" };
    cevapla({
      akislar,
      sayfa: {
        url: sekmeSayfasi.get(tabId) || "",
        ua: sayfa.ua,
        referer: sayfa.referer,
      },
    });
    return false;
  }

  if (mesaj.tur === "temizle") {
    sekmeAkislari.delete(mesaj.sekmeId);
    rozetGuncelle(mesaj.sekmeId);
    cevapla({ ok: true });
    return false;
  }

  if (mesaj.tur === "cerez") {
    // Hedef adresin (ve sayfanın) çerezlerini oku; HttpOnly dahil
    chrome.cookies.getAll({ url: mesaj.url }, (cerezler) => {
      const liste = (cerezler || []).map((c) => `${c.name}=${c.value}`);
      cevapla({ cerez: liste.join("; ") });
    });
    return true; // asenkron cevap
  }

  return false;
});
