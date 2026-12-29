"""Miruro (miruro.cx) as a video source.

The site is a SvelteKit app, so every page also exists as ``<path>/__data.json``: one JSON
line with the page data, then one line for each value that was still loading. Search results,
episode lists and the video servers of an episode all come from there.

The servers point to HLS playlists on other hosts, which check ``Referer`` and ``Origin``.
Their segments are MPEG-TS disguised as images, so FFmpeg tools that know the option only open
them with ``-extension_picky 0``. mpv 0.42 sets that by itself.
"""

import json
import logging
import re
import unicodedata
from collections.abc import Mapping
from concurrent.futures import Future, wait
from dataclasses import dataclass, replace
from typing import Any, ClassVar
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from anime_cli.models import Anime, Audio, Episode, Stream, Subtitle
from anime_cli.providers import NotFound, Provider, ProviderChanged, ProviderUnavailable
from anime_cli.threads import DaemonPool

log = logging.getLogger(__name__)

BASE_URL = "https://miruro.cx"
# Keep it free of commas: mpv splits its list of headers on them.
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"

_SITE_TIMEOUT = 15.0
# The user is waiting, so a slow video host is skipped rather than waited for.
_HOST_TIMEOUT = 6.0
_HOST_DEADLINE = 8.0
_QUERY_LIMIT = 200  # the search box's own limit, longer queries get HTTP 400
_ID = re.compile(r"[A-Za-z0-9_-]+")
_VIDEO_ID = re.compile(r"/([0-9a-f]{20,})(?=/)")
_WATCH_PATH = re.compile(r"/watch/[A-Za-z0-9_-]+(/[^/]+)?")
_ATTRIBUTE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')

# The site's names for its sources, most dependable first. Unlisted ones come last. The hosts
# of "sun" answer HTTP 429 when a player reads far ahead, and every refused segment is a hole
# in the video (mpv did not run into it with --cache-secs=30).
_PREFERENCE = ("bee", "hop", "sun")

_LANGUAGE_NAMES = {
    "arabic": "ar",
    "bahasa indonesia": "id",
    "bahasa melayu": "ms",
    "basque": "eu",
    "bengali": "bn",
    "bulgarian": "bg",
    "cantonese": "zh",
    "catalan": "ca",
    "chinese": "zh",
    "croatian": "hr",
    "czech": "cs",
    "danish": "da",
    "dutch": "nl",
    "english": "en",
    "estonian": "et",
    "fil": "fil",
    "filipino": "fil",
    "finnish": "fi",
    "french": "fr",
    "galician": "gl",
    "german": "de",
    "greek": "el",
    "hebrew": "he",
    "hindi": "hi",
    "hungarian": "hu",
    "icelandic": "is",
    "indonesian": "id",
    "italian": "it",
    "japanese": "ja",
    "kannada": "kn",
    "korean": "ko",
    "latvian": "lv",
    "lithuanian": "lt",
    "malay": "ms",
    "malayalam": "ml",
    "mandarin": "zh",
    "marathi": "mr",
    "middle english": "en",  # an English fan track under a wrong name
    "nob": "nb",
    "norwegian": "no",
    "norwegian bokmål": "nb",
    "persian": "fa",
    "polish": "pl",
    "portuguese": "pt",
    "romanian": "ro",
    "russian": "ru",
    "serbian": "sr",
    "slovak": "sk",
    "slovenian": "sl",
    "spanish": "es",
    "swedish": "sv",
    "tagalog": "tl",
    "tamil": "ta",
    "telugu": "te",
    "thai": "th",
    "turkish": "tr",
    "ukrainian": "uk",
    "urdu": "ur",
    "vietnamese": "vi",
    "ภาษาไทย": "th",
    "中文": "zh",
}
_LONG_CODES = {
    "ara": "ar",
    "chi": "zh",
    "eng": "en",
    "fil": "fil",
    "fre": "fr",
    "ger": "de",
    "ita": "it",
    "jpn": "ja",
    "kor": "ko",
    "phi": "fil",
    "pol": "pl",
    "por": "pt",
    "rus": "ru",
    "spa": "es",
}
_ISO_CODES = frozenset(_LANGUAGE_NAMES.values())


