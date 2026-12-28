# Canlı Bilgi Yarışması (Live Quiz)

Yaklaşık 50 kişinin kendi telefonlarından (mobil veri dahil farklı ağlardan) eşzamanlı olarak katılabildiği, projeksiyonda ek kurulum gerektirmeyen canlı quiz uygulaması.

- **Backend:** Python, FastAPI, WebSocket (tek sunucu; bellek içi durum yönetimi)
- **Frontend:** Ekstra build adımı gerektirmeyen sade HTML, CSS ve Vanilla JavaScript
- **QR Kod:** Sunucu tarafında dinamik SVG QR üretimi (`segno`), `window.location.origin + "/play"` adresine yönlendirir

---

## Klasör Yapısı

```text
canli_quiz/
├── main.py              # FastAPI + WebSocket sunucusu ve oyun motoru
├── questions.json       # Sorular (UTF-8, örnek 6 Türkçe soru)
├── requirements.txt     # Python bağımlılıkları
├── render.yaml          # Render.com Blueprint yapılandırması
├── .gitignore
├── test_quiz.py         # 50 eşzamanlı oyunculu uçtan uca doğrulama testi
├── README.md
└── static/
    ├── common.css       # Ortak koyu tema stilleri
    ├── host.html        # Projeksiyon (Host) ekranı
    ├── host.css
    ├── host.js
    ├── play.html        # Oyuncu (telefon) ekranı
    ├── play.css
    └── play.js
```

---

## Render.com ile Ücretsiz Bulut Yayını (Tünel Gerektirmez)

Güvenli/kurumsal ağlarda `cloudflared` engelleniyorsa uygulamayı **Render.com** üzerinde ücretsiz olarak yayınlayabilirsiniz.

- **Hesap gereksinimi:** Ücretsiz bir **GitHub** (veya GitLab) hesabı ve ücretsiz bir **Render.com** hesabı gerekir. Render'ın Free Web Service planı için **kredi kartı gerekmez**.

