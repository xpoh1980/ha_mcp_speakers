# HA MCP for Speakers (`ha_mcp_speakers`)

Аддон Home Assistant версии **1.2.1**:
- безопасный MCP-прокси (`:8765`) для Яндекс Станций (`quasar-bridge`) с жёстким allowlist доменов и сервисов;
- веб-панель управления **Quasar Panel** (`:8099`, Home Assistant Ingress);
- локальный гибридный движок **«Моя волна»** (`wave_engine.py`, SQLite `/data/wave.db`) для семьи (`Виталий`, `Алёна`, `Макс`, `Таня`, `Дом`) с бесплатным подбором похожих треков без ключей (**Deezer Public API + ListenBrainz/MusicBrainz**), опциональным Last.fm API и **Music Assistant 2.11+** (`ws://.../ws`);
- тонкий плагин-провайдер для Music Assistant (`ma_plugin/`).

## Структура

- `wave_engine.py` — SQLite WAL БД, профили, веса артистов, лайки/дизлайки/пропуски, плейлисты, сессии, бесплатные клиенты **Deezer Public API** и **ListenBrainz/MusicBrainz** (плюс опциональный Last.fm) с LRU-кэшем, таймаутами и санитизацией ошибок, персистентный WS-клиент Music Assistant (origin pinning для токена, circuit breaker).
- `panel.py` — веб-панель Ingress (`:8099`) с вкладками **«Колонки»** и **«Моя волна»** и HTTP API `/api/wave/*`.
- `server.py` — MCP HTTP-сервер (`:8765`, `SECRET_PATH`), включая голосовые инструменты `wave_status`, `wave_start`, `wave_feedback` (проксируют на локальную панель).
- `ma_plugin/` — тонкий read-only провайдер `ha_wave` для Music Assistant ([инструкция](ma_plugin/README_MA_PLUGIN.md)).
- `tests/` — локальные unit-тесты (`pytest`).

## Настройка

Перед первым запуском задайте в настройках аддона (или `/data/options.json`):
- `secret_path` — уникальный секретный путь для MCP (в `config.yaml` репозитория указан плейсхолдер `/mcp_change_me`).
- `ma_url` — адрес Music Assistant (например, `http://192.168.100.5:8095`).
- `ma_token` *(опционально, но требуется для MA 2.11.1)* — Long-Lived Access Token из **Music Assistant → Settings → Profile → Security**.
- `lastfm_api_key` *(необязательно)* — новые ключи Last.fm требуют подписку Pro, поэтому по умолчанию подбор похожих треков работает **без ключей** через **Deezer Public API + ListenBrainz/MusicBrainz** (и локальные лайки/плейлисты). Поле используется только если у вас уже есть старый ключ Last.fm.

## Безопасность

- Существующий allowlist `allowed_read_domains` и `ALLOWED_SERVICES` для 5 Яндекс Станций сохранён без изменений.
- Токен MA привязан к origin (`scheme://host:port`) и автоматически сбрасывается при смене `ma_url`.
- GET `/api/wave/settings` возвращает только флаги наличия ключей (без значений и масок).
- Порт `8099` предназначен **только для доверенной локальной сети / Ingress**; если `ma_plugin` не используется, можно удалить `8099/tcp: 8099` из `ports:` в `config.yaml`.
- Резервные копии Home Assistant включают `/data/wave.db` (в нём хранятся сохранённые настройки и токены).

## Локальные тесты

```sh
python -m pytest -v tests
```
