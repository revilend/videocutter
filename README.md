# AI Video Cutter

Videoni **oddiy inson tilida** kesadigan loyiha: Android ilova video yuboradi, Python backend
matnli buyruqni AI bilan tushunadi, FFmpeg keraksiz joylarni qirqib tashlaydi va qolgan
qismlarni silliq ulab qaytaradi.

```
ai-video-cutter/
├── backend/                     Python FastAPI + FFmpeg + Groq
│   ├── main.py                  API, CORS, job holati, fayl tozalash
│   ├── ai_parser.py             Groq (openai/gpt-oss-120b) -> JSON oraliqlar
│   ├── video_processor.py       ffprobe tahlili, keep oraliqlar, trim/atrim + concat
│   ├── templates/index.html     Brauzerda sinash uchun qo'shimcha web UI
│   ├── requirements.txt
│   ├── Dockerfile               Render / Railway uchun tayyor image (Root Directory = backend)
│   └── .env.example
├── mobile-app/                  Capacitor 6 Android ilova
│   ├── www/index.html           Mobil Dark Mode UI
│   ├── package.json
│   ├── capacitor.config.json    uz.revilend.aivideocutter / AI Video Cutter
│   └── android/                 `npx cap add android` natijasi (ruxsatlar qo'shilgan)
├── .github/workflows/build-apk.yml   push(main) -> APK artifact
├── Dockerfile                   Ildiz Dockerfile (Render Root Directory bo'sh bo'lsa shu ishlaydi)
├── render.yaml                  Render Blueprint (1 klik deploy)
└── README.md
```

---

## 1. Backend

### 1.1 Lokal ishga tushirish

Talablar: **Python 3.10+**, **FFmpeg + ffprobe**.

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env        # Windows: copy .env.example .env
# .env ichida: GROQ_API_KEY=gsk_...   (https://console.groq.com/keys)

uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

- API: <http://127.0.0.1:8000>
- Brauzer UI (sinash uchun): <http://127.0.0.1:8000/>
- Health: <http://127.0.0.1:8000/api/health>

FFmpeg o'rnatish: `brew install ffmpeg` (macOS), `sudo apt install ffmpeg` (Ubuntu),
`winget install Gyan.FFmpeg` (Windows).

### 1.2 Docker bilan

```bash
cd backend
docker build -t ai-video-cutter-api .
docker run -p 8000:8000 -e GROQ_API_KEY=gsk_... ai-video-cutter-api
```

Image ichida FFmpeg bor, shuning uchun host'ga hech narsa o'rnatish kerak emas.

### 1.3 Render.com ga deploy (1 klik)

