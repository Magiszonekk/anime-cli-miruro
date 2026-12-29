"""Offline tests of the Miruro source.

The fixtures are real answers of the site, cut down, with made-up addresses.
"""

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from threading import Event

import httpx
import pytest
from anime_cli.models import Anime, Audio, Episode
from anime_cli.providers import NotFound, ProviderChanged, ProviderUnavailable

from anime_cli_miruro import miruro
from anime_cli_miruro.miruro import Miruro

FIXTURES = Path(__file__).parent / "fixtures" / "miruro"

ANIME = Anime(provider="miruro", provider_id="dungeon-meshi", title="Delicious in Dungeon")
FIRST = Episode(1.0)


# --- the site's data encoding --------------------------------------------------------------


@dataclass
class Promise:
    chunk: int


def unflatten(table, index=0):
    value = table[index]
    if isinstance(value, dict):
        return {key: unflatten(table, item) for key, item in value.items()}
    if isinstance(value, list) and value and value[0] == "Promise":
        return Promise(unflatten(table, value[1]))
    if isinstance(value, list):
        return [unflatten(table, item) for item in value]
    return value


def flatten(data):
    table = []

    def add(value):
        index = len(table)
        table.append(None)
        if isinstance(value, Promise):
            table[index] = ["Promise", add(value.chunk)]
        elif isinstance(value, dict):
            table[index] = {key: add(item) for key, item in value.items()}
        elif isinstance(value, list):
            table[index] = [add(item) for item in value]
        else:
            table[index] = value
        return index

    add(data)
    return table


class Page:
    """A fixture as plain data that a test may change before the site sends it."""

    def __init__(self, name):
        text = (FIXTURES / name).read_text(encoding="utf-8")
        head, *chunks = [json.loads(line) for line in text.split("\n") if line]
        self.data = unflatten(head["nodes"][-1]["data"])
        self.chunks = {chunk["id"]: unflatten(chunk["data"]) for chunk in chunks}

    def chunk(self, key):
        return self.chunks[self.data[key].chunk]

    @property
    def media(self):
        return self.data["media"]

    @property
    def episodes(self):
        return self.chunk("episodesData")["episodes"]

    @property
    def sources(self):
        return self.chunk("sourcesData")

    def providers(self, track):
        return next(t["providers"] for t in self.sources["tracks"] if t["track"] == track)

    def provider(self, track, name):
        return next(p for p in self.providers(track) if p["provider"] == name)

    def text(self):
        head = {
            "type": "data",
            "nodes": [{"type": "skip"}, {"type": "data", "data": flatten(self.data)}],
        }
        lines = [head] + [
            {"type": "chunk", "id": number, "data": flatten(data)}
            for number, data in self.chunks.items()
        ]
        return "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)


# --- the video hosts -------------------------------------------------------------------------


