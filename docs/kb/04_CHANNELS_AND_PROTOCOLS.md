# 04. Каналы и протоколы

## Яндекс Станция 2 (`stationd`) — `channels/station_ws.py`
- WebSocket-протокол демона `porfiriy_stationd` не менялся (совместим с уже установленным демоном).
- После подключения сервер отправляет полный `set_config`.
- Громкость: голос → `compute_response_voice_gain` + `scale_pcm16`; шиммеры → `compute_earcon_volume`. ALSA `Master` не трогаем, музыка идёт через `Music`.
- SSH, AirPlay, Squeezelite, Wi-Fi, Алиса: `quasar_manager.py`, `station_ducking.py`.

## Wear OS — `channels/watch_ws.py`
- Протокол WS для часов v1.0.5 не менялся.
- OTA APK: `GET /api/watch/apk/info|download` (порт `:8000`).

## Telegram — `channels/telegram/`
| Модуль | Роль |
|---|---|
| `gateway.py` | polling, проверка допуска чата, пересылка пиру, блокировки по чату, разбор медиа, вызов `PorfiriyKernel` |
| `menus_and_commands.py` | `/start /menu /jobs /schedule /memory /status /home /quiet /digest /homelab /backup` и inline-callbacks — без вызова модели |
| `content_hooks.py` | `TelegramContentHookRegistry`: хуки, срабатывающие до основного хода |

Порядок обработки: slash-команда → хуки содержимого → ядро (2-модельный пайплайн).
Callback-префиксы: `menu:/sched:/cluster:/quiet:` → меню; `act:` → `tg_actions`; остальные → `tg_approvals` (`appr:yes|no:<id>`).

### Добавить хук (например, скачивание из Instagram)
```python
from channels.telegram import telegram_content_hooks_singleton as hooks
hooks.register_hook("instagram_dl", lambda c: "instagram.com/" in c.text_in, my_async_handler, priority=50)
```
Обработчик возвращает `True`, если сообщение обработано (тогда ядро не вызывается).

## Кластер Москва ↔ Дача
- `/api/cluster/{health,sync,delegate,tg_message}` на `:8000`, заголовок `X-Porfiriy-Cluster-Token`.
- Делегирование → `PorfiriyKernel` с `allow_cluster_delegate=False`.

## Порты
`:8099` — Ingress/UI. `:8000` — кластер P2P, OTA часов, AirPlay-коллбеки Станции. Оба порта обязательны.