def _changed(detail: str) -> ProviderChanged:
    return ProviderChanged(
        f"miruro.cx answered in an unexpected way ({detail}). "
        "The site has probably changed and anime-cli-miruro needs an update."
    )


def _expect[T](value: object, kind: type[T], what: str) -> T:
    if not isinstance(value, kind):
        raise _changed(f"no {what}")
    return value


def _dicts(value: object, what: str) -> list[dict[str, Any]]:
    return [_expect(item, dict, what) for item in _expect(value, list, what)]


def _positive(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _is_http(url: object) -> bool:
    """True for the only kind of address the player opens."""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return False
    try:
        return bool(urlsplit(url).netloc)
    except ValueError:
        return False


# --- page data -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Deferred:
    """A value that arrives on a later line."""

    chunk: object


def _decode(values: object) -> Any:
    """Undo SvelteKit's flat encoding, in which containers hold indexes into ``values``."""
    table = _expect(values, list, "data table")
    done: dict[int, Any] = {}

    def value(index: object) -> Any:
        if type(index) is not int:
            raise _changed("broken data encoding")
        if index < 0:  # undefined, NaN and the like
            return None
        if index in done:
            return done[index]
        raw = table[index]
        if isinstance(raw, dict):
            done[index] = result = {}
            result.update((key, value(item)) for key, item in raw.items())
        elif isinstance(raw, list) and raw and isinstance(raw[0], str):
            if raw[0] == "Promise":
                done[index] = result = _Deferred(value(raw[1]))
            else:
                done[index] = result = raw[1] if raw[0] == "Date" else None
        elif isinstance(raw, list):
            done[index] = result = []
            result.extend(value(item) for item in raw)
        else:
            done[index] = result = raw
        return result

    try:
        return value(0)
    except (IndexError, RecursionError) as error:
        raise _changed("broken data encoding") from error


@dataclass(frozen=True, slots=True)
class _Page:
    data: dict[str, Any]
    chunks: dict[object, dict[str, Any]]

    def resolve(self, key: str) -> Any:
        if key not in self.data:
            raise _changed(f"no {key}")
        value = self.data[key]
        if not isinstance(value, _Deferred):
            return value
        chunk = self.chunks.get(value.chunk)
        if chunk is None:
            raise _changed(f"{key} never arrived")
        if "error" in chunk:
            raise ProviderUnavailable(f"miruro.cx failed to load part of the page ({key}).")
        return _decode(chunk.get("data"))


@dataclass(frozen=True, slots=True)
class _Redirect:
    location: str


@dataclass(frozen=True, slots=True)
class _ErrorPage:
    status: int
    message: str


def _parse_page(text: str) -> _Page | _Redirect | _ErrorPage:
    try:
        # Not splitlines(): JSON strings may contain U+2028.
        head, *rest = [json.loads(line) for line in text.split("\n") if line.strip()]
        if head["type"] == "redirect":
            return _Redirect(str(head["location"]))
        if head["type"] != "data":
            raise _changed(f"response type {head['type']!r}")
        node = [node for node in head["nodes"] if node and node["type"] != "skip"][-1]
        if node["type"] == "error":
            message = (node.get("error") or {}).get("message", "")
            return _ErrorPage(int(node.get("status", 500)), str(message))
        chunks = {chunk["id"]: chunk for chunk in rest if chunk["type"] == "chunk"}
        return _Page(_expect(_decode(node["data"]), dict, "page data"), chunks)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
        raise _changed("not the page data it used to send") from error


# --- search results ------------------------------------------------------------------------


def _fold(text: object) -> str:
    if not isinstance(text, str):
        return ""
    return unicodedata.normalize("NFC", " ".join(text.split())).casefold()


def _external_id(ids: dict[str, Any], database: str) -> int | None:
    values = ids.get(database)
    if values is None:
        return None
    values = _expect(values, list, f"{database} id list")
    # The site sometimes files two entries under one title. Neither id is then safe to sync.
    if len(values) != 1:
        return None
    text = str(values[0])
    return _positive(int(text)) if text.isascii() and text.isdigit() else None


def _anime(item: dict[str, Any]) -> Anime:
    titles = _expect(item.get("title"), dict, "titles")
    names = [
        name.strip()
        for key in ("english", "romaji", "native")  # the site shows English by default
        if isinstance(name := titles.get(key), str) and name.strip()
    ]
    if not names:
        raise _changed("a result without a title")
    ids = _expect(item.get("external_ids"), dict, "external ids")
    kind = item.get("format")
    return Anime(
        provider=Miruro.name,
        provider_id=_expect(item.get("id"), str, "result id"),
        title=names[0],
        mal_id=_external_id(ids, "mal"),
        anilist_id=_external_id(ids, "anilist"),
        alt_titles=tuple(name for name in dict.fromkeys(names) if name != names[0]),
        kind=kind if isinstance(kind, str) else None,
        year=_positive(item.get("season_year")),
        episode_count=_positive(item.get("episode_count")),
    )


def _episode_title(title: object) -> str | None:
    if not isinstance(title, str) or re.fullmatch(r"(Episode \d+)?", title.strip()):
        return None
    return title.strip()


# --- video sources -------------------------------------------------------------------------


def _language(code: object, label: str | None) -> str | None:
    code = code.strip().lower() if isinstance(code, str) else ""
    # Many of the site's codes are just the first letters of the English name ("po" stands
    # for both Polish and Portuguese), so the name in the label wins.
    name = re.split(r"[(\[\uff08]| - ", label or "")[0].rstrip(" 0123456789").casefold()
    for candidate in (name, name.partition(" ")[0], name.rpartition(" ")[2]):
        if known := _LANGUAGE_NAMES.get(candidate):
            return code if code.split("-")[0] == known else known
    if code in _LONG_CODES:
        return _LONG_CODES[code]
    if code.startswith("zh-"):
        return code
    # "ar" next to an unlisted "Armenian" is the truncation again, not Arabic.
    return code if code in _ISO_CODES and not (name and name.startswith(code)) else None


def _signs_only(subtitle: Subtitle) -> bool:
    label = (subtitle.label or "").casefold()
    return "forced" in label or "signs" in label


def _subtitle_order(subtitle: Subtitle, audio: Audio) -> tuple[int, int]:
    """English first. A player takes the first one, so it must suit the audio."""
    if subtitle.language != "en":
        return (1, 0)
    label = (subtitle.label or "").casefold()
    if audio is Audio.DUB:
        return (0, 0 if _signs_only(subtitle) else 1 if "dub" in label else 2)
    if _signs_only(subtitle):
        return (0, 3)
    if "dub" in label or re.search(r"\bai\b", label):
        return (0, 2)
    return (0, 1 if "sdh" in label or "honorific" in label else 0)


def _subtitles(rows: object, audio: Audio) -> tuple[Subtitle, ...]:
    rows = _dicts(rows, "subtitle list")
    if rows and not any(isinstance(row.get("file"), str) for row in rows):
        raise _changed("subtitles without addresses")
    found: dict[str, Subtitle] = {}
    for row in rows:
        url = row.get("file")
        if not _is_http(url):
            continue
        label = str(row.get("label") or "") or None
        found.setdefault(url, Subtitle(url, _language(row.get("language"), label), label))
    return tuple(sorted(found.values(), key=lambda item: _subtitle_order(item, audio)))


def _request_headers(given: object) -> dict[str, str]:
    headers = {}
    if given is not None:
        headers = {str(key): str(value) for key, value in _expect(given, dict, "headers").items()}
    if _is_http(referer := headers.get("Referer")) and "Origin" not in headers:
        # A browser adds it by itself, and one segment host answers 403 without it.
        parts = urlsplit(referer)
        headers["Origin"] = f"{parts.scheme}://{parts.netloc}"
    headers.setdefault("User-Agent", USER_AGENT)
    return headers


@dataclass(frozen=True, slots=True)
class _Source:
    """One video URL of one server, as the page lists it."""

    provider: str
    server: str
    track: str  # "ssub": separate subtitles, "sub": burned-in subtitles, "dub"
    url: str
    format: str
    headers: dict[str, str]
    subtitles: tuple[Subtitle, ...]


def _own_subtitles(sources: list[_Source]) -> list[_Source]:
    """Keep each video's own subtitle files.

    A provider may list the files of several encodes together. Their addresses then carry the
    id of the video they were made for.
    """
    ids = [set(_VIDEO_ID.findall(urlsplit(source.url).path)) for source in sources]
    every = set().union(*ids)
    result = []
    for source, own in zip(sources, ids, strict=True):
        kept = tuple(
            subtitle
            for subtitle in source.subtitles
            if not (every - own).intersection(_VIDEO_ID.findall(urlsplit(subtitle.url).path))
        )
        result.append(replace(source, subtitles=kept))
    return result


def _provider_sources(entry: dict[str, Any], track: str, audio: Audio) -> list[_Source]:
    provider = _expect(entry.get("provider"), str, "provider name")
    subtitles = _subtitles(entry.get("subtitles"), audio)
    found = []
    for server in _dicts(entry.get("servers"), "server list"):
        # Some names start with a long internal id.
        name = re.sub(r"^[0-9a-f]{20,}-", "", str(server.get("server") or ""))
        label = f"{provider} {name}".strip() + (" (hardsub)" if track == "sub" else "")
        # Servers with only an embedded web player have no streams.
        for video in _dicts(server.get("streams"), "stream list"):
            kind = _expect(video.get("format"), str, "stream format")
            url = _expect(video.get("url"), str, "stream URL")
            if kind not in ("hls", "mp4"):
                raise _changed(f"stream format {kind!r}")
            if "headers" not in server:  # the video hosts check them, so never guess
                raise _changed("no request headers")
            if _is_http(url):
                headers = _request_headers(server["headers"])
                found.append(_Source(provider, label, track, url, kind, headers, subtitles))
    return _own_subtitles(found)


def _counted(media: dict[str, Any], audio: Audio) -> int | None:
    """How many episodes the site says exist in this audio version, None when it does not."""
    counts = _expect(media.get("episodeCounts"), dict, "episode counts")
    key = "dub" if audio is Audio.DUB else "sub"
    if key not in counts or "raw" not in counts:
        raise _changed("no episode counts")
    if counts[key] is not None and type(counts[key]) is not int:
        raise _changed("an episode count that is not a number")
    return _positive(counts[key])


def _sources(data: object, audio: Audio) -> list[_Source]:
    if data is None:
        return []
    data = _expect(data, dict, "video sources")
    wanted = ("dub",) if audio is Audio.DUB else ("ssub", "sub")
    tracks = _dicts(data.get("tracks"), "audio tracks")
    if tracks and not any(track.get("track") in ("ssub", "sub", "dub") for track in tracks):
        raise _changed("unknown audio tracks")
    found: list[_Source] = []
    broken: ProviderChanged | None = None
    for track in tracks:
        if (kind := track.get("track")) not in wanted:
            continue
        for entry in _dicts(track.get("providers"), "provider list"):
            try:
                found.extend(_provider_sources(entry, kind, audio))
            except ProviderChanged as error:  # one odd source must not hide the others
                log.debug("skipping a source: %s", error)
                broken = error
    if not found and broken:
        raise broken
    return found


# --- HLS -----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Rendition:
    group: str
    language: str
    name: str
    default: bool
    url: str | None  # None when the audio is inside the video segments


@dataclass(frozen=True, slots=True)
class _Video:
    url: str
    height: int | None = None
    audio_url: str | None = None


def _attributes(line: str) -> dict[str, str]:
    return {key: value.strip('"') for key, value in _ATTRIBUTE.findall(line.partition(":")[2])}


def _audio_language(attributes: dict[str, str]) -> str:
    code = (attributes.get("LANGUAGE") or attributes.get("NAME", "")).split("-")[0].casefold()
    return {"jpn": "ja", "japanese": "ja", "eng": "en", "english": "en"}.get(code, code)


def _pick_audio(group: list[_Rendition], audio: Audio) -> _Rendition | None:
    wanted, unwanted = ("en", "ja") if audio is Audio.DUB else ("ja", "en")
    matches = [item for item in group if item.language == wanted]
    if not matches:
        # An unlabelled only track, or the original one of a Chinese or Korean show.
        matches = [
            item
            for item in group
            if item.language != unwanted
            and (len(group) == 1 or (audio is Audio.SUB and item.default))
        ]
    matches.sort(key=lambda item: ("commentary" in item.name.casefold(), not item.default))
    return matches[0] if matches else None


def _videos(source: _Source, base: str, playlist: str, audio: Audio) -> list[_Video] | None:
    """One entry per quality, each with the audio that goes with it.

    None means that the playlist works but has no audio in the wanted language.
    """
    renditions: list[_Rendition] = []
    variants: list[tuple[dict[str, str], str]] = []
    pending: dict[str, str] | None = None
    for raw_line in playlist.splitlines():
        line = raw_line.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending = _attributes(line)
        elif line.startswith("#EXT-X-MEDIA:"):
            item = _attributes(line)
            if item.get("TYPE") == "AUDIO":
                url = urljoin(base, item["URI"]) if item.get("URI") else None
                renditions.append(
                    _Rendition(
                        item.get("GROUP-ID", ""),
                        _audio_language(item),
                        item.get("NAME", ""),
                        item.get("DEFAULT") == "YES",
                        url,
                    )
                )
        elif line and not line.startswith("#") and pending is not None:
            variants.append((pending, urljoin(base, line)))
            pending = None

    if not variants:  # not a master playlist, so it is the video itself
        return [_Video(source.url)] if "#EXTINF" in playlist else []

    best: dict[int | None, tuple[int, _Video]] = {}
    lacking = False
    for attributes, url in variants:
        audio_url = None
        if group := [item for item in renditions if item.group == attributes.get("AUDIO")]:
            chosen = _pick_audio(group, audio)
            if chosen is None:
                lacking = True
                continue
            audio_url = chosen.url
        # Some playlists declare 640x360 for video that is 854x480, their NAME is right.
        named = re.fullmatch(r"(\d+)p", attributes.get("NAME", ""))
        size = named or re.fullmatch(r"\d+x(\d+)", attributes.get("RESOLUTION", ""))
        height = int(size[1]) if size else None
        bandwidth = attributes.get("BANDWIDTH", "")
        rate = int(bandwidth) if bandwidth.isdigit() else 0
        usable = _is_http(url) and (audio_url is None or _is_http(audio_url))
        if usable and (height not in best or rate > best[height][0]):
            best[height] = (rate, _Video(url, height, audio_url))
    if lacking and not best:
        return None
    return [video for _, video in best.values()]


def _finished[T](future: Future[T]) -> T | None:
    """The result of a request that made it in time."""
    if future.done() and not future.cancelled():
        return future.result()
    return None


# --- the provider --------------------------------------------------------------------------


class Miruro(Provider):
    name: ClassVar[str] = "miruro"

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self._client = httpx.Client(
            transport=transport,
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
            timeout=_SITE_TIMEOUT,
        )
        self._watch_paths: dict[str, str] = {}

    def close(self) -> None:
        self._client.close()

    def search(self, query: str) -> list[Anime]:
        """Return the first page of the site's results (up to 24)."""
        # Stray key codes and undecodable bytes from a terminal cannot be searched for.
        query = "".join(
            c for c in query if c.isspace() or unicodedata.category(c) not in ("Cc", "Cs")
        )
        query = " ".join(query.split())[:_QUERY_LIMIT].strip()
        if not query:
            return []
        page = self._load("/search/__data.json", {"q": query})
        if isinstance(page, _ErrorPage):
            raise ProviderUnavailable(f"miruro.cx could not search (error {page.status}).")
        if not isinstance(page, _Page):
            raise _changed("no search page")
        if error := page.data.get("error"):
            raise ProviderUnavailable(f"miruro.cx could not search: {error}")
        # Another mode would list other things, with ids that mean something else.
        if page.data.get("mode", "anime") != "anime":
            raise _changed("it did not search for anime")
        filters = _expect(page.data.get("filters"), dict, "search filters")
        # Without this check a renamed parameter would return popular titles as matches.
        if _fold(filters.get("q")) != _fold(query):
            raise _changed("it ignored the search query")
        return [_anime(item) for item in _dicts(page.data.get("items"), "search results")]

    def episodes(self, anime: Anime, audio: Audio = Audio.SUB) -> list[Episode]:
        page = self._watch_page(anime, 1, exact=False)
        media = _expect(page.data.get("media"), dict, "title data")
        limit = _counted(media, audio)
        if limit is None and audio is Audio.SUB and _sources(page.resolve("sourcesData"), audio):
            # Some titles with video have no "sub" count; the site then uses the aired count.
            limit = _positive(media["episodeCounts"]["raw"])
            if limit is None:
                raise _changed("video without an episode count")
        listing = _expect(page.resolve("episodesData"), dict, "episode list")
        rows = _dicts(listing.get("episodes"), "episode list")
        if limit is None:
            return []
        if not rows:
            raise ProviderUnavailable(
                f"miruro.cx sent no episode list for {anime.title}. Try again later."
            )
        found: dict[int, Episode] = {}
        beyond = False
        for row in rows:
            number = row.get("number")
            if type(number) not in (int, float):
                raise _changed("an episode without a number")
            # The list has every aired episode, the count says how far this version goes.
            # Only positive whole numbers can be asked for.
            beyond = beyond or number > limit
            if 1 <= number <= limit and number == int(number):
                provider_id = None if row.get("id") is None else str(row["id"])
                title = _episode_title(row.get("title"))
                found.setdefault(int(number), Episode(float(number), title, provider_id))
        if not found and beyond:
            raise _changed("episode numbers that do not fit the episode count")
        return [found[number] for number in sorted(found)]

    def streams(self, anime: Anime, episode: Episode, audio: Audio = Audio.SUB) -> list[Stream]:
        what = f"episode {episode.label} of {anime.title}"
        version = "English dub" if audio is Audio.DUB else "subtitled video"
        if episode.number < 1 or not episode.number.is_integer():
            raise NotFound(f"miruro.cx has no {what}.")
        number = int(episode.number)
        page = self._watch_page(anime, number, exact=True)
        data = page.resolve("sourcesData")
        sources = _sources(data, audio)
        if data is not None and data.get("episodeNumber") != number:
            raise _changed("video sources of another episode")
        if not sources:
            media = _expect(page.data.get("media"), dict, "title data")
            if number <= (_counted(media, audio) or 0):
                raise ProviderUnavailable(
                    f"miruro.cx lists a {version} for {what} but offers no video that "
                    "anime-cli can play. Try again later."
                )
            raise NotFound(f"miruro.cx has no {version} for {what}.")
        streams, wrong_audio = self._open(sources, audio)
        if streams:
            return streams
        if wrong_audio:
            raise NotFound(f"miruro.cx has no {version} for {what}.")
        raise ProviderUnavailable(
            f"No video server gave a playable stream for {what}. Try again later."
        )

    def _load(self, path: str, params: Mapping[str, str | int]) -> _Page | _Redirect | _ErrorPage:
        try:
            response = self._client.get(BASE_URL + path, params=params)
        except httpx.TimeoutException as error:
            raise ProviderUnavailable("miruro.cx did not answer in time.") from error
        except httpx.HTTPError as error:
            reason = str(error) or type(error).__name__
            raise ProviderUnavailable(f"Could not reach miruro.cx: {reason}") from error
        challenge = response.headers.get("cf-mitigated") == "challenge"
        if challenge or "<title>Just a moment" in response.text[:2000]:
            raise ProviderUnavailable(
                "miruro.cx asked for a browser check, which anime-cli cannot pass."
            )
        if response.status_code != 200:
            raise ProviderUnavailable(
                f"miruro.cx refused the request (HTTP {response.status_code})."
            )
        return _parse_page(response.text)

    def _watch_page(self, anime: Anime, number: int, *, exact: bool) -> _Page:
        """Load the player page. With ``exact`` it must be the page of episode ``number``."""
        gone = f"miruro.cx no longer has {anime.title}."
        if not _ID.fullmatch(anime.provider_id):
            raise NotFound(gone)
        path = self._watch_paths.get(anime.provider_id, f"/watch/{anime.provider_id}")
        for _ in range(4):
            page = self._load(f"{path}/__data.json", {"ep": number})
            if isinstance(page, _Page):
                self._watch_paths[anime.provider_id] = path
                return page
            if isinstance(page, _ErrorPage):
                if page.status == 404:
                    said = f" The site says: {page.message}" if page.message else ""
                    raise NotFound(gone + said)
                raise ProviderUnavailable(
                    f"miruro.cx failed to open {anime.title} (error {page.status})."
                )
            # It redirects to the address with the title's name, and from an episode that
            # does not exist to one that does.
            target = urlsplit(page.location)
            if target.path == "/":
                raise NotFound(gone)
            if not _WATCH_PATH.fullmatch(target.path):
                raise _changed("a redirect to an unknown page")
            wanted = parse_qs(target.query).get("ep", [str(number)])[0]
            if wanted != str(number):
                if exact:
                    raise NotFound(f"miruro.cx has no episode {number} of {anime.title}.")
                if not wanted.isdigit():
                    raise _changed("a redirect to an unknown episode")
                number = int(wanted)
            path = target.path
        raise _changed("redirects in a loop")

    def _playlist(self, source: _Source) -> tuple[str, str] | None:
        try:
            response = self._client.get(source.url, headers=source.headers, timeout=_HOST_TIMEOUT)
            response.raise_for_status()
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
            log.debug("%s: %s", source.server, type(error).__name__)
            return None
        if not response.text.lstrip().startswith("#EXTM3U"):
            log.debug("%s: not a playlist", source.server)
            return None
        return str(response.url), response.text

    def _refused(self, url: str, headers: Mapping[str, str]) -> bool:
        try:
            response = self._client.get(
                url, headers={**headers, "Range": "bytes=0-0"}, timeout=_HOST_TIMEOUT
            )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            return False
        return response.status_code in (401, 403)

    def _open(self, sources: list[_Source], audio: Audio) -> tuple[list[Stream], bool]:
        """Read every server's playlist at once.

        Returns the streams, best first, and whether the only thing wrong with all servers
        is that none has the wanted audio.
        """

        def host_key(url: str, source: _Source) -> tuple[str, str | None]:
            return urlsplit(url).netloc, source.headers.get("Referer")

        with DaemonPool(24) as pool:  # quitting must not wait for a video host
            playlists = [
                pool.submit(self._playlist, source) if source.format == "hls" else None
                for source in sources
            ]
            # A subtitle host may accept one server's Referer and refuse another's. The player
            # has a single set of headers, so ask once for each combination.
            checks = {}
            for source in sources:
                for subtitle in source.subtitles:
                    key = host_key(subtitle.url, source)
                    if key not in checks:
                        checks[key] = pool.submit(self._refused, subtitle.url, source.headers)
            wait([*filter(None, playlists), *checks.values()], timeout=_HOST_DEADLINE)

        ranked: list[tuple[tuple[int, bool, int, bool, int], Stream]] = []
        failed = wrong_audio = False
        for position, (source, future) in enumerate(zip(sources, playlists, strict=True)):
            videos: list[_Video] | None = [_Video(source.url)]
            if future is not None:
                playlist = _finished(future)
                try:
                    videos = _videos(source, *playlist, audio) if playlist else []
                except ValueError:  # a malformed address in this server's playlist
                    videos = []
            if not videos:
                wrong_audio = wrong_audio or videos is None
                failed = failed or videos is not None
                continue
            subtitles = tuple(
                subtitle
                for subtitle in source.subtitles
                if not _finished(checks[host_key(subtitle.url, source)])
            )
            # "ssub" video is usually clean, so without an English file it may have no subtitles.
            doubtful = source.track == "ssub" and not any(
                s.language == "en" and not _signs_only(s) for s in subtitles
            )
            hardsub = source.track == "sub"
            rank = (
                _PREFERENCE.index(source.provider)
                if source.provider in _PREFERENCE
                else len(_PREFERENCE)
            )
            for video in videos:
                key = (-(video.height or 0), doubtful, rank, hardsub, position)
                stream = Stream(
                    url=video.url,
                    server=source.server,
                    height=video.height,
                    headers=dict(source.headers),
                    audio_url=video.audio_url,
                    subtitles=subtitles,
                )
                ranked.append((key, stream))
        streams = [stream for _, stream in sorted(ranked, key=lambda item: item[0])]
        return streams, wrong_audio and not failed
