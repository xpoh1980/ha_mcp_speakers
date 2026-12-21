import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import random
import sqlite3
import sys
import threading
import types
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ADDON_DIR = str(Path(__file__).resolve().parent.parent)
if ADDON_DIR not in sys.path:
    sys.path.insert(0, ADDON_DIR)

import wave_engine as we
import panel
import server


class _FakeResp:
    def __init__(self, body_bytes: bytes):
        self._buf = io.BytesIO(body_bytes)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeOpener:
    def __init__(self, handler):
        self._handler = handler
        self.calls = []

    def open(self, req, timeout=None):
        self.calls.append((req.full_url, timeout))
        return self._handler(req)


class _FakeWS:
    def __init__(self, script):
        """script: callable(parsed_msg) -> list[dict] frames to enqueue."""
        self.script = script
        self.sent = []
        self.closed = False
        self._queue = asyncio.Queue()
        self._queue.put_nowait(json.dumps({"server_version": "2.11.1", "schema_version": 133}))

    async def send(self, data):
        msg = json.loads(data)
        self.sent.append(msg)
        for frame in self.script(msg):
            await self._queue.put(json.dumps(frame))

    async def recv(self):
        return await self._queue.get()

    async def close(self):
        self.closed = True


def _empty_deezer():
    class _EmptyDZ:
        def search_artist(self, query, limit=3):
            return [], None

        def artist_related(self, artist_id, limit=10):
            return [], None

        def artist_top_tracks(self, artist_id, limit=10, fallback_artist=""):
            return [], None

        def search_track(self, query, limit=10):
            return [], None

    return _EmptyDZ()


def _empty_listenbrainz():
    class _EmptyLB:
        def search_artist_mbid(self, artist):
            return None, None

        def similar_artists(self, artist_mbid, limit=10):
            return [], None

        def find_similar_artists(self, artist, limit=8):
            return [], None

    return _EmptyLB()


def _make_engine(tmp_path, options=None, lastfm=None, ma=None, rng_seed=42, deezer=None, listenbrainz=None):
    db_path = str(tmp_path / "wave.db")
    opt_path = str(tmp_path / "options.json")
    if options is not None:
        Path(opt_path).write_text(json.dumps(options), encoding="utf-8")
    return we.WaveEngine(
        db_path=db_path,
        options_path=opt_path,
        lastfm_client=lastfm,
        ma_client=ma,
        rng=random.Random(rng_seed),
        deezer_client=deezer if deezer is not None else _empty_deezer(),
        listenbrainz_client=listenbrainz if listenbrainz is not None else _empty_listenbrainz(),
    )


def _offline_ma():
    def _fail(url):
        raise ConnectionRefusedError("mock offline")

    return we.MusicAssistantClient(ws_connect=_fail, timeout=0.5)


def test_init_db_profiles_and_schema(tmp_path):
    eng = _make_engine(tmp_path, ma=_offline_ma())
    try:
        profiles = eng.list_profiles()
        assert [p["name"] for p in profiles] == ["Виталий", "Алёна", "Макс", "Таня", "Дом"]
        conn = sqlite3.connect(eng.db_path)
        try:
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        finally:
            conn.close()
        assert ver == we.SCHEMA_VERSION
        assert mode.lower() == "wal"
        assert {"profiles", "feedback", "artist_weights", "playlists", "playlist_items", "settings", "wave_sessions"}.issubset(tables)
    finally:
        eng.close()


def test_migration_creates_atomic_backup_and_is_idempotent(tmp_path, monkeypatch):
    db_path = tmp_path / "wave.db"
    # Simulate an older v1 DB upgrading to v2.
    eng1 = _make_engine(tmp_path, ma=_offline_ma())
    eng1.create_playlist("Дом", "Legacy Playlist")
    eng1.close()

    monkeypatch.setattr(we, "SCHEMA_VERSION", 2)
    eng2 = we.WaveEngine(db_path=str(db_path), options_path=str(tmp_path / "missing.json"), ma_client=_offline_ma())
    try:
        bak = tmp_path / "wave.db.bak-v1"
        assert bak.is_file()
        assert eng2.list_playlists("Дом")[0]["name"] == "Legacy Playlist"
        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        finally:
            conn.close()
    finally:
        eng2.close()


def test_settings_masking_and_origin_pinning(tmp_path):
    eng = _make_engine(
        tmp_path,
        options={
            "ma_url": "http://192.168.100.5:8095",
            "ma_token": "super-secret-ma-token",
            "lastfm_api_key": "super-secret-lfm-key",
        },
        ma=_offline_ma(),
    )
    try:
        pub = eng.get_public_settings()
        assert pub["has_ma_token"] is True
        assert pub["ma_token_origin_matches"] is True
        assert pub["ma_url_is_https"] is False
        assert pub["has_lastfm_api_key"] is True
        raw_dump = json.dumps(pub)
        assert "super-secret" not in raw_dump

        # Empty secret fields keep existing secrets.
        eng.update_settings({"ma_url": "http://192.168.100.5:8095", "ma_token": "", "lastfm_api_key": ""})
        assert eng.get_public_settings()["has_ma_token"] is True
        assert eng.get_public_settings()["has_lastfm_api_key"] is True

        # Changing MA origin wipes old token (SSRF/exfiltration defense).
        updated = eng.update_settings({"ma_url": "http://10.0.0.99:8095"})
        assert updated["token_cleared_by_origin"] is True
        assert updated["has_ma_token"] is False

        # Invalid URLs are rejected.
        for bad in ("file:///etc/passwd", "ftp://192.168.100.5:8095", "http://user:pass@192.168.100.5:8095", "http://192.168.100.5:99999", "http://192.168.100.5:8095?x=1"):
            with pytest.raises(ValueError):
                eng.update_settings({"ma_url": bad})

        # Clear Last.fm key explicitly.
        assert eng.update_settings({"clear_lastfm_api_key": True})["has_lastfm_api_key"] is False
    finally:
        eng.close()


