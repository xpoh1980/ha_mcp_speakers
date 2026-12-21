# Тонкий плагин «Моя волна» для Music Assistant (`ha_wave`)

Этот каталог содержит минимальный экспериментальный провайдер `music` для **Music Assistant 2.11.1**.
Плагин **не хранит локальную базу данных**: он обращается по HTTP к аддону `ha_mcp_speakers` (`http://192.168.100.5:8099/api/wave/*`), получает профили (`Виталий`, `Алёна`, `Макс`, `Таня`, `Дом`), локальные плейлисты и рекомендации.

> **Важно:**
> - зависимости `requirements` пустые (используется встроенный `aiohttp` из MA);
> - при недоступности аддона плагин не роняет запуск Music Assistant (lazy init + отрицательный кэш на 30 с);
> - плагин обращается только к HTTP GET-эндпоинтам порта `8099` и не хранит токены Music Assistant или Last.fm.

## Быстрый старт

1. Обновите аддон **HA MCP for Speakers** (`ha_mcp_speakers`) до версии `1.2.0+` и убедитесь, что он запущен.
2. Создайте Long-Lived Access Token в **Music Assistant** (**Settings → Profile → Security → Long-Lived Access Token**), т.к. `ws://192.168.100.5:8095/ws` в MA 2.11.1 требует авторизацию. Введите его во вкладке **«Моя волна»** панели аддона (или в опции `ma_token`).
3. (Опционально) Получите бесплатный **Last.fm API Key** на <https://www.last.fm/api/account/create> и укажите его во вкладке **«Моя волна»** (или в опции `lastfm_api_key`). Без ключа движок работает в локальном режиме (по лайкам и локальным плейлистам).
4. Проверьте доступность API из контейнера/терминала HA:
   ```sh
   curl -s http://192.168.100.5:8099/api/wave/profiles
   ```

## Требования

- Запущенный аддон **HA MCP for Speakers** версии `1.2.0+` (с включённой публикацией порта `8099/tcp`).
- Сетевая доступность `http://192.168.100.5:8099/api/wave/profiles` из контейнера Music Assistant.
- Для запуска воспроизведения из самой панели аддона или голосом (MCP) требуется токен **Music Assistant** (WebSocket `ws://192.168.100.5:8095/ws`).

## Установка в Music Assistant (HA Add-on)

В официальном аддоне Music Assistant каталог провайдеров находится внутри контейнера (`/app/venv/.../music_assistant/providers/`), поэтому при каждом обновлении аддона MA вручную скопированный провайдер сбрасывается.

1. Скопируйте папку `ma_plugin` как `ha_wave` на хост (например, в `/config/custom_ma_providers/ha_wave` — эта папка переживает обновления аддона MA).
2. Скопируйте её внутрь контейнера Music Assistant в каталог `providers/ha_wave`:
   ```sh
   MA_CID=$(docker ps --format '{{.Names}}' | grep -i music | head -n1)
   PROV_DIR=$(docker exec "$MA_CID" python3 -c "import inspect, music_assistant.providers as p; print(p.__path__[0])")
   docker cp /config/custom_ma_providers/ha_wave "$MA_CID:$PROV_DIR/ha_wave"
   ```
3. Перезапустите аддон Music Assistant.
4. В веб-интерфейсе MA откройте **Settings → Providers → Add provider → Моя волна (HA Speakers)** и проверьте URL: `http://192.168.100.5:8099`.

## Переустановка после обновлений Music Assistant

После каждого обновления аддона MA выполните только шаг 2 (копирование из `/config/custom_ma_providers/ha_wave`) и перезапустите аддон MA. Данные «Моей волны» (профили, веса, лайки/дизлайки, плейлисты) останутся целыми в `/data/wave.db` аддона `ha_mcp_speakers`.

## Безопасность и ограничения

- Плагин читает только GET-эндпоинты `/api/wave/profiles`, `/api/wave/playlists`, `/api/wave/playlists/<id>/items`, `/api/wave/recommendations` (запуск воспроизведения на колонках и запись фидбека выполняются через вкладку «Моя волна» в панели HA или голосовые MCP-инструменты `wave_start` / `wave_feedback`).
- **Никогда не публикуйте порт `8099` за пределы доверенной LAN** (в интернет) без reverse-proxy с TLS и авторизацией. Если `ma_plugin` по LAN не используется, можно убрать `8099/tcp: 8099` из `ports:` в `config.yaml` — тогда панель останется доступной только через защищённый Home Assistant Ingress.
- **Нешифрованный `ws://` в LAN:** при использовании `http://192.168.100.5:8095` токен MA передаётся по `ws://` в открытом виде. При возможности используйте HTTPS/WSS через локальный reverse-proxy.
- **Резервные копии HA:** бэкап аддона `ha_mcp_speakers` включает `/data/wave.db` (содержит настройки, в т.ч. `ma_token` и `lastfm_api_key`). Храните бэкапы в защищённом месте.
- Совместимость проверена по документации MA 2.11 (`get_recommendations` + fallback `recommendations`); перед постоянным использованием проверьте логи MA после перезапуска на предмет изменений сигнатур `BrowseFolder` / `RecommendationFolder` в будущих релизах MA 2.x.
