"""The installed package, the way anime-cli and pipx see it."""

from anime_cli.cli import main
from anime_cli.providers import default_provider, installed_source

from anime_cli_miruro.miruro import Miruro


def test_anime_cli_finds_the_source_and_opens_it():
    assert installed_source().dist.name == "anime-cli-miruro"

    with default_provider() as provider:
        assert isinstance(provider, Miruro)
        assert provider.name == "miruro"  # the history of every user has it with each title


def test_the_package_brings_the_command():
    commands = installed_source().dist.entry_points.select(group="console_scripts")

    assert {command.name: command.load() for command in commands} == {"anime": main}
