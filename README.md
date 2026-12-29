# anime-cli-miruro

The video source for [anime-cli](https://github.com/Magiszonekk/anime-cli) that plays from miruro.cx.

anime-cli is the program: it plays anime from the terminal, picks up where you stopped and keeps
your MyAnimeList up to date. It has no video source of its own, this package adds one. The keys and
commands are in [its README](https://github.com/Magiszonekk/anime-cli#usage).

## Install

One command installs both. If you already have anime-cli,
[uninstall that one first](#if-you-already-have-anime-cli).

What the program keeps and sends is said in the
[privacy policy of anime-cli](https://github.com/Magiszonekk/anime-cli/blob/main/PRIVACY.md). By installing
it you agree to that.

On Arch Linux:

```sh
sudo pacman -S --needed git mpv fzf python-pipx
pipx install git+https://github.com/Magiszonekk/anime-cli-miruro
```

Then start it with `anime`. If the shell cannot find it, run `pipx ensurepath` and open a new
terminal. To update both, run `pipx reinstall anime-cli-miruro`.

On Ubuntu 24.04 the first line is `sudo apt install git mpv fzf pipx`. Other systems need Python 3.12
or newer, git, [mpv](https://mpv.io), [fzf](https://github.com/junegunn/fzf) and
[pipx](https://pipx.pypa.io), but have not been tested. The `anime-cli` package on PyPI is a
different project.

### If you already have anime-cli

Up to 0.4.0 this source was a part of anime-cli. Uninstall that one before you install this package:

```sh
pipx uninstall anime-cli
```

Otherwise `anime` goes on starting the old version, because pipx does not replace the command of
another package. The same goes for a newer anime-cli that you have installed without a source. If you
did it the other way round and `anime` is gone, `pipx reinstall anime-cli-miruro` brings it back.

Your history and your MyAnimeList login stay, they are kept in `~/.local/share/anime-cli`.

## Where the videos come from

They are streamed from miruro.cx, a site this project has no ties to. This package hosts nothing.
When the site changes, playback can break until the package is updated.

## Development

```sh
uv sync --upgrade       # gets the newest anime-cli, like an installation does
uv run pytest
uv run pytest -m live   # talks to the real site and needs ffmpeg, one test needs MAL_CLIENT_ID
```

## License

MIT
