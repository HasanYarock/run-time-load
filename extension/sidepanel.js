"use strict";

/**
 * MediaGrabber Pro — Yan Panel Mantığı
 * Sunucu durum çubuğu, akış listesi, kalite seçimi, ilerleme ve indirme.
 * Akışlar asla otomatik indirilmez; her indirme kullanıcı onayıyla başlar.
 */

const VARSAYILAN_API = "https://run-time-load.onrender.com";
const $ = (kimlik) => document.getElementById(kimlik);

// ---------------------------------------------------------------------------
// Durum
// ---------------------------------------------------------------------------
const durum = {
  apiAdres: VARSAYILAN_API,
  sunucuTamam: false,
  sekmeId: null,
  sayfa: { url: "", ua: "", referer: "" },
  akislar: [],
  secili: null,            // { url, tip, streamTipi, cerez, basliklar, analiz }
  analizBellek: new Map(), // url -> analiz sonucu
  indirmeAktif: false,
  denetim: null,           // AbortController
  uyandirmaDongusu: null,
};

// ---------------------------------------------------------------------------
// Küçük yardımcılar
// ---------------------------------------------------------------------------

function apiAdresi() {
  return durum.apiAdres.replace(/\/+$/, "");
}

async function getir(url, secenek = {}, zamanAsimi = 8000) {
  const denetim = new AbortController();
  const zamanlayici = setTimeout(() => denetim.abort(), zamanAsimi);
  try {
    return await fetch(url, { ...secenek, signal: denetim.signal });
  } finally {
    clearTimeout(zamanlayici);
  }
}

function bayt(metin) {
  const n = Number(metin);
  if (!isFinite(n) || n <= 0) return "—";
  if (n >= 1073741824) return (n / 1073741824).toFixed(2) + " GB";
  if (n >= 1048576) return (n / 1048576).toFixed(1) + " MB";
  if (n >= 1024) return (n / 1024).toFixed(0) + " KB";
  return n + " B";
}

function bilgi(metin, sinif = "") {
  const el = $("bilgiSatiri");
  el.textContent = metin;
  el.className = sinif;
}

function dosyaAdiCikar(dispozisyon) {
  if (!dispozisyon) return null;
  let m = /filename\*=UTF-8''([^;]+)/i.exec(dispozisyon);
  if (m) { try { return decodeURIComponent(m[1]); } catch (e) { /* yoksa devam */ } }
  m = /filename="?([^";]+)"?/i.exec(dispozisyon);
  return m ? m[1] : null;
}