def variant(height, extra="", name=True):
    label = f',NAME="{height}p"' if name else ""
    width = {480: 854, 360: 640}.get(height, height * 16 // 9)
    return (
        f"#EXT-X-STREAM-INF:BANDWIDTH={height * 1000},RESOLUTION={width}x{height}{label}{extra}\n"
        f"{height}.m3u8\n"
    )


def audio_line(language, uri, default="NO", group="audio"):
    return (
        f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="{group}",NAME="{language}, stereo",'
        f'LANGUAGE="{language}",DEFAULT={default},URI="{uri}"\n'
    )


# "bee" puts the audio into the video, "sun" and "hop" keep it in separate playlists.
MUXED = "#EXTM3U\n" + variant(1080) + variant(720)
RENDITIONS = (
    "#EXTM3U\n"
    + audio_line("en-US", "en.m3u8")
    + audio_line("ja-JP", "ja.m3u8", default="YES")
    + variant(1080, ',AUDIO="audio"', name=False)
    + variant(480, ',AUDIO="audio"', name=False)
)
PLAYLISTS = {"bee": MUXED, "sun": RENDITIONS, "hop": RENDITIONS}


class Site:
    """Stands in for miruro.cx and the video hosts."""

    def __init__(self):
        self.search = Page("search.json")
        self.watch = Page("watch.json")
        self.playlists = dict(PLAYLISTS)
        self.failures = {}  # part of a URL -> response or exception
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        url = str(request.url)
        for part, failure in self.failures.items():
            if part in url:
                if isinstance(failure, Exception):
                    raise failure
                return failure
        host, path = request.url.host, request.url.path
        if host == "miruro.cx" and path == "/search/__data.json":
            if "filters" in self.search.data:  # the site repeats the query it searched for
                self.search.data["filters"]["q"] = request.url.params["q"]
            return httpx.Response(200, text=self.search.text())
        if host == "miruro.cx" and path == "/watch/dungeon-meshi/__data.json":
            location = f"/watch/dungeon-meshi/a-slug?ep={request.url.params['ep']}"
            return httpx.Response(200, json={"type": "redirect", "location": location})
        if host == "miruro.cx" and path == "/watch/dungeon-meshi/a-slug/__data.json":
            return httpx.Response(200, text=self.watch.text())
        provider, _, kind = host.partition(".")
        if kind == "video.example.com":
            return httpx.Response(200, text=self.playlists[provider])
        if kind == "subs.example.com":
            return httpx.Response(206, text="W")
        raise AssertionError(f"unexpected request: {url}")

    def client(self):
        return Miruro(transport=httpx.MockTransport(self))


@pytest.fixture
def site():
    return Site()


# --- search --------------------------------------------------------------------------------


def test_search_returns_the_sites_order_ids_and_titles(site):
    first, third_season, mini = site.client().search("frieren")

    assert first == Anime(
        provider="miruro",
        provider_id="frieren-s1",
        title="Frieren: Beyond Journey\u2019s End",
        mal_id=52991,
        anilist_id=154587,
        alt_titles=("Sousou no Frieren", "葬送のフリーレン"),
        kind="TV",
        year=2023,
        episode_count=28,
    )
    # No English title and no planned total yet.
    assert third_season.title == "Sousou no Frieren 3rd Season"
    assert third_season.alt_titles == ("葬送のフリーレン 第3期",)
    assert third_season.episode_count is None
    assert (mini.mal_id, mini.anilist_id) == (None, 189513)


@pytest.mark.parametrize(
    "query", ["JoJo's Bizarre Adventure", "君の名は", "Pokémon", 'a & b = "c" #?']
)
def test_search_sends_the_query_as_typed(site, query):
    assert len(site.client().search(query)) == 3
    assert site.requests[0].url.params["q"] == query


def test_search_shortens_a_query_the_site_would_reject(site):
    site.client().search("  one\n piece " + "x" * 300)

    sent = site.requests[0].url.params["q"]
    assert sent.startswith("one piece xxx")
    assert len(sent) == 200


def test_search_drops_key_codes_and_bytes_that_are_not_utf8(site):
    site.client().search("frie\x1bren \udcff")

    assert site.requests[0].url.params["q"] == "frieren"


def test_search_without_matches_is_empty(site):
    site.search.data["items"] = []

    assert site.client().search("qzxwvk") == []


def test_blank_query_is_not_sent(site):
    assert site.client().search("  ") == []
    assert site.requests == []


@pytest.mark.parametrize("ids", [["51367", "53273"], ["not a number"], ["0"], []])
def test_doubtful_mal_id_is_left_out(site, ids):
    site.search.data["items"][0]["external_ids"]["mal"] = ids

    first = site.client().search("frieren")[0]

    assert first.mal_id is None
    assert first.anilist_id == 154587


@pytest.mark.parametrize(
    "damage",
    [
        lambda data: data.pop("items"),
        lambda data: data.update(items={"0": "object instead of a list"}),
        lambda data: data.update(items=["a string instead of a result"]),
        lambda data: data["items"][1].pop("id"),
        lambda data: data["items"][1].pop("title"),
        lambda data: data["items"][1].update(title={"english": None, "romaji": "  "}),
        lambda data: data["items"][1].pop("external_ids"),
        lambda data: data.pop("filters"),
        lambda data: data.update(mode="characters"),
    ],
)
def test_search_page_with_another_structure_is_an_error(site, damage):
    damage(site.search.data)

    with pytest.raises(ProviderChanged):
        site.client().search("frieren")


def test_search_that_ignores_the_query_is_an_error():
    """Otherwise the popular titles the site shows without a query would pass for matches."""
    page = Page("search.json")
    page.data["filters"]["q"] = ""
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=page.text()))

    with pytest.raises(ProviderChanged, match="ignored"):
        Miruro(transport=transport).search("frieren")


