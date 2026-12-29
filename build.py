"""Builds a static Stremio catalog of unseen movies and series from your Stremio history.
Runs in GitHub Actions. Logs are public on a public repo, so only counts are printed."""
import datetime, gzip, io, json, os, pathlib, time, urllib.parse, urllib.request

STREMIO = "https://api.strem.io/api/"
TMDB = "https://api.themoviedb.org/3"
SEEDS, PICKS, MIN_VOTES = 60, 80, 50
IMDB_RATINGS = "https://datasets.imdbws.com/title.ratings.tsv.gz"
MIN_RATING, IMDB_MIN_VOTES = 6.0, 1000   # quality cut-off uses IMDb ratings
# Movies from before MODERN_FROM must be especially good, and still rank lower.
MODERN_FROM = "2000"
OLD_MIN_RATING, OLD_WEIGHT = 7.5, 0.5

def fetch(url, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", "User-Agent": "stremio-picks", **(headers or {})}
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data, h), timeout=60) as r:
                return json.load(r)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(3)

def imdb_ratings():
    """IMDb id -> (rating, votes), keeping only titles that could pass the cut-off."""
    req = urllib.request.Request(IMDB_RATINGS, headers={"User-Agent": "stremio-picks"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = gzip.decompress(r.read())
    ratings = {}
    lines = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")
    next(lines)  # header
    for line in lines:
        tid, rating, votes = line.split("\t")
        if float(rating) >= MIN_RATING and int(votes) >= IMDB_MIN_VOTES:
            ratings[tid] = (float(rating), int(votes))
    if not ratings:
        raise SystemExit("IMDb ratings file was empty, so the previous lists were left in place.")
    return ratings

def stremio(method, body):
    res = fetch(STREMIO + method, body)
    if res.get("error"):
        raise SystemExit(f"Stremio '{method}' failed. Check the two STREMIO secrets.")
    return res["result"]

def tmdb(path, **params):
    key = os.environ["TMDB_API_KEY"].strip()
    headers = {}
    if len(key) > 40:            # v4 read access token
        headers["Authorization"] = "Bearer " + key
    else:                        # v3 API key
        params["api_key"] = key
    return fetch(f"{TMDB}{path}?{urllib.parse.urlencode(params)}", headers=headers)

def library():
    key = stremio("login", {"type": "Login", "email": os.environ["STREMIO_EMAIL"].strip(),
                            "password": os.environ["STREMIO_PASSWORD"], "facebook": False})["authKey"]
    try:
        return stremio("datastoreGet", {"authKey": key, "collection": "libraryItem",
                                        "ids": [], "all": True})
    finally:
        try:
            stremio("logout", {"authKey": key})
        except BaseException:
            pass

def watched(item):
    s = item.get("state") or {}
    return bool(s.get("flaggedWatched") or s.get("timesWatched")
                or (s.get("overallTimeWatched") or 0) > (0 if item.get("type") == "series" else 20 * 60 * 1000))

def tmdb_id(stremio_id, kind):
    if stremio_id.startswith("tmdb:"):
        return int(stremio_id.split(":")[1])
    if stremio_id.startswith("tt"):
        found = tmdb(f"/find/{stremio_id}", external_source="imdb_id")[f"{kind}_results"]
        return found[0]["id"] if found else None
    return None

def picks(items, stremio_type, ratings):
    kind, title, date = (("movie", "title", "release_date") if stremio_type == "movie"
                         else ("tv", "name", "first_air_date"))
    # Anything in the library at all (even one episode) is treated as seen.
    seen_ids = {i["_id"] for i in items}
    seen_names = {(i.get("name") or "").casefold() for i in items if i.get("type") == stremio_type}
    seeds = sorted((i for i in items if i.get("type") == stremio_type and watched(i)),
                   key=lambda i: (i.get("state") or {}).get("lastWatched") or "", reverse=True)[:SEEDS]
    print(f"{stremio_type}: using {len(seeds)} recently watched")

    scores, info = {}, {}
    for rank, item in enumerate(seeds):
        try:
            tid = tmdb_id(item["_id"], kind)
            recs = tmdb(f"/{kind}/{tid}/recommendations")["results"] if tid else []
        except Exception:
            continue
        weight = 1 - rank / (2 * SEEDS)
        for pos, r in enumerate(recs):
            scores[r["id"]] = scores.get(r["id"], 0) + weight * (1 - pos / 40)
            info[r["id"]] = r

    today = datetime.date.today().isoformat()
    metas = []
    # Better rated titles move up: the match score is scaled by the rating squared.
    def old(t):
        return stremio_type == "movie" and (info[t].get(date) or "") < MODERN_FROM

    ranked = sorted(scores, key=lambda t: scores[t] * (info[t].get("vote_average", 0) / 10) ** 2
                    * (OLD_WEIGHT if old(t) else 1), reverse=True)
    for tid in ranked:
        r = info[tid]
        released = r.get(date) or ""
        if (not released or released > today or r.get("vote_count", 0) < MIN_VOTES
                or f"tmdb:{tid}" in seen_ids or r.get(title, "").casefold() in seen_names):
            continue
        try:
            imdb = tmdb(f"/{kind}/{tid}/external_ids").get("imdb_id")
        except Exception:
            continue
        if not imdb or imdb in seen_ids or imdb not in ratings:
            continue
        if old(tid) and ratings[imdb][0] < OLD_MIN_RATING:
            continue
        metas.append({"id": imdb, "type": stremio_type, "name": r[title],
                      "poster": f"https://image.tmdb.org/t/p/w342{r['poster_path']}" if r.get("poster_path") else None,
                      "description": r.get("overview", ""), "releaseInfo": released[:4]})
        if len(metas) == PICKS:
            break
    if not metas:
        raise SystemExit(f"No {stremio_type} picks produced, so the previous lists were left in place.")
    return metas

def main():
    items = library()
    print(f"Library: {len(items)} titles")
    ratings = imdb_ratings()
    out = pathlib.Path("public")
    for stremio_type in ("movie", "series"):
        metas = picks(items, stremio_type, ratings)
        (out / "catalog" / stremio_type).mkdir(parents=True, exist_ok=True)
        (out / "catalog" / stremio_type / "picks.json").write_text(json.dumps({"metas": metas}))
        print(f"Wrote {len(metas)} {stremio_type} picks")
    (out / "manifest.json").write_text(json.dumps({
        "id": "community.stremiopicks", "version": "1.1.0", "name": "My Picks",
        "description": "Movies and series you haven't seen, based on your history. Uses TMDB data but is not endorsed or certified by TMDB.",
        "resources": ["catalog"], "types": ["movie", "series"], "idPrefixes": ["tt"],
        "catalogs": [{"type": t, "id": "picks", "name": "Recommended for you"} for t in ("movie", "series")]}))

if __name__ == "__main__":
    main()