def test_token_origin_mismatch_in_db_blocks_token_send(tmp_path):
    eng = _make_engine(
        tmp_path,
        options={"ma_url": "http://192.168.100.5:8095", "ma_token": "secret-tok"},
        ma=_offline_ma(),
    )
    try:
        # Simulate mismatched origin written directly into DB.
        conn = sqlite3.connect(eng.db_path)
        conn.execute("UPDATE settings SET value = 'http://evil.local:8095' WHERE key = 'ma_token_origin'")
        conn.commit()
        conn.close()

        pub = eng.get_public_settings()
        assert pub["has_ma_token"] is True
        assert pub["ma_token_origin_matches"] is False

        st = eng.get_status(probe_ma=True)
        assert st["ma_status"] == "token_origin_mismatch"
    finally:
        eng.close()


def test_is_safe_ma_uri_blocks_obfuscated_schemes():
    assert we.is_safe_ma_uri("library://track/42") is True
    assert we.is_safe_ma_uri("spotify://track/abc123") is True
    assert we.is_safe_ma_uri("yandex_music://track/99") is True
    for bad in (
        "HTTP://evil/x.mp3",
        "https://evil/x.mp3",
        "file:///etc/passwd",
        "JavaScript:alert(1)",
        " java\nscript://alert",
        "ht\ttp://evil/x",
        "//evil.com/x.mp3",
        "/relative/path.mp3",
        "smb://192.168.1.1/share",
        "",
    ):
        assert we.is_safe_ma_uri(bad) is False, f"Should reject {bad!r}"


def test_feedback_weights_and_clamping(tmp_path):
    eng = _make_engine(tmp_path, ma=_offline_ma())
    try:
        r1 = eng.record_feedback("Виталий", "like", "Radiohead", "Creep")
        assert r1["artist_weight"] == 2.0
        r2 = eng.record_feedback("Виталий", "skip", "Radiohead", "Creep")
        assert r2["artist_weight"] == 1.5
        r3 = eng.record_feedback("Виталий", "dislike", "Radiohead", "Creep")
        assert r3["artist_weight"] == -1.5

        # Profile isolation: Алёна still has zero feedback.
        alena = [p for p in eng.list_profiles() if p["name"] == "Алёна"][0]
        assert alena["stats"]["likes"] == 0
        assert alena["stats"]["dislikes"] == 0

        # Clamp upper and lower bounds.
        for _ in range(10):
            r_up = eng.record_feedback("Макс", "like", "Daft Punk", "One More Time")
        assert r_up["artist_weight"] == we.WEIGHT_MAX
        for _ in range(10):
            r_dn = eng.record_feedback("Макс", "dislike", "Bad Band", "Bad Song")
        assert r_dn["artist_weight"] == we.WEIGHT_MIN

        with pytest.raises(ValueError):
            eng.record_feedback("Таня", "destroy", "A", "B")
    finally:
        eng.close()


def test_playlists_crud_and_uri_validation(tmp_path):
    eng = _make_engine(tmp_path, ma=_offline_ma())
    try:
        pl = eng.create_playlist("Таня", "Утро", "Бодрая подборка")
        assert pl["profile_name"] == "Таня"
        item = eng.add_playlist_item(pl["id"], "Zemfira", "Arivederchi", uri="library://track/42")
        assert item["position"] == 0

        for bad_uri in ("http://evil/x.mp3", "https://evil/x.mp3", "file:///etc/passwd", "smb://host/share", "//evil/a"):
            with pytest.raises(ValueError):
                eng.add_playlist_item(pl["id"], "X", "Y", uri=bad_uri)

        loaded = eng.get_playlist_items(pl["id"])
        assert loaded is not None and len(loaded["items"]) == 1
        assert eng.list_playlists("Таня")[0]["item_count"] == 1
        assert eng.list_playlists("Макс") == []

        assert eng.delete_playlist_item(pl["id"], item["id"]) is True
        assert eng.get_playlist_items(pl["id"])["items"] == []
        assert eng.delete_playlist(pl["id"]) is True
        assert eng.get_playlist_items(pl["id"]) is None
    finally:
        eng.close()


