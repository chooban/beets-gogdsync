# beets-gogd-plex

A plugin for [beets](https://github.com/beetbox/beets) to create playlists for live Grateful Dead releases in your library.

It came about because I wanted to be able to listen to individual shows with their tracks in the right order, as opposed 
to the disc order which might have been changed to fit more onto the discs.


# Features

* Creates Plex playlists from releases it finds in your collection
* Updates the same playlists if you add more releases to your library


It does this by matching the tracks for each show against your library by
Musicbrainz track IDs (so your library will need to be properly tagged) and
creating the Plex playlist directly via the Plex API.


# Installation

```sh
python3 -m pip install beets-gdplaylists

```


# Configuration

Enabled the plugin:

```yaml
plugins:
    - gdplaylists
```

Ensure your plex connection is configured:

```yaml
plex:
    host: localhost
    secure: false
    token: &lt;your token here&gt;
    library_name: "Music"
```


# Usage

```sh
beet gdplex                                # sync all shows
beet gdplex sync --playlist 1977-11-06     # sync a single show
beet gdplex --list                         # list available shows (date + title)
beet gdplex sync --dry-run                 # report gaps without changing Plex
```

Syncing checks the existing Plex playlists first and only touches a show whose
playlist is missing tracks, has extra tracks, or is in the wrong order. Shows
that are already complete are skipped, so repeat runs are quick.

By default it's very quiet, you can use `beet -vv gdplex` to see what it's doing.
