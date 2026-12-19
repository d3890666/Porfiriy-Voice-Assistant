import { h } from 'preact';
import { useEffect, useState } from 'preact/hooks';
import { api, apiUrl } from '../api/client';
import { Drawer } from '../components/Drawer';
import { SchemaForm } from '../components/SchemaForm';
import { DEVICE_BASIC_SCHEMA, DEVICE_VAD_SCHEMA, SERVER_WW_SCHEMA } from '../schemas/settingsSchemas';

const TYPE_LABELS = {
  yandex_station: 'Яндекс Станция 2',
  wear_os: 'Wear OS Часы',
  esp32: 'ESP32 Микрофон',
};

export function DevicesPage({ devices, options, onSaveGlobal, onRefreshDevices, onNotify }) {
  const [selectedMac, setSelectedMac] = useState(null);
  const [drawerTab, setDrawerTab] = useState('basic');
  const [draftCfg, setDraftCfg] = useState({});
  const [saving, setSaving] = useState(false);

  const [areas, setAreas] = useState([]);
  const [mediaPlayers, setMediaPlayers] = useState([]);
  const [earcons, setEarcons] = useState({});
  const [stationStatus, setStationStatus] = useState(null);
  const [wifiList, setWifiList] = useState([]);
  const [newWifi, setNewWifi] = useState({ ssid: '', psk: '' });
  const [watchInfo, setWatchInfo] = useState(null);
  const [wwCaptures, setWwCaptures] = useState([]);
  const [addOpen, setAddOpen] = useState(false);
  const [newStation, setNewStation] = useState({ name: 'Яндекс Станция', ip: '', mac: '' });

  const [wwDraft, setWwDraft] = useState({
    server_ww_enabled: Boolean(options?.server_ww_enabled),
    server_ww_threshold: Number(options?.server_ww_threshold ?? 0.55),
  });

  useEffect(() => {
    setWwDraft({
      server_ww_enabled: Boolean(options?.server_ww_enabled),
      server_ww_threshold: Number(options?.server_ww_threshold ?? 0.55),
    });
  }, [options?.server_ww_enabled, options?.server_ww_threshold]);

  useEffect(() => {
    api.get('api/areas').then((r) => setAreas(r.areas || r || [])).catch(() => {});
    api.get('api/media_players').then((r) => setMediaPlayers(r.media_players || r || [])).catch(() => {});
    api.get('api/earcons/catalog').then((r) => setEarcons(r.catalog || r || {})).catch(() => {});
    api.get('api/watch/apk/info').then(setWatchInfo).catch(() => {});
    api.get('api/ww_captures').then((r) => setWwCaptures(r.captures || r.items || [])).catch(() => {});
  }, []);

  const selected = devices.find((d) => d.mac === selectedMac) || null;

  const openDevice = (dev) => {
    setSelectedMac(dev.mac);
    setDrawerTab('basic');
    setDraftCfg({ ...(dev.config || {}), area_name: dev.area_name || '', name: dev.name || '' });
    setStationStatus(null);
    setWifiList([]);
    if (dev.device_type === 'yandex_station') {
      api.get(`api/station/${encodeURIComponent(dev.mac)}/native_status`).then(setStationStatus).catch(() => {});
      api.get(`api/station/${encodeURIComponent(dev.mac)}/wifi`).then((r) => setWifiList(r.networks || [])).catch(() => {});
    }
  };

  const saveDeviceConfig = async () => {
    if (!selected) return;
    setSaving(true);
    try {
      await api.post(`api/devices/${encodeURIComponent(selected.mac)}/config`, draftCfg);
      onNotify('Настройки устройства сохранены', 'ok');
      onRefreshDevices();
    } catch (e) {
      onNotify(e.message, 'err');
    } finally {
      setSaving(false);
    }
  };

  const deviceAction = async (mac, action, label) => {
    try {
      await api.post(`api/devices/${encodeURIComponent(mac)}/${action}`);
      onNotify(`${label}: отправлено`, 'ok');
    } catch (e) {
      onNotify(e.message, 'err');
    }
  };

  const stationControl = async (action) => {
    if (!selected) return;
    try {
      const res = await api.post(`api/station/${encodeURIComponent(selected.mac)}/stationd`, { action });
      onNotify(`stationd ${action}: ${res.success ? 'ОК' : res.error}`, res.success ? 'ok' : 'err');
      api.get(`api/station/${encodeURIComponent(selected.mac)}/native_status`).then(setStationStatus).catch(() => {});
    } catch (e) {
      onNotify(e.message, 'err');
    }
  };

  const stationMediaControl = async (svc, action = 'restart') => {
    if (!selected) return;
    try {
      await api.post(`api/quasar/${svc}`, { mac: selected.mac, action });
      onNotify(`${svc}: ${action} выполнен`, 'ok');
    } catch (e) {
      onNotify(e.message, 'err');
    }
  };

  const addStation = async (e) => {
    e.preventDefault();
    try {
      await api.post('api/devices/yandex/add', newStation);
      onNotify('Станция добавлена', 'ok');
      setAddOpen(false);
      onRefreshDevices();
    } catch (err) {
      onNotify(err.message, 'err');
    }
  };

  return (
    <div class="grid" style={{ gap: 14 }}>
      <div class="row" style={{ justifyContent: 'space-between' }}>
        <div class="muted">Подключённые и сохранённые устройства (обновляются в реальном времени по SSE)</div>
        <button type="button" class="btn primary sm" onClick={() => setAddOpen(true)}>+ Добавить Станцию</button>
      </div>

      {/* Device Cards */}
      <div class="grid grid-2">
        {devices.length === 0 && (
          <div class="card muted">На этом узле пока нет подключённых устройств.</div>
        )}
        {devices.map((d) => {
          const cfg = d.config || {};
          const isOnline = Boolean(d.is_online ?? d.online);
          const vol = Math.round(Number(cfg.speaker_volume ?? 0.25) * 100);
          return (
            <div class="card" key={d.mac}>
              <div class="card-head">
                <div>
                  <div class="card-title">
                    <span class={`dot ${isOnline ? 'ok' : ''}`} />
                    {d.name || d.mac}
                  </div>
                  <div class="muted">
                    {TYPE_LABELS[d.device_type] || d.device_type || 'Устройство'}
                    {d.area_name ? ` • ${d.area_name}` : ''} • <span class="mono">{d.ip || d.mac}</span>
                  </div>
                </div>
                <span class={`badge ${isOnline ? 'ok' : ''}`}>{isOnline ? (d.state || 'онлайн') : 'оффлайн'}</span>
              </div>
              <div class="row" style={{ justifyContent: 'space-between', marginBottom: 10 }}>
                <span class="badge">🔊 Голос: {vol}%</span>
                {d.device_type === 'yandex_station' && (
                  <div class="row">
                    {d.airplay_running && <span class="badge accent">AirPlay</span>}
                    {d.squeezelite_running && <span class="badge accent">Squeezelite</span>}
                  </div>
                )}
              </div>
              <div class="row">
                <button type="button" class="btn sm" onClick={() => deviceAction(d.mac, 'wake', 'Активация')}>🎙 Wake</button>
                <button type="button" class="btn sm" onClick={() => deviceAction(d.mac, 'stop', 'Стоп')}>⏹ Stop</button>
                <button type="button" class="btn sm" onClick={() => deviceAction(d.mac, 'beep', 'Сигнал')}>🔔 Beep</button>
                <button type="button" class="btn sm primary" style={{ marginLeft: 'auto' }} onClick={() => openDevice(d)}>
                  Настроить →
                </button>
              </div>
            </div>
          );
        })}
      </div>

      {/* Collapsible Server WakeWord for future Dacha ESP32 mics */}
      <details class="accordion">
        <summary>
          <span>🎙 Серверный WakeWord (для будущих ESP32-микрофонов)</span>
          <span class={`badge ${wwDraft.server_ww_enabled ? 'ok' : ''}`}>
            {wwDraft.server_ww_enabled ? 'Включён' : 'Спит'}
          </span>
        </summary>
        <div class="accordion-body">
          <SchemaForm fields={SERVER_WW_SCHEMA} values={wwDraft} onChange={setWwDraft} />
          <div class="row" style={{ justifyContent: 'flex-end', marginTop: 8 }}>
            <button type="button" class="btn sm primary" onClick={() => onSaveGlobal(wwDraft)}>
              Сохранить настройки WakeWord
            </button>
          </div>
        </div>
      </details>

      {/* Wear OS APK OTA Card */}
      {watchInfo && (
        <div class="card">
          <div class="card-head">
            <div class="card-title">⌚ Wear OS APK (OTA для часов)</div>
            <span class="badge accent">{watchInfo.version || watchInfo.target_version || '—'}</span>
          </div>
          <div class="row" style={{ justifyContent: 'space-between' }}>
            <span class="muted">
              {watchInfo.exists ? `Файл готов (${Math.round((watchInfo.size || 0) / 1024)} КБ)` : 'APK не загружен в backend/firmware/'}
            </span>
            {watchInfo.exists && (
              <a class="btn sm" href={apiUrl('api/watch/apk/download')} download>⬇ Скачать APK</a>
            )}
          </div>
        </div>
      )}

      {/* Device Drawer */}
      <Drawer
        open={Boolean(selected)}
        title={selected?.name || selected?.mac || ''}
        subtitle={selected ? `${TYPE_LABELS[selected.device_type] || selected.device_type} • ${selected.mac}` : ''}
        onClose={() => setSelectedMac(null)}
        footer={
          selected && (
            <>
              <button
                type="button"
                class="btn sm danger"
                onClick={async () => {
                  if (!confirm(`Удалить устройство ${selected.name || selected.mac}?`)) return;
                  await api.del(`api/devices/${encodeURIComponent(selected.mac)}`);
                  setSelectedMac(null);
                  onRefreshDevices();
                  onNotify('Устройство удалено', 'ok');
                }}
              >
                Удалить
              </button>
              <div class="row">
                <button type="button" class="btn sm" onClick={() => setSelectedMac(null)}>Закрыть</button>
                <button type="button" class="btn sm primary" disabled={saving} onClick={saveDeviceConfig}>
                  {saving ? 'Сохранение…' : 'Сохранить'}
                </button>
              </div>
            </>
          )
        }
      >
        {selected && (
          <div>
            <div class="tabs">
              <button type="button" class={`tab ${drawerTab === 'basic' ? 'active' : ''}`} onClick={() => setDrawerTab('basic')}>Звук и VAD</button>
              <button type="button" class={`tab ${drawerTab === 'diag' ? 'active' : ''}`} onClick={() => setDrawerTab('diag')}>Диагностика</button>
              {selected.device_type === 'yandex_station' && (
                <button type="button" class={`tab ${drawerTab === 'station' ? 'active' : ''}`} onClick={() => setDrawerTab('station')}>Станция (SSH)</button>
              )}
            </div>

            {drawerTab === 'basic' && (
              <div>
                <div class="field">
                  <label class="field-label">Имя устройства</label>
                  <input class="input" value={draftCfg.name || ''} onInput={(e) => setDraftCfg({ ...draftCfg, name: e.currentTarget.value })} />
                </div>
                <div class="field">
                  <label class="field-label">Комната (HA Area)</label>
                  <select class="select" value={draftCfg.area_name || ''} onChange={(e) => setDraftCfg({ ...draftCfg, area_name: e.currentTarget.value })}>
                    <option value="">— Не выбрана —</option>
                    {areas.map((a) => {
                      const nm = typeof a === 'string' ? a : (a.name || a.area_id);
                      return <option key={nm} value={nm}>{nm}</option>;
                    })}
                  </select>
                </div>
                <div class="field">
                  <label class="field-label">Медиаплеер (Music Assistant)</label>
                  <select class="select" value={draftCfg.music_player || ''} onChange={(e) => setDraftCfg({ ...draftCfg, music_player: e.currentTarget.value })}>
                    <option value="">— Глобальный по умолчанию —</option>
                    {mediaPlayers.map((mp) => {
                      const eid = typeof mp === 'string' ? mp : mp.entity_id;
                      const lbl = typeof mp === 'string' ? mp : `${mp.name || eid} (${eid})`;
                      return <option key={eid} value={eid}>{lbl}</option>;
                    })}
                  </select>
                </div>

                <SchemaForm fields={DEVICE_BASIC_SCHEMA} values={draftCfg} onChange={setDraftCfg} />

                <details class="accordion">
                  <summary><span>🎛 Тонкая настройка VAD и WakeWord</span><span>▾</span></summary>
                  <div class="accordion-body">
                    <SchemaForm fields={DEVICE_VAD_SCHEMA} values={draftCfg} onChange={setDraftCfg} />
                  </div>
                </details>

                {Object.keys(earcons).length > 0 && (
                  <details class="accordion">
                    <summary><span>🔔 Тест шиммеров (Earcons)</span><span>▾</span></summary>
                    <div class="accordion-body row">
                      {['wake', 'eos', 'smarthome', 'volume'].map((cat) => (
                        <button
                          key={cat}
                          type="button"
                          class="btn sm"
                          onClick={() => api.post(`api/devices/${encodeURIComponent(selected.mac)}/play_earcon`, { category: cat }).then(() => onNotify(`Проигран ${cat}`, 'ok')).catch((e) => onNotify(e.message, 'err'))}
                        >
                          ▶ {cat}
                        </button>
                      ))}
                    </div>
                  </details>
                )}
              </div>
            )}

            {drawerTab === 'diag' && (
              <div class="grid" style={{ gap: 10 }}>
                <div class="row">
                  <button type="button" class="btn sm" onClick={() => api.post(`api/devices/${encodeURIComponent(selected.mac)}/mic_test/start`).then(() => onNotify('Тест микрофона запущен (5с)', 'ok')).catch((e) => onNotify(e.message, 'err'))}>
                    🎤 Тест микрофона
                  </button>
                  <button type="button" class="btn sm" onClick={() => deviceAction(selected.mac, 'reboot', 'Перезагрузка')}>
                    🔄 Перезагрузить
                  </button>
                </div>
                <div class="field">
                  <label class="field-label">Последняя записанная фраза</label>
                  <audio controls style={{ width: '100%' }} src={apiUrl(`api/devices/${encodeURIComponent(selected.mac)}/last_utterance/audio?t=${Date.now()}`)} />
                </div>
                <div class="field">
                  <div class="row" style={{ justifyContent: 'space-between' }}>
                    <label class="field-label">Клипы WakeWord ({wwCaptures.length})</label>
                    <a class="btn sm" href={apiUrl('api/ww_captures/archive')} download>⬇ ZIP архив</a>
                  </div>
                </div>
              </div>
            )}

            {drawerTab === 'station' && (
              <div class="grid" style={{ gap: 10 }}>
                <div class="card" style={{ background: 'var(--bg)' }}>
                  <div class="card-title" style={{ marginBottom: 6 }}>Демон stationd</div>
                  <div class="muted" style={{ marginBottom: 8 }}>
                    {stationStatus ? `stationd: ${stationStatus.stationd_running ? 'работает' : 'остановлен'} • Алиса: ${stationStatus.alice_disabled ? 'отключена' : 'активна'}` : 'Загрузка статуса по SSH…'}
                  </div>
                  <div class="row">
                    <button type="button" class="btn sm primary" onClick={() => stationControl('deploy')}>⚡ Deploy stationd</button>
                    <button type="button" class="btn sm" onClick={() => stationControl('restart')}>↻ Restart</button>
                    <button type="button" class="btn sm" onClick={() => stationMediaControl('airplay', 'restart')}>↻ AirPlay</button>
                    <button type="button" class="btn sm" onClick={() => stationMediaControl('squeezelite', 'restart')}>↻ Squeezelite</button>
                  </div>
                </div>

                <div class="card" style={{ background: 'var(--bg)' }}>
                  <div class="card-title" style={{ marginBottom: 8 }}>Wi-Fi сети на Станции</div>
                  {wifiList.map((w, i) => (
                    <div class="field-row" key={i}>
                      <span class="mono">{w.ssid || w}</span>
                      <button
                        type="button"
                        class="btn sm danger"
                        onClick={async () => {
                          await api.del(`api/station/${encodeURIComponent(selected.mac)}/wifi`, { ssid: w.ssid || w });
                          setWifiList(wifiList.filter((_, j) => j !== i));
                          onNotify('Сеть удалена', 'ok');
                        }}
                      >
                        ✕
                      </button>
                    </div>
                  ))}
                  <div class="row" style={{ marginTop: 8 }}>
                    <input class="input" style={{ flex: 1 }} placeholder="SSID" value={newWifi.ssid} onInput={(e) => setNewWifi({ ...newWifi, ssid: e.currentTarget.value })} />
                    <input class="input" style={{ flex: 1 }} type="password" placeholder="Пароль" value={newWifi.psk} onInput={(e) => setNewWifi({ ...newWifi, psk: e.currentTarget.value })} />
                    <button
                      type="button"
                      class="btn sm primary"
                      onClick={async () => {
                        await api.post(`api/station/${encodeURIComponent(selected.mac)}/wifi`, newWifi);
                        onNotify('Wi-Fi сохранён', 'ok');
                        setNewWifi({ ssid: '', psk: '' });
                        api.get(`api/station/${encodeURIComponent(selected.mac)}/wifi`).then((r) => setWifiList(r.networks || [])).catch(() => {});
                      }}
                    >
                      Добавить
                    </button>
                  </div>
                </div>
              </div>
            )}
          </div>
        )}
      </Drawer>

      {/* Add Station Drawer */}
      <Drawer open={addOpen} title="Добавить Яндекс Станцию" onClose={() => setAddOpen(false)}>
        <form onSubmit={addStation}>
          <div class="field">
            <label class="field-label">Название</label>
            <input class="input" value={newStation.name} onInput={(e) => setNewStation({ ...newStation, name: e.currentTarget.value })} required />
          </div>
          <div class="field">
            <label class="field-label">IP-адрес в LAN</label>
            <input class="input" placeholder="192.168.110.39" value={newStation.ip} onInput={(e) => setNewStation({ ...newStation, ip: e.currentTarget.value })} required />
          </div>
          <div class="field">
            <label class="field-label">MAC-адрес (опционально)</label>
            <input class="input" placeholder="b8:87:6e:59:fb:38" value={newStation.mac} onInput={(e) => setNewStation({ ...newStation, mac: e.currentTarget.value })} />
          </div>
          <button type="submit" class="btn primary">Добавить</button>
        </form>
      </Drawer>
    </div>
  );
}
