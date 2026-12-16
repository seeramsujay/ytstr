<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/banner.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/banner.svg">
  <img alt="ytstr banner" src="assets/banner.svg" width="100%">
</picture>

<br/><br/>

[![GitHub Release](https://img.shields.io/github/v/release/seeramsujay/ytstr?style=flat-square&color=00f5d4)](https://github.com/seeramsujay/ytstr/releases)
[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-blue.svg?style=flat-square)](LICENSE)
[![Python: >=3.10](https://img.shields.io/badge/Python->=3.10-3776ab.svg?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![Backend: mpv](https://img.shields.io/badge/Engine-Direct%20MPV-800080?style=flat-square)](https://mpv.io)
[![Installer: One-Line](https://img.shields.io/badge/Install-1--Liner-orange?style=flat-square)](https://github.com/seeramsujay/ytstr#installation)

**A fast, lightweight YouTube and YouTube Music player for the terminal, with automatic DJ mixing.**

[Installation](#-installation) • [Key Features](#-key-features) • [Interactive TUI](#-interactive-tui) • [Keybindings](#-keybindings) • [Memory](#-memory-use) • [Releases](https://github.com/seeramsujay/ytstr/releases)

</div>

---

## ✨ Overview

`ytstr` delivers an uncompromising audio experience right from your **macOS or Linux** terminal:
- **Light on resources**: audio is played by mpv straight from the source and never passes through Python. See [memory use](#-memory-use).
- **Interactive Curses TUI**: Effortlessly browse personalized YouTube Music feeds, library playlists, liked songs, live continuous radio queues, and search directly inside a rich terminal interface.
- **1-Click Browser Authentication**: Seamlessly authenticates with your active YouTube Music account from **Zen Browser**, **Firefox**, **Chrome**, **Brave**, **LibreWolf**, or **Edge**—no manual cookie exports or header pasting required.
- **Auto-DJ**: compares loudness, bass and treble where two tracks meet, and picks one of 8 transitions to suit (bass swap, filter wash, tape stop, rise, melt and more).

---

## ⚡ Installation

### 1. One-Line Script (Recommended)
Needs `mpv` and `ffmpeg`, and [Deno](https://deno.com) or Node.js for full YouTube support. Sets up the environment with `uv`, adds `ytstr` to `~/.local/bin/`, and puts that on your `$PATH`:

```bash
curl -fsSL https://raw.githubusercontent.com/seeramsujay/ytstr/master/install.sh | bash
```

### 2. Standalone Binary (no Python needed)
Has the same requirements. Download from the [Latest Release](https://github.com/seeramsujay/ytstr/releases):

```bash
curl -L -o ytstr https://github.com/seeramsujay/ytstr/releases/latest/download/ytstr
chmod +x ytstr
mv ytstr ~/.local/bin/
```

### 3. Build from Source
```bash
git clone https://github.com/seeramsujay/ytstr.git
cd ytstr
uv sync
./ytstr.py
```

To compile your own standalone single-file binary:
```bash
./build.sh
```

---

## 🔑 1-Click Browser Authentication

Connect your YouTube Music library and personal recommendations with a single command:

```bash
# Auto-detects session from Zen, Firefox, Chrome, Brave, Edge, etc.
ytstr --login

# Or target your browser profile directly:
ytstr --login zen
ytstr --login chrome
```

---

## 🖥️ Interactive TUI

Launch the full interactive terminal player:

```bash
ytstr
```

<div align="center">
  <img alt="ytstr TUI preview" src="assets/banner.svg" width="90%">
</div>

### 🎛️ Keybindings

| Key | Action | Description |
| :---: | :--- | :--- |
| <kbd>1</kbd> – <kbd>6</kbd> / <kbd>Tab</kbd> | **Switch Tab** | Switch: Recommended, Playlists, Liked Songs, Radio Queue, Search, Account |
| <kbd>↑</kbd> / <kbd>↓</kbd> or <kbd>k</kbd> / <kbd>j</kbd> | **Navigate** | Move cursor up / down through track or playlist lists |
| <kbd>Enter</kbd> | **Play / Open** | Start track & spawn infinite radio / Drill into playlist |
| <kbd>Backspace</kbd> / <kbd>Esc</kbd> | **Back** | Exit playlist drilldown back to playlist list |
| <kbd>Shift</kbd> + <kbd>P</kbd> | **Play Playlist** | Play the whole selected playlist; inside one, play on from the selected track |
| <kbd>Space</kbd> | **Play / Pause** | Toggle playback pause / resume |
| <kbd>←</kbd> / <kbd>→</kbd> or <kbd>h</kbd> / <kbd>l</kbd> | **Seek (5s)** | Fast-forward or rewind current track by 5 seconds (MPV style) |
| <kbd>[</kbd> / <kbd>]</kbd> | **Seek (30s)** | Fast-forward or rewind current track by 30 seconds |
| <kbd>&gt;</kbd> or <kbd>.</kbd> / <kbd>n</kbd> | **Next Track** | Advance to next track in radio queue |
| <kbd>&lt;</kbd> or <kbd>,</kbd> / <kbd>p</kbd> | **Previous Track** | Skip back to previous track |
| <kbd>d</kbd> or <kbd>Delete</kbd> | **Discard Track** | Drop upcoming song from radio queue (or highlighted song in Queue tab) |
| <kbd>u</kbd> | **Queue View** | Jump directly to live Radio Queue tab |
| <kbd>9</kbd> / <kbd>0</kbd> or <kbd>-</kbd> / <kbd>+</kbd> | **Volume** | Step volume down / up by 5% |
| <kbd>/</kbd> | **Search** | Open instant search prompt across YouTube Music catalog |
| <kbd>r</kbd> | **Start Radio** | Force seed a brand new radio station from highlighted track |
| <kbd>m</kbd> | **Cycle Mode** | Direct → Light Mix → Stream → Auto-DJ |
| <kbd>s</kbd> | **Save** | Save the selected track to `~/Music` |
| <kbd>x</kbd> | **Stop** | Stop playback |
| <kbd>?</kbd> | **Help** | Show all keys |
| **Media Keys** | **Hardware Controls** | Play/Pause, Next, Previous (Linux, with the `media-keys` extra; `YTSTR_MEDIA_KEYS=0` disables) |
| <kbd>q</kbd> | **Quit** | Cleanly terminate playback and exit |

---

## 📊 Memory Use

Resident memory while playing, measured on Linux (Python 3.12, mpv 0.37):

| Process | Before | Now |
| :--- | :---: | :---: |
| ytstr, interactive | 98 MB | **50 MB** |
| ytstr, command line | – | **20 MB** |
| mpv | 59 MB | 61–72 MB |

Looking up a track also runs yt-dlp for a second or two (about 60 MB), all of
which is released when it exits.

Downloaded tracks are kept in `~/.cache/ytstr`. Beyond 200 MB, the oldest are
removed first, except for the current track and the two after it. Set
`YTSTR_CACHE_MB` to change the limit. With `--stream`, only tracks you save are
written to disk.

---

## 💻 CLI Usage

Prefer a command-line one-liner without launching the TUI? `ytstr` provides a fast CLI:

```bash
# Play search results without mixing (lightest on CPU)
ytstr "synthwave chill mix" --no-mix

# Direct HTTPS stream with zero disk writes
ytstr "lofi hip hop radio" --stream

# Auto-DJ mode (the default)
ytstr "https://www.youtube.com/playlist?list=PL4fGSI1pDJn5kI81J1fYWK5eZRl1zJ5kM"

# Fast equal-power crossfade (Light Mix)
ytstr "cyberpunk 2077 ambient" --light-mix

# Save tracks while playing
ytstr "chill hop essentials" --save ~/Music/ytstr

# List or manage saved playlist shortcuts
ytstr --list
ytstr --add "Focus Beats" "https://www.youtube.com/playlist?list=..."
ytstr --remove 1
```

---

## 🏗️ Architecture

```
src/ytstr/
├── cli.py              # Command-line options
├── playback/
│   ├── player.py       # The queue, prefetching and mixing; used by both interfaces
│   └── mpv.py          # Runs and talks to mpv
├── media/
│   ├── ytdlp.py        # Runs yt-dlp to find, stream and download tracks
│   └── cache.py        # Size-bounded cache on disk
├── audio/
│   ├── analysis.py     # Picks a transition
│   └── mix.py          # Renders it with ffmpeg
├── ui/                 # Interactive (tui.py) and plain (console.py) interfaces
└── ytm/                # YouTube Music login and browsing
```

mpv plays every track from its original file or URL. To mix two tracks, ffmpeg
renders only the few seconds where they overlap, and mpv is told to play: first
track up to that point, then the rendered overlap, then the rest of the second.

### Development

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

---

## 🤝 Contributing & License

Contributions, bug reports, and suggestions are welcome! Feel free to open an issue or pull request.

Distributed under the [GNU General Public License v3.0 or later](LICENSE).
