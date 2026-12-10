"""YouTube Music login and response parsing."""

import json
import stat
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ytstr.core.types import Playlist, Track
from ytstr.ytm.auth import AuthManager
from ytstr.ytm.client import YouTubeMusicClient, YouTubeMusicError, parse_track


@pytest.fixture
def auth(tmp_path):
    return AuthManager(tmp_path / "config" / "auth.json")


@pytest.fixture
def client(auth):
    client = YouTubeMusicClient(auth)
    client._ytm = MagicMock()
    return client


def log_in(auth):
    auth._write({"cookie": "SAPISID=1"})


def cookie(name, value, domain=".youtube.com"):
    return SimpleNamespace(name=name, value=value, domain=domain)


def import_cookies(auth, cookies):
    with patch("yt_dlp.cookies.extract_cookies_from_browser", return_value=cookies):
        return auth.import_cookies_from_browser("chrome")


def test_login_lifecycle(auth):
    assert not auth.is_authenticated()
    assert auth.get_auth_filepath() is None
    log_in(auth)
    assert auth.is_authenticated()
    assert auth.get_auth_filepath() == str(auth.auth_path)
    auth.logout()
    auth.logout()
    assert not auth.is_authenticated()


def test_login_file_is_private(auth):
    """It holds session cookies, which are as good as a password."""
    auth.auth_path.parent.mkdir()
    auth.auth_path.write_text("{}")  # as left world-readable by earlier versions
    auth.auth_path.chmod(0o644)
    ok, _ = import_cookies(auth, [cookie("SAPISID", "x")])
    assert ok
    assert stat.S_IMODE(auth.auth_path.stat().st_mode) == 0o600


def test_login_prefers_youtube_cookies_and_drops_unrelated_ones(auth):
    import_cookies(
        auth, [cookie("SID", "yt"), cookie("SID", "google", ".google.com"), cookie("SAPISID", "a"), cookie("junk", "z")]
    )
    saved = json.loads(auth.auth_path.read_text())["cookie"]
    assert "SID=yt" in saved
    assert "google" not in saved
    assert "junk" not in saved


def test_login_without_a_session_fails(auth):
    ok, message = import_cookies(auth, [cookie("PREF", "x")])
    assert not ok
    assert "Chrome" in message


@pytest.mark.parametrize("content", ["", "not json", "[]", "{}", '{"cookie": null}'])
def test_damaged_login_file_counts_as_logged_out(auth, content):
    auth.auth_path.parent.mkdir()
    auth.auth_path.write_text(content)
    assert not auth.is_authenticated()


def test_parse_track():
    raw = {"videoId": "abc", "title": "Starboy", "artists": [{"name": "The Weeknd"}, {"name": "Daft Punk"}]}
    assert parse_track(raw | {"duration_seconds": 230}) == Track("abc", "Starboy", "The Weeknd, Daft Punk", 230.0)
    assert parse_track(raw | {"duration": "1:02:03"}).duration_sec == 3723
    assert parse_track(raw | {"length": "3:50"}).duration_sec == 230  # as in radio responses


@pytest.mark.parametrize(
    "raw",
    [
        {"videoId": "x"},
        {"videoId": "x", "title": None, "artists": None, "duration": "??"},
        {"videoId": "x", "artists": [{}, {"name": None}], "duration_seconds": "bad"},
    ],
)
def test_parse_track_tolerates_missing_fields(raw):
    assert parse_track(raw) == Track("x")


def test_parse_track_rejects_non_tracks():
    assert parse_track({"title": "An album"}) is None


def test_home(client, auth):
    log_in(auth)
    client._ytm.get_home.return_value = [
        {"title": "Quick picks", "contents": [{"videoId": "v"}, None, {"playlistId": "PL", "title": "P"}]},
        {"title": "Today's Biggest Hits", "contents": [{"videoId": "v"}]},
        {"title": "Artists", "contents": [{"browseId": "UC123", "title": "Someone"}]},
        {"title": "Albums for you", "contents": [{"browseId": "MPREb_1", "title": "LP"}]},
    ]
    sections = client.home()
    assert [s.title for s in sections] == ["Quick picks", "Albums for you"]
    assert sections[0].items == [Track("v"), Playlist("PL", "P")]
    assert sections[1].items == [Playlist("MPREb_1", "LP")]


def test_albums_are_fetched_as_albums(client):
    client._ytm.get_album.return_value = {"tracks": [{"videoId": "v"}]}
    assert client.playlist_tracks("MPREb_1") == [Track("v")]


def test_library_is_empty_when_logged_out(client):
    assert client.playlists() == client.liked() == []
    assert not client._ytm.mock_calls


def test_failures_are_not_disguised_as_empty_results(client):
    client._ytm.search.side_effect = OSError("no network")
    with pytest.raises(YouTubeMusicError, match="no network"):
        client.search("x")


def test_unusable_credentials_fall_back_to_the_public_catalogue(auth):
    log_in(auth)
    public = MagicMock()
    public.search.return_value = [{"videoId": "v"}]
    with patch("ytmusicapi.YTMusic", side_effect=[ValueError("bad cookie"), public]):
        assert YouTubeMusicClient(auth).search("x") == [Track("v")]


def test_personal_requests_explain_a_rejected_login(auth):
    log_in(auth)
    client = YouTubeMusicClient(auth)
    with patch("ytmusicapi.YTMusic", side_effect=[ValueError("bad cookie"), MagicMock()]):
        client.search("x")
    for request in (client.liked, client.playlists):
        with pytest.raises(YouTubeMusicError, match="Log in again"):
            request()


def test_logging_out_while_connecting_does_not_keep_the_old_login(auth):
    log_in(auth)
    client = YouTubeMusicClient(auth)
    old, new = MagicMock(), MagicMock()

    def connect(path=None):
        if path:
            auth.logout()
            client.reset()
            return old
        return new

    with patch("ytmusicapi.YTMusic", side_effect=connect):
        client.search("x")
        client.search("x")
    assert new.search.called


def test_a_failed_write_leaves_the_login_alone(auth):
    log_in(auth)
    with pytest.raises(TypeError):
        auth._write({"cookie": object()})
    assert auth.is_authenticated()
    assert list(auth.auth_path.parent.iterdir()) == [auth.auth_path]
