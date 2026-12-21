"""Thin Music Assistant 2.x music provider client for ha_mcp_speakers 'My Wave'.

Stores NO local database: fetches profiles, playlists, and recommendations via
HTTP from the ha_mcp_speakers addon (default: http://192.168.100.5:8099).
Designed to fail gracefully (lazy init + negative cache) if the addon is offline.
"""

from __future__ import annotations

import asyncio
import logging
import time
import urllib.parse
from typing import TYPE_CHECKING, Any, AsyncGenerator

import aiohttp

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType, MediaType, ProviderFeature
from music_assistant_models.media_items import (
    BrowseFolder,
    ItemMapping,
    MediaItemType,
    RecommendationFolder,
    Track,
)
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.config_entries import ConfigValueType, ProviderConfig
    from music_assistant.models.provider import ProviderManifest
    from music_assistant.models.enums import ProviderInstanceType

LOGGER = logging.getLogger(__name__)

CONF_WAVE_API_URL = "wave_api_url"
DEFAULT_WAVE_API_URL = "http://192.168.100.5:8099"
HTTP_TIMEOUT_SECONDS = 3.0
NEGATIVE_CACHE_SECONDS = 30.0

SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
    ProviderFeature.RECOMMENDATIONS,
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the thin My Wave provider instance."""
    return HaWaveMusicProvider(mass, manifest, config, SUPPORTED_FEATURES)


async def get_config_entries(
    mass: MusicAssistant,
    instance_id: str | None = None,
    action: str | None = None,
    values: dict[str, ConfigValueType] | None = None,
) -> tuple[ConfigEntry, ...]:
    """Return provider configuration entries for Music Assistant UI."""
    del mass, instance_id, action, values
    return (
        ConfigEntry(
            key=CONF_WAVE_API_URL,
            type=ConfigEntryType.STRING,
            label="URL аддона ha_mcp_speakers",
            default_value=DEFAULT_WAVE_API_URL,
            description="HTTP-адрес панели ha_mcp_speakers (например http://192.168.100.5:8099).",
            required=True,
        ),
    )


def _normalize_base_url(raw: str) -> str:
    url = (raw or DEFAULT_WAVE_API_URL).strip().rstrip("/")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("wave_api_url must use http:// or https://")
    return url


class HaWaveMusicProvider(MusicProvider):
    """Thin HTTP proxy provider exposing My Wave profiles and playlists to MA."""

    def __init__(
        self,
        mass: MusicAssistant,
        manifest: ProviderManifest,
        config: ProviderConfig,
        supported_features: set[ProviderFeature] | None = None,
    ) -> None:
        super().__init__(mass, manifest, config, supported_features or SUPPORTED_FEATURES)
        self._base_url: str = DEFAULT_WAVE_API_URL
        self._session: aiohttp.ClientSession | None = None
        self._offline_until: float = 0.0

    async def handle_async_init(self) -> None:
        """Lazy init: never block or fail MA startup if the addon is offline."""
        raw_url = str(self.config.get_value(CONF_WAVE_API_URL) or DEFAULT_WAVE_API_URL)
        self._base_url = _normalize_base_url(raw_url)
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
        self._session = aiohttp.ClientSession(timeout=timeout)
        LOGGER.info("HA Wave thin provider initialized -> %s (lazy mode)", self._base_url)

    async def unload(self, is_removed: bool = False) -> None:
        """Close HTTP session cleanly."""
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        await super().unload(is_removed)

    async def _get_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any] | None:
        now = time.monotonic()
        if now < self._offline_until:
            return None
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS))
        url = f"{self._base_url}{path}"
        for attempt in range(2):
            try:
                async with self._session.get(url, params=params) as resp:
                    if resp.status >= 400:
                        LOGGER.warning("HA Wave HTTP %s for %s", resp.status, path)
                        return None
                    data = await resp.json()
                    return data if isinstance(data, dict) else None
            except (aiohttp.ClientError, TimeoutError) as exc:
                if attempt == 0:
                    continue
                LOGGER.warning("HA Wave unreachable (%s); caching offline state for %ss", type(exc).__name__, int(NEGATIVE_CACHE_SECONDS))
                self._offline_until = time.monotonic() + NEGATIVE_CACHE_SECONDS
                return None
        return None

    def _to_item_mapping(self, item: dict[str, Any], idx: int) -> ItemMapping:
        artist = str(item.get("artist") or "").strip()
        track = str(item.get("track") or "").strip()
        label = f"{artist} — {track}" if artist and track else (track or artist or f"Track {idx + 1}")
        item_id = f"rec:{urllib.parse.quote(artist, safe='')}:{urllib.parse.quote(track, safe='')}"
        return ItemMapping(
            media_type=MediaType.TRACK,
            item_id=item_id,
            provider=self.instance_id,
            name=label,
        )

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """MA 2.11+ recommendations hook: one row per family profile (parallel HTTP)."""
        profiles_data = await self._get_json("/api/wave/profiles")
        if not profiles_data:
            return []
        valid_profiles = [
            (prof.get("id"), str(prof.get("name") or "").strip())
            for prof in profiles_data.get("profiles") or []
            if isinstance(prof, dict) and str(prof.get("name") or "").strip()
        ]
        if not valid_profiles:
            return []

        rec_results = await asyncio.gather(
            *(self._get_json("/api/wave/recommendations", {"profile": name, "limit": "10"}) for _, name in valid_profiles),
            return_exceptions=True,
        )
        folders: list[RecommendationFolder] = []
        for (pid, name), rec_data in zip(valid_profiles, rec_results):
            if isinstance(rec_data, Exception) or not isinstance(rec_data, dict):
                rec_data = {}
            items = [
                self._to_item_mapping(it, idx)
                for idx, it in enumerate(rec_data.get("items") or [])
                if isinstance(it, dict)
            ]
            folders.append(
                RecommendationFolder(
                    item_id=f"wave_profile_{pid or name}",
                    provider=self.instance_id,
                    name=f"Моя волна: {name}",
                    items=items,
                )
            )
        return folders

    async def recommendations(self) -> list[RecommendationFolder]:
        """Backward-compatible alias for earlier MA 2.x releases."""
        return await self.get_recommendations()

    async def browse(self, path: str) -> list[MediaItemType | ItemMapping | BrowseFolder]:
        """Expose family profiles and their local playlists in MA Browse."""
        parts = [urllib.parse.unquote(p) for p in (path or "").split("/") if p]
        if len(parts) <= 1:
            data = await self._get_json("/api/wave/profiles")
            profiles = (data or {}).get("profiles") or []
            return [
                BrowseFolder(
                    item_id=f"profile:{prof['id']}",
                    provider=self.instance_id,
                    name=str(prof.get("name") or f"Profile {prof['id']}"),
                    path=f"{self.instance_id}://profile/{prof['id']}",
                )
                for prof in profiles
                if isinstance(prof, dict) and "id" in prof
            ]

        if len(parts) >= 3 and parts[1] == "profile" and parts[2].isdigit():
            prof_id = parts[2]
            data = await self._get_json("/api/wave/playlists", {"profile": prof_id})
            playlists = (data or {}).get("playlists") or []
            return [
                BrowseFolder(
                    item_id=f"playlist:{pl['id']}",
                    provider=self.instance_id,
                    name=str(pl.get("name") or f"Playlist {pl['id']}"),
                    path=f"{self.instance_id}://playlist/{pl['id']}",
                )
                for pl in playlists
                if isinstance(pl, dict) and "id" in pl
            ]

        if len(parts) >= 3 and parts[1] == "playlist" and parts[2].isdigit():
            pl_id = parts[2]
            data = await self._get_json(f"/api/wave/playlists/{pl_id}/items")
            items = (data or {}).get("items") or []
            return [
                self._to_item_mapping(it, idx)
                for idx, it in enumerate(items)
                if isinstance(it, dict)
            ]

        return []

    async def get_track(self, prov_track_id: str) -> Track:
        """Minimal metadata stub; actual playback resolves via MA search/panel."""
        parts = (prov_track_id or "").split(":", 2)
        artist = urllib.parse.unquote(parts[1]) if len(parts) > 1 else ""
        title = urllib.parse.unquote(parts[2]) if len(parts) > 2 else prov_track_id
        return Track(
            item_id=prov_track_id,
            provider=self.instance_id,
            name=f"{artist} — {title}" if artist else title,
        )

    async def get_library_tracks(self) -> AsyncGenerator[Track, None]:
        """Thin provider keeps no local library."""
        if False:  # pragma: no cover
            yield