def test_search_failure_reported_by_the_page(site):
    site.search.data.update(error="Search is temporarily unavailable", items=[])

    with pytest.raises(ProviderUnavailable, match="temporarily"):
        site.client().search("frieren")


@pytest.mark.parametrize(
    "body",
    [
        "<!doctype html><title>Miruro</title>",
        "",
        "[]",
        '{"results": []}',
        '{"type":"data","nodes":[]}',
        '{"type":"data","nodes":[{"type":"data","data":{"items":[]}}]}',
        '{"type":"data","nodes":[{"type":"data","data":[{"items":99}]}]}',
        '{"type":"redirect","location":"/elsewhere"}',
    ],
)
def test_answer_that_is_not_page_data_is_an_error(site, body):
    site.failures["miruro.cx"] = httpx.Response(200, text=body)

    with pytest.raises(ProviderChanged):
        site.client().search("frieren")


# --- the site does not answer ----------------------------------------------------------------

FAILURES = {
    "blocked": httpx.Response(403, text="<title>Attention Required! | Cloudflare</title>"),
    "rate limit": httpx.Response(429),
    "server error": httpx.Response(500),
    "not found": httpx.Response(404),
    "challenge header": httpx.Response(200, headers={"cf-mitigated": "challenge"}),
    "challenge page": httpx.Response(200, text="<html><title>Just a moment...</title>"),
    "timeout": httpx.ReadTimeout("timed out"),
    "no network": httpx.ConnectError("Name or service not known"),
    "error page": httpx.Response(
        200, json={"type": "data", "nodes": [{"type": "error", "status": 500}]}
    ),
}
CALLS = {
    "search": lambda miruro: miruro.search("frieren"),
    "episodes": lambda miruro: miruro.episodes(ANIME),
    "streams": lambda miruro: miruro.streams(ANIME, FIRST),
}


@pytest.mark.parametrize("failure", FAILURES.values(), ids=FAILURES)
@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS)
def test_site_failure_is_never_an_empty_result(site, call, failure):
    site.failures["miruro.cx"] = failure

    with pytest.raises(ProviderUnavailable):
        call(site.client())


# --- episodes ------------------------------------------------------------------------------


def test_episodes_follow_the_redirect_once(site):
    miruro = site.client()

    episodes = miruro.episodes(ANIME)

    assert episodes == [
        Episode(1.0, "Hot Pot/Tart", "1"),
        Episode(2.0, "Roast Basilisk/Omelet/Kakiage", "2"),
        Episode(3.0, "Living Armor", "3"),
    ]
    assert len(site.requests) == 2
    miruro.episodes(ANIME)
    assert len(site.requests) == 3  # the address with the slug is remembered


def test_episodes_that_are_not_out_yet_are_left_out(site):
    site.watch.media["episodeCounts"] = {"raw": 3, "sub": 2, "dub": 1}

    assert [e.label for e in site.client().episodes(ANIME)] == ["1", "2"]
    assert [e.label for e in site.client().episodes(ANIME, Audio.DUB)] == ["1"]


def test_placeholder_titles_and_numbers_the_site_cannot_open(site):
    site.watch.episodes[0].update(number=0, title="Recap")
    site.watch.episodes[1].update(number=1.5)
    site.watch.episodes[2].update(title="Episode 3")

    assert site.client().episodes(ANIME) == [Episode(3.0, None, "3")]


def test_title_without_a_dub(site):
    site.watch.media["episodeCounts"]["dub"] = None
    site.watch.sources["tracks"] = [t for t in site.watch.sources["tracks"] if t["track"] != "dub"]
    miruro = site.client()

    assert miruro.episodes(ANIME, Audio.DUB) == []
    with pytest.raises(NotFound, match="no English dub"):
        miruro.streams(ANIME, FIRST, Audio.DUB)


def test_video_without_a_subtitled_count_uses_the_aired_count(site):
    site.watch.media["episodeCounts"] = {"raw": 2, "sub": None, "dub": None}

    assert [e.label for e in site.client().episodes(ANIME)] == ["1", "2"]


def test_title_without_any_video_has_no_episodes(site):
    site.watch.media["episodeCounts"] = {"raw": 1, "sub": None, "dub": None}
    site.watch.chunks[site.watch.data["sourcesData"].chunk] = None

    assert site.client().episodes(ANIME) == []
    with pytest.raises(NotFound):
        site.client().streams(ANIME, FIRST)


