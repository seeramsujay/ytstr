"""Entry point for ``python -m ytstr`` and for the standalone executable."""

import os
import sys


def main() -> int:
    if getattr(sys, "frozen", False):
        # PyInstaller points LD_LIBRARY_PATH at its bundle. Undo that, or mpv and
        # ffmpeg would load the bundled libraries instead of the system's.
        original = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
        os.environ.pop("LD_LIBRARY_PATH", None)
        if original:
            os.environ["LD_LIBRARY_PATH"] = original

    # The standalone executable has no separate Python to run yt-dlp with, so it
    # runs itself. Must match media.ytdlp.WORKER_FLAG, not imported to stay light.
    if sys.argv[1:2] == ["--internal-yt-dlp"]:
        import yt_dlp

        return yt_dlp.main(sys.argv[2:])
    from ytstr.cli import main as cli_main

    return cli_main()


if __name__ == "__main__":
    sys.exit(main())
