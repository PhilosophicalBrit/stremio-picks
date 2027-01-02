"""Builds a static Stremio catalog of unseen movies and series from your Stremio history.
Runs in GitHub Actions. Logs are public on a public repo, so only counts are printed."""
import datetime, gzip, io, json, os, pathlib, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

STREMIO = "https://api.strem.io/api/"
TMDB = "https://api.themoviedb.org/3"
SEEDS, MIN_VOTES = 60, 50
# What gets in, for both movies and series, lives in criteria.json.
CRITERIA = json.loads(pathlib.Path(__file__).with_name("criteria.json").read_text())
IMDB_RATINGS = "https://datasets.imdbws.com/title.ratings.tsv.gz"
MIN_RATING, IMDB_MIN_VOTES = CRITERIA["imdb_min_rating"], CRITERIA["imdb_min_votes"]
# Titles from before MODERN_FROM must be especially good, and still rank lower.
MODERN_FROM = str(CRITERIA["modern_from"])
OLD_MIN_RATING, OLD_WEIGHT = CRITERIA["old_min_imdb_rating"], CRITERIA["old_score_weight"]
PICKS = CRITERIA["picks_per_list"]
JW_SEEDS, DISLIKE = 200, 0.75   # newest JustWatch likes used; penalty per disliked title
# Variety: picks left unwatched slip down the row for a while, then come back.
FRONT, GRACE = CRITERIA["front_of_row"], CRITERIA["days_before_slipping"]
STEP = CRITERIA["places_slipped_per_day"]
BACK_TIRE, RECOVER, CYCLE = 0.35, 0.5, 10
POOL = 3   # candidates checked per list, as a multiple of the list size
ANIMATION = 16   # TMDB genre id
STATE_FILE = "state.json"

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

def norm(title):
    return "".join(c for c in title.casefold() if c.isalnum())

def justwatch():
    """Optional JUSTWATCH secret: lines of m|t~title~year~l|d|blank, newest first."""
    rows = []
    for line in os.environ.get("JUSTWATCH", "").splitlines():
        parts = line.strip().split("~")
        if len(parts) >= 4 and parts[0] in ("m", "t") and parts[-2].isdigit():
            rows.append(("movie" if parts[0] == "m" else "series", "~".join(parts[1:-2]),
                         int(parts[-2]), parts[-1]))
    return rows

def rated_in_stremio():
    """Optional LIKED_URL / LOVED_URL secrets (the add-ons' private install links).
    -> {(type, id): weight}. Errors are swallowed so the links never reach the public log."""
    out = {}
    for var, weight in (("LIKED_URL", 1.5), ("LOVED_URL", 2.0)):
        url = os.environ.get(var, "").strip().replace("stremio://", "https://")
        if not url:
            continue
        try:
            base = url.rsplit("/manifest.json", 1)[0]
            for c in fetch(base + "/manifest.json")["catalogs"]:
                metas = fetch(f"{base}/catalog/{c['type']}/{urllib.parse.quote(c['id'])}.json")["metas"]
                for m in metas:
                    out[(c["type"], m["id"])] = weight
                print(f"{var} {c['type']}: {len(metas)}")
        except Exception:
            print(f"Could not read {var}; carrying on without it")
    return out

def search(kind, title, year):
    field = "primary_release_year" if kind == "movie" else "first_air_date_year"
    found = tmdb(f"/search/{kind}", query=title, **{field: year})["results"]
    return found[0]["id"] if found else None

def recommendations(kind, seed):
    """seed is (weight, stremio id or None, title, year)."""
    weight, sid, title, year = seed
    try:
        tid = tmdb_id(sid, kind) if sid else search(kind, title, year)
        return weight, tmdb(f"/{kind}/{tid}/recommendations")["results"] if tid else []
    except Exception:
        return weight, []

def finished_date(tid):
    """When a series ended. One that is still running counts as modern."""
    try:
        show = tmdb(f"/tv/{tid}")
    except Exception:
        return tid, None          # unknown: fall back to the first-aired date
    if show.get("status") in ("Ended", "Canceled"):
        return tid, show.get("last_air_date") or None
    return tid, "9999"

def is_anime(details):
    """Japanese animation, or anything TMDB tags as anime. Other animation is fine."""
    if not any(g.get("id") == ANIMATION for g in details.get("genres") or []):
        return False
    keywords = details.get("keywords") or {}
    tags = keywords.get("keywords") or keywords.get("results") or []   # movie / tv
    return (details.get("original_language") == "ja"
            or any(k.get("name", "").casefold() == "anime" for k in tags))