def test_announced_title_has_no_episodes(site):
    site.watch.media["episodeCounts"] = {"raw": None, "sub": None, "dub": None}
    site.watch.episodes.clear()
    site.watch.chunks[site.watch.data["sourcesData"].chunk] = None

    assert site.client().episodes(ANIME) == []


def test_missing_list_for_a_title_with_episodes_is_an_error(site):
    site.watch.episodes.clear()

    with pytest.raises(ProviderUnavailable):
        site.client().episodes(ANIME)


@pytest.mark.parametrize(
    "damage",
    [
        lambda page: page.data.pop("media"),
        lambda page: page.data.pop("episodesData"),
        lambda page: page.media.pop("episodeCounts"),
        lambda page: page.media["episodeCounts"].pop("sub"),
        lambda page: page.media["episodeCounts"].update(sub="24"),
        lambda page: page.chunk("episodesData").pop("episodes"),
        lambda page: page.episodes[0].pop("number"),
        lambda page: [row.update(number=row["number"] + 100) for row in page.episodes],
        lambda page: page.chunks.pop(page.data["episodesData"].chunk),
    ],
)
def test_watch_page_with_another_structure_is_an_error(site, damage):
    damage(site.watch)

    with pytest.raises(ProviderChanged):
        site.client().episodes(ANIME)


def test_part_of_the_page_that_failed_to_load(site):
    lines = site.watch.text().split("\n")
    number = site.watch.data["episodesData"].chunk
    lines = [
        json.dumps({"type": "chunk", "id": number, "error": [{"message": 1}, "Internal Error"]})
        if line.startswith(f'{{"type": "chunk", "id": {number},')
        else line
        for line in lines
    ]
    site.failures["a-slug"] = httpx.Response(200, text="\n".join(lines))

    with pytest.raises(ProviderUnavailable):
        site.client().episodes(ANIME)


@pytest.mark.parametrize(
    "answer",
    [
        {"type": "redirect", "location": "/"},
        {
            "type": "data",
            "nodes": [{"type": "error", "status": 404, "error": {"message": "Removed."}}],
        },
    ],
)
def test_title_the_site_no_longer_has(site, answer):
    site.failures["miruro.cx"] = httpx.Response(200, json=answer)

    with pytest.raises(NotFound):
        site.client().episodes(ANIME)
    with pytest.raises(NotFound):
        site.client().streams(ANIME, FIRST)


def test_redirect_to_an_unknown_page_is_an_error(site):
    site.failures["miruro.cx"] = httpx.Response(200, json={"type": "redirect", "location": "/new"})

    with pytest.raises(ProviderChanged, match=r"changed and anime-cli-miruro needs an update\.$"):
        site.client().episodes(ANIME)


def test_id_that_cannot_be_the_sites_is_not_sent(site):
    old = Anime(provider="miruro", provider_id="../api/x", title="Old entry")

    with pytest.raises(NotFound):
        site.client().episodes(old)
    assert site.requests == []


# --- streams -------------------------------------------------------------------------------


def names(streams):
    return [(s.height, s.server) for s in streams]


def test_streams_are_one_per_server_and_quality_best_first(site):
    streams = site.client().streams(ANIME, FIRST)

    assert names(streams) == [
        (1080, "bee HD-2"),
        (1080, "hop Vid"),
        (1080, "sun vault-7-direct-2"),
        (720, "bee HD-2"),
        (480, "hop Vid"),
        (480, "sun vault-7-direct-2"),
    ]
    bee, hop = streams[:2]
    assert bee.url == "https://bee.video.example.com/ssub/1080.m3u8"
    assert bee.audio_url is None
    assert hop.url == "https://hop.video.example.com/ssub/1080.m3u8"
    assert hop.audio_url == "https://hop.video.example.com/ssub/ja.m3u8"


def test_streams_carry_the_headers_the_hosts_check(site):
    stream = site.client().streams(ANIME, FIRST)[0]

    assert stream.headers["Referer"] == "https://bee.player.example.com/"
    assert stream.headers["Origin"] == "https://bee.player.example.com"
    assert stream.headers["User-Agent"].startswith("Mozilla/5.0")
    playlist = next(r for r in site.requests if r.url.host == "bee.video.example.com")
    assert {k: playlist.headers[k] for k in stream.headers} == dict(stream.headers)


