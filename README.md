# 🤖 YouTube Downloader, Auto-Editor & Multi-Channel Uploader Bot

Bot Telegram berbasis Python untuk berjalan 24/7 di **VPS Linux / Termux** menggunakan **Local Bot API Server** (`localhost:8081`) dengan dukungan unggah dan unduh file hingga **2 GB**.

## ✨ Fitur Utama
- **Multi-Channel YouTube & Upload Sekaligus:** Hubungkan beberapa channel atau *Brand Account* lewat `/addchannel` (kompatibel dengan Safari iPhone & Chrome Android) tanpa memindahkan file token secara manual. Pada menu upload, admin bisa memilih **1 atau lebih channel target sekaligus**—bot mengunduh sumber 1x, memakai *render cache* FFmpeg per kombinasi aset/mode (`raw` / `overlay` / `full`), menerapkan template deskripsi & komentar per channel, dan mengisolasi kegagalan tiap channel.
- **Manajemen Multi-OAuth (`/0auth`):** Kelola banyak kredensial `client_secret_*.json` (kirim file JSON langsung lewat chat bot) lengkap dengan batas jumlah channel per OAuth.
- **Routing Proxy per Channel & OAuth (`/proxy`):** Atur proxy HTTP/HTTPS/SOCKS5 secara khusus per channel atau mewarisi proxy OAuth untuk unduhan `yt-dlp` dan upload YouTube Data API.
- **Auto-Edit Video 16:9 (`FFmpeg`) + Preview 1 Frame:** Gabungkan *Intro*, *Video Utama + Overlay PNG transparan*, dan *Outro* otomatis ke format 720p 30fps (audio intro/outro maks. 70% + *fade*), lalu kirim pratinjau 1 frame dari tengah video utama untuk konfirmasi sebelum diunggah.
- **Upload Video Mentahan hingga 2 GB:** Kirim langsung file video mentahan ke chat bot (atau ambil dari link YouTube) untuk di-auto-edit dan diunggah ke YouTube.
- **Parser `SEO.txt` & Preset Gaming:** Otomatis membaca format `JUDUL / DESKRIPSI / TAG` dari file `.txt` maupun teks tempel, dilengkapi preset kategori *Gaming* (*Higgs Games Island*).
- **Kelola Aset per Channel (`/aset`):** Atur `intro.mp4`, `outro.mp4`, dan `overlay.png` secara terpisah untuk masing-masing channel langsung dari Telegram.
- **Kelola & Buat Podcast (`/podcast`):** Lihat daftar Podcast/Playlist channel atau buat Podcast baru lengkap dengan *auto-crop* cover rasio **1:1** (`1000x1000`).
- **Pantau Jadwal Tayang & Smart Schedule (`/jadwal`, `/setjam`):** Tampilkan daftar video terjadwal YouTube (zona waktu **WIB**) beserta antrean render/upload lokal & komentar tertahan (bisa edit/hapus antrean), serta atur slot jam tayang inline lewat `/setjam`.
- **Pemisahan Akses (Admin, Auto-Upload User & Teman):** Teman mendapat menu *Downloader* lewat persetujuan 1 klik (`bot_config.json`), dan admin dapat memberikan atau mencabut izin **Auto-Upload** untuk user tertentu (`/accupload` / `/cabutupload`).
- **Kompatibilitas Video iPhone:** Pengunduh memprioritaskan MP4/H.264/AAC. Video yang sudah sesuai dikirim tanpa re-encode; FFmpeg hanya mengonversi sumber yang tidak kompatibel (misalnya AV1/VP9) ke H.264 (`yuv420p`) dan AAC agar lebih kompatibel saat disimpan ke galeri iOS.
- **Backup, Auto-Backup & Pemeliharaan Jarak Jauh:** Backup manual (`/backup`), restore aman dari `.zip` (`/restore`), auto-backup mingguan (`/autobackup`), update kode dari GitHub (`/update_bot`), update `yt-dlp` (`/update_ytdlp`), cek penyimpanan (`/status`), dan restart (`/restart`) langsung dari Telegram.

---

## 🛠️ 1. Instalasi Awal

