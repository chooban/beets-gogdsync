import argparse
import os
import pathlib
import traceback
from typing import Any, Generator

import yaml
from beets import config, ui
from beets.dbcore.query import MatchQuery
from beets.library import Library
from beets.plugins import BeetsPlugin
from plexapi import exceptions
from plexapi.server import PlexServer
from py_markdown_table.markdown_table import markdown_table


class GdPlaylists(BeetsPlugin):
    def __init__(self):
        super().__init__()

        self.config_dir = config.config_dir()

        config["plex"].add(
            {
                "host": "localhost",
                "port": "",
                "token": "",
                "library_name": "Music",
                "secure": False,
                "ignore_cert_errors": False,
            }
        )

        config["plex"]["token"].redact = True
        protocol = "https" if config["plex"]["secure"].get() else "http"

        baseurl = f"{protocol}://" + config["plex"]["host"].get()

        self.plex_url = baseurl
        self.plex: PlexServer | None = None
        self.music = None

    def setup(self):
        if self.plex is not None:
            return

        try:
            self._log.debug("Attempting to connect to {}", self.plex_url)
            self.plex = PlexServer(self.plex_url, config["plex"]["token"].get())
            self._log.debug("Connection established")
        except exceptions.Unauthorized:
            raise ui.UserError("Plex authorization failed")

        try:
            self.music = self.plex.library.section(config["plex"]["library_name"].get())
        except exceptions.NotFound:
            raise ui.UserError(f"{config['plex']['library_name']} library not found")

    def _check_playlist(
        self,
        lib: Library,
        title: str,
        tracks: list[dict[str, Any]],
    ) -> tuple[str, int, dict[str, list[str]]]:
        """Looks through the library to find out how many tracks it contains from each playlist.

        Returns a tuple:
            * playlist title
            * percentage of tracks found
            * dict of releases that have missing tracks, and their missing tracks
        """
        found_count = 0
        missing_tracks = []
        with lib.transaction():
            for t in tracks:
                query = MatchQuery("mb_trackid", t["mbid"], fast=True)
                found = lib.items(query)
                if found:
                    found_count = found_count + 1
                else:
                    missing_tracks.append(t)

        found_pct = int(found_count / len(tracks) * 100)

        releases = dict()
        if len(missing_tracks):
            for t in missing_tracks:
                disc, track_number = t["release_position"].split("-")
                release_title = t["release_title"]

                missing_discs = releases.get(release_title, {})
                if disc in missing_discs:
                    missing_discs[disc].append(int(track_number))
                else:
                    missing_discs[disc] = [int(track_number)]

                releases[release_title] = missing_discs

            for title, discs in releases.items():
                disc_infos = []
                for k, v in discs.items():
                    disc_infos.append(f"Disc {k}: {compress_ranges(sorted(v))}")
                releases[title] = disc_infos
        else:
            releases = {t["release_title"]: [] for t in tracks}

        return (title, found_pct, releases)

    def _create_playlist(self, lib: Library, title, tracks):

        self._log.info(f"Looking for tracks for {title}")
        with lib.transaction():
            track_entries = []
            for t in tracks:
                query = MatchQuery("mb_trackid", t["mbid"], fast=True)
                found = lib.items(query)
                if found:
                    item = found[0]
                    track_entries.append(
                        {
                            "title": item.title,
                            "album": item.album,
                            "disc": item.disc,
                            "track": item.track,
                        }
                    )

        if len(track_entries) == 0:
            self._log.debug("No tracks found for {}", title)
            return

        plex_items = []
        not_found = []

        for entry in track_entries:
            try:
                self._log.debug("Searching for {}", entry["title"])
                results = self.music.searchTracks(title=entry["title"])
            except Exception as e:
                self._log.warning(
                    "Search failed for track '{}': {}", entry["title"], e
                )
                not_found.append(entry["title"])
                continue

            match = None
            for r in results:
                if r.parentTitle == entry["album"]:
                    if r.parentIndex == entry["disc"] and r.index == entry["track"]:
                        match = r
                        break

            if not match:
                for r in results:
                    if r.parentTitle == entry["album"]:
                        match = r
                        break

            if not match and len(results) == 1:
                match = results[0]

            if match:
                plex_items.append(match)
            else:
                not_found.append(entry["title"])

        if not_found:
            self._log.warning(
                "{} / {} tracks not found in Plex for '{}': {}",
                len(not_found),
                len(track_entries),
                title,
                ", ".join(not_found[:5]),
            )

        if not plex_items:
            self._log.debug("No tracks found in Plex for {}", title)
            return

        try:
            assert self.plex is not None
            self.plex.createPlaylist(title, section=self.music, items=plex_items)
            self._log.info(
                "Created Plex playlist '{}' with {} tracks", title, len(plex_items)
            )
        except Exception as e:
            traceback.print_exc()
            self._log.error("Error creating playlist: {}", e)

    def _playlist_data(self) -> Generator[tuple[pathlib.Path, dict[str, Any]], None, None]:
        base = pathlib.Path(
            os.path.join(pathlib.Path(__file__).parent.absolute(), "playlists")
        )

        paths = sorted(str(i) for i in base.iterdir() if not i.is_dir())

        for item in paths:
            path = pathlib.Path(item)
            with open(item, "r") as _f:
                yield path, yaml.safe_load(_f)

    def playlists(self, playlist: str | None = None) -> Generator[dict[str, Any], None, None]:
        for path, data in self._playlist_data():
            if playlist is None:
                yield data
            elif path.stem == playlist or playlist.lower() in data["title"].lower():
                yield data

    def list_playlists(self):
        for path, data in self._playlist_data():
            print(f"{path.stem}\t{data['title']}")

    def sync(self, lib, playlist=None):
        self.setup()

        for data in self.playlists(playlist):
            self._create_playlist(lib, data["title"], data["tracks"])

    def list(self, lib, *, missing_only: bool = False):
        """Lists the releases found in the current library"""
        pl_data = []
        for data in self.playlists():
            print(f"Checking {data['title']}")
            pl_data.append(
                self._check_playlist(
                    lib,
                    data["title"],
                    data["tracks"],
                )
            )

        md_data = []
        for p in pl_data:
            if missing_only and p[1] < 100 or not missing_only:
                md_data.append(
                    {
                        "title": p[0],
                        "completeness": p[1],
                        "missing": ",".join(
                            [f"{k} ({', '.join(v)})" for k, v in p[2].items()]
                        ),
                    }
                )

        markdown = markdown_table(md_data).get_markdown()
        print(markdown)

    def commands(self) -> tuple[()]:
        sync_cmd = SyncCommand(self)
        list_cmd = ListCommand(self)

        return tuple([sync_cmd, list_cmd])