def test_dub_uses_the_dub_video_and_english_audio(site):
    streams = site.client().streams(ANIME, FIRST, Audio.DUB)

    assert all("/dub/" in stream.url for stream in streams)
    assert streams[1].audio_url == "https://hop.video.example.com/dub/en.m3u8"


def test_subtitles_are_english_first_with_real_language_codes(site):
    bee = site.client().streams(ANIME, FIRST)[0]

    assert [s.language for s in bee.subtitles] == ["en", "en", "fr", "pt", "pl"]
    # The player takes the first one, so it must not be the signs-only track.
    assert bee.subtitles[0].label == "English (English)"
    assert bee.subtitles[-1].label == "Polish (Polish)"


@pytest.mark.parametrize(
    ("code", "label", "expected"),
    [
        ("po", "Polish", "pl"),
        ("po", "Portuguese (- European)", "pt"),
        ("in", "Indonesian (Indonesia, Bahasa Indonesia - Indonesian)", "id"),
        ("ge", "German (Germany, Deutsch - German, Forced)", "de"),
        ("zh-hans", "中文\uff08简体\uff09", "zh-hans"),
        ("phi", "Default", "fil"),
        ("du", "Dubtitle fil", "fil"),
        ("no", "nob", "nb"),
        ("en", None, "en"),
        ("ar", "Armenian", None),
        ("xx", "Klingon", None),
    ],
)
def test_subtitle_language(site, code, label, expected):
    row = {"language": code, "label": label, "file": "https://bee.subs.example.com/x.vtt"}
    site.watch.provider("ssub", "bee")["subtitles"] = [row]

    bee = next(s for s in site.client().streams(ANIME, FIRST) if s.server == "bee HD-2")

    assert bee.subtitles[0].language == expected


def test_addresses_the_player_cannot_open_are_left_out(site):
    bee = site.watch.provider("ssub", "bee")
    bee["subtitles"][1]["file"] = "data:text/vtt;base64,V0VCVlRU"
    bee["subtitles"][2]["file"] = None
    site.watch.provider("ssub", "hop")["servers"][0]["streams"][0]["url"] = "blob:hop"
    site.playlists["sun"] = RENDITIONS.replace('URI="ja.m3u8"', 'URI="data:,"')

    streams = site.client().streams(ANIME, FIRST)

    assert {s.server for s in streams} == {"bee HD-2"}
    assert all(s.url.startswith("https://") for s in streams[0].subtitles)
    assert len(streams[0].subtitles) == 3


BROKEN = {
    "server error": httpx.Response(500),
    "refused": httpx.Response(403, text="<html>"),
    "timeout": httpx.ReadTimeout("timed out"),
    "dead host": httpx.ConnectError("no route"),
    "not a playlist": httpx.Response(200, text="<html>maintenance</html>"),
    "empty playlist": httpx.Response(200, text="#EXTM3U\n"),
    "bad address inside": httpx.Response(200, text="#EXTM3U\n" + variant(720) + "//[broken\n"),
}


@pytest.mark.parametrize("failure", BROKEN.values(), ids=BROKEN)
def test_one_broken_server_does_not_spoil_the_others(site, failure):
    site.failures["bee.video.example.com/ssub/master.m3u8"] = failure

    servers = {s.server for s in site.client().streams(ANIME, FIRST)}

    assert {"hop Vid", "sun vault-7-direct-2"} <= servers


def silent(site, part, wait):
    """A client whose requests for addresses with ``part`` hang in ``wait``, then time out."""

    def answer(request):
        if part in str(request.url):
            wait()
            raise httpx.ReadTimeout("timed out")
        return site(request)

    return Miruro(transport=httpx.MockTransport(answer))


def test_a_silent_server_is_only_waited_for_until_the_deadline(site, monkeypatch):
    monkeypatch.setattr(miruro, "_HOST_DEADLINE", 0.5)
    release, gave_up = Event(), Event()

    def wait():
        release.wait(10)
        gave_up.set()

    try:
        streams = silent(site, "bee.video.example.com", wait).streams(ANIME, FIRST)
        assert not gave_up.is_set()  # returned while the server was still silent
    finally:
        release.set()

    assert {s.server for s in streams} == {"hop Vid", "sun vault-7-direct-2"}