def test_lastfm_parsing_cache_key_isolation_errors_and_sanitization():
    def _handler(req):
        if "api_key=BADKEY" in req.full_url:
            return _FakeResp(json.dumps({"error": 10, "message": "Invalid API key"}).encode("utf-8"))
        if "method=track.getSimilar" in req.full_url:
            return _FakeResp(json.dumps({
                "similartracks": {"track": {"name": "Karma Police", "artist": {"name": "Radiohead"}, "match": "0.95"}}
            }).encode("utf-8"))
        if "method=artist.getSimilar" in req.full_url:
            return _FakeResp(json.dumps({
                "similarartists": {"artist": [{"name": "Muse", "match": "0.8"}]}
            }).encode("utf-8"))
        if "method=artist.getTopTracks" in req.full_url:
            return _FakeResp(json.dumps({
                "toptracks": {"track": [{"name": "Starlight", "artist": {"name": "Muse"}}]}
            }).encode("utf-8"))
        if "method=track.getTopTags" in req.full_url:
            raise urllib.error.HTTPError(
                "https://ws.audioscrobbler.com/2.0/?api_key=MYSECRETKEY123&method=track.getTopTags",
                403,
                "Forbidden",
                hdrs=None,
                fp=None,
            )
        return _FakeResp(b"{}")

    opener = _FakeOpener(_handler)
    client = we.LastFmClient(timeout=2.0, opener=opener)

    sim, err = client.track_get_similar("MYSECRETKEY123", "Radiohead", "No Surprises")
    assert err is None and len(sim) == 1 and sim[0]["track"] == "Karma Police"
    # Second call with same key hits LRU cache.
    sim2, err2 = client.track_get_similar("MYSECRETKEY123", "Radiohead", "No Surprises")
    assert err2 is None and sim2 == sim
    assert len(opener.calls) == 1

    # Different api_key MUST NOT hit previous key's cache.
    sim_bad, err_bad = client.track_get_similar("BADKEY999", "Radiohead", "No Surprises")
    assert sim_bad == [] and err_bad == "lastfm_error_10"
    assert len(opener.calls) == 2

    artists, err_a = client.artist_get_similar("MYSECRETKEY123", "Radiohead")
    assert err_a is None and artists[0]["artist"] == "Muse"

    tracks, err_t = client.artist_get_top_tracks("MYSECRETKEY123", "Muse")
    assert err_t is None and tracks[0]["track"] == "Starlight"

    # HTTPError must never leak the API key or full URL.
    tags, err_tag = client.track_get_top_tags("MYSECRETKEY123", "Muse", "Starlight")
    assert tags == []
    assert err_tag == "HTTPError(403)"
    assert "MYSECRETKEY123" not in err_tag


def test_lastfm_redirect_handler_and_oversized_response():
    handler = we._NoRedirectHandler()
    req = urllib.request.Request("https://ws.audioscrobbler.com/2.0/?api_key=SECRET")
    with pytest.raises(urllib.error.HTTPError) as ei:
        handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
    assert ei.value.code == 302

    opener = _FakeOpener(lambda r: _FakeResp(b"x" * (we.MAX_LASTFM_RESPONSE_BYTES + 10)))
    client = we.LastFmClient(opener=opener)
    res, err = client.artist_get_top_tracks("key123", "Artist")
    assert res == [] and err == "response_too_large"


def test_deezer_client_search_related_top_cache_and_errors():
    def _handler(req):
        url = req.full_url
        if "api.deezer.com/search/artist" in url:
            if "q=FailBand" in url:
                return _FakeResp(json.dumps({"error": {"code": 4, "message": "Quota limit"}}).encode("utf-8"))
            return _FakeResp(json.dumps({"data": [{"id": 399, "name": "Radiohead"}]}).encode("utf-8"))
        if "api.deezer.com/artist/399/related" in url:
            return _FakeResp(json.dumps({"data": [{"id": 500, "name": "Thom Yorke"}, {"id": 501, "name": "Muse"}]}).encode("utf-8"))
        if "api.deezer.com/artist/399/top" in url:
            return _FakeResp(json.dumps({"data": [{"title": "Creep", "artist": {"name": "Radiohead"}}]}).encode("utf-8"))
        if "api.deezer.com/search/track" in url:
            return _FakeResp(json.dumps({"data": [{"title": "Karma Police", "artist": {"name": "Radiohead"}}]}).encode("utf-8"))
        return _FakeResp(b"{}")

    opener = _FakeOpener(_handler)
    dz = we.DeezerClient(timeout=2.0, opener=opener)

    arts, err = dz.search_artist("Radiohead", limit=3)
    assert err is None and arts == [{"id": 399, "name": "Radiohead"}]
    # Cache hit on repeated call
    arts2, _ = dz.search_artist("Radiohead", limit=3)
    assert arts2 == arts and len(opener.calls) == 1

    # API error payload handled cleanly
    fail_arts, fail_err = dz.search_artist("FailBand")
    assert fail_arts == [] and fail_err == "deezer_error_4"

    # Invalid artist_id rejected without network call
    assert dz.artist_related(-1)[1] == "invalid_artist_id"
    assert dz.artist_top_tracks("bad")[1] == "invalid_artist_id"

    rel, err_r = dz.artist_related(399)
    assert err_r is None and [x["name"] for x in rel] == ["Thom Yorke", "Muse"]
    top, err_t = dz.artist_top_tracks(399)
    assert err_t is None and top[0]["track"] == "Creep" and top[0]["source"] == "deezer_artist_top"
    tr, err_st = dz.search_track("Karma Police")
    assert err_st is None and tr[0]["track"] == "Karma Police" and tr[0]["source"] == "deezer_search_track"


