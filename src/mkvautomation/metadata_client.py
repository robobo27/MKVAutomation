"""TMDB metadata client and title/filename normalization utilities."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import re
from typing import Any

import httpx

from mkvautomation.secrets import redact_secrets

TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_IMG_BASE = "https://image.tmdb.org/t/p/w185"

_TV_GENRES: dict[int, str] = {
    16: "Animation",
    18: "Drama",
    35: "Comedy",
    37: "Western",
    80: "Crime",
    99: "Documentary",
    9648: "Mystery",
    10751: "Family",
    10759: "Action & Adventure",
    10762: "Kids",
    10763: "News",
    10764: "Reality",
    10765: "Sci-Fi & Fantasy",
    10766: "Soap",
    10767: "Talk",
    10768: "War & Politics",
}

_MOVIE_GENRES: dict[int, str] = {
    12: "Adventure",
    14: "Fantasy",
    16: "Animation",
    18: "Drama",
    27: "Horror",
    28: "Action",
    35: "Comedy",
    36: "History",
    37: "Western",
    53: "Thriller",
    80: "Crime",
    99: "Documentary",
    878: "Sci-Fi",
    9648: "Mystery",
    10402: "Music",
    10749: "Romance",
    10751: "Family",
    10752: "War",
    10770: "TV Movie",
}

_EDITION_RE = re.compile(r"\s*\{edition\s*-\s*([^}]+)\}", re.IGNORECASE)
_YEAR_RE = re.compile(r"\((\d{4})\)\s*$")
_MAKEMKV_SUFFIX_RE = re.compile(r"[-_](?:[A-Za-z]+\d*)?_t\d+$")
_ILLEGAL_WIN_RE = re.compile(r'[<>"/\\|?*]')


def normalize_plex_edition(edition: str) -> str:
    """Normalize '{edition - Name}' to exact Plex syntax '{edition-Name}'."""
    m = _EDITION_RE.search(edition)
    if not m:
        return edition.strip()
    val = re.sub(r"\s+", " ", m.group(1)).strip()
    return f"{{edition-{val}}}"


def sanitize_windows_filename(title: str) -> str:
    """Convert canonical title to Windows-safe filename matching library convention (':' -> '-')."""
    s = title.replace(": ", "- ").replace(":", "-")
    s = _ILLEGAL_WIN_RE.sub("", s)
    s = re.sub(r"\s{2,}", " ", s).strip().rstrip(".")
    return s


def clean_search_query(raw: str) -> str:
    """Clean a folder name or disc volume label for TMDB search."""
    s = _EDITION_RE.sub("", raw)
    s = _YEAR_RE.sub("", s)
    s = _MAKEMKV_SUFFIX_RE.sub("", s)
    s = s.replace("_", " ")
    # Convert folder-style "Title- Subtitle" back to space for search
    s = re.sub(r"\s*-\s*", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def strip_edition(name: str) -> tuple[str, str | None]:
    """Return (base_name, normalized '{edition-Name}' or None)."""
    m = _EDITION_RE.search(name)
    if not m:
        return name.strip(), None
    edition_norm = normalize_plex_edition(m.group(0))
    base = _EDITION_RE.sub("", name).strip()
    return base, edition_norm


def extract_year(name: str) -> str | None:
    """Extract trailing (YYYY) year from a folder/file name if present."""
    base, _ = strip_edition(name)
    m = _YEAR_RE.search(base)
    return m.group(1) if m else None


def format_plex_movie_names(
    title: str,
    year: str | int | None = None,
    edition: str | None = None,
) -> tuple[str, str]:
    """Return (Plex Windows filename 'Title (YYYY) {edition-Name}.mkv', canonical container title)."""
    clean_title = title.strip()
    fname_stem = clean_title
    yr = str(year).strip() if year else ""
    if yr and len(yr) == 4 and yr.isdigit() and f"({yr})" not in fname_stem:
        fname_stem = f"{fname_stem} ({yr})"
    if edition:
        norm_ed = normalize_plex_edition(edition)
        if norm_ed.lower() not in fname_stem.lower():
            fname_stem = f"{fname_stem} {norm_ed}"
    return f"{sanitize_windows_filename(fname_stem)}.mkv", clean_title


class TmdbClient:
    """Thin TMDB v3 REST client using httpx."""

    def __init__(self, api_key: str, timeout: float = 12.0) -> None:
        self.api_key = api_key.strip()
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        client: httpx.Client | None = None,
    ) -> dict[str, Any]:
        if not self.configured:
            return {}
        q = dict(params or {})
        headers: dict[str, str] = {}
        if self.api_key.startswith("eyJ") and len(self.api_key) > 40:
            headers["Authorization"] = f"Bearer {self.api_key}"
        else:
            q["api_key"] = self.api_key
        try:
            if client is not None:
                resp = client.get(f"{TMDB_BASE}{path}", params=q, headers=headers)
                resp.raise_for_status()
                return resp.json()
            with httpx.Client(timeout=self.timeout) as own_client:
                resp = own_client.get(f"{TMDB_BASE}{path}", params=q, headers=headers)
                resp.raise_for_status()
                return resp.json()
        except httpx.HTTPError as exc:
            raise RuntimeError(redact_secrets(str(exc))) from None

    @staticmethod
    def _fallback_genres(item: dict[str, Any], genre_map: dict[int, str]) -> list[str]:
        out: list[str] = []
        for gid in item.get("genre_ids") or []:
            name = genre_map.get(gid)
            if name:
                out.append(name)
        return out

    def search_movie(
        self,
        query: str,
        runtime_sec: float | None = None,
        limit: int = 12,
        year: int | None = None,
    ) -> list[dict[str, Any]]:
        """Search movies on TMDB with full details and rank by runtime proximity when runtime_sec is known."""
        if not self.configured:
            return []
        cleaned = clean_search_query(query)
        if not cleaned:
            return []
        clamped = max(1, min(20, int(limit)))
        search_params: dict[str, Any] = {"query": cleaned, "include_adult": "false"}
        if year is not None:
            search_params["year"] = str(int(year))

        with httpx.Client(timeout=self.timeout) as shared_client:
            data = self._get("/search/movie", search_params, client=shared_client)
            results = (data.get("results") or [])[:clamped]

            def _fetch_detail(mid: Any) -> dict[str, Any]:
                if not mid:
                    return {}
                try:
                    return self._get(f"/movie/{mid}", client=shared_client)
                except Exception:
                    return {}

            with ThreadPoolExecutor(max_workers=6) as pool:
                details_list = list(pool.map(lambda it: _fetch_detail(it.get("id")), results))

        enriched: list[dict[str, Any]] = []
        for item, details in zip(results, details_list):
            mid = item.get("id")
            runtime_min = details.get("runtime") if isinstance(details, dict) else None
            diff_sec: float | None = None
            if runtime_sec and runtime_sec > 0 and runtime_min:
                diff_sec = abs(runtime_sec - runtime_min * 60)

            detail_genres = [
                g.get("name")
                for g in (details.get("genres") or [])
                if isinstance(g, dict) and g.get("name")
            ]
            genres = detail_genres or self._fallback_genres(item, _MOVIE_GENRES)
            poster_path = (details.get("poster_path") if isinstance(details, dict) else None) or item.get("poster_path") or ""
            rel_date = item.get("release_date") or (details.get("release_date") if isinstance(details, dict) else "") or ""
            vote_avg = item.get("vote_average")
            enriched.append(
                {
                    "id": mid,
                    "title": item.get("title") or (details.get("title") if isinstance(details, dict) else "") or "",
                    "original_title": item.get("original_title") or (details.get("original_title") if isinstance(details, dict) else "") or "",
                    "release_date": rel_date,
                    "year": rel_date[:4],
                    "runtime_min": runtime_min,
                    "runtime_diff_sec": round(diff_sec, 1) if diff_sec is not None else None,
                    "genres": genres,
                    "tagline": (details.get("tagline") if isinstance(details, dict) else "") or "",
                    "status": (details.get("status") if isinstance(details, dict) else "") or "",
                    "overview": (item.get("overview") or (details.get("overview") if isinstance(details, dict) else "") or "")[:320],
                    "vote_average": round(float(vote_avg), 1) if isinstance(vote_avg, (int, float)) else None,
                    "vote_count": item.get("vote_count") or 0,
                    "original_language": item.get("original_language") or "",
                    "poster_url": f"{TMDB_IMG_BASE}{poster_path}" if poster_path else "",
                    "tmdb_url": f"https://www.themoviedb.org/movie/{mid}" if mid else "",
                }
            )

        if runtime_sec and runtime_sec > 0:
            enriched.sort(
                key=lambda x: (
                    x["runtime_diff_sec"] is None,
                    x["runtime_diff_sec"] if x["runtime_diff_sec"] is not None else 999999,
                )
            )
        return enriched

    def search_tv(
        self,
        query: str,
        limit: int = 12,
        year: int | None = None,
    ) -> list[dict[str, Any]]:
        """Search TV series on TMDB with full details (networks, genres, seasons/episodes, year span)."""
        if not self.configured:
            return []
        cleaned = clean_search_query(query)
        if not cleaned:
            return []
        clamped = max(1, min(20, int(limit)))
        search_params: dict[str, Any] = {"query": cleaned, "include_adult": "false"}
        if year is not None:
            search_params["first_air_date_year"] = str(int(year))

        with httpx.Client(timeout=self.timeout) as shared_client:
            data = self._get("/search/tv", search_params, client=shared_client)
            results = (data.get("results") or [])[:clamped]

            def _fetch_detail(tid: Any) -> dict[str, Any]:
                if not tid:
                    return {}
                try:
                    return self._get(f"/tv/{tid}", client=shared_client)
                except Exception:
                    return {}

            with ThreadPoolExecutor(max_workers=6) as pool:
                details_list = list(pool.map(lambda it: _fetch_detail(it.get("id")), results))

        out: list[dict[str, Any]] = []
        for item, details in zip(results, details_list):
            tid = item.get("id")
            d = details if isinstance(details, dict) else {}
            first_air = item.get("first_air_date") or d.get("first_air_date") or ""
            last_air = d.get("last_air_date") or ""
            first_year = first_air[:4]
            last_year = last_air[:4]
            status = d.get("status") or ""

            if first_year and status == "Returning Series":
                year_span = f"{first_year}–Present"
            elif first_year and last_year and last_year != first_year:
                year_span = f"{first_year}–{last_year}"
            else:
                year_span = first_year

            detail_genres = [
                g.get("name") for g in (d.get("genres") or []) if isinstance(g, dict) and g.get("name")
            ]
            genres = detail_genres or self._fallback_genres(item, _TV_GENRES)
            networks = [
                n.get("name") for n in (d.get("networks") or []) if isinstance(n, dict) and n.get("name")
            ]
            ep_runtimes = [r for r in (d.get("episode_run_time") or []) if isinstance(r, int) and r > 0]
            poster_path = d.get("poster_path") or item.get("poster_path") or ""
            vote_avg = item.get("vote_average")
            out.append(
                {
                    "id": tid,
                    "name": item.get("name") or d.get("name") or "",
                    "original_name": item.get("original_name") or d.get("original_name") or "",
                    "first_air_date": first_air,
                    "last_air_date": last_air,
                    "year": first_year,
                    "year_span": year_span,
                    "status": status,
                    "number_of_seasons": d.get("number_of_seasons"),
                    "number_of_episodes": d.get("number_of_episodes"),
                    "episode_runtime_min": ep_runtimes[0] if ep_runtimes else None,
                    "networks": networks,
                    "genres": genres,
                    "origin_country": item.get("origin_country") or d.get("origin_country") or [],
                    "original_language": item.get("original_language") or d.get("original_language") or "",
                    "vote_average": round(float(vote_avg), 1) if isinstance(vote_avg, (int, float)) else None,
                    "vote_count": item.get("vote_count") or 0,
                    "overview": (item.get("overview") or d.get("overview") or "")[:320],
                    "poster_url": f"{TMDB_IMG_BASE}{poster_path}" if poster_path else "",
                    "tmdb_url": f"https://www.themoviedb.org/tv/{tid}" if tid else "",
                }
            )
        return out

    def get_tv_season(self, tv_id: int, season_number: int) -> list[dict[str, Any]]:
        """Fetch episode metadata for a TV season from TMDB."""
        if not self.configured:
            return []
        data = self._get(f"/tv/{tv_id}/season/{season_number}")
        episodes: list[dict[str, Any]] = []
        for ep in data.get("episodes", []):
            episodes.append(
                {
                    "season_number": ep.get("season_number", season_number),
                    "episode_number": ep.get("episode_number"),
                    "name": ep.get("name") or "",
                    "runtime": ep.get("runtime"),
                    "air_date": ep.get("air_date") or "",
                    "overview": ep.get("overview") or "",
                }
            )
        return episodes
