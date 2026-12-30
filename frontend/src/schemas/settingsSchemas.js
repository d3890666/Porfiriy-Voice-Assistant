/**
 * Declarative UI Schemas for Porfiriy Settings & Devices.
 * Adding a new setting, device capability, or Telegram hook requires only adding a schema entry here.
 */

export const NAV_SECTIONS = [
  { id: 'dashboard', icon: '🏠', label: 'Пульт' },
  { id: 'devices', icon: '🔊', label: 'Устройства' },
  { id: 'users', icon: '👥', label: 'Жильцы' },
  { id: 'plugins', icon: '🧩', label: 'Плагины и Задачи' },
  { id: 'system', icon: '⚙️', label: 'Система' },
];

export const DEVICE_BASIC_SCHEMA = [
  { key: 'speaker_volume', label: 'Громкость голоса Порфирия', type: 'slider', min: 0.05, max: 1.0, step: 0.05, default: 0.25, format: (v) => `${Math.round(v * 100)}%` },
  { key: 'adaptive_volume_mode', label: 'Адаптивная громкость по шуму', type: 'select', default: 'medium', options: [
    { value: 'off', label: 'Выключена' },
    { value: 'weak', label: 'Слабая' },
    { value: 'medium', label: 'Средняя (рекомендуется)' },
    { value: 'strong', label: 'Сильная' },
  ] },
  { key: 'earcon_volume_scale', label: 'Громкость шиммеров (Earcons)', type: 'slider', min: 0.15, max: 1.5, step: 0.05, default: 0.7, format: (v) => `${Math.round(v * 100)}%` },
];

export const DEVICE_VAD_SCHEMA = [
  { key: 'silence_timeout_ms', label: 'Пауза тишины до отправки (мс)', type: 'slider', min: 400, max: 3000, step: 100, default: 1100, format: (v) => `${v} мс`, hint: 'Сколько ждать после окончания фразы' },
  { key: 'max_utterance_s', label: 'Макс. длительность фразы (сек)', type: 'slider', min: 6, max: 30, step: 1, default: 15, format: (v) => `${v} с` },
  { key: 'listen_timeout_s', label: 'Таймаут ожидания речи после активации (сек)', type: 'slider', min: 3, max: 15, step: 1, default: 7, format: (v) => `${v} с` },
  { key: 'wake_threshold', label: 'Порог активации WakeWord', type: 'slider', min: 0.2, max: 0.95, step: 0.05, default: 0.5, format: (v) => v.toFixed(2) },
  { key: 'dialogue_mode_enabled', label: 'Непрерывный диалог без повторного wake-word', type: 'toggle', default: true },
];

export const QUIET_MODE_SCHEMA = [
  { key: 'quiet_mode_enabled', label: 'Умный ночной тихий режим', type: 'toggle', default: false },
  { key: 'quiet_mode_start', label: 'Начало окна (ЧЧ:ММ)', type: 'text', default: '23:00', placeholder: '23:00' },
  { key: 'quiet_mode_end', label: 'Конец окна (ЧЧ:ММ)', type: 'text', default: '07:30', placeholder: '07:30' },
  { key: 'quiet_mode_voice_scale', label: 'Множитель громкости голоса ночью', type: 'slider', min: 0.1, max: 1.0, step: 0.05, default: 0.45, format: (v) => `${Math.round(v * 100)}%` },
  { key: 'quiet_mode_earcon_scale', label: 'Множитель громкости шиммеров ночью', type: 'slider', min: 0.0, max: 1.0, step: 0.05, default: 0.3, format: (v) => `${Math.round(v * 100)}%` },
];

export const SERVER_WW_SCHEMA = [
  { key: 'server_ww_enabled', label: 'Серверный WakeWord (для будущих ESP32-микрофонов)', type: 'toggle', default: false, hint: 'Выключайте, если активна только Яндекс Станция со встроенным stationd' },
  { key: 'server_ww_threshold', label: 'Порог серверного WakeWord', type: 'slider', min: 0.2, max: 0.95, step: 0.05, default: 0.55, format: (v) => v.toFixed(2) },
];

export const TG_HOOKS_SCHEMA = [
  { key: 'tg_video_downloader_enabled', label: 'Скачивание видео по ссылке (Instagram / TikTok / Shorts / VK)', type: 'toggle', default: true, hint: 'Работает напрямую через yt-dlp без вызова LLM' },
];

