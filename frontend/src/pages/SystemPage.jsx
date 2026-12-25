import { h } from 'preact';
import { useEffect, useState } from 'preact/hooks';
import { api, apiUrl } from '../api/client';
import { DirtyBar } from '../components/Drawer';
import { SchemaForm } from '../components/SchemaForm';
import { CLUSTER_CONFIG_SCHEMA, PROMPT_TABS, QUIET_MODE_SCHEMA } from '../schemas/settingsSchemas';

export function SystemPage({ options, canonicalPrompts, models, cluster, initialTab, onSaveGlobal, onRefreshCore, onNotify }) {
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

  const resetCanonicalPrompts = async () => {
    if (!confirm('Сбросить все системные промпты к каноническим значениям из текущей версии?')) return;
    let canon = canonicalPrompts || {};
    if (!canon || Object.keys(canon).length === 0) {
      try {
        const gRes = await api.get('api/global');
        canon = gRes?.canonical_prompts || {};
      } catch (e) {
        onNotify(`Не удалось получить канонические промпты: ${e.message}`, 'err');
        return;
      }
    }
    const patch = {};
    for (const pt of PROMPT_TABS) {
      if (pt.canonicalKey && typeof canon[pt.canonicalKey] === 'string') {
        patch[pt.key] = canon[pt.canonicalKey];
      }
    }
    if (Object.keys(patch).length === 0) {
      onNotify('Канонические промпты не найдены', 'err');
      return;
    }
    setSaving(true);
    try {
      setDraft((prev) => ({ ...prev, ...patch }));
      await onSaveGlobal(patch);
      onNotify('Системные промпты сброшены к каноническим', 'ok');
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
              <div class="card-title">🚦 Пул больших моделей (Round-Robin, до 8 шт.)</div>
              <button
                type="button"
                class="btn sm"
                onClick={() => api.post('api/big_models/unban', {}).then((r) => { setBigStatus({ ...bigStatus, health: r.health }); onNotify('Все баны сброшены', 'ok'); })}
              >
                Сбросить баны
              </button>
            </div>
            <div class="row" style={{ flexWrap: 'wrap', gap: 8, marginBottom: 12 }}>
              <span class="muted">Активных ключей: <strong>{bigStatus?.api_keys_count ?? '—'}</strong></span>
              <select
                class="select"
                style={{ width: 170 }}
                value={draft._auto_pick_strategy || 'balanced'}
                onChange={(e) => setDraft({ ...draft, _auto_pick_strategy: e.currentTarget.value })}
              >
                <option value="balanced">Баланс (4 + Flash)</option>
                <option value="smartest">Макс. ум (4 / Pro)</option>
                <option value="fast_quota">Макс. квота (Flash)</option>
              </select>
              <button
                type="button"
                class="btn sm primary"
                disabled={Boolean(draft._auto_picking)}
                onClick={async () => {
                  setDraft({ ...draft, _auto_picking: true, _auto_pick_res: null });
                  try {
                    const r = await api.post('api/big_models/auto_pick', {
                      strategy: draft._auto_pick_strategy || 'balanced',
                      max_models: 8,
                      apply: true,
                    });
                    setDraft({
                      ...draft,
                      big_models_pool: r.pool || draft.big_models_pool || [],
                      _auto_picking: false,
                      _auto_pick_res: r,
                    });
                    loadBigStatus();
                    onNotify(r.success ? `Пул обновлён: ${r.working_count} моделей` : 'Не удалось подобрать рабочие модели', r.success ? 'ok' : 'err');
                  } catch (e) {
                    setDraft({ ...draft, _auto_picking: false });
                    onNotify(e.message, 'err');
                  }
                }}
              >
                {draft._auto_picking ? '⏳ Тестирую…' : '✨ Автоподбор и тест (до 8)'}
              </button>
            </div>
            <div class="row" style={{ gap: 8, marginBottom: 12 }}>
              <select
                class="select"
                style={{ flex: 1 }}
                value={draft._add_big_model || ''}
                onChange={(e) => setDraft({ ...draft, _add_big_model: e.currentTarget.value })}
              >
                <option value="">Выберите модель для добавления в пул…</option>
                {(models || []).filter((m) => !m.is_live).map((m) => {
                  const mid = m.id || m.name;
                  return <option key={mid} value={mid}>{mid}</option>;
                })}
              </select>
              <button
                type="button"
                class="btn sm"
                onClick={() => {
                  const mid = draft._add_big_model;
                  if (!mid) return;
                  const cur = Array.isArray(draft.big_models_pool) ? [...draft.big_models_pool] : [];
                  if (cur.some((x) => x.model === mid)) return onNotify('Модель уже в пуле', 'err');
                  cur.push({ model: mid, priority: cur.length + 1, enabled: true });
                  setDraft({ ...draft, big_models_pool: cur, _add_big_model: '' });
                }}
              >
                + Добавить
              </button>
            </div>
            {(Array.isArray(draft.big_models_pool) ? draft.big_models_pool : []).map((entry, idx) => {
              const mid = entry.model;
              const info = (bigStatus?.health || {})[mid] || {};
              const move = (dir) => {
                const copy = [...draft.big_models_pool];
                const j = idx + dir;
                if (j < 0 || j >= copy.length) return;
                [copy[idx], copy[j]] = [copy[j], copy[idx]];
                setDraft({ ...draft, big_models_pool: copy.map((it, k) => ({ ...it, priority: k + 1 })) });
              };
              return (
                <div class="field-row" key={mid}>
                  <div style={{ minWidth: 0, flex: 1 }}>
                    <div class="mono">{idx + 1}. {mid}</div>
                    <div class="muted">
                      {info.banned
                        ? `В бане до ${String(info.banned_until || '').slice(11, 16)} UTC • ${info.last_error || ''}`
                        : `Статус: ${info.status || '—'} • ${info.latency_ms || 0} мс`}
                    </div>
                  </div>
                  <div class="row" style={{ gap: 4 }}>
                    <span class={`badge ${info.banned ? 'err' : (info.status === 'ok' ? 'ok' : '')}`}>{info.banned ? 'БАН' : (info.status === 'ok' ? 'ОК' : '—')}</span>
                    <button type="button" class="btn sm" onClick={() => move(-1)} disabled={idx === 0}>↑</button>
                    <button type="button" class="btn sm" onClick={() => move(1)} disabled={idx === draft.big_models_pool.length - 1}>↓</button>
                    <button
                      type="button"
                      class="btn sm"
                      onClick={() => api.post('api/big_models/test', { model: mid }).then((r) => { loadBigStatus(); onNotify(r.success ? `${mid}: ОК (${r.latency_ms} мс)` : `${mid}: ${r.error}`, r.success ? 'ok' : 'err'); }).catch((e) => onNotify(e.message, 'err'))}
                    >
                      Тест
                    </button>
                    {info.banned && (
                      <button
                        type="button"
                        class="btn sm"
                        onClick={() => api.post('api/big_models/unban', { model: mid }).then((r) => { setBigStatus({ ...bigStatus, health: r.health }); onNotify(`Разбанено: ${mid}`, 'ok'); })}
                      >
                        Разбан
                      </button>
                    )}
                    <button
                      type="button"
                      class="btn sm danger"
                      onClick={() => {
                        const copy = draft.big_models_pool.filter((_, k) => k !== idx).map((it, k) => ({ ...it, priority: k + 1 }));
                        setDraft({ ...draft, big_models_pool: copy });
                      }}
                    >
                      ✕
                    </button>
                  </div>
                </div>
              );
            })}
            {draft._auto_pick_res?.tested && (
              <div style={{ marginTop: 12 }}>
                <div class="muted" style={{ marginBottom: 6 }}>Отчёт последнего автоподбора:</div>
                {draft._auto_pick_res.tested.map((t) => (
                  <div class="row" key={t.model} style={{ justifyContent: 'space-between', fontSize: 12, padding: '2px 0' }}>
                    <span class="mono">{t.model.replace('models/', '')}</span>
                    <span class={t.ok ? 'ok' : 'muted'}>{t.ok ? `ОК ${t.latency_ms} мс` : `✗ ${String(t.error || '').slice(0, 60)}`}</span>
                  </div>
                ))}
              </div>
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
            <div class="row">
              <button type="button" class="btn sm" disabled={saving} onClick={resetCanonicalPrompts}>
                ↺ Сбросить к каноническим
              </button>
              <button type="button" class="btn sm" onClick={() => api.post('api/phrases/regenerate', {}).then(() => onNotify('Перегенерация фраз запущена', 'ok'))}>
                🔊 Перегенерировать фразы
              </button>
            </div>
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
