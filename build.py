"""Builds a static Stremio catalog of unseen movies from your Stremio history.
Runs in GitHub Actions. Logs are public on a public repo, so only counts are printed."""
import datetime, json, os, pathlib, time, urllib.parse, urllib.request

STREMIO = "https://api.strem.io/api/"
TMDB = "https://api.themoviedb.org/3"
SEEDS, PICKS, MIN_VOTES = 60, 80, 50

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
                or (s.get("overallTimeWatched") or 0) > 20 * 60 * 1000)

def tmdb_id(stremio_id):
    if stremio_id.startswith("tmdb:"):
        return int(stremio_id.split(":")[1])
    if stremio_id.startswith("tt"):
        found = tmdb(f"/find/{stremio_id}", external_source="imdb_id")["movie_results"]
        return found[0]["id"] if found else None
    return None

def main():
    items = library()
    # Anything in the library at all is treated as seen or already known.
    seen_ids = {i["_id"] for i in items}
    seen_names = {(i.get("name") or "").casefold() for i in items if i.get("type") == "movie"}
    seeds = sorted((i for i in items if i.get("type") == "movie" and watched(i)),
                   key=lambda i: (i.get("state") or {}).get("lastWatched") or "", reverse=True)[:SEEDS]
    print(f"Library: {len(items)} titles, using {len(seeds)} recent movies")

    scores, info = {}, {}
    for rank, item in enumerate(seeds):
        try:
            mid = tmdb_id(item["_id"])
            recs = tmdb(f"/movie/{mid}/recommendations")["results"] if mid else []
        except Exception:
            continue
        weight = 1 - rank / (2 * SEEDS)
        for pos, m in enumerate(recs):
            scores[m["id"]] = scores.get(m["id"], 0) + weight * (1 - pos / 40)
            info[m["id"]] = m

    today = datetime.date.today().isoformat()
    metas = []
    for mid in sorted(scores, key=scores.get, reverse=True):
        m = info[mid]
        released = m.get("release_date") or ""
        if (not released or released > today or m.get("vote_count", 0) < MIN_VOTES
                or f"tmdb:{mid}" in seen_ids or m.get("title", "").casefold() in seen_names):
            continue
        try:
            imdb = tmdb(f"/movie/{mid}/external_ids").get("imdb_id")
        except Exception:
            continue
        if not imdb or imdb in seen_ids:
            continue
        metas.append({"id": imdb, "type": "movie", "name": m["title"],
                      "poster": f"https://image.tmdb.org/t/p/w342{m['poster_path']}" if m.get("poster_path") else None,
                      "description": m.get("overview", ""), "releaseInfo": released[:4]})
        if len(metas) == PICKS:
            break
    if not metas:
        raise SystemExit("No picks produced, so the previous list was left in place.")

    out = pathlib.Path("public")
    (out / "catalog/movie").mkdir(parents=True, exist_ok=True)
    (out / "catalog/movie/picks.json").write_text(json.dumps({"metas": metas}))
    (out / "manifest.json").write_text(json.dumps({
        "id": "community.stremiopicks", "version": "1.0.0", "name": "My Picks",
        "description": "Movies you haven't seen, based on your history. Uses TMDB data but is not endorsed or certified by TMDB.",
        "resources": ["catalog"], "types": ["movie"], "idPrefixes": ["tt"],
        "catalogs": [{"type": "movie", "id": "picks", "name": "Recommended for you"}]}))
    print(f"Wrote {len(metas)} picks")

if __name__ == "__main__":
    main()
