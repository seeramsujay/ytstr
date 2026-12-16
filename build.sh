#!/usr/bin/env bash
# Build a standalone executable at ./ytstr
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

uv run --with pyinstaller pyinstaller --noconfirm --onefile --name ytstr \
    --paths src \
    --collect-all ytmusicapi \
    --collect-all yt_dlp \
    --collect-all yt_dlp_ejs \
    src/ytstr/__main__.py

install -m 755 dist/ytstr ./ytstr
echo "Built $(pwd)/ytstr ($(du -h ./ytstr | cut -f1))"