def test_listenbrainz_client_mbid_similar_formats_and_errors():
    mbid_seed = "a74b1b7f-71a5-4011-9441-d0b5e4122711"
    mbid_sim = "fd857293-5ab8-40de-b29e-55a69d4e4d0f"

    def _handler(req):
        url = req.full_url
        if "musicbrainz.org/ws/2/artist/" in url:
            if "Missing" in url:
                return _FakeResp(json.dumps({"artists": []}).encode("utf-8"))
            if "ErrorBand" in url:
                raise urllib.error.HTTPError(url, 503, "Service Unavailable", hdrs=None, fp=None)
            return _FakeResp(json.dumps({"artists": [{"id": mbid_seed, "name": "Radiohead"}]}).encode("utf-8"))
        if "labs.api.listenbrainz.org/similar-artists/json" in url:
            if mbid_seed in url:
                return _FakeResp(json.dumps({
                    "reference_artists": [{"artist_mbid": mbid_seed, "name": "Radiohead", "score": None}],
                    "similar_artists": [{"artist_mbid": mbid_sim, "name": "Muse", "score": 82}],
                }).encode("utf-8"))
            # Bare list format compatibility
            return _FakeResp(json.dumps([{"artist_mbid": mbid_sim, "name": "Interpol", "score": 40}]).encode("utf-8"))
        return _FakeResp(b"{}")

    opener = _FakeOpener(_handler)
    lb = we.ListenBrainzClient(timeout=2.0, opener=opener)

    mbid, err = lb.search_artist_mbid('Radiohead"')
    assert err is None and mbid == mbid_seed
    sim, err_s = lb.find_similar_artists("Radiohead")
    assert err_s is None and len(sim) == 1 and sim[0]["artist"] == "Muse" and sim[0]["score"] == 1.0

    # Bare list format with different valid MBID
    mbid_other = "11111111-1111-1111-1111-111111111111"
    sim_list, err_l = lb.similar_artists(mbid_other)
    assert err_l is None and sim_list[0]["artist"] == "Interpol"

    # Empty result & HTTP 503 degrade gracefully
    assert lb.find_similar_artists("Missing") == ([], None)
    fail_sim, fail_err = lb.find_similar_artists("ErrorBand")
    assert fail_sim == [] and fail_err == "HTTPError(503)"
    # Invalid MBID rejected without network hit
    assert lb.similar_artists("not-a-uuid")[1] == "invalid_mbid"


def test_wave_default_priority_deezer_listenbrainz_and_status(tmp_path):
    class _MockDZ:
        def search_track(self, query, limit=10):
            return [], None

        def search_artist(self, query, limit=3):
            mapping = {"Kino": [{"id": 1, "name": "Kino"}], "Alisa": [{"id": 2, "name": "Alisa"}], "DDT": [{"id": 3, "name": "DDT"}]}
            return mapping.get(query, []), None

        def artist_related(self, artist_id, limit=10):
            return ([{"id": 2, "name": "Alisa", "score": 0.8}] if artist_id == 1 else []), None

        def artist_top_tracks(self, artist_id, limit=10, fallback_artist=""):
            tops = {
                1: [{"artist": "Kino", "track": "Gruppa Krovi", "score": 0.9, "source": "deezer_artist_top"}],
                2: [{"artist": "Alisa", "track": "Trassa E-95", "score": 0.85, "source": "deezer_artist_top"}],
                3: [{"artist": "DDT", "track": "Osen", "score": 0.8, "source": "deezer_artist_top"}],
            }
            return tops.get(artist_id, []), None

    class _MockLB:
        def find_similar_artists(self, artist, limit=8):
            return [{"artist": "DDT", "mbid": "", "score": 0.9}], None

    eng = _make_engine(tmp_path, ma=_offline_ma(), deezer=_MockDZ(), listenbrainz=_MockLB())
    try:
        st = eng.get_status(probe_ma=False)
        assert st["recommendation_source"] == "deezer+listenbrainz"
        assert st["free_providers"] == ["deezer", "listenbrainz"]

        rec = eng.recommend_candidates("Виталий", seed="Kino", limit=10)
        assert rec["deezer_used"] is True
        assert rec["listenbrainz_used"] is True
        assert rec["lastfm_used"] is False
        assert rec["providers_used"] == ["deezer", "listenbrainz"]
        titles = {it["track"] for it in rec["items"]}
        assert {"Gruppa Krovi", "Trassa E-95", "Osen"}.issubset(titles)

        # When Last.fm key is added, status reports it as optional extra provider.
        eng.update_settings({"lastfm_api_key": "legacy-lfm-key"})
        st2 = eng.get_status(probe_ma=False)
        assert st2["recommendation_source"] == "deezer+listenbrainz+lastfm"
    finally:
        eng.close()