export const INTERCOM_SCHEMA = [
  { key: 'intercom_camera_entity', label: 'Камера домофона (HA entity)', type: 'text', default: 'camera.251_vol_nyj_11', placeholder: 'camera.251_vol_nyj_11' },
  { key: 'intercom_switch_entity', label: 'Замок / кнопка открытия (HA entity)', type: 'text', default: 'switch.251_vol_nyj_11', placeholder: 'switch.251_vol_nyj_11' },
  {
    key: 'intercom_face_model',
    label: 'Модель распознавания лиц (ONNX)',
    type: 'select',
    default: 'w600k_r50',
    options: [
      { value: 'w600k_r50', label: 'ArcFace R50 (512-d, лучшая точность)' },
      { value: 'w600k_mbf', label: 'ArcFace MobileFaceNet (512-d, лёгкая)' },
      { value: 'sface', label: 'SFace 2021 (128-d, базовая)' },
    ],
    hint: 'Запускается только при появлении лица в кадре; при смене модели отсканируйте лица повторно',
  },
  {
    key: 'intercom_security_profile',
    label: 'Профиль безопасности',
    type: 'select',
    default: 'normal',
    options: [
      { value: 'normal', label: 'Обычный (подъезд: ArcFace + консенсус + Liveness)' },
      { value: 'strict', label: 'Строгий (Дача: + обязательный Gemini / макс. защита)' },
    ],
  },
  { key: 'intercom_sface_threshold', label: 'Порог сходства лица (ArcFace / SFace)', type: 'slider', min: 0.2, max: 0.75, step: 0.02, default: 0.48, format: (v) => Number(v).toFixed(2) },
  { key: 'intercom_consensus_frames', label: 'Подтверждение по серии кадров (K из 4 сек)', type: 'slider', min: 1, max: 5, step: 1, default: 3, format: (v) => `${Number(v)} кадр.` },
  { key: 'intercom_liveness_enabled', label: 'Антиспуфинг MiniFASNetV2 (защита от фото/экрана)', type: 'toggle', default: true },
  { key: 'intercom_liveness_threshold', label: 'Порог живости (Liveness)', type: 'slider', min: 0.3, max: 0.9, step: 0.05, default: 0.55, format: (v) => Number(v).toFixed(2) },
  { key: 'intercom_yunet_score', label: 'Порог детектора лиц YuNet', type: 'slider', min: 0.4, max: 0.95, step: 0.02, default: 0.72, format: (v) => Number(v).toFixed(2) },
  { key: 'intercom_min_face_pct', label: 'Мин. размер лица (% высоты кадра)', type: 'slider', min: 3, max: 25, step: 0.5, default: 9.5, format: (v) => `${Number(v).toFixed(1)}%` },
  { key: 'intercom_fps', label: 'Частота кадров (FPS)', type: 'slider', min: 0.5, max: 4.0, step: 0.5, default: 1.5, format: (v) => `${Number(v).toFixed(1)}` },
  { key: 'intercom_require_gemini', label: 'Проверять спорные лица через Gemini', type: 'toggle', default: true },
  { key: 'intercom_debug_tg', label: 'Шлёпнуть отладочные кадры в Telegram', type: 'toggle', default: false },
  { key: 'intercom_dry_run', label: 'Тестовый режим (не открывать замок)', type: 'toggle', default: false },
  { key: 'intercom_open_on_ring', label: 'Авто-запуск по звонку в домофон', type: 'toggle', default: false },
  {
    key: 'intercom_auto_watch_mode',
    label: 'Режим авто-слежки домофона',
    type: 'select',
    default: 'off',
    options: [
      { value: 'off', label: 'Выкл (только вручную / голос / звонок)' },
      { value: 'on_leave_30m', label: 'На 30 мин при выходе жильца' },
      { value: 'while_away', label: 'Постоянно, пока кто-то не дома' },
      { value: 'always', label: 'Постоянно 24/7 (без авто-выключения)' },
    ],
    hint: 'В постоянных режимах после открытия двери действует пауза 30 с, затем дежурство продолжается',
  },
  { key: 'intercom_ring_sensor', label: 'Сенсор уведомления о звонке', type: 'text', default: 'sensor.pixel_9_last_notification', placeholder: 'sensor.pixel_9_last_notification' },
];

