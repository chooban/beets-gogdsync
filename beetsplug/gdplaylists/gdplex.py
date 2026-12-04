import argparse
import os
import pathlib
import re
import traceback
from typing import Any, Generator

import yaml
from beets import config, ui
from beets.dbcore.query import MatchQuery, OrQuery
from beets.library import Library
from beets.plugins import BeetsPlugin
from plexapi import exceptions
from plexapi.playlist import Playlist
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

    @staticmethod
    def _track_key(title, disc, track) -> tuple[str, int, int]:
        """A tolerance-light identity for a track: title plus disc/track numbers.

        Punctuation and album titles are deliberately left out so slightly
        different tagging between beets and Plex doesn't make every track look
        like a gap.
        """
        normalised = re.sub(r"[^\w]+", "", str(title)).casefold()
        return (normalised, int(disc or 0), int(track or 0))

    def _library_tracks(self, lib: Library, tracks) -> list[dict[str, Any]]:
        """Return the library items for a show's tracks, in playlist order."""
        if not tracks:
            return []

        queries = [MatchQuery("mb_trackid", t["mbid"], fast=True) for t in tracks]
        with lib.transaction():
            found = lib.items(OrQuery(queries))

        by_mbid = {}
        for item in found:
            by_mbid.setdefault(item.mb_trackid, item)

        entries = []
        for t in tracks:
            item = by_mbid.get(t["mbid"])
            if item is None:
                continue
            entries.append(
                {
                    "title": item.title,
                    "album": item.album,
                    "disc": item.disc,
                    "track": item.track,
                }
            )
        return entries

    def _search_plex_track(self, entry):
        """Find the Plex track matching one library entry, or None."""
        try:
            results = self.music.searchTracks(title=entry["title"])
        except Exception as e:
            self._log.warning("Search failed for track '{}': {}", entry["title"], e)
            return None

        for r in results:
            if r.parentTitle == entry["album"]:
                if r.parentIndex == entry["disc"] and r.index == entry["track"]:
                    return r

        for r in results:
            if r.parentTitle == entry["album"]:
                return r

        if len(results) == 1:
            return results[0]

        return None

    def _create_playlist(
        self,
        lib: Library,
        title: str,
        tracks,
        existing: list[Playlist] | None = None,
        dry_run: bool = False,
    ) -> str:
        """Create or update one Plex playlist. Returns a short status string."""
        entries = self._library_tracks(lib, tracks)
        if not entries:
            self._log.debug("No tracks found for {}", title)
            return "empty"

        existing = existing or []
        if len(existing) > 1:
            self._log.warning(
                "{} playlists named '{}' found; consolidating to one",
                len(existing),
                title,
            )

        existing_items = []
        for pl in existing:
            existing_items.extend(pl.items())

        # Map what's already in the playlist by track key, so we only need to
        # search Plex for the tracks that aren't there yet.
        present = {}
        for item in existing_items:
            key = self._track_key(item.title, item.parentIndex, item.index)
            present.setdefault(key, item)

        gaps = [
            e
            for e in entries
            if self._track_key(e["title"], e["disc"], e["track"]) not in present
        ]

        if gaps:
            self._log.info(
                "{}: {} gap(s) to fill ({} of {} tracks present)",
                title,
                len(gaps),
                len(entries) - len(gaps),
                len(entries),
            )

        not_found = []
        for entry in gaps:
            key = self._track_key(entry["title"], entry["disc"], entry["track"])
            if key in present:
                continue
            match = self._search_plex_track(entry)
            if match is None:
                not_found.append(entry["title"])
            else:
                present[key] = match

        wanted = [
            present[self._track_key(e["title"], e["disc"], e["track"])]
            for e in entries
            if self._track_key(e["title"], e["disc"], e["track"]) in present
        ]

        if not wanted:
            self._log.debug("No tracks found in Plex for {}", title)
            return "empty"

        current_keys = [
            self._track_key(i.title, i.parentIndex, i.index) for i in existing_items
        ]
        wanted_keys = [
            self._track_key(i.title, i.parentIndex, i.index) for i in wanted
        ]

        if current_keys == wanted_keys:
            self._log.info("{}: up to date ({} tracks)", title, len(wanted))
            if not_found:
                self._log.warning(
                    "{} track(s) not in Plex for '{}': {}",
                    len(not_found),
                    title,
                    ", ".join(not_found),
                )
            return "unchanged"

        missing = len(set(wanted_keys) - set(current_keys))
        extra = len(set(current_keys) - set(wanted_keys))
        reasons = []
        if len(existing) > 1:
            reasons.append(f"{len(existing)} duplicate playlists")
        if missing:
            reasons.append(f"{missing} missing")
        if extra:
            reasons.append(f"{extra} extra")
        if not reasons:
            reasons.append("wrong order")
        reason = ", ".join(reasons)

        if dry_run:
            print(f"{title}: would update ({reason})")
            if not_found:
                print(f"{title}: not in Plex: {', '.join(not_found)}")
            return "would-update"

        self._log.info("{}: updating ({})", title, reason)

        try:
            assert self.plex is not None
            # Create the replacement before removing the old copies so a
            # failure can't leave the show without a playlist.
            self.plex.createPlaylist(title, section=self.music, items=wanted)
            for pl in existing:
                pl.delete()
            self._log.info(
                "Created Plex playlist '{}' with {} tracks", title, len(wanted)
            )
        except Exception as e:
            traceback.print_exc()
            self._log.error("Error creating playlist: {}", e)
            return "error"

        if not_found:
            self._log.warning(
                "{} track(s) not in Plex for '{}': {}",
                len(not_found),
                title,
                ", ".join(not_found),
            )

        return "created"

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

    def existing_playlists(self) -> dict[str, list[Playlist]]:
        """All audio playlists on the server, grouped by title."""
        assert self.plex is not None
        playlists: dict[str, list[Playlist]] = {}
        for pl in self.plex.playlists(playlistType="audio"):
            playlists.setdefault(pl.title, []).append(pl)
        return playlists

    def sync(self, lib, playlist=None, dry_run=False):
        self.setup()

        existing = self.existing_playlists()
        counts: dict[str, int] = {}
        for data in self.playlists(playlist):
            result = self._create_playlist(
                lib,
                data["title"],
                data["tracks"],
                existing=existing.get(data["title"]),
                dry_run=dry_run,
            )
            counts[result] = counts.get(result, 0) + 1

        labels = {
            "created": "updated",
            "unchanged": "up to date",
            "would-update": "would update",
            "empty": "skipped (no library tracks)",
            "error": "failed",
        }
        summary = ", ".join(
            f"{counts[key]} {label}"
            for key, label in labels.items()
            if counts.get(key)
        )
        print(f"Done: {summary or 'nothing to do'}")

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
        parser.add_argument(
            "--dry-run",
            action="store_true",
            dest="dry_run",
            help="report which playlists would be updated, without changing Plex",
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
        sync_parser.add_argument(
            "--dry-run",
            action="store_true",
            dest="dry_run",
            help="report which playlists would be updated, without changing Plex",
        )

        super(SyncCommand, self).__init__(
            self.name, parser, self.help, aliases=self.aliases
        )

    def sync(self, lib, opts):
        o = vars(opts)
        if o.get("list_playlists"):
            self.plugin.list_playlists()
            return
        self.plugin.sync(lib, o.get("playlist"), dry_run=o.get("dry_run", False))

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