def details(kind, tid):
    try:
        return tmdb(f"/{kind}/{tid}", append_to_response="external_ids,keywords")
    except Exception:
        return None

def collection_parts(cid, today):
    """The released films of a TMDB collection, oldest first. None if it can't be read."""
    try:
        parts = tmdb(f"/collection/{cid}")["parts"]
    except Exception:
        return None
    out = [p for p in parts if "0000" < (p.get("release_date") or "") <= today]
    return sorted(out, key=lambda p: (p["release_date"], p["id"]))

def rotate(candidates, tired):
    """Best-first candidates -> the row, after moving down the ones ignored lately."""
    def place(pair):
        rank, meta = pair
        return rank + STEP * max(0, tired.get(meta["id"], 0) - GRACE), rank
    return [m for _, m in sorted(enumerate(candidates), key=place)][:PICKS]

def tire(row, tired):
    """One day's update: listed titles tire (front of the row fastest), others recover."""
    new = {i: t - RECOVER for i, t in tired.items() if t > RECOVER}
    for pos, meta in enumerate(row):
        t = tired.get(meta["id"], 0) + (1 if pos < FRONT else BACK_TIRE)
        new[meta["id"]] = round(t, 2) if t < CYCLE else 0   # start afresh
    return new

def previous_state():
    """Yesterday's tiredness, read back from the published site."""
    owner, _, repo = os.environ.get("GITHUB_REPOSITORY", "").partition("/")
    if not repo:
        return {}
    try:
        return fetch(f"https://{owner.lower()}.github.io/{repo}/{STATE_FILE}")
    except Exception:
        print("No previous variety state; starting fresh")
        return {}

def picks(items, stremio_type, ratings, history=(), rated=None, tired=None):
    kind, title, date = (("movie", "title", "release_date") if stremio_type == "movie"
                         else ("tv", "name", "first_air_date"))
    # Anything in the library at all (even one episode) is treated as seen.
    seen_ids = {i["_id"] for i in items}
    seen_names = {(i.get("name") or "").casefold() for i in items if i.get("type") == stremio_type}
    seeds = sorted((i for i in items if i.get("type") == stremio_type and watched(i)),
                   key=lambda i: (i.get("state") or {}).get("lastWatched") or "", reverse=True)[:SEEDS]
    print(f"{stremio_type}: using {len(seeds)} recently watched")

    mine = [h for h in history if h[0] == stremio_type]
    jw_seen = {(norm(t), y) for _, t, y, _ in mine}
    liked = [h for h in mine if h[3] == "l"][:JW_SEEDS]
    seed_list = [(1 - rank / (2 * SEEDS), i["_id"], None, None) for rank, i in enumerate(seeds)]
    seed_list += [(1 - rank / (2 * JW_SEEDS), None, t, y) for rank, (_, t, y, _) in enumerate(liked)]
    seed_list += [(w, sid, None, None) for (kind_, sid), w in (rated or {}).items() if kind_ == stremio_type]
    seed_list += [(-DISLIKE, None, t, y) for _, t, y, f in mine if f == "d"]
    print(f"{stremio_type}: {len(mine)} from JustWatch, {len(seed_list)} seeds")

    scores, info = {}, {}
    with ThreadPoolExecutor(8) as pool:
        for weight, recs in pool.map(lambda x: recommendations(kind, x), seed_list):
            for pos, r in enumerate(recs):
                scores[r["id"]] = scores.get(r["id"], 0) + weight * (1 - pos / 40)
                info[r["id"]] = r

    today = datetime.date.today().isoformat()
    candidates = {}
    # Better rated titles move up: the match score is scaled by the rating squared.
    # Movies are dated by release, series by when they finished.
    dated = {t: info[t].get(date) or "" for t in scores}
    if stremio_type == "series":
        early = [t for t in scores if scores[t] > 0 and dated[t] < MODERN_FROM]
        with ThreadPoolExecutor(8) as pool:
            for t, ended in pool.map(finished_date, early):
                dated[t] = ended or dated[t]

    def old(t):
        return dated[t] < MODERN_FROM

    ranked = sorted(scores, key=lambda t: scores[t] * (info[t].get("vote_average", 0) / 10) ** 2
                    * (OLD_WEIGHT if old(t) else 1), reverse=True)
    def suitable(tid):
        r = info[tid]
        released = r.get(date) or ""
        if scores[tid] <= 0:
            return False
        year = int(released[:4] or 0)
        if any((norm(r.get(title, "")), year + d) in jw_seen for d in (-1, 0, 1)):
            return False
        return not (not released or released > today or r.get("vote_count", 0) < MIN_VOTES
                    or f"tmdb:{tid}" in seen_ids or r.get(title, "").casefold() in seen_names)

    # "Watched" is stricter than "in the library": a saved but unplayed film doesn't count
    # as having seen the earlier part of a series of films.
    watched_ids = {i["_id"] for i in items if watched(i)} | {sid for _, sid in rated or {}}

    def have_seen(part):
        year = int(part["release_date"][:4])
        if (f"tmdb:{part['id']}" in watched_ids
                or any((norm(part.get("title", "")), year + d) in jw_seen for d in (-1, 0, 1))):
            return True
        d = details(kind, part["id"])
        return bool(d) and (d.get("external_ids") or {}).get("imdb_id") in watched_ids

    def meta(r, imdb):
        return {"id": imdb, "type": stremio_type, "name": r[title],
                "poster": f"https://image.tmdb.org/t/p/w342{r['poster_path']}" if r.get("poster_path") else None,
                "description": r.get("overview", ""), "releaseInfo": r[date][:4]}

    swapped = set()

    def in_order(tid, collection, own):
        """A sequel is only shown once the earlier films are seen. Otherwise the first unseen
        one takes its place, whatever its rating or age."""
        parts = collection_parts(collection["id"], today)
        if parts is None:
            return None
        for part in parts:
            if part["id"] == tid:
                return own
            if have_seen(part):
                continue
            d = details(kind, part["id"])
            imdb = d and (d.get("external_ids") or {}).get("imdb_id")
            if not imdb or is_anime(d):
                return None
            swapped.add(imdb)
            return meta(part, imdb)
        return own

    def candidate(tid):
        d = details(kind, tid)
        if not d or is_anime(d):
            return None
        imdb = (d.get("external_ids") or {}).get("imdb_id")
        if not imdb or imdb in seen_ids or imdb not in ratings:
            return None
        if old(tid) and ratings[imdb][0] < OLD_MIN_RATING:
            return None
        own = meta(info[tid], imdb)
        collection = d.get("belongs_to_collection")   # only films have these
        return in_order(tid, collection, own) if collection else own

    # Collect more than a row's worth, so there is something to rotate in.
    queue = [t for t in ranked if suitable(t)]
    with ThreadPoolExecutor(8) as pool:
        for start in range(0, len(queue), PICKS):
            # Several sequels can lead to the same first film, so keep each id once.
            for m in filter(None, pool.map(candidate, queue[start:start + PICKS])):
                candidates.setdefault(m["id"], m)
            if len(candidates) >= POOL * PICKS:
                break
    metas = rotate(list(candidates.values())[:POOL * PICKS], tired or {})
    if not metas:
        raise SystemExit(f"No {stremio_type} picks produced, so the previous lists were left in place.")
    if stremio_type == "movie":
        print(f"{stremio_type}: {sum(m['id'] in swapped for m in metas)} picks are an earlier film "
              "shown in place of a sequel")
    return metas

