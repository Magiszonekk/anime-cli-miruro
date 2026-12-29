"""The Miruro source against the real site. Run with ``uv run pytest -m live``.

One client and every page only once, to go easy on the site.
"""

import json
import shutil
import subprocess
from functools import cache

import httpx
import pytest
from anime_cli.models import Audio, Stream

from anime_cli_miruro.miruro import Miruro

pytestmark = pytest.mark.live

FRIEREN = ("Frieren", 52991)
ONE_PIECE = ("One Piece", 21)
MOVIE = ("Kimi no Na wa.", 32281)
NO_DUB = ("Yuru Yuri", 10495)


@pytest.fixture(scope="module")
def miruro():
    with Miruro() as provider:
        yield provider


@pytest.fixture(scope="module")
def site(miruro):
    class Site:
        search = staticmethod(cache(miruro.search))
        episodes = staticmethod(cache(miruro.episodes))
        streams = staticmethod(cache(miruro.streams))

        def find(self, title):
            query, mal_id = title
            matches = [a for a in self.search(query) if a.mal_id == mal_id]
            assert matches, f"MAL {mal_id} is not among the results for {query!r}"
            return matches[0]

    return Site()


@cache
def takes_extension_picky(ffprobe: str) -> bool:
    help_text = subprocess.run(
        [ffprobe, "-hide_banner", "-h", "demuxer=hls"], capture_output=True, text=True, check=True
    )
    return "extension_picky" in help_text.stdout


def decode(url: str, stream: Stream, kind: str) -> dict:
    """Read two seconds of actual packets, sending exactly the headers of ``stream``."""
    ffprobe = shutil.which("ffprobe")
    assert ffprobe, "ffprobe is needed for the live tests"
    command = [ffprobe, "-v", "error"]
    if takes_extension_picky(ffprobe):  # the segments are MPEG-TS disguised as images
        command += ["-extension_picky", "0"]
    command += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in stream.headers.items())]
    command += ["-select_streams", f"{kind}:0", "-read_intervals", "%+2", "-count_packets"]
    command += ["-show_entries", "stream=codec_name,height,nb_read_packets", "-of", "json"]
    result = subprocess.run([*command, "-i", url], capture_output=True, text=True, timeout=60)
    found = json.loads(result.stdout or "{}").get("streams") or []
    assert found, f"{stream.server}: no {kind} stream. {result.stderr.strip()[:500]}"
    assert int(found[0].get("nb_read_packets", 0)) > 0, f"{stream.server}: no {kind} data"
    return found[0]


def play(streams: list[Stream]) -> None:
    """The best stream of each source has to deliver picture and sound."""
    assert streams
    best = {}
    for stream in streams:
        best.setdefault(stream.server.split()[0], stream)
    opened, failed = 0, []
    for stream in best.values():
        try:
            video = decode(stream.url, stream, "v")
            decode(stream.audio_url or stream.url, stream, "a")
        except (AssertionError, subprocess.TimeoutExpired) as error:
            failed.append(str(error))
            continue
        assert stream.height is None or video["height"] == stream.height
        opened += 1
    # A dead server is normal, the player moves on. All but one failing is not.
    assert opened >= min(2, len(best)), failed


@pytest.mark.parametrize(("title", "count"), [(FRIEREN, 28), (MOVIE, 1)], ids=["frieren", "movie"])
def test_finished_title(site, title, count):
    anime = site.find(title)

    assert anime.anilist_id
    assert anime.episode_count == count
    episodes = site.episodes(anime)
    assert [e.number for e in episodes] == list(range(1, count + 1))
    assert len(site.episodes(anime, Audio.DUB)) == count
    play(site.streams(anime, episodes[0]))


def test_long_running_show_that_is_airing(site):
    anime = site.find(ONE_PIECE)

    episodes = site.episodes(anime)

    assert anime.episode_count is None  # the site states no planned total
    assert len(episodes) > 1000
    assert episodes[-1].number == len(episodes)
    assert 1000 < len(site.episodes(anime, Audio.DUB)) <= len(episodes)
    play(site.streams(anime, episodes[-1]))


def test_english_dub(site):
    anime = site.find(FRIEREN)

    streams = site.streams(anime, site.episodes(anime, Audio.DUB)[0], Audio.DUB)

    play(streams)


def test_title_without_a_dub(site):
    anime = site.find(NO_DUB)

    assert site.episodes(anime, Audio.DUB) == []
    assert len(site.episodes(anime)) == 12


def test_subtitles_open_with_the_headers_of_their_stream(site):
    anime = site.find(FRIEREN)
    streams = site.streams(anime, site.episodes(anime)[0])
    best = {}
    for stream in streams:
        if stream.subtitles:
            best.setdefault(stream.server.split()[0], stream)

    assert best
    for stream in best.values():
        first = stream.subtitles[0]
        assert first.language == "en"
        response = httpx.get(first.url, headers=dict(stream.headers), follow_redirects=True)
        assert response.status_code == 200, f"{stream.server}: {response.status_code}"
        assert response.text.lstrip("\ufeff").startswith(("WEBVTT", "[Script Info]"))


@pytest.mark.parametrize("query", ["JoJo's Bizarre Adventure", "君の名は", "Pokémon"])
def test_query_with_apostrophe_or_non_ascii_characters(site, query):
    assert site.search(query)


def test_query_without_matches(site):
    assert site.search("qzxwvkjhqwe") == []