def test_quitting_does_not_wait_for_a_video_host():
    program = """
import sys, threading

sys.path.insert(0, sys.argv[1])
from test_miruro import ANIME, FIRST, Site, silent

asked = threading.Event()


def wait():
    asked.set()
    threading.Event().wait()


client = silent(Site(), "video.example.com", wait)
threading.Thread(target=client.streams, args=(ANIME, FIRST), daemon=True).start()
assert asked.wait(5)
"""
    tests = str(Path(__file__).parent)

    subprocess.run([sys.executable, "-c", program, tests], check=True, timeout=30)


def test_all_servers_broken_is_an_error_not_a_missing_episode(site):
    site.failures["video.example.com"] = httpx.ReadTimeout("timed out")

    with pytest.raises(ProviderUnavailable):
        site.client().streams(ANIME, FIRST)


def test_one_server_with_another_structure_does_not_spoil_the_others(site):
    del site.watch.provider("ssub", "bee")["servers"]

    assert {s.server for s in site.client().streams(ANIME, FIRST)} == {
        "hop Vid",
        "sun vault-7-direct-2",
    }


@pytest.mark.parametrize(
    "damage",
    [
        lambda page: page.data.pop("sourcesData"),
        lambda page: page.sources.pop("tracks"),
        lambda page: page.sources.update(episodeNumber=2),
        lambda page: [t.update(track="raw") for t in page.sources["tracks"]],
        lambda page: [p.pop("servers") for p in page.providers("ssub")],
        lambda page: [p.pop("subtitles") for p in page.providers("ssub")],
        lambda page: [r.pop("file") for p in page.providers("ssub") for r in p["subtitles"]],
        lambda page: [s.pop("headers") for p in page.providers("ssub") for s in p["servers"]],
        lambda page: [
            v.update(format="dash")
            for p in page.providers("ssub")
            for s in p["servers"]
            for v in s["streams"]
        ],
    ],
)
def test_sources_with_another_structure_are_an_error(site, damage):
    damage(site.watch)

    with pytest.raises(ProviderChanged):
        site.client().streams(ANIME, FIRST)


def test_episode_without_sources_that_the_site_counts_is_an_error(site):
    for provider in site.watch.providers("ssub"):
        provider["servers"] = []

    with pytest.raises(ProviderUnavailable):
        site.client().streams(ANIME, FIRST)


def test_episode_the_site_redirects_away_from(site):
    site.failures["a-slug/__data.json?ep=99"] = httpx.Response(
        200, json={"type": "redirect", "location": "/watch/dungeon-meshi/a-slug?ep=24"}
    )

    with pytest.raises(NotFound, match="episode 99"):
        site.client().streams(ANIME, Episode(99.0))


@pytest.mark.parametrize("number", [0.0, 12.5])
def test_number_the_site_cannot_have_is_not_sent(site, number):
    with pytest.raises(NotFound):
        site.client().streams(ANIME, Episode(number))
    assert site.requests == []


def test_server_without_the_wanted_audio_is_skipped(site):
    japanese_only = "#EXTM3U\n" + audio_line("ja", "ja.m3u8") + variant(1080, ',AUDIO="audio"')
    site.playlists["sun"] = site.playlists["hop"] = japanese_only

    assert {s.server for s in site.client().streams(ANIME, FIRST, Audio.DUB)} == {"bee HD-2"}


def test_no_server_with_the_wanted_audio(site):
    japanese_only = "#EXTM3U\n" + audio_line("ja", "ja.m3u8") + variant(1080, ',AUDIO="audio"')
    site.playlists = dict.fromkeys(PLAYLISTS, japanese_only)

    with pytest.raises(NotFound, match="no English dub"):
        site.client().streams(ANIME, FIRST, Audio.DUB)


@pytest.mark.parametrize(
    ("tracks", "expected"),
    [
        # A Chinese show: no Japanese track, the original one is the default.
        ([("en", "NO"), ("zh", "YES")], "zh"),
        ([("und", "NO")], "und"),
        ([("ja", "NO"), ("en", "YES")], "ja"),
    ],
)
def test_original_audio_for_subtitled_video(site, tracks, expected):
    lines = "".join(audio_line(code, f"{code}.m3u8", default) for code, default in tracks)
    site.playlists["hop"] = "#EXTM3U\n" + lines + variant(720, ',AUDIO="audio"')

    hop = next(s for s in site.client().streams(ANIME, FIRST) if s.server == "hop Vid")

    assert hop.audio_url == f"https://hop.video.example.com/ssub/{expected}.m3u8"