def main():
    items = library()
    print(f"Library: {len(items)} titles")
    ratings = imdb_ratings()
    history, rated = justwatch(), rated_in_stremio()
    seen_ids = {i["_id"] for i in items}
    items = items + [{"_id": sid, "type": t} for t, sid in rated if sid not in seen_ids]
    out = pathlib.Path("public")
    # Re-runs on the same day start from the same point, so they don't count twice.
    state, today = previous_state(), datetime.date.today().isoformat()
    before = state.get("before" if state.get("date") == today else "after") or {}
    after = {}
    for stremio_type in ("movie", "series"):
        tired = before.get(stremio_type) or {}
        metas = picks(items, stremio_type, ratings, history, rated, tired)
        after[stremio_type] = tire(metas, tired)
        (out / "catalog" / stremio_type).mkdir(parents=True, exist_ok=True)
        (out / "catalog" / stremio_type / "picks.json").write_text(json.dumps({"metas": metas}))
        print(f"Wrote {len(metas)} {stremio_type} picks")
    (out / STATE_FILE).write_text(json.dumps({"date": today, "before": before, "after": after}))
    (out / "manifest.json").write_text(json.dumps({
        "id": "community.stremiopicks", "version": "1.1.0", "name": "My Picks",
        "description": "Movies and series you haven't seen, based on your history. Uses TMDB data but is not endorsed or certified by TMDB.",
        "resources": ["catalog"], "types": ["movie", "series"], "idPrefixes": ["tt"],
        "catalogs": [{"type": t, "id": "picks", "name": "Recommended for you"} for t in ("movie", "series")]}))

if __name__ == "__main__":
    main()