### 1. Dosyaları GitHub'a Yükleyin (`git` Kurulumu Gerekmeden)
1. GitHub'da **New repository** ile yeni bir depo oluşturun (ör. `canli-quiz`; **Private** olabilir).
2. **uploading an existing file** linkine tıklayıp [canli_quiz](file:///C:/Users/agulumsek/Desktop/gemini_proje/canli_quiz) klasöründeki şu dosya ve klasörü sürükleyip bırakın:
   - `main.py`, `questions.json`, `requirements.txt`, `render.yaml`, `.gitignore`, `README.md`
   - `static/` klasörünün tamamı
   - **Önemli:** `.venv/` ve `__pycache__/` klasörlerini **kesinlikle yüklemeyin**.
3. **Commit changes** butonuna basarak kaydedin.

### 2. Render.com'a Bağlayın
**Yöntem A — Blueprint (Otomatik, Önerilen):**
1. Render.com'a GitHub hesabınızla giriş yapın.
2. **New → Blueprint** seçeneğini açıp `canli-quiz` deponuzu seçin.
3. `render.yaml` otomatik okunur. İsterseniz `QUIZ_HOST_KEY` değerini kendi belirleyeceğiniz bir PIN ile değiştirin ve **Apply** butonuna basın.

**Yöntem B — Manuel Web Service:**
**New → Web Service** seçip deponuzu bağlarsanız şu ayarları kullanın:
- **Runtime:** Python
- **Plan:** Free
- **Build Command:** `pip install -r requirements.txt`
- **Start Command:** `uvicorn main:app --host 0.0.0.0 --port $PORT --workers 1 --proxy-headers --forwarded-allow-ips="*"`
- **Health Check Path:** `/api/health`
- **Environment Variables:** `PYTHON_VERSION=3.12.8`, `QUIZ_HOST_KEY=1234` (kendi PIN'inizle değiştirin)

### 3. Kullanım ve Ücretsiz Plan Notları
- Yayın tamamlandığında Render size `https://<uygulama-adiniz>.onrender.com` şeklinde kalıcı bir HTTPS adresi verir.
- Projeksiyon bilgisayarında **`https://<uygulama-adiniz>.onrender.com/host`** adresini açıp PIN ile giriş yapın ve tam ekran yapın; QR kod otomatik olarak bu adrese göre üretilir.
- **Uyku modu:** Ücretsiz plan 15 dakika hareketsizlikte uyku moduna geçer. Yarışmadan **2–3 dakika önce** `/host` sayfasını açıp sunucuyu uyandırın. Yarışma başladığında 20 saniyelik WebSocket `ping/pong` sinyali sunucuyu uyanık tutar.
- **Tek worker zorunlu:** Oyun durumu bellekte (`in-memory`) tutulduğu için tek instance ve `--workers 1` ayarı korunmalıdır (`render.yaml` içinde hazırdır).

---

## Kurulum (Windows PowerShell — Yerel Çalıştırma)

```powershell
cd canli_quiz
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

---

## Çalıştırma

Varsayılan Host PIN kodu **`1234`**'tür. Kendi şifrenizi belirlemek için `QUIZ_HOST_KEY` ortam değişkenini ayarlayabilirsiniz (boş bırakırsanız PIN koruması kapanır):

```powershell
# İsteğe bağlı: özel PIN belirle
$env:QUIZ_HOST_KEY = "2026"

# Sunucuyu başlat
.\.venv\Scripts\python.exe -m uvicorn main:app --host 0.0.0.0 --port 8000
```

> **Not:** `questions.json` dosyasını düzenlediğinizde sunucuyu yeniden başlatabilir veya Host ekranındaki sıfırlama ("Aynı Oyuncularla Tekrar Oyna" / "Yeni Yarışma") butonlarını kullanabilirsiniz; sorular sıfırlama sırasında otomatik yeniden okunur.

---

## Cloudflare Tunnel ile Dış Dünyaya Açma (HTTPS)

İkinci bir PowerShell penceresi açın ve şu komutu çalıştırın:

```powershell
cloudflared tunnel --url http://localhost:8000
```

Çıktıda `https://ornek-rastgele-ad.trycloudflare.com` şeklinde bir HTTPS linki verilecektir.

1. **Projeksiyon bilgisayarı (kurulum gerekmez):**
   Tarayıcıda şu adresi açıp tam ekran (`F11` veya üstteki **Tam Ekran** butonu) yapın:
   ```text
   https://<tunnel-adresi>/host
   ```
   (İsterseniz `https://<tunnel-adresi>/host?key=1234` şeklinde doğrudan açabilirsiniz; PIN girişten sonra adres çubuğundan otomatik gizlenir.)
2. **Katılımcılar (telefon):**
   Projeksiyondaki QR kodu okutmaları yeterlidir; QR kod her yeni tunnel adresinde otomatik olarak `https://<tunnel-adresi>/play` linkine güncellenir.
   WebSocket protokolü `https:` için otomatik `wss://`, `http:` için `ws://` seçilir.

---

## Soruları Düzenleme (`questions.json`)

```json
{
  "title": "Canlı Bilgi Yarışması",
  "default_time_limit": 20,
  "questions": [
    {
      "id": 1,
      "question": "Soru metni buraya yazılır.",
      "options": ["A şıkkı", "B şıkkı", "C şıkkı", "D şıkkı"],
      "correct_index": 0,
      "time_limit": 20
    }
  ]
}
```

- `options` tam **4** şık içermelidir.
- `correct_index`: `0 = A`, `1 = B`, `2 = C`, `3 = D`.
- `time_limit`: saniye cinsinden en az `5`.

---

## Puanlama ve Dayanıklılık

- Süre kontrolü ve puanlama **tamamen sunucu tarafında** (`time.monotonic()`) yapılır.
- Doğru cevap için hıza bağlı **500–1000 puan**, yanlış veya boş bırakma için **0 puan** verilir.
- Her oyuncunun `player_id` bilgisi tarayıcıda `localStorage`'a kaydedilir; sayfa yenilense veya mobil veri anlık kopup gelse de puanı ve durumu korunarak oyuna devam eder.
- Bağlantı koptuğunda otomatik yeniden bağlanma yapılır ve `20 sn` aralıklı `ping/pong` ile Cloudflare Tunnel bağlantısı canlı tutulur.

---

## Otomatik Testi Çalıştırma

50 eşzamanlı WebSocket oyuncusu, isim çakışması, hıza bağlı puanlama, cevap kilidi, oturum kurtarma (`resume`), kopmuş soket yayın dayanıklılığı, liderlik tablosu, podyum ve sıfırlama akışını test etmek için:

```powershell
.\.venv\Scripts\python.exe test_quiz.py
```