Jalankan perintah berikut saat menyiapkan perangkat/server baru (contoh di Termux):

```bash
pkg update && pkg upgrade -y
pkg install -y python ffmpeg nodejs tmux git nano
```

Clone repository dan instal dependensi Python:

```bash
cd ~
git clone https://github.com/zeen-project/bot-yt.git
cd ~/bot-yt
pip install -r requirements.txt
```

*(Pastikan `telegram-bot-api` sudah terpasang dan berjalan pada port `8081` untuk Local Bot API Server.)*

---

## 🔐 2. Konfigurasi File Lokal (Jangan Diunggah ke GitHub)

Buat file `.env` di dalam folder `~/bot-yt`:

```bash
nano ~/bot-yt/.env
```

Isi dengan format berikut (dapatkan `TG_API_ID` & `TG_API_HASH` dari [my.telegram.org](https://my.telegram.org)):

```env
BOT_TOKEN=123456789:AAxxxxxxxxxxxxxxxxxxxxxxxxxxxx
ADMIN_ID=123456789
TG_API_ID=12345678
TG_API_HASH=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

### Struktur File & Folder Lokal
File berikut dikecualikan lewat `.gitignore` dan tersimpan lokal di `~/bot-yt`:
- `client_secret.json` & `client_secret_*.json` — Kredensial OAuth Google Cloud Console (*OAuth Consent Screen* disarankan berstatus **Published / In Production** agar token login tidak kedaluwarsa tiap 7 hari; bisa ditambah lewat `/0auth`).
- `tokens/<channel_id>.json` & `channels.json` — Token OAuth dan metadata multi-channel (otomatis dibuat lewat `/addchannel`).
- `assets/<channel_id>/` — Menyimpan `intro.mp4`, `outro.mp4`, dan `overlay.png` per channel (diatur lewat `/aset`).
- `bot_config.json` — Konfigurasi daftar teman, izin auto-upload, template deskripsi/komentar, proxy per channel/OAuth, slot jam tayang, dan pengaturan auto-backup.
- `pending_comments.json` & `quota_usage.json` — Antrean komentar tertunda dan catatan estimasi kuota API harian.

---

## 🚀 3. Setup Auto-Run Saat Restart (Termux:Boot)

1. Pasang aplikasi **Termux:Boot** dari sumber yang sama dengan aplikasi Termux utama (sama-sama F-Droid atau sama-sama GitHub Releases).
2. Buka aplikasi **Termux:Boot** minimal **1 kali** untuk mendaftarkan izin *boot* Android.
3. Jalankan skrip setup otomatis di Termux:

```bash
cd ~/bot-yt
bash setup_boot.sh
```

4. Uji coba langsung tanpa restart perangkat:

```bash
bash ~/.termux/boot/start-bot.sh && tmux ls
```

Jika muncul sesi `server` dan `ytbot` (serta `monitor` bila aktif), maka seluruh layanan sudah berjalan dan akan menyala otomatis setiap kali perangkat di-restart. *(Pada VPS Linux dengan systemd, gunakan unit service `bot-yt.service` dan `telegram-bot-api.service`.)*

---

## 💻 4. Contekan Perintah `tmux`

| Kebutuhan | Perintah |
| :--- | :--- |
| Lihat semua sesi aktif | `tmux ls` |
| Masuk ke log bot utama | `tmux attach -t ytbot` |
| Masuk ke log Local Bot API | `tmux attach -t server` |
| Keluar dari `tmux` tanpa mematikan bot | Tekan **`CTRL + B`** lalu **`D`** |
| Jalankan ulang semua layanan | `bash ~/.termux/boot/start-bot.sh` |

---

## 📋 5. Daftar Perintah Bot

### Untuk Semua Pengguna (Teman)
- `/start` atau `/help` — Memulai bot, melihat panduan, & meminta persetujuan akses Downloader.

### Untuk Admin & User Berizin Auto-Upload (`/accupload`)
- `/addchannel` — Tambah channel YouTube / Brand Account baru via login OAuth browser HP.

### Khusus Admin

#### Channel, OAuth & Proxy
- `/channel` — Lihat daftar channel terhubung, atur channel default, refresh nama, atau hapus channel.
- `/0auth` — Kelola beberapa kredensial OAuth (`client_secret_*.json`) & pantau batas channel per OAuth.
- `/proxy` — Atur proxy IP (HTTP/HTTPS/SOCKS5) per channel atau warisi proxy dari OAuth-nya.

#### Aset, Podcast, Template & Komentar
- `/aset` — Kelola `intro.mp4`, `outro.mp4`, dan `overlay.png` per channel.
- `/podcast` — Lihat daftar Podcast/Playlist atau buat Podcast baru (auto-crop cover 1:1).
- `/setdeskripsi` — Atur template deskripsi otomatis (Global atau Per Channel, mendukung `{JUDUL}`, `{CHANNEL}`, `{TANGGAL}`).
- `/setkomen` — Atur template auto-komen (Global atau Per Channel).
- `/komen` — Kirim komentar manual ke video YouTube.

#### Jadwal & Pemantauan
- `/jadwal` — Pantau jadwal tayang YouTube (**WIB**), antrean render/upload lokal, dan kelola komentar tertahan.
- `/setjam [HH:MM, ...]` — Lihat atau atur slot jam tayang inline & *Smart Schedule* (WIB), misal `/setjam 12:00, 19:00`.
- `/status` — Cek sisa penyimpanan, estimasi kuota API harian, antrean aktif, jumlah channel, dan status Local Bot API.

#### Backup & Restore
- `/backup` — Unduh arsip `.zip` konfigurasi, token, dan aset bot ke Telegram.
- `/restore` — Kirim `restore.zip`, tinjau daftar file, lalu ketik `/restore confirm` untuk memulihkan; file lain tidak dihapus dan `.env` diabaikan.
- `/autobackup [on|off|now]` — Cek status, aktif/nonaktifkan auto-backup mingguan (tiap 7 hari ke chat Admin), atau jalankan backup sekarang.

#### Manajemen Akses Pengguna
- `/listuser` — Lihat daftar teman terdaftar & status izin aksesnya.
- `/tambahuser <ID>` — Tambah akses *Downloader* untuk user lewat Telegram ID.
- `/hapususer <ID>` — Cabut akses user dari bot.
- `/accupload <ID>` — Beri izin fitur *Auto-Upload* YouTube ke user tertentu.
- `/cabutupload <ID>` — Cabut izin *Auto-Upload* user (user tetap dapat memakai *Downloader*).

#### Pemeliharaan & Reset
- `/update_bot` — Tarik kode terbaru dari GitHub (`origin/main`) & restart bot otomatis.
- `/update_ytdlp` — Perbarui `yt-dlp` dan `yt-dlp-ejs` langsung dari Telegram.
- `/restart` — Mulai ulang proses `bot_yt.py`.
- `/reset` | `/bersihkan` — Bersihkan folder sementara (`dl_*`, `raw_*`, `pod_*`) dan sesi aktif (`/reset all` untuk reset template & kategori).
- `/batal` — Batalkan proses input yang sedang berjalan.

---

## 🩺 6. Troubleshooting Cepat

- **`Connection refused` pada `localhost:8081`:** Local Bot API Server belum menyala. Jalankan ulang `bash ~/.termux/boot/start-bot.sh` (atau `sudo systemctl restart telegram-bot-api` di VPS).
- **`Error code: 409 Conflict`:** Ada proses `bot_yt.py` ganda yang memakai token sama. Jalankan `pkill -9 -f bot_yt.py` lalu nyalakan ulang layanan bot.
- **`Sign in to confirm your age` / `confirm you're not a bot`:** Pastikan profil Firefox di server sudah login YouTube dan tidak terkunci, atau atur proxy channel lewat `/proxy`.
- **Kuota Upload Harian (`quotaExceeded`):** 1 proyek Google Cloud Console memiliki kuota 10.000 unit/hari (±5 upload lengkap per hari) dan otomatis reset pukul 00:00 PT (~14:00 WIB). Gunakan `/0auth` untuk membagi channel ke beberapa proyek OAuth.
