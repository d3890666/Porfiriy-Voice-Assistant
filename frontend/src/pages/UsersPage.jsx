import { h } from 'preact';
import { useEffect, useState } from 'preact/hooks';
import { api, apiUrl } from '../api/client';
import { Drawer } from '../components/Drawer';
import { FaceScannerModal } from '../components/FaceScannerModal';

const POSE_LABELS = {
  front: 'Анфас',
  left: 'Влево',
  right: 'Вправо',
  up: 'Вверх',
  down: 'Вниз',
  extra: 'Доп.',
  photo: 'Фото',
};

export function UsersPage({ cluster, devices, onNotify, onRefreshCore }) {
  const [users, setUsers] = useState([]);
  const [family, setFamily] = useState({ telegram_chat: '' });
  const [trackers, setTrackers] = useState([]);
  const [editing, setEditing] = useState(null);
  const [photos, setPhotos] = useState([]);
  const [voices, setVoices] = useState([]);
  const [faceProfile, setFaceProfile] = useState(null);
  const [scannerOpen, setScannerOpen] = useState(false);

  const loadAll = async () => {
    try {
      const [uRes, tRes] = await Promise.all([
        api.get('api/users'),
        api.get('api/ha/trackers').catch(() => ({ trackers: [] })),
      ]);
      setUsers(uRes.users || uRes || []);
      if (uRes.family_channels) setFamily(uRes.family_channels);
      setTrackers(tRes.trackers || tRes || []);
    } catch (e) {
      onNotify(e.message, 'err');
    }
  };

  useEffect(() => { loadAll(); }, []);

  const loadFaceProfile = async (uid) => {
    if (!uid) return;
    try {
      const r = await api.get(`api/users/${encodeURIComponent(uid)}/face`);
      setFaceProfile(r);
      if (Array.isArray(r.photos)) setPhotos(r.photos);
    } catch {
      setFaceProfile(null);
    }
  };

  const openUser = async (u) => {
    setEditing({ ...u });
    setPhotos([]);
    setVoices([]);
    setFaceProfile(null);
    if (u.id) {
      api.get(`api/users/${encodeURIComponent(u.id)}/photos`).then((r) => setPhotos(r.photos || [])).catch(() => {});
      api.get(`api/users/${encodeURIComponent(u.id)}/voice`).then((r) => setVoices(r.samples || [])).catch(() => {});
      loadFaceProfile(u.id);
    }
  };

  const saveUser = async () => {
    try {
      await api.post('api/users', editing);
      onNotify('Жилец сохранён', 'ok');
      setEditing(null);
      loadAll();
    } catch (e) {
      onNotify(e.message, 'err');
    }
  };

  const setUserHome = async (uid, home) => {
    try {
      await api.post('api/cluster/set_user_home', { user_id: uid, home });
      onNotify(`Активный дом для ${uid}: ${home}`, 'ok');
      onRefreshCore();
    } catch (e) {
      onNotify(e.message, 'err');
    }
  };

  const uploadPhoto = async (file) => {
    if (!file || !editing?.id) return;
    const fd = new FormData();
    fd.append('file', file);
    try {
      const res = await api.upload(`api/users/${encodeURIComponent(editing.id)}/photos`, fd);
      setPhotos(res.photos || []);
      onNotify('Эталонное фото загружено', 'ok');
    } catch (e) {
      onNotify(e.message, 'err');
    }
  };

  const uploadVoice = async (file) => {
    if (!file || !editing?.id) return;
    const fd = new FormData();
    fd.append('file', file);
    try {
      const res = await api.upload(`api/users/${encodeURIComponent(editing.id)}/voice`, fd);
      setVoices(res.samples || []);
      onNotify('Голосовой профиль добавлен', 'ok');
    } catch (e) {
      onNotify(e.message, 'err');
    }
  };

  const activeHomes = cluster?.user_homes || {};

  return (
    <div class="grid" style={{ gap: 14 }}>
      <div class="row" style={{ justifyContent: 'space-between' }}>
        <div class="muted">Профили жильцов: Telegram, трекеры присутствия, домофон и Voiceprint</div>
        <button type="button" class="btn primary sm" onClick={() => openUser({ id: '', name: '', gender: 'male', telegram_chat_id: '', ha_tracker_entity: '' })}>
          + Добавить жильца
        </button>
      </div>

      <div class="grid grid-2">
        {users.map((u) => {
          const home = activeHomes[u.id] || cluster?.site_id || 'moscow';
          return (
            <div class="card" key={u.id}>
              <div class="card-head">
                <div>
                  <div class="card-title">👤 {u.name} <span class="mono muted">({u.id})</span></div>
                  <div class="muted">TG: {u.telegram_chat_id || 'не задан'} • Трекер: {u.ha_tracker_entity || (Array.isArray(u.ha_trackers) && u.ha_trackers[0]) || 'нет'}</div>
                  <div class="row" style={{ gap: 6, marginTop: 6, flexWrap: 'wrap' }}>
                    {Number(u.face_templates_count || 0) > 0 ? (
                      <span class="badge ok">🪪 {u.face_templates_count} шаблонов ({u.face_model || 'arcface'})</span>
                    ) : (
                      <span class="badge">🪪 Лицо не отсканировано</span>
                    )}
                  </div>
                </div>
                <span class="badge accent">{home}</span>
              </div>
              <div class="row" style={{ justifyContent: 'space-between' }}>
                {cluster?.enabled && (
                  <div class="row">
                    <button type="button" class="btn sm" onClick={() => setUserHome(u.id, cluster.site_id)}>Здесь ({cluster.site_title})</button>
                    {cluster.peer_site_id && (
                      <button type="button" class="btn sm" onClick={() => setUserHome(u.id, cluster.peer_site_id)}>{cluster.peer_site_title || cluster.peer_site_id}</button>
                    )}
                  </div>
                )}
                <button type="button" class="btn sm primary" style={{ marginLeft: 'auto' }} onClick={() => openUser(u)}>Открыть →</button>
              </div>
            </div>
          );
        })}
      </div>

      <div class="card">
        <div class="card-head">
          <div class="card-title">💬 Семейный общий чат Telegram</div>
        </div>
        <div class="row">
          <input
            class="input"
            style={{ flex: 1 }}
            placeholder="-1001234567890"
            value={family.telegram_chat || ''}
            onInput={(e) => setFamily({ ...family, telegram_chat: e.currentTarget.value })}
          />
          <button
            type="button"
            class="btn primary sm"
            onClick={() => api.post('api/family/channels', family).then(() => onNotify('Семейный чат сохранён', 'ok')).catch((e) => onNotify(e.message, 'err'))}
          >
            Сохранить
          </button>
        </div>
      </div>

      <Drawer
        open={Boolean(editing)}
        title={editing?.id ? `Жилец: ${editing.name}` : 'Новый жилец'}
        onClose={() => setEditing(null)}
        footer={
          editing && (
            <>
              {editing.id && (
                <button
                  type="button"
                  class="btn sm danger"
                  onClick={async () => {
                    if (!confirm(`Удалить жильца ${editing.name}?`)) return;
                    await api.del(`api/users/${encodeURIComponent(editing.id)}`);
                    setEditing(null);
                    loadAll();
                    onNotify('Жилец удалён', 'ok');
                  }}
                >
                  Удалить
                </button>
              )}
              <div class="row">
                <button type="button" class="btn sm" onClick={() => setEditing(null)}>Закрыть</button>
                <button type="button" class="btn sm primary" onClick={saveUser}>Сохранить</button>
              </div>
            </>
          )
        }
      >
        {editing && (
          <div>
            <div class="field">
              <label class="field-label">ID (латиницей)</label>
              <input class="input" value={editing.id || ''} onInput={(e) => setEditing({ ...editing, id: e.currentTarget.value })} placeholder="denis" />
            </div>
            <div class="field">
              <label class="field-label">Имя</label>
              <input class="input" value={editing.name || ''} onInput={(e) => setEditing({ ...editing, name: e.currentTarget.value })} placeholder="Денис" />
            </div>
            <div class="field">
              <label class="field-label">Пол</label>
              <select class="select" value={editing.gender || 'unknown'} onChange={(e) => setEditing({ ...editing, gender: e.currentTarget.value })}>
                <option value="male">Мужской</option>
                <option value="female">Женский</option>
                <option value="unknown">Не указан</option>
              </select>
            </div>
            <div class="field">
              <label class="field-label">Telegram Chat ID</label>
              <input class="input" value={editing.telegram_chat_id || ''} onInput={(e) => setEditing({ ...editing, telegram_chat_id: e.currentTarget.value })} />
            </div>
            <div class="field">
              <label class="field-label">HA Трекер присутствия</label>
              <select
                class="select"
                value={editing.ha_tracker_entity || (Array.isArray(editing.ha_trackers) && editing.ha_trackers[0]) || ''}
                onChange={(e) => {
                  const val = e.currentTarget.value;
                  setEditing({ ...editing, ha_tracker_entity: val, ha_trackers: val ? [val] : [] });
                }}
              >
                <option value="">— Не выбран —</option>
                {trackers.map((t) => {
                  const eid = typeof t === 'string' ? t : t.entity_id;
                  return <option key={eid} value={eid}>{eid}</option>;
                })}
              </select>
            </div>

            {editing.id && (
              <>
                <details class="accordion" open>
                  <summary>
                    <span>
                      🪪 Лицо для домофона (шаблонов: {faceProfile?.templates_count ?? 0}, фото: {photos.length})
                    </span>
                    <span>▾</span>
                  </summary>
                  <div class="accordion-body">
                    <div
                      style={{
                        padding: 10,
                        borderRadius: 10,
                        background: 'rgba(59, 130, 246, 0.08)',
                        border: '1px solid rgba(59, 130, 246, 0.22)',
                        marginBottom: 10,
                      }}
                    >
                      <div class="row" style={{ justifyContent: 'space-between', flexWrap: 'wrap', gap: 8 }}>
                        <div>
                          <div style={{ fontWeight: 600 }}>
                            {faceProfile?.templates_count > 0
                              ? `✅ Профиль готов (${faceProfile.templates_count} шаблонов)`
                              : 'Сканирование лица не выполнено'}
                          </div>
                          <div class="muted" style={{ fontSize: 12 }}>
                            Модель: <span class="mono">{faceProfile?.model || 'w600k_r50'}</span>
                            {faceProfile?.active_model && faceProfile?.model && faceProfile.model !== faceProfile.active_model
                              ? ` (активна ${faceProfile.active_model} — рекомендуется пересканировать)`
                              : ''}
                          </div>
                        </div>
                        <div class="row" style={{ gap: 6 }}>
                          <button type="button" class="btn sm primary" onClick={() => setScannerOpen(true)}>
                            🪪 Сканировать лицо
                          </button>
                          {(faceProfile?.templates_count || 0) > 0 && (
                            <button
                              type="button"
                              class="btn sm danger"
                              onClick={async () => {
                                if (!confirm(`Удалить скан лица для ${editing.name}?`)) return;
                                await api.del(`api/users/${encodeURIComponent(editing.id)}/face`);
                                await loadFaceProfile(editing.id);
                                loadAll();
                                onNotify('Скан лица сброшен', 'ok');
                              }}
                            >
                              Сбросить
                            </button>
                          )}
                        </div>
                      </div>
                      {faceProfile?.poses && Object.keys(faceProfile.poses).length > 0 && (
                        <div class="row" style={{ flexWrap: 'wrap', gap: 6, marginTop: 8 }}>
                          {Object.entries(faceProfile.poses).map(([pose, cnt]) => (
                            <span class="badge ok" key={pose}>
                              {POSE_LABELS[pose] || pose}: {cnt}
                            </span>
                          ))}
                        </div>
                      )}
                    </div>

                    <div class="muted" style={{ fontSize: 12, marginBottom: 6 }}>Эталонные фото (резерв и проверка через Gemini):</div>
                    <div class="row" style={{ marginBottom: 8, flexWrap: 'wrap', gap: 6 }}>
                      {photos.map((p) => {
                        const fn = typeof p === 'string' ? p : p.filename;
                        return (
                          <div key={fn} style={{ position: 'relative' }}>
                            <img src={apiUrl(`api/users/${encodeURIComponent(editing.id)}/photos/${encodeURIComponent(fn)}`)} style={{ width: 72, height: 72, objectFit: 'cover', borderRadius: 8 }} />
                            <button
                              type="button"
                              class="btn sm danger"
                              style={{ position: 'absolute', top: 2, right: 2, padding: '0 5px', minHeight: 20 }}
                              onClick={async () => {
                                const r = await api.del(`api/users/${encodeURIComponent(editing.id)}/photos/${encodeURIComponent(fn)}`);
                                setPhotos(r.photos || []);
                              }}
                            >
                              ✕
                            </button>
                          </div>
                        );
                      })}
                    </div>
                    <input type="file" accept="image/*" onChange={(e) => uploadPhoto(e.currentTarget.files?.[0])} />
                  </div>
                </details>

                <details class="accordion">
                  <summary><span>🎙 Голосовые сэмплы Voiceprint ({voices.length})</span><span>▾</span></summary>
                  <div class="accordion-body">
                    {voices.map((v) => (
                      <div class="field-row" key={v.filename}>
                        <span class="mono">{v.filename} ({v.duration_s}с)</span>
                        <button
                          type="button"
                          class="btn sm danger"
                          onClick={async () => {
                            await api.del(`api/users/${encodeURIComponent(editing.id)}/voice/${encodeURIComponent(v.filename)}`);
                            setVoices(voices.filter((x) => x.filename !== v.filename));
                          }}
                        >
                          ✕
                        </button>
                      </div>
                    ))}
                    <div class="row" style={{ marginTop: 8 }}>
                      <input type="file" accept="audio/*" onChange={(e) => uploadVoice(e.currentTarget.files?.[0])} />
                      {devices.slice(0, 2).map((d) => (
                        <button
                          key={d.mac}
                          type="button"
                          class="btn sm"
                          onClick={async () => {
                            try {
                              const r = await api.post(`api/users/${encodeURIComponent(editing.id)}/voice`, { from_device_mac: d.mac });
                              setVoices(r.samples || []);
                              onNotify(`Голос записан с ${d.name}`, 'ok');
                            } catch (e) {
                              onNotify(e.message, 'err');
                            }
                          }}
                        >
                          Из последней фразы ({d.name})
                        </button>
                      ))}
                    </div>
                  </div>
                </details>
              </>
            )}
          </div>
        )}
      </Drawer>

      <FaceScannerModal
        open={scannerOpen && Boolean(editing?.id)}
        user={editing}
        onClose={() => setScannerOpen(false)}
        onNotify={onNotify}
        onCompleted={() => {
          if (editing?.id) loadFaceProfile(editing.id);
          loadAll();
        }}
      />
    </div>
  );
}