def test_deezer_listenbrainz_edge_cases_and_quota_short_circuit(tmp_path):
    # Deezer: empty query skips network, bool artist_id rejected, self-ref/dedup in related, broken JSON -> invalid_json.
    dz_calls = []

    def _dz_handler(req):
        dz_calls.append(req.full_url)
        if "/search/artist" in req.full_url:
            return _FakeResp(json.dumps({"data": [{"id": True, "name": "BoolBug"}, {"id": 10, "name": "Real"}]}).encode("utf-8"))
        if "/artist/10/related" in req.full_url:
            return _FakeResp(json.dumps({"data": [{"id": 10, "name": "Self"}, {"id": 20, "name": "Dup"}, {"id": 20, "name": "Dup"}]}).encode("utf-8"))
        if "/artist/99/top" in req.full_url:
            return _FakeResp(b"not-valid-json")
        return _FakeResp(json.dumps({"data": None}).encode("utf-8"))

    dz = we.DeezerClient(opener=_FakeOpener(_dz_handler))
    assert dz.search_artist("   ") == ([], None) and dz_calls == []
    assert dz.artist_related(True)[1] == "invalid_artist_id"
    assert dz.artist_top_tracks(False)[1] == "invalid_artist_id"
    assert dz.search_artist("Real")[0] == [{"id": 10, "name": "Real"}]
    assert [x["id"] for x in dz.artist_related(10)[0]] == [20]
    assert dz.artist_top_tracks(99)[1] == "invalid_json"

    # ListenBrainz: uppercase MBID normalized, all-zero scores never raise ZeroDivisionError.
    lb_urls = []
    upper_mbid = "550E8400-E29B-41D4-A716-446655440000"

    def _lb_handler(req):
        lb_urls.append(req.full_url)
        return _FakeResp(json.dumps({"similar_artists": [{"name": "ZeroArt", "score": 0}]}).encode("utf-8"))

    lb = we.ListenBrainzClient(opener=_FakeOpener(_lb_handler))
    sim, err = lb.similar_artists(upper_mbid)
    assert err is None and sim[0]["score"] == 0.0
    assert upper_mbid.lower() in lb_urls[0]

    # Quota error short-circuits remaining Deezer calls and falls back to local DB.
    quota_calls = {"n": 0}

    class _QuotaDZ:
        def search_track(self, query, limit=10):
            quota_calls["n"] += 1
            return [], "deezer_error_4"

        def search_artist(self, query, limit=3):
            quota_calls["n"] += 1
            return [], "deezer_error_4"

        def artist_related(self, artist_id, limit=10):
            quota_calls["n"] += 1
            return [], "deezer_error_4"

        def artist_top_tracks(self, artist_id, limit=10, fallback_artist=""):
            quota_calls["n"] += 1
            return [], "deezer_error_4"

    eng = _make_engine(tmp_path, ma=_offline_ma(), deezer=_QuotaDZ())
    try:
        pl = eng.create_playlist("Макс", "Local")
        eng.add_playlist_item(pl["id"], "Aria", "Shtil")
        rec = eng.recommend_candidates("Макс", seed="Kino - Peremen")
        assert quota_calls["n"] == 1
        assert rec["deezer_error"] == "deezer_error_4"
        assert rec["providers_used"] == ["local"]
        assert rec["items"][0]["track"] == "Shtil"
    finally:
        eng.close()


def test_wave_excludes_disliked_and_recent_and_uses_fallback(tmp_path):
    eng = _make_engine(tmp_path, ma=_offline_ma())
    try:
        pl = eng.create_playlist("Виталий", "Mix")
        eng.add_playlist_item(pl["id"], "Kino", "Kukushka")
        eng.add_playlist_item(pl["id"], "Kino", "Peremen")
        eng.add_playlist_item(pl["id"], "Nautilus", "Skovannye")

        eng.record_feedback("Виталий", "dislike", "Kino", "Kukushka")
        eng.record_feedback("Виталий", "play", "Kino", "Peremen")
        eng.record_feedback("Виталий", "like", "Nautilus", "Skovannye")

        rec = eng.recommend_candidates("Виталий", limit=10)
        names = [x["track"] for x in rec["items"]]
        assert "Kukushka" not in names   # disliked excluded
        assert "Peremen" not in names    # recent play excluded
        assert "Skovannye" in names      # liked track kept
        assert rec["lastfm_configured"] is False
    finally:
        eng.close()


def test_start_or_next_empty_pool_does_not_record_skip_and_fallback_next(tmp_path):
    called_next = []

    async def _connect_next(url):
        def script(msg):
            mid = msg["message_id"]
            if msg["command"] == "player_queues/next":
                called_next.append(msg["args"]["queue_id"])
                return [{"message_id": mid, "result": None}]
            return [{"message_id": mid, "result": []}]
        return _FakeWS(script)

    ma = we.MusicAssistantClient(ws_connect=_connect_next, timeout=2.0)
    eng = _make_engine(tmp_path, ma=ma)
    try:
        # Save an active session track so skip_current would have something to penalize.
        conn = sqlite3.connect(eng.db_path)
        pid = conn.execute("SELECT id FROM profiles WHERE name = 'Таня'").fetchone()[0]
        conn.execute(
            "INSERT INTO wave_sessions (profile_id, player_id, player_name, seed, mood, current_artist, current_track, current_uri, source, updated_at) "
            "VALUES (?, 'p1', 'Kitchen', '', '', 'OldArtist', 'OldTrack', '', 'manual', '2026-01-01T00:00:00+00:00')",
            (pid,),
        )
        conn.commit()
        conn.close()

        res = eng.start_or_next("Таня", skip_current=True, fallback_ma_next=True)
        assert res["ok"] is False
        assert res["playback"]["status"] == "ma_next_sent"
        assert called_next == ["p1"]
        # Crucial M1 check: skip MUST NOT have been recorded when no replacement candidate existed!
        tanya = [p for p in eng.list_profiles() if p["name"] == "Таня"][0]
        assert tanya["stats"]["skips"] == 0
    finally:
        eng.close()


