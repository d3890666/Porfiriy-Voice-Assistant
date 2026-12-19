# Архитектура звука, голоса, шиммеров и музыки (Яндекс Станция 2)

> **ОБЯЗАТЕЛЬНО К ПРОЧТЕНИЮ** перед любыми изменениями громкости, ALSA, `stationd`, `audio_utils.py`, `tool_executor.py` или `prompt_builder.py`.

## 1. Аппаратный и ALSA-тракт на Яндекс Станции 2

На Станции 2 два независимых программных канала громкости перед общим усилителем:

- **Аппаратный усилитель**: `SY6045S Master = 95% (-6.00 dB)` — фиксирован, не трогать.
- **Канал голоса и шиммеров Порфирия (`Master`)**:
  - Сервер (`backend/audio_utils.py`): `compute_response_voice_gain` + `scale_pcm16` (из `speaker_volume`, `adaptive_volume`, `quiet_mode`) и `compute_earcon_volume` (из `earcon_volume_scale`, `quiet_mode`).
  - На Станции: `porfiriy_stationd.py` → `aplay64` → ALSA `default` → `soft_volume` (**`Master`**, фиксирован на **`62%`** при старте `stationd`).
  - **ЗАПРЕЩЕНО** менять `Master` командами музыки (`volume_up/down/set`).
- **Канал музыки (`Music` — и AirPlay с телефона, и Music Assistant)**:
  - Оба источника играют через `shairport-sync` → `/data/opt/shairport-sync/alsa.conf` → `sps_music_duck` (ALSA **`Music`**, `10..100%`) → `plug:sps_dmix_spk` → `hw:0,0` (**в обход `Master`**).
  - Вся регулировка громкости музыки на Станции идёт **только через ALSA `Music`** (`_apply_music_volume` в `porfiriy_stationd.py`, состояние хранится в `/tmp/porfiriy_music_vol`).
  - Авто-дакинг (`duck_music`) при обращении к Порфирию приглушает `Music` до `min(25%, music_vol_pct)` и возвращает **обратно в `music_vol_pct`** (а не в `100%`).

## 2. Правила маршрутизации команд (`backend/playback_watcher.py` + `media_control`)

- **Единый источник правды (`PlaybackStateWatcher`)**:
  - Отслеживает все зоны/колонки дома (`zones[zone_id]`): `ma` (HA `media_player`), `airplay` (`shairport-sync` metadata `/tmp/shairport-sync-metadata` + DACP), или `none` (`idle`), сохраняя `last_active_source`.
  - Приоритет на одной колонке: `MA playing` > `AirPlay (DACP)` > `MA paused` > `idle`.
- **Разделение инструментов**:
  - **MA MCP (`search_music`, `play`)** — только поиск и запуск новой музыки (транспортные `control_player` и `set_volume` скрыты).
  - **`media_control(action, target?, level?)`** — единый роутер для `play`, `pause`, `stop`, `next`, `previous`, `volume_up/down/set`:
    - При `MA` → команды и громкость идут в HA `media_player` (ALSA `Music=95%`).
    - При `AirPlay` → `pause/play/next/previous/volume_up/volume_down` идут напрямую на iPhone по DACP; если DACP недоступен, `stop/pause` перезапускает `S98shairport-sync`, а громкость регулирует ALSA `Music` (с авто-возвратом в `95%` по окончании AirPlay).
    - При `idle` → `volume_up/down` меняют громкость голоса Порфирия (`speaker_volume`), а `play` будит `last_active_source`.
- **Явные команды про голос/шиммеры** («говори тише/громче», «шиммеры тише»):
  - Инструмент **`set_assistant_audio(target="voice"|"earcons", action="up"|"down"|"set")`** обновляет `speaker_volume` или `earcon_volume_scale` в `device_manager` (синхронизируется с Web UI).
