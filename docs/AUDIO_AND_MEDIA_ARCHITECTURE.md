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

## 2. Правила маршрутизации команд (`backend/tool_executor.py`)

- **Когда играет музыка** (`media_player.iandeks_stantsiia_2 == playing` или `airplay_active == true`):
  - `volume_up / volume_down / volume_set` на Станции → **всегда** крутят ALSA `Music` на Станции (шаг `±15%`), не трогая `Master` и громкость MA.
  - `media_pause / media_stop`: если MA `playing` → пауза в MA; иначе если активен AirPlay → стоп AirPlay на Станции.
- **Когда музыка НЕ играет** (`idle` и `airplay_active == false`):
  - Простая команда `volume_up / volume_down` на Станции → меняет **громкость голоса Порфирия (`speaker_volume`)** в конфиге устройства.
- **Явные команды про голос/шиммеры** («говори тише/громче», «шиммеры тише»):
  - Инструмент **`set_assistant_audio(target="voice"|"earcons", action="up"|"down"|"set")`** обновляет `speaker_volume` или `earcon_volume_scale` в `device_manager` (синхронизируется с Web UI).
- **Запуск и переключение треков MA**:
  - `search_music_assistant`, `play_music_assistant`, `media_next_track`, `media_previous_track` работают штатно через `media_player.iandeks_stantsiia_2`.
