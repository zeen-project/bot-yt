# Telegram YouTube Downloader Bot (Local Bot API 2GB)

Bot Telegram pengunduh video & audio YouTube untuk dijalankan di Termux (Redfinger) dengan dukungan pengiriman file hingga **2 GB**, pilihan resolusi, ekstraksi metadata `.txt`, thumbnail HD, serta dukungan `cookies.txt`.

## 1. Instalasi Paket & Build Local Bot API di Termux
Jalankan perintah berikut satu per satu di Termux:

```bash
pkg update && pkg upgrade -y
pkg install python ffmpeg git cmake gperf openssl clang make tmux -y

git clone --recursive [https://github.com/tdlib/telegram-bot-api.git](https://github.com/tdlib/telegram-bot-api.git)
cd telegram-bot-api
mkdir build && cd build
cmake -DCMAKE_BUILD_TYPE=Release ..
cmake --build . --target install -j4
cd ~
