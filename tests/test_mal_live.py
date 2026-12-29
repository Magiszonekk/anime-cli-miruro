"""Talks to the real MyAnimeList: MAL_CLIENT_ID=... uv run pytest -m live"""

import os
from datetime import date

import pytest
from anime_cli.mal import Airing, MyAnimeList, season_at
from anime_cli.models import Audio
from anime_cli.session import open_title

from anime_cli_miruro.miruro import Miruro

pytestmark = pytest.mark.live


@pytest.fixture
def mal():
    client_id = os.environ.get("MAL_CLIENT_ID")
    if not client_id:
        pytest.skip("needs MAL_CLIENT_ID")
    with MyAnimeList(client_id) as mal:
        yield mal


def test_popular_titles_are_found_on_the_video_site(mal):
    titles = mal.season(*season_at(date.today()))
    out = [title.anime for title in titles if title.airing is not Airing.UPCOMING]

    with Miruro() as site:
        for anime in out[:3]:
            found, episodes = open_title(site, anime, Audio.SUB)
            assert found.mal_id == anime.mal_id
            assert episodes