function guvenliDosyaAdi(ad) {
  return (ad || "mediagrabber.indirme").replace(/[<>:"/\\|?*\x00-\x1f]+/g, "_").slice(0, 150);
}

async function mesajGonder(mesaj) {
  try {
    return await chrome.runtime.sendMessage(mesaj);
  } catch (e) {
    return null;
  }
}

async function cerezleriTopla(hedefUrl, sayfaUrl) {
  const parcalar = [];
  const ekle = (satir) => {
    if (!satir) return;
    for (const cift of satir.split("; ")) {
      if (cift && !parcalar.includes(cift)) parcalar.push(cift);
    }
  };
  if (sayfaUrl) {
    const s = await mesajGonder({ tur: "cerez", url: sayfaUrl });
    ekle(s && s.cerez);
  }
  if (hedefUrl && hedefUrl !== sayfaUrl) {
    const h = await mesajGonder({ tur: "cerez", url: hedefUrl });
    ekle(h && h.cerez);
  }
  return parcalar.join("; ");
}

// ---------------------------------------------------------------------------
// Başlangıç
// ---------------------------------------------------------------------------

async function baslat() {
  const kayit = await chrome.storage.local.get({ apiAdres: VARSAYILAN_API });
  durum.apiAdres = kayit.apiAdres || VARSAYILAN_API;
  $("apiGiris").value = durum.apiAdres;

  $("kaydetBtn").addEventListener("click", apiKaydet);
  $("apiGiris").addEventListener("keydown", (e) => { if (e.key === "Enter") apiKaydet(); });
  $("uyandirBtn").addEventListener("click", () => sunucuyuUyandir());
  $("temizleBtn").addEventListener("click", akislariTemizle);
  $("sayfaTaraBtn").addEventListener("click", sayfayiTara);
  $("indirBtn").addEventListener("click", indirmeyiBaslat);
  $("iptalBtn").addEventListener("click", indirmeyiIptal);

  await aktifSekmeyiYukle();
  saglikKontrol();
  setInterval(akislariYenile, 2000);
  setInterval(() => saglikKontrol(), 60000);
}

async function aktifSekmeyiYukle() {
  try {
    const sekmeler = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    const sekme = sekmeler && sekmeler[0];
    durum.sekmeId = sekme ? sekme.id : null;
  } catch (e) {
    durum.sekmeId = null;
  }
  await akislariYenile();
}

async function apiKaydet() {
  const giris = $("apiGiris").value.trim();
  if (!/^https?:\/\/.+/.test(giris)) {
    bilgi("Geçersiz API adresi. Örnek: https://run-time-load.onrender.com", "hata");
    return;
  }
  durum.apiAdres = giris;
  await chrome.storage.local.set({ apiAdres: giris });
  bilgi("API adresi kaydedildi: " + giris);
  saglikKontrol();
}

// ---------------------------------------------------------------------------
// Sunucu sağlık kontrolü + uyandırma
// ---------------------------------------------------------------------------

function durumYaz(noktaSinif, metin) {
  const nokta = $("durumNokta");
  nokta.className = "nokta " + noktaSinif;
  $("durumMetin").textContent = metin;
}

function sunucuHazirOldu(saglik) {
  durum.sunucuTamam = true;
  durumYaz("tamam", "Bağlı — sunucu hazır");
  $("uyandirBtn").classList.remove("goster");
  const arac = saglik.arac_sayisi || "?/?";
  const bellek = saglik.bellek_limiti_mb ? saglik.bellek_limiti_mb + " MB RAM" : "RAM ? MB";
  const disk = saglik.disk_bos_mb >= 0 ? bayt(saglik.disk_bos_mb * 1048576) + " boş disk" : "disk ?";
  $("aracDetay").textContent = `${arac} araç hazır • ${bellek} • ${disk}`;
  $("aracDetay").title = Object.entries(saglik.araclar || {})
    .map(([ad, a]) => `${ad}: ${a.durum === "tamam" ? (a.surum || "tamam") : "EKSİK"}`)
    .join("\n");
}

function sunucuUyudu(sebep) {
  durum.sunucuTamam = false;
  durumYaz("hata", "Sunucuya erişilemiyor");
  $("uyandirBtn").classList.add("goster");
  $("aracDetay").textContent = "Render ücretsiz katmanında sunucu uyuyabilir; uyanması 30–60 saniye sürer.";
  if (sebep) bilgi("Sunucu hatası: " + sebep, "hata");
}

async function saglikKontrol() {
  if (durum.indirmeAktif) return;
  durumYaz("bekle", "Sunucu kontrol ediliyor…");
  try {
    const cevap = await getir(apiAdresi() + "/health");
    if (!cevap.ok) throw new Error("HTTP " + cevap.status);
    const saglik = await cevap.json();
    sunucuHazirOldu(saglik);
  } catch (e) {
    sunucuUyudu(e.name === "AbortError" ? "zaman aşımı" : e.message);
    otomatikUyandirma();
  }
}

function otomatikUyandirma() {
  if (durum.uyandirmaDongusu) return;
  let deneme = 0;
  bilgi("Sunucu uyku modunda olabilir; otomatik uyanıyor…");
  durum.uyandirmaDongusu = setInterval(async () => {
    deneme += 1;
    durumYaz("bekle", `Sunucu uyanıyor… (${deneme * 4} sn)`);
    try {
      const cevap = await getir(apiAdresi() + "/health", {}, 6000);
      if (cevap.ok) {
        const saglik = await cevap.json();
        clearInterval(durum.uyandirmaDongusu);
        durum.uyandirmaDongusu = null;
        sunucuHazirOldu(saglik);
        bilgi("Sunucu uyandı ve hazır.");
      }
    } catch (e) { /* uyanmaya devam */ }
    if (deneme >= 24) {
      clearInterval(durum.uyandirmaDongusu);
      durum.uyandirmaDongusu = null;
      sunucuUyudu("uyandırma zaman aşımı (96 sn)");
    }
  }, 4000);
}

async function sunucuyuUyandir() {
  bilgi("Sunucu uyandırılıyor…");
  durumYaz("bekle", "Sunucu uyandırılıyor…");
  clearInterval(durum.uyandirmaDongusu);
  durum.uyandirmaDongusu = null;
  otomatikUyandirma();
}

// ---------------------------------------------------------------------------
// Akış listesi
// ---------------------------------------------------------------------------

function akisTuruTurkce(tip) {
  return { HLS: "HLS", DASH: "DASH", YT: "YT", SES: "SES", DIREKT: "DİREKT", SAYFA: "SAYFA" }[tip] || tip;
}

function akisiAkisaCevir(akis) {
  const streamTipi = akis.tip === "HLS" ? "hls" : akis.tip === "DASH" ? "dash" : null;
  return {
    url: akis.url,
    tip: akis.tip,
    streamTipi,
    basliklar: akis.basliklar || { ua: "", referer: "", cookie: "" },
  };
}

async function akislariYenile() {
  if (durum.sekmeId == null) {
    $("sayfaAdres").textContent = "Sekme bulunamadı";
    return;
  }
  const yanit = await mesajGonder({ tur: "durum", sekmeId: durum.sekmeId });
  if (!yanit) return;
  durum.akislar = yanit.akislar || [];
  durum.sayfa = yanit.sayfa || { url: "", ua: "", referer: "" };

  const sayfaAdresEl = $("sayfaAdres");
  sayfaAdresEl.textContent = durum.sayfa.url || "(okunamadı)";
  sayfaAdresEl.title = durum.sayfa.url || "";

  $("akisSayisi").textContent = String(durum.akislar.length);
  const liste = $("akisListesi");
  liste.textContent = "";

  if (durum.akislar.length === 0) {
    const bos = document.createElement("div");
    bos.className = "bos-mesaj";
    bos.textContent = "Bu sekmede henüz akış yakalanmadı. Medya içeren bir sayfayı açın veya oynatıcıyı başlatın; akışlar burada listelenir. YouTube, X ve Bilibili için 'Sayfayı Tara' düğmesini kullanın.";
    liste.appendChild(bos);
    return;
  }

  for (const akis of durum.akislar) {
    const satir = document.createElement("div");
    satir.className = "akis";

    const rozet = document.createElement("span");
    rozet.className = "tur-rozet " + akis.tip;
    rozet.textContent = akisTuruTurkce(akis.tip);

    const bilgiKismi = document.createElement("div");
    bilgiKismi.className = "akis-bilgi";
    const host = document.createElement("div");
    host.className = "akis-host";
    host.textContent = akis.host;
    const yol = document.createElement("div");
    yol.className = "akis-yol";
    yol.textContent = akis.url;
    yol.title = akis.url;
    bilgiKismi.appendChild(host);
    bilgiKismi.appendChild(yol);
    if (akis.tip === "YT") {
      const not = document.createElement("div");
      not.className = "akis-yol";
      not.textContent = "YouTube akışı — 'Sayfayı Tara' daha güvenilirdir";
      bilgiKismi.appendChild(not);
    }

    const dugme = document.createElement("button");
    dugme.className = "getir-btn";
    dugme.textContent = "Kaliteleri Getir";
    dugme.addEventListener("click", () => kaliteleriGetir(akisiAkisaCevir(akis), dugme));

    satir.appendChild(rozet);
    satir.appendChild(bilgiKismi);
    satir.appendChild(dugme);
    liste.appendChild(satir);
  }
}

async function akislariTemizle() {
  await mesajGonder({ tur: "temizle", sekmeId: durum.sekmeId });
  bilgi("Yakalanan akış listesi temizlendi.");
  await akislariYenile();
}

// ---------------------------------------------------------------------------
// Analiz (/analyze) ve kalite listesi
// ---------------------------------------------------------------------------

async function analizYap(akis) {
  // akis.cerez, kaliteleriGetir icinde onceden hesaplanmistir (onbellek vurusunda da dolu olsun)
  const yuk = {
    url: akis.url,
    cookies: akis.cerez || null,
    referer: akis.basliklar.referer || durum.sayfa.url || null,
    user_agent: durum.sayfa.ua || navigator.userAgent || null,
  };
  const cevap = await getir(apiAdresi() + "/analyze", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(yuk),
  }, 90000);
  if (!cevap.ok) {
    let mesaj = "HTTP " + cevap.status;
    try { const j = await cevap.json(); mesaj = typeof j.detail === "string" ? j.detail : mesaj; } catch (e) { /* yoksay */ }
    throw new Error(mesaj);
  }
  return await cevap.json();
}

async function kaliteleriGetir(akis, dugme) {
  if (durum.indirmeAktif) {
    bilgi("Bir indirme sürüyor; bitene kadar bekleyin.", "hata");
    return;
  }
  const eski = dugme ? dugme.textContent : "";
  if (dugme) { dugme.disabled = true; dugme.textContent = "Analiz ediliyor…"; }
  bilgi("Kaliteler sunucudan alınıyor…");
  try {
    akis.cerez = await cerezleriTopla(akis.url, durum.sayfa.url);
    const bellikAnahtari = akis.url;
    let analiz = durum.analizBellek.get(bellikAnahtari);
    if (!analiz) {
      analiz = await analizYap(akis);
      if (durum.analizBellek.size > 10) durum.analizBellek.clear();
      durum.analizBellek.set(bellikAnahtari, analiz);
    }
    akis.analiz = analiz;
    durum.secili = akis;
    kaliteleriCiz(analiz);
    bilgi(`Analiz tamam: ${analiz.formatlar.length} seçenek bulundu.`, "basari");
  } catch (e) {
    bilgi("Analiz başarısız: " + e.message, "hata");
    $("kaliteKart").style.display = "none";
  } finally {
    if (dugme) { dugme.disabled = false; dugme.textContent = eski; }
  }
}

async function sayfayiTara() {
  const adres = durum.sayfa.url || (durum.akislar.length ? durum.akislar[0].url : "");
  if (!adres) {
    bilgi("Aktif sekmenin adresi okunamadı. Uzantı simgesine tıklayarak paneli açın.", "hata");
    return;
  }
  await kaliteleriGetir({ url: adres, tip: "SAYFA", streamTipi: null, basliklar: { ua: durum.sayfa.ua, referer: durum.sayfa.url, cookie: "" } }, null);
}

function kaliteleriCiz(analiz) {
  const kart = $("kaliteKart");
  $("kaliteBaslik").textContent = analiz.baslik || "Bilinmeyen medya";
  $("kaliteBaslik").title = analiz.baslik || "";

  const secim = $("kaliteSecim");
  secim.textContent = "";

  const videolar = analiz.formatlar.filter((f) => f.tur !== "ses");
  const sesler = analiz.formatlar.filter((f) => f.tur === "ses");

  const videoGrup = document.createElement("optgroup");
  videoGrup.label = "Video Kaliteleri";
  for (const f of videolar) {
    const opsiyon = document.createElement("option");
    const kapsayiciNot = f.kapsayici ? ` • ${String(f.kapsayici).toUpperCase()}` : "";
    opsiyon.textContent = `${f.etiket}${kapsayiciNot}`;
    opsiyon.value = "v:" + f.id;
    opsiyon.dataset.secim = JSON.stringify({ t: "video", id: f.id, yukseklik: f.yukseklik, kapsayici: f.kapsayici });
    videoGrup.appendChild(opsiyon);
  }
  if (videolar.length) secim.appendChild(videoGrup);

  const sesGrup = document.createElement("optgroup");
  sesGrup.label = "Sadece Ses";
  const sesSecenekleri = [
    ["mp3", "MP3 — 320 kbps"],
    ["m4a", "M4A — AAC 256 kbps"],
    ["opus", "OPUS — 160 kbps"],
    ["flac", "FLAC — Kayıpsız"],
    ["kaynak", "Orijinal Biçim — dönüşümsüz ayıklama"],
  ];
  for (const [deger, etiket] of sesSecenekleri) {
    const opsiyon = document.createElement("option");
    opsiyon.textContent = etiket;
    opsiyon.value = "a:" + deger;
    opsiyon.dataset.secim = JSON.stringify({ t: "ses", format: deger });
    sesGrup.appendChild(opsiyon);
  }
  secim.appendChild(sesGrup);

  if (videolar.length) videoGrup.firstChild.selected = true;
  kart.style.display = "block";
}

// ---------------------------------------------------------------------------
// İndirme (/download) + ilerleme
// ---------------------------------------------------------------------------

function ilerlemeGoster(yuzde, detay, asama) {
  $("ilerlemeKart").classList.add("goster");
  $("ilerlemeIc").style.width = Math.max(0, Math.min(100, yuzde)) + "%";
  $("ilerlemeYuzde").textContent = (yuzde >= 0 ? Math.round(yuzde) + "%" : "…");
  $("ilerlemeDetay").textContent = detay || "";
  $("ilerlemeAsama").textContent = asama || "İndiriliyor…";
}

function indirmeArayuzuBaslat() {
  durum.indirmeAktif = true;
  durum.denetim = new AbortController();
  $("indirBtn").disabled = true;
  $("iptalBtn").classList.add("goster");
}

function indirmeArayuzuBitir() {
  durum.indirmeAktif = false;
  durum.denetim = null;
  $("indirBtn").disabled = false;
  $("iptalBtn").classList.remove("goster");
}

function indirmeYukunuOlustur(secim, akis) {
  const temel = {
    url: akis.url,
    baslik: akis.analiz && akis.analiz.baslik ? akis.analiz.baslik : null,
    cookies: akis.cerez || null,
    referer: akis.basliklar.referer || durum.sayfa.url || null,
    user_agent: durum.sayfa.ua || navigator.userAgent || null,
  };
  if (secim.t === "ses") {
    return { ...temel, sadece_ses: true, ses_formati: secim.format, stream_tipi: akis.streamTipi };
  }
  if (akis.streamTipi === "hls" || akis.streamTipi === "dash") {
    return { ...temel, stream_tipi: akis.streamTipi, yukseklik: secim.yukseklik || null, kapsayici: "mp4" };
  }
  return { ...temel, format_id: secim.id || null, kapsayici: secim.kapsayici || "mp4", stream_tipi: akis.streamTipi };
}

async function indirmeyiBaslat() {
  if (durum.indirmeAktif) return;
  const secimNesnesi = $("kaliteSecim").selectedOptions[0];
  if (!secimNesnesi || !durum.secili) {
    bilgi("Önce kaliteleri getirin.", "hata");
    return;
  }
  const secim = JSON.parse(secimNesnesi.dataset.secim);
  const akis = durum.secili;
  const yuk = indirmeYukunuOlustur(secim, akis);

  indirmeArayuzuBaslat();
  bilgi("İndirme başlatılıyor…");
  ilerlemeGoster(0, "Sunucu dosyayı hazırlıyor; büyük akışlarda bu aşama uzayabilir.", "Hazırlanıyor…");

  try {
    const cevap = await fetch(apiAdresi() + "/download", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(yuk),
      signal: durum.denetim.signal,
    });
    if (!cevap.ok) {
      let mesaj = "HTTP " + cevap.status;
      try {
        const j = await cevap.json();
        mesaj = typeof j.detail === "string" ? j.detail : mesaj;
      } catch (e) { /* yoksay */ }
      throw new Error(mesaj);
    }

    const toplam = Number(cevap.headers.get("Content-Length") || 0);
    const dosyaAdi = guvenliDosyaAdi(
      dosyaAdiCikar(cevap.headers.get("Content-Disposition")) ||
      (akis.analiz && akis.analiz.baslik ? akis.analiz.baslik + (secim.t === "ses" ? ".mp3" : ".mp4") : null)
    );

    const okuyucu = cevap.body.getReader();
    const parcalar = [];
    let alinan = 0;
    while (true) {
      const adim = await okuyucu.read();
      if (adim.done) break;
      parcalar.push(adim.value);
      alinan += adim.value.length;
      if (toplam > 0) {
        ilerlemeGoster((alinan / toplam) * 100, `${bayt(alinan)} / ${bayt(toplam)} alındı`, "İndiriliyor…");
      } else {
        ilerlemeGoster(-1, `${bayt(alinan)} alındı (toplam boyut bilinmiyor)`, "İndiriliyor…");
      }
    }

    ilerlemeGoster(100, `${bayt(alinan)} alındı; tarayıcıya kaydediliyor…`, "Kaydediliyor…");
    const ikili = new Blob(parcalar);
    const nesneUrl = URL.createObjectURL(ikili);

    chrome.downloads.download(
      { url: nesneUrl, filename: dosyaAdi, saveAs: false },
      (indirmeId) => {
        if (chrome.runtime.lastError) {
          bilgi("Tarayıcı indirme hatası: " + chrome.runtime.lastError.message, "hata");
        } else {
          bilgi(`İndirildi: ${dosyaAdi}`, "basari");
          ilerlemeGoster(100, `Dosya İndirilenler klasörüne kaydedildi (${bayt(alinan)}).`, "Tamamlandı");
        }
        setTimeout(() => URL.revokeObjectURL(nesneUrl), 120000);
      }
    );
  } catch (e) {
    if (e.name === "AbortError") {
      bilgi("İndirme iptal edildi.");
      $("ilerlemeKart").classList.remove("goster");
    } else {
      bilgi("İndirme başarısız: " + e.message, "hata");
      $("ilerlemeKart").classList.remove("goster");
    }
  } finally {
    indirmeArayuzuBitir();
  }
}

function indirmeyiIptal() {
  if (durum.denetim) durum.denetim.abort();
}

// ---------------------------------------------------------------------------
document.addEventListener("DOMContentLoaded", baslat);
