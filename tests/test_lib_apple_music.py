import json
import shutil
import subprocess
import uuid
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from music_stuff.lib.lib_apple_music import (
    AppleMusicSong,
    _to_song,
    create_playlist,
    delete_playlist,
    find_playlist_by_name,
    find_song_by_id,
    find_songs_by_folder_name,
    find_songs_by_playlist_name,
    set_song_bpm,
    set_song_key,
)


def _try_launch_music() -> bool:
    """Try to launch Music.app and verify the library is accessible via JXA."""
    if shutil.which("osascript") is None:
        return False
    try:
        subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", 'Application("Music").launch()'],
            capture_output=True,
            text=True,
            timeout=30,
        )
        # Probe that the library is actually queryable, not just that the app launched
        result = subprocess.run(
            [
                "osascript",
                "-l",
                "JavaScript",
                "-e",
                'Application("Music").playlists.length',
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.returncode == 0
    except Exception:
        return False


needs_osascript = pytest.mark.skipif(
    not _try_launch_music(),
    reason="Music app unavailable",
)


# --- Music.app fixture data ---

# Everything the tests create in Music.app starts with this, so that cleaning up
# can never match the user's own items.
_PREFIX = "music-stuff-test-"
_FOLDER = f"{_PREFIX}folder"
_PLAYLIST = f"{_PREFIX}playlist"
_DUPLICATE = f"{_PREFIX}duplicate"


def _jxa(body: str):
    script = f"""
    const music = Application("Music");
    const PREFIX = {json.dumps(_PREFIX)};
    const ours = (items) => items.whose({{ name: {{ _beginsWith: PREFIX }} }});
    const byId = (items, id) => items.whose({{ persistentID: {{ _equals: id }} }})[0];
    JSON.stringify((() => {{ {body} }})())
    """
    result = subprocess.run(
        ["osascript", "-l", "JavaScript"],
        input=script,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    return json.loads(result.stdout)


def _remove_test_items() -> None:
    """Remove everything named with _PREFIX, including leftovers of a killed run."""
    _jxa("""
        while (ours(music.playlists).length > 0) music.delete(ours(music.playlists)[0]);
        return null;
    """)
    tracks = _jxa("""
        const tracks = ours(music.libraryPlaylists[0].tracks);
        const result = [];
        for (let i = 0; i < tracks.length; i++) {
            let location = null;
            try { location = tracks[i].location().toString(); } catch (e) {}
            result.push([tracks[i].persistentID(), location]);
        }
        return result;
    """)
    for track_id, location in tracks:
        # Delete the file first: Music.app asks what to do with one that exists.
        if location and Path(location).name.startswith(_PREFIX):
            Path(location).unlink(missing_ok=True)
            for folder in list(Path(location).parents)[:2]:
                if folder.name in ("Unknown Album", "Unknown Artist"):
                    try:
                        folder.rmdir()
                    except OSError:
                        break  # not empty
        _jxa(f"""
            music.delete(byId(music.libraryPlaylists[0].tracks, {json.dumps(track_id)}));
            return null;
        """)


def _import_silence(directory: Path, number: int) -> str:
    path = directory / f"{_PREFIX}{number}.wav"
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(44100)
        f.writeframes(bytes(2 * 44100))
    return _jxa(f"return music.add(Path({json.dumps(str(path))})).persistentID();")


@pytest.fixture(scope="module")
def track_ids(tmp_path_factory):
    """IDs of silent tracks, in _PLAYLIST inside _FOLDER. At least two, one of
    them with the high bit set (once negative as signed int64)."""
    _remove_test_items()
    try:
        directory = tmp_path_factory.mktemp("music")
        ids: list[str] = []
        while len(ids) < 2 or not any(i[0] in "89ABCDEF" for i in ids):
            assert len(ids) < 30, "Music.app never assigned a high-bit ID"
            ids.append(_import_silence(directory, len(ids)))
        playlist = create_playlist(_PLAYLIST, ids)
        _jxa(f"""
            const folder = music.make({{
                new: "folderPlaylist",
                withProperties: {{ name: {json.dumps(_FOLDER)} }},
            }});
            const id = {json.dumps(playlist["persistentID"])};
            music.move(byId(music.playlists, id), {{ to: folder }});
            return null;
        """)
        yield ids
    finally:
        _remove_test_items()


# --- _to_song ---


def test_to_song_extracts_key_from_comment():
    raw = {
        "persistentID": "ABC",
        "name": "T",
        "artist": "A",
        "comment": "Key 6d",
        "bpm": 120,
        "location": "",
    }
    song = _to_song(raw)
    assert song.key == "6d"


def test_to_song_extracts_minor_key():
    raw = {
        "persistentID": "ABC",
        "name": "T",
        "artist": "A",
        "comment": "Key 3M",
        "bpm": 120,
        "location": "",
    }
    song = _to_song(raw)
    assert song.key == "3m"


def test_to_song_key_embedded_in_comment():
    raw = {
        "persistentID": "ABC",
        "name": "T",
        "artist": "A",
        "comment": "some text Key 11d more text",
        "bpm": 120,
        "location": "",
    }
    song = _to_song(raw)
    assert song.key == "11d"


def test_to_song_empty_key_when_no_comment():
    raw = {
        "persistentID": "ABC",
        "name": "T",
        "artist": "A",
        "comment": "",
        "bpm": 120,
        "location": "",
    }
    song = _to_song(raw)
    assert song.key == ""


def test_to_song_empty_key_when_comment_has_no_key():
    raw = {
        "persistentID": "ABC",
        "name": "T",
        "artist": "A",
        "comment": "ignore",
        "bpm": 120,
        "location": "",
    }
    song = _to_song(raw)
    assert song.key == ""


def test_to_song_missing_optional_fields():
    raw = {"persistentID": "ABC"}
    song = _to_song(raw)
    assert song.id == "ABC"
    assert song.name == ""
    assert song.artist == ""
    assert song.bpm == 0
    assert song.rating == 0
    assert song.genre == ""
    assert song.key == ""


def test_to_song_maps_all_fields():
    raw = {
        "persistentID": "DEADBEEF",
        "name": "My Song",
        "artist": "DJ Test",
        "comment": "Key 9m",
        "bpm": 138,
        "location": "/path/to/file.mp3",
        "rating": 100,
        "genre": "Techno",
    }
    song = _to_song(raw)
    assert song.id == "DEADBEEF"
    assert song.name == "My Song"
    assert song.artist == "DJ Test"
    assert song.comment == "Key 9m"
    assert song.bpm == 138
    assert song.location == "/path/to/file.mp3"
    assert song.rating == 100
    assert song.genre == "Techno"
    assert song.key == "9m"


# --- create_playlist ---


def test_create_playlist_passes_name_and_ids_to_jxa():
    mock = MagicMock(
        returncode=0,
        stdout=json.dumps({"name": "My Set", "persistentID": "P1", "trackCount": 2}),
    )
    with patch(
        "music_stuff.lib.lib_apple_music.subprocess.run", return_value=mock
    ) as mock_run:
        result = create_playlist("My Set", ["AAA", "BBB"])
    script = mock_run.call_args.kwargs["input"]
    assert json.dumps("My Set") in script
    assert json.dumps(["AAA", "BBB"]) in script
    assert result["trackCount"] == 2


def test_create_playlist_raises_on_error():
    mock = MagicMock(
        returncode=1, stderr="execution error: Error: Track not found: ZZZ (-2700)"
    )
    with patch("music_stuff.lib.lib_apple_music.subprocess.run", return_value=mock):
        with pytest.raises(RuntimeError, match="Track not found"):
            create_playlist("My Set", ["ZZZ"])


def test_delete_playlist_passes_id_to_jxa():
    mock = MagicMock(returncode=0, stdout="null")
    with patch(
        "music_stuff.lib.lib_apple_music.subprocess.run", return_value=mock
    ) as mock_run:
        delete_playlist("P1")
    script = mock_run.call_args.kwargs["input"]
    assert json.dumps("P1") in script


def test_delete_playlist_raises_on_error():
    mock = MagicMock(
        returncode=1, stderr="execution error: Error: Playlist not found: P1 (-2700)"
    )
    with patch("music_stuff.lib.lib_apple_music.subprocess.run", return_value=mock):
        with pytest.raises(RuntimeError, match="Playlist not found"):
            delete_playlist("P1")


@needs_osascript
def test_create_playlist_creates_populates_and_deletes(track_ids):
    """End-to-end: build a real playlist, verify its tracks (in order), then
    delete it."""
    track_ids = [track_ids[1], track_ids[0]]
    name = f"{_PREFIX}{uuid.uuid4().hex[:8]}"

    result = create_playlist(name, track_ids)
    try:
        assert result["name"] == name
        assert result["trackCount"] == 2
        assert result["persistentID"]
        # Tracks land in the playlist in the order they were added.
        added = find_songs_by_playlist_name(name)
        assert [s.id for s in added] == track_ids
    finally:
        delete_playlist(result["persistentID"])

    with pytest.raises(RuntimeError, match=f"No playlist named {name}"):
        find_playlist_by_name(name)


# --- set_song_key ---


def test_set_song_key_passes_id_and_key_to_jxa():
    mock = MagicMock(returncode=0, stdout="null")
    with patch(
        "music_stuff.lib.lib_apple_music.subprocess.run", return_value=mock
    ) as mock_run:
        set_song_key("DEADBEEF", "6d")
    script = mock_run.call_args.kwargs["input"]
    assert json.dumps("DEADBEEF") in script
    assert json.dumps("6d") in script


def test_set_song_key_raises_on_error():
    mock = MagicMock(
        returncode=1, stderr="execution error: Comment contains more than a key (-2700)"
    )
    with patch("music_stuff.lib.lib_apple_music.subprocess.run", return_value=mock):
        with pytest.raises(RuntimeError, match="Comment contains more than a key"):
            set_song_key("DEADBEEF", "6d")


def test_run_jxa_raises_on_nonzero_returncode():
    mock = MagicMock(returncode=1, stderr="execution error: Error: test error (-2700)")
    with patch("music_stuff.lib.lib_apple_music.subprocess.run", return_value=mock):
        with pytest.raises(RuntimeError, match="test error"):
            find_songs_by_folder_name("Test Folder")


def test_find_song_by_id_passes_id_as_string_to_jxa():
    mock = MagicMock(returncode=0, stdout="null")
    with patch(
        "music_stuff.lib.lib_apple_music.subprocess.run", return_value=mock
    ) as mock_run:
        find_song_by_id("966EC6D01F2DED99")
    script = mock_run.call_args.kwargs["input"]
    assert json.dumps("966EC6D01F2DED99") in script


@needs_osascript
def test_find_playlist_by_name_not_unique(track_ids):
    create_playlist(_DUPLICATE, [])
    create_playlist(_DUPLICATE, [])
    with pytest.raises(
        RuntimeError, match=f"More than one playlist named {_DUPLICATE}"
    ):
        find_playlist_by_name(_DUPLICATE)


@needs_osascript
def test_find_playlist_by_name_not_found():
    name = f"{_PREFIX}{uuid.uuid4().hex}"
    with pytest.raises(RuntimeError, match=f"No playlist named {name}"):
        find_playlist_by_name(name)


@needs_osascript
def test_find_playlist_by_name(track_ids):
    playlist = find_playlist_by_name(_FOLDER)
    assert "id" in playlist
    assert "name" in playlist
    assert "duration" in playlist
    assert "favorited" in playlist


@needs_osascript
def test_find_songs_by_folder_name(track_ids):
    result = find_songs_by_folder_name(_FOLDER)
    assert all(isinstance(s, AppleMusicSong) for s in result)
    assert [s.id for s in result] == track_ids


@needs_osascript
def test_find_songs_by_playlist_name(track_ids):
    result = find_songs_by_playlist_name(_PLAYLIST)
    assert all(isinstance(s, AppleMusicSong) for s in result)
    assert [s.id for s in result] == track_ids


@needs_osascript
def test_find_song_by_id(track_ids):
    """Look up songs by ID, including high-bit-set IDs."""
    for number, track_id in enumerate(track_ids):
        result = find_song_by_id(track_id)
        assert isinstance(result, AppleMusicSong)
        assert result.id == track_id
        assert result.name == f"{_PREFIX}{number}"


@needs_osascript
def test_find_song_by_id_returns_none_when_not_found():
    result = find_song_by_id("FFFFFFFFFFFFFFFF")
    assert result is None


@needs_osascript
def test_set_song_bpm(track_ids):
    for bpm in (999, 120):
        set_song_bpm(track_ids[0], bpm)
        assert find_song_by_id(track_ids[0]).bpm == bpm


@needs_osascript
def test_set_song_bpm_not_found():
    with pytest.raises(RuntimeError, match="Track not found"):
        set_song_bpm("FFFFFFFFFFFFFFFF", 120)
