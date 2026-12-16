"""Saved playlists."""

import pytest

from ytstr.core import playlist


@pytest.fixture(autouse=True)
def path(tmp_path, monkeypatch):
    path = tmp_path / "playlists"
    monkeypatch.setattr(playlist, "PLAYLIST_FILE", path)
    return path


def test_malformed_lines_are_ignored(path):
    path.write_text("Good|https://x\n\nno separator\n|no name\nno url|\n")
    assert playlist.parse_playlists() == [{"name": "Good", "url": "https://x"}]


def test_a_failed_save_keeps_the_old_file(path):
    playlist.add_playlist("A", "https://a")
    with pytest.raises(KeyError):
        playlist.save_playlists([{"name": "B", "url": "https://b"}, {}])
    assert [p["name"] for p in playlist.parse_playlists()] == ["A"]
    assert list(path.parent.iterdir()) == [path]


def test_remove_out_of_range():
    assert playlist.remove_playlist(0) is None
