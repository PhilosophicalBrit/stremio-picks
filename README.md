# stremio-picks
Nightly "Recommended for you" row for Stremio.
Install: https://philosophicalbrit.github.io/stremio-picks/manifest.json

Uses the TMDB API but is not endorsed or certified by TMDB.

Information courtesy of IMDb (https://www.imdb.com). Used with permission.

Edit `criteria.json` to change what gets picked (applies to movies and series). A finished series is dated by its last episode; a running one counts as modern.

Anime is left out (Japanese animation, or anything TMDB tags as anime). Other animation stays.

Picks you leave unwatched slip down the row after a few days so others get a turn. Nothing is banned: they work their way back. The counts are kept in `state.json` on the published site.

A sequel is only recommended once you've watched the earlier films in its collection. Until then the first one you haven't watched takes its place, whatever its rating or age.
