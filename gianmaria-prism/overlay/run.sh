#!/bin/sh
# Avvio di Prism Web: al primo avvio (e a ogni nuova versione) compila il motore di Prism
# dal sorgente ufficiale, poi lo avvia. ffmpeg è installato; yt-dlp non viene mai scaricato.
set -e
PRISM_TAG="v1.4.2"
BIN_DIR=/data/bin
MARK="$PRISM_TAG+$(cat /overlay/VERSION)"

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends ffmpeg ca-certificates cmake clang pkg-config git >/dev/null

mkdir -p "$BIN_DIR" /downloads
if [ ! -x "$BIN_DIR/prism-web" ] || [ "$(cat "$BIN_DIR/.built" 2>/dev/null)" != "$MARK" ]; then
  echo "Prima compilazione di Prism ($MARK): può richiedere molto tempo..."
  rm -rf /tmp/src /tmp/target
  git clone --depth 1 --branch "$PRISM_TAG" https://github.com/FortoGraphy/prism-download-manager /tmp/src
  cp -r /overlay/prism-web /tmp/src/crates/prism-web
  cd /tmp/src
  sed -i 's|  "crates/prism-send",|  "crates/prism-send",\n  "crates/prism-web",|' Cargo.toml
  CARGO_TARGET_DIR=/tmp/target CARGO_BUILD_JOBS=2 cargo build --release -p prism-web
  cp /tmp/target/release/prism-web "$BIN_DIR/prism-web.new"
  mv "$BIN_DIR/prism-web.new" "$BIN_DIR/prism-web"
  echo "$MARK" > "$BIN_DIR/.built"
  rm -rf /tmp/src /tmp/target
  echo "Compilazione completata."
fi

chown -R 1000:1000 /data
export PRISM_DATA_DIR=/data/prism PRISM_DOWNLOAD_DIR=/downloads HOME=/data PORT=8080
exec setpriv --reuid=1000 --regid=1000 --clear-groups "$BIN_DIR/prism-web"
