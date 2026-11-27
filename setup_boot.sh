#!/data/data/com.termux/files/usr/bin/bash

BOT_DIR="$HOME/bot-yt"
ENV_FILE="$BOT_DIR/.env"
BOOT_DIR="$HOME/.termux/boot"
BOOT_SCRIPT="$BOOT_DIR/start-bot.sh"

echo "⚙️ Menyiapkan konfigurasi Auto-Run Termux:Boot..."

# 1. Pastikan file .env ada
if [ ! -f "$ENV_FILE" ]; then
    echo "❌ File $ENV_FILE tidak ditemukan!"
    echo "Buat dulu file .env berisi BOT_TOKEN, ADMIN_ID, TG_API_ID, dan TG_API_HASH."
    exit 1
fi

# 2. Baca TG_API_ID dan TG_API_HASH dari .env (bersihkan spasi/tanda kutip/CRLF)
TG_API_ID=$(grep -E '^TG_API_ID=' "$ENV_FILE" | head -n1 | cut -d'=' -f2- | tr -d '"\r'\'' ')
TG_API_HASH=$(grep -E '^TG_API_HASH=' "$ENV_FILE" | head -n1 | cut -d'=' -f2- | tr -d '"\r'\'' ')

if [ -z "$TG_API_ID" ] || [ -z "$TG_API_HASH" ]; then
    echo "❌ TG_API_ID atau TG_API_HASH belum diisi di dalam $ENV_FILE!"
    echo "Tambahkan baris berikut ke $ENV_FILE:"
    echo "TG_API_ID=12345678"
    echo "TG_API_HASH=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
    exit 1
fi

# 3. Cari lokasi binary telegram-bot-api
API_BIN=$(command -v telegram-bot-api || find "$HOME" "$PREFIX" -name "telegram-bot-api" -type f 2>/dev/null | head -n1)
if [ -z "$API_BIN" ]; then
    echo "⚠️ Binary telegram-bot-api tidak ditemukan otomatis, menggunakan default 'telegram-bot-api'."
    API_BIN="telegram-bot-api"
fi

# 4. Buat folder & tulis skrip Termux:Boot
mkdir -p "$BOOT_DIR"

cat <<EOF > "$BOOT_SCRIPT"
#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
sleep 15

# Hentikan sesi lama jika ada agar tidak bentrok (Error 409)
tmux kill-session -t server 2>/dev/null
tmux kill-session -t ytbot 2>/dev/null
tmux kill-session -t monitor 2>/dev/null

# 1. Jalankan Local Bot API Server (port 8081)
tmux new-session -d -s server "cd \$HOME && $API_BIN --api-id=$TG_API_ID --api-hash=$TG_API_HASH --local"

# Tunggu server lokal siap
sleep 5

# 2. Jalankan Bot Utama (YouTube Downloader & Auto-Uploader)
tmux new-session -d -s ytbot "cd \$HOME/bot-yt && while true; do python bot_yt.py; echo 'Bot berhenti, restart 3 detik...'; sleep 3; done"

# 3. Jalankan Bot Monitoring (jika file ~/monitor-cip/monitor.py tersedia)
if [ -f "\$HOME/monitor-cip/monitor.py" ]; then
    tmux new-session -d -s monitor "cd \$HOME/monitor-cip && while true; do python monitor.py; echo 'Monitor berhenti, restart 3 detik...'; sleep 3; done"
fi
EOF

chmod +x "$BOOT_SCRIPT"

echo "✅ Skrip berhasil dibuat di: $BOOT_SCRIPT"
echo ""
echo "📌 Langkah selanjutnya:"
echo "1. Pastikan aplikasi Termux:Boot sudah terpasang dan dibuka minimal 1 kali."
echo "2. Uji coba sekarang tanpa restart dengan perintah:"
echo "   bash ~/.termux/boot/start-bot.sh && tmux ls"