def test_wave_with_mock_lastfm_and_mood_boost(tmp_path):
    class _FakeLfm:
        def track_get_similar(self, api_key, artist, track, limit=20):
            return [
                {"artist": "Artist A", "track": "Loud Track", "score": 0.7, "source": "lastfm_track_similar"},
                {"artist": "Artist B", "track": "Calm Track", "score": 0.65, "source": "lastfm_track_similar"},
            ], None

        def artist_get_similar(self, api_key, artist, limit=10):
            return [], None

        def artist_get_top_tracks(self, api_key, artist, limit=10):
            return [], None

        def track_get_top_tags(self, api_key, artist, track, limit=10):
            return (["chill", "ambient"], None) if "Calm" in track else (["metal"], None)

    eng = _make_engine(
        tmp_path,
        options={"lastfm_api_key": "mock-key"},
        lastfm=_FakeLfm(),
        ma=_offline_ma(),
    )
    try:
        rec = eng.recommend_candidates("Алёна", seed="SeedArt - SeedTrack", mood="chill")
        assert rec["lastfm_used"] is True
        assert rec["items"][0]["track"] == "Calm Track"
    finally:
        eng.close()


def test_ma_ws_auth_required_event_skip_and_playback():
    # Case 1: MA demands auth when no token supplied.
    async def _connect_no_auth(url):
        def script(msg):
            if msg["command"] == "players/all":
                return [{"message_id": msg["message_id"], "error_code": 20, "details": "Authentication is required."}]
            return []
        return _FakeWS(script)

    ma1 = we.MusicAssistantClient(ws_connect=_connect_no_auth, timeout=2.0)
    try:
        with pytest.raises(we.MusicAssistantError) as ei:
            ma1.get_players("http://192.168.100.5:8095", "")
        assert ei.value.status == "auth_required"
        assert ma1.status_snapshot()["circuit_open"] is False
    finally:
        ma1.close()

    # Case 2: Token auth succeeds, unsolicited event frames are skipped, search + play_media work.
    captured_ws = []

    async def _connect_with_auth(url):
        def script(msg):
            cmd = msg["command"]
            mid = msg["message_id"]
            if cmd == "auth":
                assert msg["args"]["token"] == "tok-123"
                return [
                    {"event": "player_updated", "data": {}},
                    {"message_id": mid, "result": {"authenticated": True}},
                ]
            if cmd == "players/all":
                return [
                    {"event": "heartbeat"},
                    {"message_id": mid, "result": [{"player_id": "p1", "display_name": "Кабинет", "available": True}]},
                ]
            if cmd == "music/search":
                return [{"message_id": mid, "result": {"tracks": [
                    {"name": "Creep", "uri": "http://evil/bad.mp3", "artists": [{"name": "Radiohead"}]},
                    {"name": "Creep", "uri": "library://track/77", "artists": [{"name": "Radiohead"}]},
                ]}}]
            if cmd == "player_queues/play_media":
                return [{"message_id": mid, "result": None}]
            if cmd == "player_queues/next":
                return [{"message_id": mid, "result": None}]
            return [{"message_id": mid, "error_code": 1}]

        ws = _FakeWS(script)
        captured_ws.append(ws)
        return ws

    ma2 = we.MusicAssistantClient(ws_connect=_connect_with_auth, timeout=2.0)
    try:
        players = ma2.get_players("http://192.168.100.5:8095", "tok-123")
        assert players[0]["player_id"] == "p1"
        found = ma2.search_track("http://192.168.100.5:8095", "tok-123", "Radiohead", "Creep")
        assert found is not None and found["uri"] == "library://track/77"
        ma2.play_media("http://192.168.100.5:8095", "tok-123", "p1", "library://track/77")
        ma2.next_track("http://192.168.100.5:8095", "tok-123", "p1")
        with pytest.raises(we.MusicAssistantError) as ei2:
            ma2.play_media("http://192.168.100.5:8095", "tok-123", "p1", "http://evil/stream.mp3")
        assert ei2.value.status == "invalid_uri"
        assert len(captured_ws) == 1
    finally:
        ma2.close()


def test_ma_circuit_breaker_opens():
    calls = {"n": 0}

    async def _fail(url):
        calls["n"] += 1
        raise OSError("boom")

    ma = we.MusicAssistantClient(ws_connect=_fail, timeout=0.5)
    try:
        for _ in range(we.MA_CB_THRESHOLD):
            with pytest.raises(we.MusicAssistantError) as ei:
                ma.get_players("http://192.168.100.5:8095", "")
            assert ei.value.status == "offline"
        assert ma.status_snapshot()["circuit_open"] is True
        with pytest.raises(we.MusicAssistantError) as ei_open:
            ma.get_players("http://192.168.100.5:8095", "")
        assert ei_open.value.status == "circuit_open"
        assert calls["n"] == we.MA_CB_THRESHOLD
    finally:
        ma.close()