class ListCommand(ui.Subcommand):
    name = "gdlist"
    aliases = ()
    help = "List the releases found in the local database"

    def __init__(self, plugin: GdPlaylists):
        self.plugin = plugin

        parser = argparse.ArgumentParser()
        parser.add_argument("-m", "--missing", action="store_true")

        super(ListCommand, self).__init__(
            self.name, parser, self.help, aliases=self.aliases
        )

    def func(self, lib, opts, _):
        v = vars(opts)
        self.plugin.list(lib, missing_only=v.get("missing"))

    def parse_args(self, args):
        return self.parser.parse_args(args), []


class SyncCommand(ui.Subcommand):
    name = "gdplex"
    aliases = ()
    help = "Sync Grateful Dead live releases as plex playlists"

    def __init__(self, plugin: GdPlaylists):
        self.plugin = plugin

        parser = argparse.ArgumentParser()
        parser.set_defaults(func=self.sync)
        parser.add_argument(
            "--list",
            action="store_true",
            dest="list_playlists",
            help="list available playlist dates and titles, then exit",
        )

        subparsers = parser.add_subparsers(
            prog=parser.prog + " gdplex", dest="command", required=False
        )

        sync_parser = subparsers.add_parser("sync")
        sync_parser.set_defaults(func=self.sync)
        sync_parser.add_argument(
            "--playlist",
            dest="playlist",
            metavar="DATE",
            help="only sync the playlist for the given show date (YYYY-MM-DD)",
        )
        sync_parser.add_argument(
            "--list",
            action="store_true",
            dest="list_playlists",
            help="list available playlist dates and titles, then exit",
        )

        super(SyncCommand, self).__init__(
            self.name, parser, self.help, aliases=self.aliases
        )

    def sync(self, lib, opts):
        o = vars(opts)
        if o.get("list_playlists"):
            self.plugin.list_playlists()
            return
        self.plugin.sync(lib, o.get("playlist"))

    def func(self, lib, opts, _):
        opts.func(lib, opts)

    def parse_args(self, args):
        return self.parser.parse_args(args), []


def compress_ranges(nums):
    if not nums:
        return ""

    result = []
    start = nums[0]
    end = nums[0]

    for i in range(1, len(nums)):
        if nums[i] == end + 1:
            end = nums[i]
        else:
            if start == end:
                result.append(str(start))
            else:
                result.append(f"{start}-{end}")
            start = end = nums[i]

    if start == end:
        result.append(str(start))
    else:
        result.append(f"{start}-{end}")

    return ", ".join(result)