def test_commentary_is_not_the_default_audio(site):
    commentary = (
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Commentary",LANGUAGE="ja",'
        'DEFAULT=YES,URI="commentary.m3u8"\n'
    )
    site.playlists["hop"] = (
        "#EXTM3U\n" + commentary + audio_line("ja", "ja.m3u8") + variant(720, ',AUDIO="audio"')
    )

    hop = next(s for s in site.client().streams(ANIME, FIRST) if s.server == "hop Vid")

    assert hop.audio_url == "https://hop.video.example.com/ssub/ja.m3u8"


def test_burned_in_subtitles_are_labelled_and_rank_below_separate_ones(site):
    sun = site.watch.provider("ssub", "sun")
    hardsub = {**sun, "subtitles": []}
    site.watch.sources["tracks"].append({"track": "sub", "providers": [hardsub]})

    servers = [s.server for s in site.client().streams(ANIME, FIRST) if s.height == 1080]

    assert servers == [
        "bee HD-2",
        "hop Vid",
        "sun vault-7-direct-2",
        "sun vault-7-direct-2 (hardsub)",
    ]


def test_clean_video_without_english_subtitles_ranks_last(site):
    site.watch.provider("ssub", "bee")["subtitles"] = []

    servers = [s.server for s in site.client().streams(ANIME, FIRST) if s.height == 1080]

    assert servers == ["hop Vid", "sun vault-7-direct-2", "bee HD-2"]


def test_subtitles_a_host_refuses_to_this_server_are_left_out(site):
    site.failures["hop.subs.example.com"] = httpx.Response(403)

    streams = {s.server: s for s in site.client().streams(ANIME, FIRST)}

    assert streams["hop Vid"].subtitles == ()
    assert streams["bee HD-2"].subtitles
    checks = [r for r in site.requests if r.url.host == "hop.subs.example.com"]
    assert len(checks) == 1
    assert checks[0].headers["Referer"] == "https://hop.player.example.com/"


def test_each_video_keeps_only_its_own_subtitle_files(site):
    first, second = "a" * 24, "b" * 24
    hop = site.watch.provider("ssub", "hop")
    hop["servers"] = [
        {
            "server": name,
            "headers": {"Referer": "https://hop.player.example.com/"},
            "streams": [
                {"url": f"https://hop.video.example.com/{video}/master.m3u8", "format": "hls"}
            ],
        }
        for name, video in (("Vid", first), ("Cat", second))
    ]
    hop["subtitles"] = [
        {"language": "en", "label": "English", "file": f"https://hop.subs.example.com/{v}/en.vtt"}
        for v in (first, second)
    ]

    streams = site.client().streams(ANIME, FIRST)

    for server, video in (("hop Vid", first), ("hop Cat", second)):
        urls = [t.url for s in streams if s.server == server for t in s.subtitles]
        assert set(urls) == {f"https://hop.subs.example.com/{video}/en.vtt"}


def test_height_comes_from_the_name_when_the_resolution_is_wrong(site):
    site.playlists["bee"] = (
        '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=8,RESOLUTION=640x360,NAME="480p"\nlow.m3u8\n'
    )

    heights = [s.height for s in site.client().streams(ANIME, FIRST) if s.server == "bee HD-2"]

    assert heights == [480]


def test_playlist_without_qualities_and_plain_file(site):
    site.playlists["bee"] = "#EXTM3U\n#EXTINF:4,\nsegment.ts\n#EXT-X-ENDLIST\n"
    video = site.watch.provider("ssub", "hop")["servers"][0]["streams"][0]
    video.update(format="mp4", url="https://hop.video.example.com/episode.mp4")

    streams = {s.server: s for s in site.client().streams(ANIME, FIRST) if s.height is None}

    assert streams["bee HD-2"].url == "https://bee.video.example.com/ssub/master.m3u8"
    assert streams["hop Vid"].url == "https://hop.video.example.com/episode.mp4"


def test_close_releases_the_client(site):
    with site.client() as miruro:
        miruro.search("frieren")

    with pytest.raises(RuntimeError):
        miruro.search("frieren")
