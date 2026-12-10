"""Entry point for ``python -m ytstr`` and for the standalone executable."""

import sys


def main() -> int:
    # The standalone executable has no separate Python to run yt-dlp with, so it
    # runs itself. Must match media.ytdlp.WORKER_FLAG, not imported to stay light.
    if sys.argv[1:2] == ["--internal-yt-dlp"]:
        import yt_dlp

        return yt_dlp.main(sys.argv[2:])
    from ytstr.cli import main as cli_main

    return cli_main()


if __name__ == "__main__":
    sys.exit(main())