**A variant — Blueprint (tavsiya):** repo'ni GitHub'ga push qilgach,
Render → **New +** → **Blueprint** → reponi tanlang. `render.yaml` avtomatik o'qiladi.
Keyin `GROQ_API_KEY` ni **Environment** bo'limida qo'shing (Blueprint `sync: false` qilgani uchun
qiymat so'raladi).

**B variant — qo'lda:** Render → **New +** → **Web Service** → repo →
**Runtime: Docker**, **Root Directory:** bo'sh, **Dockerfile Path:** `Dockerfile` → Environment:

> ⚠️ `Error: failed to read dockerfile: open Dockerfile: no such file or directory` = Render repo
> ildizidan `Dockerfile` qidirgan, lekin fayl `backend/` ichida bo'lgan. Ikki yechim:
> 1. **Oson:** ildizda `Dockerfile` bor (repo'da mavjud) — shunchaki servisni qayta deploy qiling.
> 2. **Muqobil:** **Settings → Root Directory** = `backend`, **Dockerfile Path** = `./Dockerfile`
>    (Dockerfile Path ildiz papkaga nisbatan hisoblanadi, `backend/backend/Dockerfile` bo'lmasin).

Environment:

| Key | Value |
|---|---|
| `GROQ_API_KEY` | `gsk_...` |
| `GROQ_MODEL` | `openai/gpt-oss-120b` (ixtiyoriy, default shu) |
| `MAX_UPLOAD_MB` | `0` (cheklovsiz) |
| `TEMP_TTL_MINUTES` | `60` |
| `FFMPEG_TIMEOUT` | `1800` |

Deploy tugagach manzil shunday bo'ladi: `https://ai-video-cutter-api.onrender.com`.
Tekshirish: `https://<manzil>/api/health` → `{"status":"ok","groq_configured":true,...}`.

**Railway:** repo'ni ulang → Railway `backend/Dockerfile` ni o'zi topadi →
**Variables** bo'limiga `GROQ_API_KEY` qo'shing → **Settings → Networking → Generate Domain**.

> Render bepul tarifda konteyner 15 daqiqa harakatsizlikdan keyin uxlaydi (birinchi so'rov
> 30–60 s kutiladi), disk va RAM esa cheklangan. Backend'da yuklash hajmiga dasturiy cheklov
> yo'q, lekin juda katta videolar uchun pullik tarif (ko'proq disk/RAM) tanlang.
>
> Yuklash cheklovini qaytarish kerak bo'lsa: `MAX_UPLOAD_MB=500` (MB da) qo'ying.

### 1.4 GitHub Pages (statik sayt)

`docs/index.html` — brauzer UI'nining statik nusxasi. GitHub Pages uni shu manzilda ochadi:

```
https://revilend.github.io/videocutter/
```

Pages faqat fayl beradi, Python va FFmpeg ishlamaydi. Shuning uchun video kesish uchun saytga
backend manzilini bering:

- sahifadagi **Server manzili** maydoniga Render/Railway havolasini yozib **Ulash** ni bosing
  (manzil brauzerda saqlanadi), yoki
- havolaga qo'shib oching: `https://revilend.github.io/videocutter/?api=https://<backend>`.

Deploy `.github/workflows/pages.yml` orqali `main`ga push qilganda avtomatik ishlaydi.
Agar workflow Pages sozlamasini yoqa olmasa: repo **Settings → Pages → Source: GitHub Actions**.

> `DEFAULT_API_BASE` ni `docs/index.html` boshidagi skriptda to'ldirsangiz, manzilni har safar
> yozish shart bo'lmaydi.

### 1.5 API

| Metod | Manzil | Tavsif |
|---|---|---|
| `GET` | `/` | Brauzer UI (ixtiyoriy) |
| `GET` | `/api/health` | `{status, groq_configured, max_upload_mb}` |
| `POST` | `/api/upload` | `multipart/form-data` maydon: `file` → `{video_id, duration, has_audio, video_url, …}` (eski, bir so'rovli usul) |
| `POST` | `/api/upload/init` | `{"filename":"a.mp4","size":12345}` → `{upload_id, chunk_size}` |
| `PUT` | `/api/upload/chunk/{upload_id}/{index}` | Bo'lak baytlari (body) → `{index, bytes}` |
| `POST` | `/api/upload/complete/{upload_id}` | Bo'laklarni ulaydi va `upload` javobini qaytaradi |
| `POST` | `/api/process` | `{"video_id":"…","prompt":"03:20 dan 04:30 gacha kes"}` → `{job_id}` (jarayon ketayotgan bo'lsa o'sha `job_id` qaytadi) |
| `GET` | `/api/jobs/{job_id}` | `status`: `running` / `done` / `error`, `stage`, `progress`, `result` |
| `GET` | `/api/jobs/by-video/{video_id}` | Shu video uchun eng so'nggi jarayon (sahifa qayta ochilganda kerak) |
| `GET` | `/api/download/{video_id}` | Tayyor videoni `Content-Disposition: attachment` bilan beradi |
| `GET` | `/files/uploads/…`, `/files/outputs/…` | Yuklangan va tayyor fayllar (ko'rish uchun) |

> **Katta videolar.** UI faylni 8 MB bo'laklarga bo'lib yuboradi: sekin internetda aloqa
> uzilsa, butun video qaytadan ketmaydi. Kesish stream copy bilan bajariladi, shuning uchun
> serverdagi ish original video uzunligiga emas, fayl hajmiga bog'liq (1 GB ≈ 1 daqiqa).
> Umumiy vaqt esa yuklash tezligiga bog'liq: 1 GB faylni 1 MB/s tezlikda yuklash ≈ 17 daqiqa.
> Render bepul tarifida 0.1 CPU / 512 MB RAM va vaqtinchalik disk bor — juda katta fayllar
> uchun pullik tarif tanlang.
| `GET` | `/files/uploads/…` | Yuklangan video (preview) |
| `GET` | `/files/outputs/…` | Tayyor kesilgan video |

CORS barcha manzillar uchun ochiq (`allow_origins=["*"]`), shuning uchun Capacitor WebView
(`https://localhost`) bemalol so'rov yuboradi.

Ishlash mantiqi: `ffprobe` → davomiylik/audio → Groq `{"remove":[{"start","end"}]}` →
`keep` oraliqlar → bitta FFmpeg `filter_complex` (`trim`/`atrim` + `concat`) →
`outputs/<id>_cut.mp4`. Eski fayllar TTL bo'yicha avtomatik o'chiriladi.

---

## 2. Android ilova (APK)

### 2.1 Loyihani tayyorlash

Android platformasi allaqachon qo'shilgan (`mobile-app/android/`). Qayta yig'ish kerak bo'lsa:

```bash
cd mobile-app
npm install
npx cap sync android        # www -> android/app/src/main/assets/public
```

### 2.2 GitHub Actions orqali APK yig'ish

```bash
git add .
git commit -m "AI Video Cutter: backend + Capacitor Android app"
git branch -M main
git remote add origin https://github.com/<user>/<repo>.git
git push -u origin main
```

`main` branchga push bo'lishi bilan `.github/workflows/build-apk.yml` ishga tushadi:

1. Node.js 20, Java 17 (Temurin), Android SDK 34 o'rnatiladi
2. `npm ci` → `npx cap sync android` → `./gradlew assembleDebug`
3. `app-debug.apk` → **`AI-Video-Cutter.apk`** nomi bilan artifactga yuklanadi

APK'ni olish: GitHub → **Actions** → **Build Android APK** → oxirgi run →
**Artifacts** → **AI-Video-Cutter-APK** (zip ichida `AI-Video-Cutter.apk`).

Telefonda o'rnatish: APK'ni telefonga ko'chirib oching va "Noma'lum manbalardan o'rnatish"ga
ruxsat bering (debug imzo bilan imzolangan).

### 2.3 Ilovani sozlash

1. Ilovani oching → yuqoridagi ⚙️ tugmasi → **Server URL** ga backend manzilini yozing:
   `https://ai-video-cutter-api.onrender.com` → **Saqlash**.
   Manzil `localStorage`da saqlanadi va keyingi ochilishda esda qoladi.
2. Holat belgisi: **Server tayyor** (yashil) — hammasi joyida; **Kalit yo'q** (sariq) —
   backend'da `GROQ_API_KEY` qo'shilmagan.
3. **Videoni tanlash** → galereya/fayllardan video.
4. Buyruqni yozing, masalan:
   *03:20 dan 04:30 gacha kesib tashla, keyin 08:10 dan 08:25 gacha va oxirgi 15 soniya.*
5. **Videoni kesishni boshlash** → yuklash/AI/FFmpeg jarayoni foizlar bilan ko'rsatiladi.
6. Tayyor videoni ilovada ko'rish yoki **Yuklab olish / Saqlash** (Android ulashish oynasi orqali
   telefonga saqlash yoki boshqa ilovaga yuborish) mumkin.

### 2.4 Ruxsatlar (`AndroidManifest.xml`)

```xml
INTERNET
ACCESS_NETWORK_STATE
READ_MEDIA_VIDEO                                  <!-- Android 13+ -->
READ_EXTERNAL_STORAGE  (maxSdkVersion=32)         <!-- Android 12 va eski -->
WRITE_EXTERNAL_STORAGE (maxSdkVersion=28)         <!-- Android 9 va eski -->
```

`android:usesCleartextTraffic="true"` ham qo'shilgan — shu tufayli `http://` (masalan
`http://10.0.2.2:8000` emulyator manzili yoki lokal Wi-Fi server) bilan ham ishlaydi.
Render/Railway `https://` beradi, u har holatda ishlaydi.

### 2.5 Ilova qanday ishlaydi

- `www/index.html` — sof HTML/CSS/JS (Tailwind CDN), bundler yo'q.
- Yuklash: `XMLHttpRequest` + `FormData` (progress bilan).
- Holat: `GET /api/jobs/{id}` har 0.9 sekundda so'raladi.
- Yuklab olish (native): `@capacitor/filesystem` `downloadFile()` → kesh →
  `@capacitor/share` bilan ulashish oynasi. Xato bo'lsa `@capacitor/browser` bilan ochiladi.
- `@capacitor/browser`, `@capacitor/filesystem`, `@capacitor/share` — `cap sync` bilan
  avtomatik ro'yxatga olinadi.

---

## 3. Foydali buyruqlar

```bash
# backend
cd backend && uvicorn main:app --reload --port 8000
docker build -t avc-api ./backend

# mobile
cd mobile-app
npm install
npx cap sync android
npx cap open android          # Android Studio (agar o'rnatilgan bo'lsa)
cd android && ./gradlew assembleDebug
```

## 4. Muammolar

| Muammo | Yechim |
|---|---|
| `ffmpeg topilmadi` | FFmpeg o'rnatilganini tekshiring, Docker image'da u bor |
| Ilovada "Serverga ulanib bo'lmadi" | 1) Server URL Render'dagi haqiqiy manzil bilan **aynan** bir xilmi (oxirida `/` yo'q); 2) telefondagi brauzerda `https://<manzil>/api/health` ochib ko'ring; 3) Render servisi **Live** holatdami. Render free 15 daq. harakatsizlikdan keyin uxlaydi — birinchi so'rov 30–60 s, ilova endi 60 s kutadi va qayta urinadi |
| Deploy'da `failed to read dockerfile` | Root Directory bo'sh bo'lsa ildiz `Dockerfile` ishlatiladi (repo'da bor). Root Directory = `backend` qilsangiz, Dockerfile Path = `./Dockerfile` |
| Ilova serverga ulanmaydi | Server URL to'g'rimi? Render uxlagan bo'lsa 30–60 s kuting |
| `GROQ_API_KEY sozlanmagan` | Backend Environment'ga kalit qo'shib, qayta deploy qiling |
| `model ... does not exist or you do not have access to it` (404) | Groq modelni o'chirgan. Kod endi default `openai/gpt-oss-120b` ishlatadi va o'chirilgan modelda avtomatik zaxira modelga o'tadi. Baribir chiqsa: Render → Environment → `GROQ_MODEL` = `openai/gpt-oss-120b` → qayta deploy |
| `Buyruqdan aniq vaqt oralig'i aniqlanmadi` | Buyruqni aniqroq yozing: `03:20 dan 04:30 gacha` |
| Yuklashda timeout / xotira xatosi | Render bepul tarif disk va RAM'i cheklangan — kichikroq video yoki pullik tarif |
| APK artifact topilmadi | Actions logida `assembleDebug` xatosini ko'ring; `android/` papkasi commit qilingan bo'lsin |
| Release APK kerak | `android/app/build.gradle` da `signingConfigs` qo'shib, keystore bilan `assembleRelease` qiling |

## 5. Eslatmalar

- `backend/uploads/` va `backend/outputs/` vaqtinchalik, `.gitignore`da.
- API'da autentifikatsiya yo'q — shaxsiy foydalanish uchun. Ommaviy foydalanish uchun
  API kalit, navbat (queue) va fayl saqlashni S3/R2 ga chiqarish tavsiya etiladi.
- Debug APK o'rnatish uchun qulay; Play Store uchun release imzo (keystore) kerak.