export const CLUSTER_CONFIG_SCHEMA = [
  { key: 'cluster_enabled', label: 'Кластер двух домов (Москва ↔ Дача)', type: 'toggle', default: false },
  { key: 'cluster_site_id', label: 'ID этого узла', type: 'text', default: 'moscow', placeholder: 'moscow или dacha' },
  { key: 'cluster_site_title', label: 'Название этого дома', type: 'text', default: 'Москва' },
  { key: 'cluster_role', label: 'Роль узла', type: 'select', default: 'primary', options: [
    { value: 'primary', label: 'Primary (ведущий Telegram)' },
    { value: 'standby', label: 'Standby (резервный)' },
  ] },
  { key: 'cluster_peer_url', label: 'URL второго узла (WireGuard :8000)', type: 'text', placeholder: 'http://192.168.111.114:8000' },
  { key: 'cluster_token', label: 'Токен кластера (X-Porfiriy-Cluster-Token)', type: 'secret', placeholder: 'Оставьте пустым, чтобы не менять' },
];

export const PROMPT_TABS = [
  { key: 'prompt_persona', canonicalKey: 'persona', label: 'Персона' },
  { key: 'prompt_users', canonicalKey: 'users', label: 'Жильцы' },
  { key: 'prompt_smart_home', canonicalKey: 'smart-home', label: 'Умный дом' },
  { key: 'prompt_general', canonicalKey: 'general', label: 'Общие / Поиск и Музыка' },
];

export function buildSearchIndex(providers = []) {
  const items = [
    { id: 'nav-dashboard', title: 'Пульт и Самодиагностика', hint: 'Self-Check, быстрые режимы, чат-отладчик', section: 'Пульт', target: { page: 'dashboard' } },
    { id: 'nav-devices', title: 'Устройства и Станции', hint: 'Громкость, VAD, SSH, Wi-Fi, AirPlay, WakeWord', section: 'Устройства', target: { page: 'devices' } },
    { id: 'nav-users', title: 'Жильцы и Биометрия', hint: 'Telegram, трекеры HA, фото домофона, Voiceprint', section: 'Жильцы', target: { page: 'users' } },
    { id: 'nav-plugins', title: 'Плагины, Память и Планировщик', hint: 'MCP, Telegram-хуки, списки, расписания', section: 'Плагины', target: { page: 'plugins' } },
    { id: 'nav-intercom', title: 'Домофон (настройки камеры и порогов)', hint: 'Камера, замок, SFace, YuNet, отладка TG', section: 'Плагины', target: { page: 'plugins', tab: 'intercom' } },
    { id: 'nav-models', title: 'Модели, Ключи и Баны BigModelPool', hint: 'Gemini Live, fallback, Serper, сброс банов', section: 'Система', target: { page: 'system', tab: 'models' } },
    { id: 'nav-prompts', title: 'Редактор промптов', hint: 'Персона, Умный дом, Музыка, Камеры', section: 'Система', target: { page: 'system', tab: 'prompts' } },
    { id: 'nav-cluster', title: 'Кластер и Бэкапы', hint: 'Синхронизация Москва ↔ Дача, скачать/восстановить БД', section: 'Система', target: { page: 'system', tab: 'cluster' } },
    { id: 'nav-logs', title: 'Логи и Аудит', hint: 'Живые логи, скачивание, вызовы тулзов', section: 'Система', target: { page: 'system', tab: 'logs' } },
    { id: 'set-quiet', title: 'Тихий режим', hint: 'Ночное расписание, пороги громкости', section: 'Система', target: { page: 'system', tab: 'quiet' } },
    { id: 'set-ww', title: 'Серверный WakeWord (ESP32)', hint: 'Для микрофонов на Даче', section: 'Устройства', target: { page: 'devices' } },
  ];
  for (const p of providers) {
    items.push({
      id: `prov-${p.id}`,
      title: p.title || p.id,
      hint: `${p.kind} • ${p.enabled ? 'включён' : 'выключен'}`,
      section: 'Плагины',
      target: { page: 'plugins', providerId: p.id },
    });
  }
  return items.map((it) => ({
    ...it,
    searchText: `${it.title} ${it.hint || ''} ${it.section}`.toLowerCase(),
  }));
}