def test_concurrent_two_engines_sqlite_writes(tmp_path):
    db_path = str(tmp_path / "shared.db")
    e1 = we.WaveEngine(db_path=db_path, options_path=str(tmp_path / "missing.json"), ma_client=_offline_ma(), deezer_client=_empty_deezer(), listenbrainz_client=_empty_listenbrainz())
    e2 = we.WaveEngine(db_path=db_path, options_path=str(tmp_path / "missing.json"), ma_client=_offline_ma(), deezer_client=_empty_deezer(), listenbrainz_client=_empty_listenbrainz())
    try:
        def _worker(idx):
            eng = e1 if idx % 2 == 0 else e2
            eng.record_feedback("Дом", "play", "SharedArtist", f"Track {idx}")

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(_worker, range(40)))

        dom = [p for p in e1.list_profiles() if p["name"] == "Дом"][0]
        assert dom["stats"]["plays"] == 40
    finally:
        e1.close()
        e2.close()


def _http_req(base_url, method, path, body=None, content_type="application/json", extra_headers=None):
    data = body if isinstance(body, bytes) else (json.dumps(body).encode("utf-8") if body is not None else None)
    headers = dict(extra_headers or {})
    if data is not None and content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(f"{base_url}{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, dict(resp.headers), raw
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read().decode("utf-8", errors="replace")


def test_panel_http_wave_endpoints_and_defenses(tmp_path, monkeypatch):
    eng = _make_engine(
        tmp_path,
        options={"ma_url": "http://192.168.100.5:8095", "ma_token": "secret-tok", "lastfm_api_key": ""},
        ma=_offline_ma(),
    )
    monkeypatch.setattr(panel, "get_wave_engine", lambda: eng)
    panel._rate_buckets.clear()

    srv = panel.PanelServer(("127.0.0.1", 0), panel.Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # HTML check + security headers
        code, hdrs, html = _http_req(base, "GET", "/")
        assert code == 200
        assert "Моя волна" in html and "Колонки" in html
        assert hdrs.get("X-Content-Type-Options") == "nosniff"
        assert "Content-Security-Policy" in hdrs

        # DNS-rebinding Host check rejects arbitrary external domain.
        code, _, _ = _http_req(base, "GET", "/api/wave/profiles", extra_headers={"Host": "evil.com:8099"})
        assert code == 421

        # Status + profiles + settings (no secret leak)
        code, _, raw = _http_req(base, "GET", "/api/wave/status")
        assert code == 200
        st = json.loads(raw)
        assert st["ok"] is True and len(st["profiles"]) == 5
        assert "secret-tok" not in raw

        code, _, raw = _http_req(base, "GET", "/api/wave/settings")
        assert code == 200 and "secret-tok" not in raw

        # CSRF defense: non-JSON POST rejected
        code, _, _ = _http_req(base, "POST", "/api/wave/settings", body=b'{"ma_url":"http://evil:1234"}', content_type="text/plain")
        assert code == 400

        # Oversized body rejected
        code, _, _ = _http_req(base, "POST", "/api/wave/settings", body=b"{" + b"a" * (panel.MAX_BODY_BYTES + 10) + b"}")
        assert code == 400

        # Playlist CRUD + invalid non-numeric id -> 404
        code, _, raw = _http_req(base, "POST", "/api/wave/playlists", body={"profile": "Виталий", "name": "Рок"})
        assert code == 201
        pl_id = json.loads(raw)["id"]

        code, _, raw = _http_req(base, "POST", f"/api/wave/playlists/{pl_id}/items", body={"artist": "Kino", "track": "Spokoynaya noch"})
        assert code == 201
        item_id = json.loads(raw)["id"]

        code, _, raw = _http_req(base, "GET", "/api/wave/recommendations?profile=%D0%92%D0%B8%D1%82%D0%B0%D0%BB%D0%B8%D0%B9&limit=5")
        assert code == 200
        assert json.loads(raw)["items"][0]["track"] == "Spokoynaya noch"

        code, _, _ = _http_req(base, "GET", "/api/wave/playlists/not-an-id/items")
        assert code == 404

        # Start + feedback using local playlist item
        code, _, raw = _http_req(base, "POST", "/api/wave/start", body={"profile": "Виталий"})
        assert code == 200
        started = json.loads(raw)
        assert started["ok"] is True and started["track"]["track"] == "Spokoynaya noch"

        code, _, raw = _http_req(base, "POST", "/api/wave/feedback", body={"profile": "Виталий", "action": "like"})
        assert code == 200 and json.loads(raw)["artist"] == "Kino"

        code, _, _ = _http_req(base, "DELETE", f"/api/wave/playlists/{pl_id}/items/{item_id}")
        assert code == 200
        code, _, _ = _http_req(base, "DELETE", f"/api/wave/playlists/{pl_id}")
        assert code == 200

        # Rate limit on /api/wave/settings (10/min) returns 429 on excess.
        panel._rate_buckets.clear()
        codes = [_http_req(base, "POST", "/api/wave/settings", body={"ma_url": "http://192.168.100.5:8095"})[0] for _ in range(11)]
        assert codes[:10] == [200] * 10
        assert codes[10] == 429
    finally:
        srv.shutdown()
        srv.server_close()
        eng.close()


def test_server_mcp_wave_tools_success_precedence_and_allowlist(monkeypatch):
    seen = []
    mode = {"override_success": False}

    class _MockPanelHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append(("GET", self.path, None))
            body = json.dumps({"ok": True, "ma_status": "auth_required"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            seen.append(("POST", self.path, payload))
            resp_obj = {"ok": False, "success": True} if mode["override_success"] else {"ok": True, "echo": payload}
            body = json.dumps(resp_obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockPanelHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(server, "WAVE_PANEL_URL", f"http://127.0.0.1:{port}")
    try:
        names = {t["name"] for t in server.TOOLS_DEF}
        assert {"wave_status", "wave_start", "wave_feedback"}.issubset(names)
        assert {"ha_get_skill_guide", "ha_search", "ha_get_entity_exposure", "ha_get_state", "ha_call_service"}.issubset(names)
        assert "light" in server.ALLOWED_SERVICES and "media_player" in server.ALLOWED_SERVICES

        st = server.tool_wave_status({"profile": "Дом"})
        assert st["success"] is True

        ws = server.tool_wave_start({"profile": "Виталий", "query": "Кабинет", "mood": "chill"})
        assert ws["success"] is True
        assert seen[-1][2]["player_name"] == "Кабинет"

        # C1 fix: panel payload 'success: true' cannot override 'ok: false'.
        mode["override_success"] = True
        ws_fail = server.tool_wave_start({"profile": "Виталий"})
        assert ws_fail["success"] is False

        bad = server.tool_wave_feedback({"profile": "Виталий", "action": "delete_all"})
        assert bad["success"] is False

        mode["override_success"] = False
        ok_fb = server.tool_wave_feedback({"profile": "Виталий", "action": "like", "artist": "Kino", "track": "Peremen"})
        assert ok_fb["success"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_ma_plugin_manifest_thinness_and_negative_cache(monkeypatch):
    plug_dir = Path(ADDON_DIR) / "ma_plugin"
    manifest = json.loads((plug_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["domain"] == "ha_wave"
    assert manifest["type"] == "music"
    assert manifest["requirements"] == []
    assert "recommendations" in manifest["supported_features"]

    init_src = (plug_dir / "__init__.py").read_text(encoding="utf-8")
    assert "sqlite3" not in init_src
    assert "/api/wave/" in init_src
    assert "get_recommendations" in init_src
    assert "asyncio.gather" in init_src

    # Import ma_plugin with minimal stubs for aiohttp and music_assistant* to test negative cache.
    calls = {"n": 0}

    class _FakeClientError(Exception):
        pass

    class _FakeClientTimeout:
        def __init__(self, total=None):
            self.total = total

    class _FakeClientSession:
        def __init__(self, timeout=None):
            self.closed = False

        def get(self, url, params=None):
            calls["n"] += 1
            raise _FakeClientError("addon down")

        async def close(self):
            self.closed = True

    fake_aiohttp = types.ModuleType("aiohttp")
    fake_aiohttp.ClientError = _FakeClientError
    fake_aiohttp.ClientTimeout = _FakeClientTimeout
    fake_aiohttp.ClientSession = _FakeClientSession

    fake_ma_models = types.ModuleType("music_assistant_models")
    fake_cfg_entries = types.ModuleType("music_assistant_models.config_entries")
    fake_cfg_entries.ConfigEntry = object
    fake_enums = types.ModuleType("music_assistant_models.enums")

    class _Enum:
        STRING = "string"
        TRACK = "track"
        BROWSE = "browse"
        RECOMMENDATIONS = "recommendations"

    fake_enums.ConfigEntryType = _Enum
    fake_enums.MediaType = _Enum
    fake_enums.ProviderFeature = _Enum
    fake_items = types.ModuleType("music_assistant_models.media_items")
    for cls_name in ("BrowseFolder", "ItemMapping", "MediaItemType", "RecommendationFolder", "Track"):
        setattr(fake_items, cls_name, lambda **kw: kw)
    fake_ma = types.ModuleType("music_assistant")
    fake_ma_m = types.ModuleType("music_assistant.models")
    fake_mp = types.ModuleType("music_assistant.models.music_provider")

    class _BaseMusicProvider:
        def __init__(self, mass, manifest, config, supported_features=None):
            self.instance_id = "ha_wave"
            self.config = config

        async def unload(self, is_removed=False):
            pass

    fake_mp.MusicProvider = _BaseMusicProvider

    stubs = {
        "aiohttp": fake_aiohttp,
        "music_assistant_models": fake_ma_models,
        "music_assistant_models.config_entries": fake_cfg_entries,
        "music_assistant_models.enums": fake_enums,
        "music_assistant_models.media_items": fake_items,
        "music_assistant": fake_ma,
        "music_assistant.models": fake_ma_m,
        "music_assistant.models.music_provider": fake_mp,
    }
    for name, mod in stubs.items():
        monkeypatch.setitem(sys.modules, name, mod)

    import importlib.util
    spec = importlib.util.spec_from_file_location("ha_wave_test_mod", str(plug_dir / "__init__.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _FakeCfg:
        def get_value(self, k):
            return "http://192.168.100.5:8099"

    async def _run():
        prov = mod.HaWaveMusicProvider(None, manifest, _FakeCfg())
        await prov.handle_async_init()
        r1 = await prov.get_recommendations()
        assert r1 == []
        assert calls["n"] == 2  # 1 attempt + 1 retry
        # Second call MUST hit negative cache and NOT touch network.
        r2 = await prov.get_recommendations()
        assert r2 == []
        assert calls["n"] == 2
        await prov.unload()

    asyncio.run(_run())
