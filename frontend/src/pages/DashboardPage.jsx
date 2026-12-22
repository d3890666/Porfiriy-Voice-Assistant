import { h } from 'preact';
import { useEffect, useState } from 'preact/hooks';
import { api } from '../api/client';

export function DashboardPage({ cluster, quietStatus, intercomStatus, onNavigate, onNotify, onRefreshCore }) {
  const [selfCheck, setSelfCheck] = useState(null);
  const [checking, setChecking] = useState(false);
  const [feed, setFeed] = useState([]);
  const [debugInput, setDebugInput] = useState('');
  const [debugBusy, setDebugBusy] = useState(false);
  const [debugResult, setDebugResult] = useState(null);

  const runSelfCheck = async () => {
    setChecking(true);
    try {
      const res = await api.get('api/system/self_check');
      setSelfCheck(res);
    } catch (e) {
      onNotify(`Ошибка самодиагностики: ${e.message}`, 'err');
    } finally {
      setChecking(false);
    }
  };

  const loadFeed = async () => {
    try {
      const res = await api.get('api/activity/feed?limit=20');
      setFeed(res.items || []);
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    runSelfCheck();
    loadFeed();
  }, []);

  const toggleIntercom = async () => {
    const active = intercomStatus?.state && intercomStatus.state !== 'idle';
    try {
      await api.post('api/intercom_watch', { action: active ? 'stop' : 'start', duration_minutes: 15 });
      onNotify(active ? 'Слежка за домофоном остановлена' : 'Слежка за домофоном запущена на 15 мин', 'ok');
      onRefreshCore();
    } catch (e) {
      onNotify(e.message, 'err');
    }
  };

  const runDebugTurn = async (e) => {
    e.preventDefault();
    const txt = debugInput.trim();
    if (!txt || debugBusy) return;
    setDebugBusy(true);
    try {
      const res = await api.post('api/debug/turn', { text: txt });
      setDebugResult(res);
      loadFeed();
    } catch (err) {
      setDebugResult({ status: 'error', error: err.message });
    } finally {
      setDebugBusy(false);
    }
  };

  const statusBadge = (st) => {
    if (st === 'ok') return 'ok';
    if (st === 'warn') return 'warn';
    if (st === 'error') return 'err';
    return '';
  };

  return (
    <div class="grid" style={{ gap: 14 }}>
      {/* Self-Check Traffic Light */}
      <div class="card">
        <div class="card-head">
          <div class="card-title">
            <span class={`dot ${statusBadge(selfCheck?.status)}`} />
            Самодиагностика системы
            {selfCheck && <span class="muted">({selfCheck.duration_ms} мс)</span>}
          </div>
          <button type="button" class="btn sm" disabled={checking} onClick={runSelfCheck}>
            {checking ? 'Проверка…' : '↻ Проверить всё'}
          </button>
        </div>
        <div class="grid grid-3">
          {(selfCheck?.checks || []).map((c) => (
            <div
              key={c.id}
              class="row"
              style={{
                justifyContent: 'space-between',
                padding: '8px 10px',
                background: 'var(--bg)',
                borderRadius: 'var(--radius-sm)',
                border: '1px solid var(--border)',
                cursor: c.id === 'cluster' ? 'pointer' : 'default',
              }}
              onClick={() => {
                if (c.id === 'cluster') onNavigate('system', { tab: 'cluster' });
                if (c.id === 'gemini') onNavigate('system', { tab: 'models' });
                if (c.id === 'devices') onNavigate('devices');
                if (c.id === 'providers') onNavigate('plugins');
              }}
            >
              <div>
                <div style={{ fontWeight: 600, fontSize: 13 }}>{c.title}</div>
                <div class="muted">{c.detail}</div>
              </div>
              <span class={`badge ${statusBadge(c.status)}`}>
                {c.status === 'ok' ? 'ОК' : c.status === 'warn' ? 'Внимание' : c.status === 'error' ? 'Ошибка' : 'Выкл'}
              </span>
            </div>
          ))}
        </div>
      </div>

      {/* Quick Modes + Sandbox */}
      <div class="grid grid-2">
        <div class="card">
          <div class="card-head">
            <div class="card-title">⚡ Быстрые режимы</div>
          </div>
          <div class="field-row">
            <div>
              <div class="field-label">🌙 Тихий режим</div>
              <div class="field-hint">{quietStatus?.active ? 'Сейчас активен' : 'Обычная громкость'}</div>
            </div>
            <button type="button" class="btn sm" onClick={() => onNavigate('system', { tab: 'quiet' })}>
              Настроить
            </button>
          </div>
          <div class="field-row">
            <div>
              <div class="field-label">🚪 Слежка за домофоном</div>
              <div class="field-hint">Статус: {intercomStatus?.state || 'idle'}</div>
            </div>
            <div class="row">
              <button type="button" class="btn sm" onClick={toggleIntercom}>
                {intercomStatus?.state && intercomStatus.state !== 'idle' ? 'Остановить' : 'Запустить 15 мин'}
              </button>
              <button type="button" class="btn sm" onClick={() => onNavigate('plugins', { tab: 'intercom' })}>
                Настроить →
              </button>
            </div>
          </div>
          <div class="field-row">
            <div>
              <div class="field-label">🏡 Кластер ({cluster?.site_title || cluster?.site_id || 'локальный'})</div>
              <div class="field-hint">
                {cluster?.enabled
                  ? `Пир ${cluster?.peer_site_title || cluster?.peer_site_id}: ${cluster?.peer_online ? 'онлайн' : 'недоступен'}`
                  : 'Синхронизация не включена'}
              </div>
            </div>
            <button type="button" class="btn sm" onClick={() => onNavigate('system', { tab: 'cluster' })}>
              Кластер и Бэкап
            </button>
          </div>
        </div>

        <div class="card">
          <div class="card-head">
            <div class="card-title">🧪 Песочница Порфирия (Live API)</div>
            <span class="badge accent">POST /api/debug/turn</span>
          </div>
          <form class="row" onSubmit={runDebugTurn}>
            <input
              class="input"
              style={{ flex: 1 }}
              placeholder="Напишите запрос Порфирию (например: какая погода или статус дома)…"
              value={debugInput}
              onInput={(e) => setDebugInput(e.currentTarget.value)}
            />
            <button type="submit" class="btn primary" disabled={debugBusy}>
              {debugBusy ? '…' : 'Отправить'}
            </button>
          </form>
          {debugResult && (
            <div style={{ marginTop: 10, padding: 10, background: 'var(--bg)', borderRadius: 'var(--radius-sm)', border: '1px solid var(--border)' }}>
              {debugResult.status === 'ok' ? (
                <div>
                  <div style={{ marginBottom: 6 }}>{debugResult.reply_text || '(пустой ответ)'}</div>
                  <div class="row">
                    <span class="badge">{debugResult.model_used || 'Live'}</span>
                    {(debugResult.executed_tools || []).map((t, i) => (
                      <span key={i} class="badge accent">🔧 {t.name}</span>
                    ))}
                  </div>
                </div>
              ) : (
                <div style={{ color: 'var(--err)' }}>Ошибка: {debugResult.error}</div>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Live Activity Feed */}
      <div class="card">
        <div class="card-head">
          <div class="card-title">📜 Лента активности инструментов</div>
          <button type="button" class="btn sm" onClick={loadFeed}>↻ Обновить</button>
        </div>
        {feed.length === 0 ? (
          <div class="muted">Пока нет записей аудита.</div>
        ) : (
          <div class="grid" style={{ gap: 6 }}>
            {feed.map((it, idx) => (
              <div
                key={idx}
                class="row"
                style={{
                  justifyContent: 'space-between',
                  padding: '6px 10px',
                  background: 'var(--bg)',
                  borderRadius: 'var(--radius-sm)',
                  border: '1px solid var(--border)',
                }}
              >
                <div style={{ minWidth: 0, flex: 1 }}>
                  <div class="row">
                    <span class={`badge ${it.status === 'ok' ? 'ok' : 'err'}`}>{it.tool}</span>
                    <span class="muted">{it.provider}</span>
                    {it.duration_ms > 0 && <span class="mono muted">{it.duration_ms} мс</span>}
                  </div>
                  {it.summary && <div class="muted" style={{ marginTop: 2, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{it.summary}</div>}
                </div>
                <span class="mono muted">{String(it.ts || '').slice(11, 19)}</span>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
