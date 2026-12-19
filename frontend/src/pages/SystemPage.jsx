import { h } from 'preact';
import { useEffect, useState } from 'preact/hooks';
import { api, apiUrl } from '../api/client';
import { DirtyBar } from '../components/Drawer';
import { SchemaForm } from '../components/SchemaForm';
import { CLUSTER_CONFIG_SCHEMA, PROMPT_TABS, QUIET_MODE_SCHEMA } from '../schemas/settingsSchemas';

export function SystemPage({ options, models, cluster, initialTab, onSaveGlobal, onRefreshCore, onNotify }) {
  const [tab, setTab] = useState(initialTab || 'models');
  const [draft, setDraft] = useState({ ...(options || {}) });
  const [saving, setSaving] = useState(false);

  const [promptTab, setPromptTab] = useState('prompt_persona');
  const [bigStatus, setBigStatus] = useState(null);
  const [logs, setLogs] = useState('');
  const [logFilter, setLogFilter] = useState('');
  const [restoring, setRestoring] = useState(false);

  useEffect(() => { if (initialTab) setTab(initialTab); }, [initialTab]);
  useEffect(() => { setDraft({ ...(options || {}) }); }, [options]);

  const loadBigStatus = () => api.get('api/big_models/status').then(setBigStatus).catch(() => {});
  const loadLogs = () => api.get('api/logs?lines=250').then((r) => setLogs(r.logs || r.text || JSON.stringify(r))).catch(() => {});

  useEffect(() => {
    if (tab === 'models') loadBigStatus();
    if (tab === 'logs') loadLogs();
  }, [tab]);

  const dirtyKeys = Object.keys(draft).filter((k) => JSON.stringify(draft[k]) !== JSON.stringify((options || {})[k]));

  const commitSave = async () => {
    setSaving(true);
    try {
      const patch = {};
      for (const k of dirtyKeys) patch[k] = draft[k];
      await onSaveGlobal(patch);
    } finally {
      setSaving(false);
    }
  };

  const restoreBackup = async (file) => {
    if (!file) return;
    if (!confirm('Восстановить базу данных из выбранного бэкапа? Текущая БД будет предварительно сохранена.')) return;
    setRestoring(true);
    try {
      const fd = new FormData();
      fd.append('file', file);
      const res = await api.upload('api/backup/restore', fd);
      onNotify(res.message || 'База восстановлена!', 'ok');
      onRefreshCore();
    } catch (e) {
      onNotify(`Ошибка восстановления: ${e.message}`, 'err');
    } finally {
      setRestoring(false);
    }
  };

  const liveModels = (models || []).filter((m) => m.is_live !== false);
  const healthEntries = Object.entries(bigStatus?.health || {});
  const filteredLogs = logFilter.trim()
    ? logs.split('\n').filter((l) => l.toLowerCase().includes(logFilter.toLowerCase())).join('\n')
    : logs;

  return (
    <div class="grid" style={{ gap: 14 }}>
      <div class="tabs">
        <button type="button" class={`tab ${tab === 'models' ? 'active' : ''}`} onClick={() => setTab('models')}>🧠 Модели и Ключи</button>
        <button type="button" class={`tab ${tab === 'quiet' ? 'active' : ''}`} onClick={() => setTab('quiet')}>🌙 Тихий режим</button>
        <button type="button" class={`tab ${tab === 'prompts' ? 'active' : ''}`} onClick={() => setTab('prompts')}>✍️ Промпты</button>
        <button type="button" class={`tab ${tab === 'cluster' ? 'active' : ''}`} onClick={() => setTab('cluster')}>🏡 Кластер и Бэкапы</button>
        <button type="button" class={`tab ${tab === 'logs' ? 'active' : ''}`} onClick={() => setTab('logs')}>📋 Логи</button>
      </div>

      {tab === 'models' && (
        <div class="grid grid-2">
          <div class="card">
            <div class="card-head">
              <div class="card-title">⚡ Gemini Live API (основной контур)</div>
              <button type="button" class="btn sm" onClick={() => api.post('api/models/refresh', {}).then(() => { onRefreshCore(); onNotify('Список моделей обновлён', 'ok'); })}>↻ Модели</button>
            </div>
            <div class="field">
              <label class="field-label">Основная Live-модель</label>
              <select class="select" value={draft.gemini_model || ''} onChange={(e) => setDraft({ ...draft, gemini_model: e.currentTarget.value })}>
                {liveModels.map((m) => <option key={m.id} value={m.id}>{m.id}</option>)}
                {draft.gemini_model && !liveModels.some((m) => m.id === draft.gemini_model) && (
                  <option value={draft.gemini_model}>{draft.gemini_model}</option>
                )}
              </select>
            </div>
            <div class="field">
              <label class="field-label">Резервная Live-модель (fallback)</label>
              <input class="input" value={draft.gemini_fallback_model || ''} onInput={(e) => setDraft({ ...draft, gemini_fallback_model: e.currentTarget.value })} placeholder="models/gemini-2.5-flash-native-audio-preview" />
            </div>
            <div class="field">
              <label class="field-label">Голос Порфирия</label>
              <select class="select" value={draft.voice_name || 'Charon'} onChange={(e) => setDraft({ ...draft, voice_name: e.currentTarget.value })}>
                {['Charon', 'Fenrir', 'Puck', 'Kore', 'Aoede', 'Orus'].map((v) => <option key={v} value={v}>{v}</option>)}
              </select>
            </div>
            <div class="field">
              <label class="field-label">Gemini API Key (можно несколько через запятую)</label>
              <input class="input" type="password" placeholder="Оставьте пустым, чтобы не менять" value={draft.gemini_api_key || ''} onInput={(e) => setDraft({ ...draft, gemini_api_key: e.currentTarget.value })} />
            </div>
            <div class="field">
              <label class="field-label">Serper Web Search API Key</label>
              <div class="row">
                <input class="input" style={{ flex: 1 }} type="password" placeholder="Оставьте пустым, чтобы не менять" value={draft.serper_api_key || ''} onInput={(e) => setDraft({ ...draft, serper_api_key: e.currentTarget.value })} />
                <button type="button" class="btn sm" onClick={() => api.post('api/web_search/test', { query: 'погода Москва' }).then((r) => onNotify(r.success ? 'Serper ОК' : r.error, r.success ? 'ok' : 'err')).catch((e) => onNotify(e.message, 'err'))}>Тест</button>
              </div>
            </div>
          </div>

          <div class="card">
            <div class="card-head">
              <div class="card-title">🚦 Здоровье BigModelPool и баны (4ч)</div>
              <button
                type="button"
                class="btn sm"
                onClick={() => api.post('api/big_models/unban', {}).then((r) => { setBigStatus({ ...bigStatus, health: r.health }); onNotify('Все баны сброшены', 'ok'); })}
              >
                Сбросить все баны
              </button>
            </div>
            <div class="muted" style={{ marginBottom: 10 }}>
              Активных API-ключей: <strong>{bigStatus?.api_keys_count ?? '—'}</strong>
            </div>
            {healthEntries.length === 0 ? (
              <div class="muted">Пока нет статистики вызовов BigModelPool.</div>
            ) : (
              healthEntries.map(([mid, info]) => (
                <div class="field-row" key={mid}>
                  <div style={{ minWidth: 0, flex: 1 }}>
                    <div class="mono">{mid}</div>
                    <div class="muted">
                      {info.banned ? `В бане до ${String(info.banned_until || '').slice(11, 16)} UTC • ${info.last_error || ''}` : `Статус: ${info.status || 'ok'} • ${info.latency_ms || 0} мс`}
                    </div>
                  </div>
                  <div class="row">
                    <span class={`badge ${info.banned ? 'err' : 'ok'}`}>{info.banned ? 'БАН' : 'ОК'}</span>
                    {info.banned && (
                      <button
                        type="button"
                        class="btn sm"
                        onClick={() => api.post('api/big_models/unban', { model: mid }).then((r) => { setBigStatus({ ...bigStatus, health: r.health }); onNotify(`Разбанено: ${mid}`, 'ok'); })}
                      >
                        Разбан
                      </button>
                    )}
                  </div>
                </div>
              ))
            )}
          </div>
        </div>
      )}

      {tab === 'quiet' && (
        <div class="card">
          <div class="card-head"><div class="card-title">🌙 Настройки ночного тихого режима</div></div>
          <SchemaForm fields={QUIET_MODE_SCHEMA} values={draft} onChange={setDraft} />
        </div>
      )}

      {tab === 'prompts' && (
        <div class="card">
          <div class="card-head">
            <div class="card-title">✍️ Системные промпты</div>
            <button type="button" class="btn sm" onClick={() => api.post('api/phrases/regenerate', {}).then(() => onNotify('Перегенерация фраз запущена', 'ok'))}>
              🔊 Перегенерировать фразы
            </button>
          </div>
          <div class="tabs">
            {PROMPT_TABS.map((pt) => (
              <button key={pt.key} type="button" class={`tab ${promptTab === pt.key ? 'active' : ''}`} onClick={() => setPromptTab(pt.key)}>
                {pt.label}
              </button>
            ))}
          </div>
          <textarea
            class="textarea"
            rows={14}
            value={draft[promptTab] || ''}
            onInput={(e) => setDraft({ ...draft, [promptTab]: e.currentTarget.value })}
          />
        </div>
      )}

      {tab === 'cluster' && (
        <div class="grid grid-2">
          <div class="card">
            <div class="card-head">
              <div class="card-title">🏡 Кластер Москва ↔ Дача</div>
              <button
                type="button"
                class="btn sm primary"
                onClick={() => api.post('api/cluster/sync_now', {}).then((r) => { onRefreshCore(); onNotify(r.peer_online ? 'Синхронизация выполнена' : 'Пир недоступен', r.peer_online ? 'ok' : 'err'); })}
              >
                ↻ Синхронизировать сейчас
              </button>
            </div>
            <div class="row" style={{ marginBottom: 12 }}>
              <span class={`badge ${cluster?.peer_online ? 'ok' : 'warn'}`}>
                Пир ({cluster?.peer_site_title || cluster?.peer_site_id || '—'}): {cluster?.peer_online ? 'ОНЛАЙН' : 'ОФФЛАЙН'}
              </span>
              <span class="badge">Роль: {cluster?.role || '—'}</span>
              {cluster?.last_sync_at && <span class="muted">Последний синк: {String(cluster.last_sync_at).slice(11, 19)}</span>}
            </div>
            <SchemaForm fields={CLUSTER_CONFIG_SCHEMA} values={draft} onChange={setDraft} />
          </div>

          <div class="card">
            <div class="card-head"><div class="card-title">💾 Горячие бэкапы базы данных (SQLite)</div></div>
            <p class="muted" style={{ marginTop: 0 }}>
              Все настройки, жильцы, память, списки, провайдеры и задачи хранятся в одной SQLite БД.
            </p>
            <div class="row" style={{ marginBottom: 16 }}>
              <a class="btn primary" href={apiUrl('api/backup/download')} download>⬇ Скачать горячий бэкап (.db.gz)</a>
            </div>
            <div class="field">
              <label class="field-label">Восстановить БД из файла (.db или .db.gz)</label>
              <div class="field-hint">Перед подменой автоматически выполняется `PRAGMA integrity_check` и создаётся страховочная копия текущей БД.</div>
              <input type="file" accept=".db,.gz,.sqlite" disabled={restoring} onChange={(e) => restoreBackup(e.currentTarget.files?.[0])} />
            </div>
          </div>
        </div>
      )}

      {tab === 'logs' && (
        <div class="card">
          <div class="card-head">
            <div class="card-title">📋 Логи сервера</div>
            <div class="row">
              <input class="input" style={{ width: 200 }} placeholder="Фильтр…" value={logFilter} onInput={(e) => setLogFilter(e.currentTarget.value)} />
              <button type="button" class="btn sm" onClick={loadLogs}>↻ Обновить</button>
              <a class="btn sm" href={apiUrl('api/logs/download')} download>⬇ Скачать</a>
            </div>
          </div>
          <div class="log-box">{filteredLogs || 'Логи пусты.'}</div>
        </div>
      )}

      <DirtyBar
        count={dirtyKeys.length}
        saving={saving}
        onSave={commitSave}
        onReset={() => setDraft({ ...(options || {}) })}
      />
    </div>
  );
}
