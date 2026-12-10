"""Command-line routing."""

from pathlib import Path
from unittest.mock import patch

import pytest

from ytstr.cli import main
from ytstr.core import playlist
from ytstr.core.types import PlaybackMode
from ytstr.playback.mpv import MpvError


@pytest.fixture(autouse=True)
def saved(tmp_path, monkeypatch):
    path = tmp_path / "config" / "playlists"
    monkeypatch.setattr(playlist, "PLAYLIST_FILE", path)
    return path


@pytest.fixture
def play():
    with patch("ytstr.ui.console.play", return_value=0) as mock:
        yield mock


@pytest.fixture
def tui():
    with patch("ytstr.ui.tui.run", return_value=0) as mock:
        yield mock


@pytest.mark.parametrize("flag", ["--version", "--help"])
def test_version_and_help(flag, capsys):
    with pytest.raises(SystemExit) as e:
        main([flag])
    assert e.value.code == 0
    assert "ytstr" in capsys.readouterr().out


def test_playlists_round_trip(capsys, play):
    assert main(["--list"]) == 0
    assert "No saved playlists" in capsys.readouterr().out
    assert main(["--add", "Lo|fi", "https://example.com/1"]) == 0
    assert main(["--add", "Rock", "https://example.com/2"]) == 0
    main(["--list"])
    out = capsys.readouterr().out
    assert "Lo/fi (https://example.com/1)" in out
    assert main(["2"]) == 0
    assert play.call_args.args[0] == "https://example.com/2"
    assert main(["--remove", "1"]) == 0
    assert [p["name"] for p in playlist.parse_playlists()] == ["Rock"]


@pytest.mark.parametrize("number", ["0", "-1", "9"])
def test_removing_a_nonexistent_playlist_is_an_error(number, tui):
    assert main([f"--remove={number}"]) == 1
    assert not tui.called


def test_playing_a_nonexistent_playlist_is_an_error(play):
    assert main(["3"]) == 1
    assert not play.called


@pytest.mark.parametrize(
    ("flags", "mode"),
    [
        ([], PlaybackMode.AUTO_DJ),
        (["--no-mix"], PlaybackMode.NO_MIX),
        (["--light-mix"], PlaybackMode.LIGHT_MIX),
        (["--stream"], PlaybackMode.STREAM),
    ],
)
def test_modes(flags, mode, play):
    main(["query", *flags])
    assert play.call_args.args == ("query", mode)
    assert play.call_args.kwargs == {"shuffle": True, "save_dir": None, "ipc_socket": None}


def test_playback_options(play):
    main(["query", "--no-shuffle", "--save", "~/x", "--ipc-socket", "/tmp/s"])
    assert play.call_args.kwargs == {"shuffle": False, "save_dir": Path.home() / "x", "ipc_socket": "/tmp/s"}


def test_tui_is_the_default(tui):
    main([])
    tui.assert_called_once_with(PlaybackMode.NO_MIX)
    main(["--tui", "--stream"])
    tui.assert_called_with(PlaybackMode.STREAM)


def test_missing_mpv_is_explained(play, capsys):
    play.side_effect = MpvError("mpv is not installed")
    assert main(["query"]) == 1
    assert "mpv is not installed" in capsys.readouterr().err


def test_unwritable_playlists_are_explained(saved, capsys):
    saved.parent.write_text("a file where the directory should be")
    assert main(["--add", "x", "https://example.com"]) == 1
    assert "Saved playlists" in capsys.readouterr().err
