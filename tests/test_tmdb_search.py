from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from mkvautomation import config
from mkvautomation.app import create_app
from mkvautomation.metadata_client import TmdbClient


def _mock_json_resp(payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = payload
    return resp


def test_tmdb_search_tv_enriches_remakes_and_filters_year():
    def fake_get(url: str, params=None, headers=None):
        if url.endswith("/search/tv"):
            assert params["query"] == "Avatar the Last Airbender"
            return _mock_json_resp(
                {
                    "results": [
                        {
                            "id": 246,
                            "name": "Avatar: The Last Airbender",
                            "original_name": "Avatar: The Last Airbender",
                            "first_air_date": "2005-02-21",
                            "overview": "Animated elemental bending epic.",
                            "origin_country": ["US"],
                            "original_language": "en",
                            "vote_average": 8.74,
                            "vote_count": 4100,
                            "poster_path": "/avatar2005.jpg",
                            "genre_ids": [16, 10759, 10765],
                        },
                        {
                            "id": 82452,
                            "name": "Avatar: The Last Airbender",
                            "original_name": "Avatar: The Last Airbender",
                            "first_air_date": "2024-02-22",
                            "overview": "Live-action adaptation on Netflix.",
                            "origin_country": ["US"],
                            "original_language": "en",
                            "vote_average": 7.82,
                            "vote_count": 900,
                            "poster_path": "/avatar2024.jpg",
                            "genre_ids": [10759, 10765, 18],
                        },
                    ]
                }
            )
        if url.endswith("/tv/246"):
            return _mock_json_resp(
                {
                    "id": 246,
                    "last_air_date": "2008-07-19",
                    "status": "Ended",
                    "number_of_seasons": 3,
                    "number_of_episodes": 61,
                    "networks": [{"name": "Nickelodeon"}],
                    "genres": [{"name": "Animation"}, {"name": "Action & Adventure"}],
                    "episode_run_time": [25],
                }
            )
        if url.endswith("/tv/82452"):
            return _mock_json_resp(
                {
                    "id": 82452,
                    "last_air_date": "2024-02-22",
                    "status": "Returning Series",
                    "number_of_seasons": 1,
                    "number_of_episodes": 8,
                    "networks": [{"name": "Netflix"}],
                    "genres": [{"name": "Sci-Fi & Fantasy"}, {"name": "Drama"}],
                    "episode_run_time": [54],
                }
            )
        return _mock_json_resp({})

    client = TmdbClient("tmdb_test_key")
    with patch("mkvautomation.metadata_client.httpx.Client") as mock_cls:
        mock_http = mock_cls.return_value.__enter__.return_value
        mock_http.get.side_effect = fake_get
        rows = client.search_tv("Avatar the Last Airbender", limit=12)

    assert len(rows) == 2
    s2005, s2024 = rows[0], rows[1]
    assert s2005["year_span"] == "2005–2008"
    assert s2005["networks"] == ["Nickelodeon"]
    assert s2005["genres"] == ["Animation", "Action & Adventure"]
    assert s2005["number_of_seasons"] == 3
    assert s2005["number_of_episodes"] == 61
    assert s2005["status"] == "Ended"
    assert s2005["poster_url"] == "https://image.tmdb.org/t/p/w185/avatar2005.jpg"
    assert s2005["tmdb_url"] == "https://www.themoviedb.org/tv/246"

    assert s2024["year_span"] == "2024–Present"
    assert s2024["networks"] == ["Netflix"]
    assert s2024["number_of_seasons"] == 1
    assert s2024["number_of_episodes"] == 8

    # Year filter passes first_air_date_year
    seen_params: list[dict] = []

    def fake_year_get(url: str, params=None, headers=None):
        if url.endswith("/search/tv"):
            seen_params.append(dict(params or {}))
            return _mock_json_resp({"results": []})
        return _mock_json_resp({})

    with patch("mkvautomation.metadata_client.httpx.Client") as mock_cls:
        mock_cls.return_value.__enter__.return_value.get.side_effect = fake_year_get
        client.search_tv("Avatar", year=2005, limit=15)

    assert seen_params and seen_params[0]["first_air_date_year"] == "2005"


def test_tmdb_search_movie_enriches_and_sorts_by_runtime():
    def fake_get(url: str, params=None, headers=None):
        if url.endswith("/search/movie"):
            return _mock_json_resp(
                {
                    "results": [
                        {
                            "id": 101,
                            "title": "Dune",
                            "release_date": "1984-12-14",
                            "overview": "1984 David Lynch adaptation.",
                            "vote_average": 6.2,
                            "original_language": "en",
                            "poster_path": "/dune1984.jpg",
                        },
                        {
                            "id": 102,
                            "title": "Dune",
                            "release_date": "2021-09-15",
                            "overview": "2021 Denis Villeneuve adaptation.",
                            "vote_average": 7.8,
                            "original_language": "en",
                            "poster_path": "/dune2021.jpg",
                        },
                    ]
                }
            )
        if url.endswith("/movie/101"):
            return _mock_json_resp({"runtime": 137, "genres": [{"name": "Sci-Fi"}], "tagline": "A world beyond"})
        if url.endswith("/movie/102"):
            return _mock_json_resp({"runtime": 155, "genres": [{"name": "Sci-Fi"}, {"name": "Adventure"}], "tagline": "It begins"})
        return _mock_json_resp({})

    client = TmdbClient("tmdb_test_key")
    with patch("mkvautomation.metadata_client.httpx.Client") as mock_cls:
        mock_cls.return_value.__enter__.return_value.get.side_effect = fake_get
        rows = client.search_movie("Dune", runtime_sec=155 * 60, limit=12)

    assert [r["id"] for r in rows] == [102, 101]
    assert rows[0]["runtime_min"] == 155
    assert rows[0]["runtime_diff_sec"] == 0.0
    assert rows[0]["genres"] == ["Sci-Fi", "Adventure"]
    assert rows[0]["poster_url"].endswith("/dune2021.jpg")
    assert rows[0]["tmdb_url"] == "https://www.themoviedb.org/movie/102"


def test_api_tmdb_endpoints_and_ui_markers(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(config, "DEFAULT_CONFIG_PATH", cfg_path)
    config.save_config(config.AppConfig(tmdb_api_key="fake_tmdb_key"), config_path=cfg_path)

    app = create_app(enable_watcher=False)
    with TestClient(app) as client:
        r_idx = client.get("/")
        assert r_idx.status_code == 200
        assert "tmdbTvYear" in r_idx.text
        assert "tmdbMovieYear" in r_idx.text

        r_js = client.get("/static/app.js")
        assert r_js.status_code == 200
        assert "renderTmdbTvMatches" in r_js.text
        assert "tmdb-card" in r_js.text

        with patch("mkvautomation.app.TmdbClient.search_tv", return_value=[{"id": 246, "name": "Avatar: The Last Airbender", "year_span": "2005–2008"}]) as m_tv:
            r_tv = client.get("/api/tmdb/search-tv?query=Avatar&year=2005&limit=15")
            assert r_tv.status_code == 200
            assert r_tv.json()["configured"] is True
            assert len(r_tv.json()["results"]) == 1
            m_tv.assert_called_once_with("Avatar", limit=15, year=2005)

        with patch("mkvautomation.app.TmdbClient.search_movie", return_value=[{"id": 102, "title": "Dune", "year": "2021"}]) as m_mv:
            r_mv = client.get("/api/tmdb/search-movie?query=Dune&year=2021&limit=10")
            assert r_mv.status_code == 200
            assert len(r_mv.json()["results"]) == 1
            m_mv.assert_called_once_with("Dune", None, limit=10, year=2021)
