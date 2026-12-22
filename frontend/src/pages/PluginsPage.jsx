import { h } from 'preact';
import { useEffect, useState } from 'preact/hooks';
import { api } from '../api/client';
import { Drawer } from '../components/Drawer';
import { SchemaForm } from '../components/SchemaForm';
import { INTERCOM_SCHEMA, TG_HOOKS_SCHEMA } from '../schemas/settingsSchemas';

export function PluginsPage({ providers, options, initialProviderId, initialTab, intercomStatus, onRefreshCore, onSaveGlobal, onRefreshProviders, onNotify }) {
  const [tab, setTab] = useState(initialTab || 'plugins');
  const [selectedProv, setSelectedProv] = useState(null);
  const [provConfigJson, setProvConfigJson] = useState('{}');
  const [provTitle, setProvTitle] = useState('');
  const [maPlayers, setMaPlayers] = useState([]);
  const [mcpAddOpen, setMcpAddOpen] = useState(false);
  const [newMcp, setNewMcp] = useState({ id: 'mcp.', title: '', url: '', prompt_hint: '' });

  // Telegram Hooks
  const [hooksDraft, setHooksDraft] = useState({ tg_video_downloader_enabled: options?.tg_video_downloader_enabled !== false });
  useEffect(() => {
    setHooksDraft({ tg_video_downloader_enabled: options?.tg_video_downloader_enabled !== false });
  }, [options?.tg_video_downloader_enabled]);

  // Memory
  const [memory, setMemory] = useState([]);
  const [memQuery, setMemQuery] = useState('');
  const [memKindFilter, setMemKindFilter] = useState('');
  const [newMem, setNewMem] = useState({ kind: 'note', title: '', content: '' });

  // Schedules
  const [schedules, setSchedules] = useState([]);
  const [runsModal, setRunsModal] = useState(null);

  const [intercomDraft, setIntercomDraft] = useState({});
  useEffect(() => {
    setIntercomDraft({
      intercom_camera_entity: options?.intercom_camera_entity || 'camera.251_vol_nyj_11',
      intercom_switch_entity: options?.intercom_switch_entity || 'switch.251_vol_nyj_11',
      intercom_sface_threshold: options?.intercom_sface_threshold ?? 0.38,
      intercom_yunet_score: options?.intercom_yunet_score ?? 0.72,
      intercom_min_face_pct: options?.intercom_min_face_pct ?? 9.5,
      intercom_fps: options?.intercom_fps ?? 1.5,
      intercom_require_gemini: options?.intercom_require_gemini !== false,
      intercom_debug_tg: Boolean(options?.intercom_debug_tg),
      intercom_dry_run: Boolean(options?.intercom_dry_run),
      intercom_open_on_ring: Boolean(options?.intercom_open_on_ring),
      intercom_ring_sensor: options?.intercom_ring_sensor || 'sensor.pixel_9_last_notification',
    });
  }, [options]);

  useEffect(() => {
    if (initialTab) setTab(initialTab);
  }, [initialTab]);

  useEffect(() => {
    if (initialProviderId) {
      const found = providers.find((p) => p.id === initialProviderId);
      if (found) openProvider(found);
    }
  }, [initialProviderId, providers]);

  const loadMemory = async (q = memQuery, kindFilter = memKindFilter) => {
    try {
      const params = new URLSearchParams();
      if (q) params.set('q', q);
      if (kindFilter) params.set('kind', kindFilter);
      const qs = params.toString();
      const r = await api.get(`api/memory${qs ? `?${qs}` : ''}`);
      setMemory(r.items || []);
    } catch {}
  };

  const loadSchedules = async () => {
    try {
      const r = await api.get('api/schedules');
      setSchedules(r.jobs || r.schedules || []);
    } catch {}
  };

  useEffect(() => {
    if (tab === 'memory') loadMemory();
    if (tab === 'schedules') loadSchedules();
  }, [tab]);

  const openProvider = (p) => {
    setSelectedProv(p);
    setProvTitle(p.title || p.id);
    setProvConfigJson(JSON.stringify(p.config || {}, null, 2));
    setMaPlayers([]);
    if (p.kind === 'mcp_http' && (p.cached_tools || []).some((t) => t.name === 'get_players')) {
      api.get(`api/providers/${encodeURIComponent(p.id)}/ma_players`).then((r) => setMaPlayers(r.players || [])).catch(() => {});
    }
  };

  const toggleProvider = async (p, enabled) => {
    try {
      await api.post(`api/providers/${encodeURIComponent(p.id)}/toggle`, { enabled });
      onRefreshProviders();
      onNotify(`${p.title || p.id}: ${enabled ? 'включён' : 'выключен'}`, 'ok');
    } catch (e) {
      onNotify(e.message, 'err');
    }
  };

  const saveProvider = async () => {
    if (!selectedProv) return;
    try {
      const parsedCfg = JSON.parse(provConfigJson || '{}');
      await api.post('api/providers', {
        id: selectedProv.id,
        kind: selectedProv.kind,
        title: provTitle,
        enabled: selectedProv.enabled,
        config: parsedCfg,
      });
      onNotify('Провайдер сохранён', 'ok');
      setSelectedProv(null);
      onRefreshProviders();
    } catch (e) {
      onNotify(`Ошибка JSON/сохранения: ${e.message}`, 'err');
    }
  };

  const testProvider = async (pid) => {
    const map = {
      'builtin.telegram_bot': () => api.post('api/providers/builtin.telegram_bot/test', { text: 'Тест из нового Web UI Порфирия' }),
      'builtin.keenetic': () => api.post('api/providers/builtin.keenetic/test', {}),
      'builtin.yandex_maps': () => api.post('api/providers/builtin.yandex_maps/test', {}),
      'builtin.homelab': () => api.post('api/providers/builtin.homelab/test', {}),
    };
    const fn = map[pid];
    if (!fn) return;
    try {
      const r = await fn();
      onNotify(r.success || r.status === 'ok' ? 'Тест пройден!' : (r.error || 'Ошибка теста'), (r.success || r.status === 'ok') ? 'ok' : 'err');
    } catch (e) {
      onNotify(e.message, 'err');
    }
  };

  return (
    <div class="grid" style={{ gap: 14 }}>
      <div class="tabs">
        <button type="button" class={`tab ${tab === 'plugins' ? 'active' : ''}`} onClick={() => setTab('plugins')}>🧩 Плагины и MCP ({providers.length})</button>
        <button type="button" class={`tab ${tab === 'hooks' ? 'active' : ''}`} onClick={() => setTab('hooks')}>🪝 Telegram-хуки</button>
        <button type="button" class={`tab ${tab === 'memory' ? 'active' : ''}`} onClick={() => setTab('memory')}>🧠 Память и Списки</button>
        <button type="button" class={`tab ${tab === 'intercom' ? 'active' : ''}`} onClick={() => setTab('intercom')}>🚪 Домофон</button>
        <button type="button" class={`tab ${tab === 'schedules' ? 'active' : ''}`} onClick={() => setTab('schedules')}>⏰ Планировщик</button>
      </div>

      {tab === 'plugins' && (
        <div class="grid" style={{ gap: 12 }}>
          <div class="row" style={{ justifyContent: 'space-between' }}>
            <div class="muted">11 встроенных плагинов + внешние Streamable HTTP MCP-серверы</div>
            <button type="button" class="btn sm primary" onClick={() => setMcpAddOpen(true)}>+ Добавить MCP</button>
          </div>
          <div class="grid grid-3">
            {providers.map((p) => (
              <div class="card" key={p.id}>
                <div class="card-head">
                  <div>
                    <div class="card-title">{p.title || p.id}</div>
                    <div class="mono muted">{p.id}</div>
                  </div>
                  <label class="switch">
                    <input type="checkbox" checked={Boolean(p.enabled)} onChange={(e) => toggleProvider(p, e.currentTarget.checked)} />
                    <span class="switch-track" />
                  </label>
                </div>
                <div class="row" style={{ justifyContent: 'space-between' }}>
                  <span class={`badge ${p.kind === 'mcp_http' ? 'accent' : ''}`}>{p.kind}</span>
                  <button type="button" class="btn sm" onClick={() => openProvider(p)}>Настроить →</button>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {tab === 'hooks' && (
        <div class="card">
          <div class="card-head">
            <div class="card-title">🪝 Конвейер Telegram-хуков (до вызова модели)</div>
          </div>
          <div class="field-row">
            <div>
              <div class="field-label">📝 Расшифровка пересланных голосовых (встроено)</div>
              <div class="field-hint">Пересланное голосовое расшифровывается дословно через Gemini Live API без ответа от лица Порфирия</div>
            </div>
            <span class="badge ok">Активен</span>
          </div>
          <SchemaForm fields={TG_HOOKS_SCHEMA} values={hooksDraft} onChange={setHooksDraft} />
          <div class="row" style={{ justifyContent: 'flex-end', marginTop: 10 }}>
            <button type="button" class="btn sm primary" onClick={() => onSaveGlobal(hooksDraft)}>Сохранить</button>
          </div>
        </div>
      )}

      {tab === 'memory' && (
        <div class="grid" style={{ gap: 12 }}>
          <div class="card">
            <div class="row" style={{ flexWrap: 'wrap', gap: 8 }}>
              <input class="input" style={{ flex: 1, minWidth: 180 }} placeholder="Поиск по памяти (FTS5)…" value={memQuery} onInput={(e) => setMemQuery(e.currentTarget.value)} onKeyDown={(e) => { if (e.key === 'Enter') loadMemory(e.currentTarget.value, memKindFilter); }} />
              <select
                class="select"
                style={{ width: 150 }}
                value={memKindFilter}
                onChange={(e) => {
                  const nextKind = e.currentTarget.value;
                  setMemKindFilter(nextKind);
                  loadMemory(memQuery, nextKind);
                }}
              >
                <option value="">Все категории</option>
                <option value="recipe">🍳 Рецепты</option>
                <option value="note">Заметки</option>
                <option value="fact">Факты</option>
                <option value="playbook">Playbooks</option>
                <option value="list_item">Списки</option>
              </select>
              <button type="button" class="btn sm" onClick={() => loadMemory(memQuery, memKindFilter)}>Найти</button>
              <button type="button" class="btn sm danger" onClick={() => api.post('api/memory/cleanup', {}).then(() => { loadMemory(memQuery, memKindFilter); onNotify('Очистка выполнена', 'ok'); })}>Очистить старое</button>
            </div>
          </div>
          <div class="card">
            <div class="row" style={{ marginBottom: 10 }}>
              <select class="select" style={{ width: 140 }} value={newMem.kind} onChange={(e) => setNewMem({ ...newMem, kind: e.currentTarget.value })}>
                <option value="note">Заметка</option>
                <option value="fact">Факт</option>
                <option value="recipe">🍳 Рецепт</option>
                <option value="playbook">Playbook</option>
              </select>
              <input class="input" style={{ flex: 1 }} placeholder="Заголовок" value={newMem.title} onInput={(e) => setNewMem({ ...newMem, title: e.currentTarget.value })} />
              <input class="input" style={{ flex: 2 }} placeholder="Содержание" value={newMem.content} onInput={(e) => setNewMem({ ...newMem, content: e.currentTarget.value })} />
              <button
                type="button"
                class="btn sm primary"
                onClick={async () => {
                  if (!newMem.content.trim()) return;
                  await api.post('api/memory', newMem);
                  setNewMem({ kind: newMem.kind, title: '', content: '' });
                  loadMemory(memQuery, memKindFilter);
                  onNotify('Запись добавлена', 'ok');
                }}
              >
                + Добавить
              </button>
            </div>
            {memory.map((m) => (
              <div class="field-row" key={m.id}>
                <div style={{ minWidth: 0, flex: 1 }}>
                  <div class="row" style={{ flexWrap: 'wrap', gap: 6 }}>
                    <span class={`badge ${m.kind === 'recipe' ? 'accent' : ''}`}>{m.kind === 'recipe' ? '🍳 Рецепт' : m.kind}</span>
                    <span class={`badge ${m.sync_scope === 'shared' ? 'ok' : ''}`}>{m.sync_scope === 'shared' ? 'общая' : 'локальная'}</span>
                    <strong>{m.title || '(без заголовка)'}</strong>
                  </div>
                  <div class="muted" style={{ marginTop: 2, whiteSpace: 'pre-wrap' }}>{m.content}</div>
                </div>
                <button type="button" class="btn sm danger" onClick={() => api.del(`api/memory/${m.id}`).then(() => loadMemory(memQuery, memKindFilter))}>✕</button>
              </div>
            ))}
          </div>
        </div>
      )}

      {tab === 'intercom' && (
        <div class="card">
          <div class="card-head">
            <div>
              <div class="card-title">🚪 Настройки домофона</div>
              <div class="muted">Статус: <strong>{intercomStatus?.state || 'idle'}</strong></div>
            </div>
            <button
              type="button"
              class="btn sm"
              onClick={async () => {
                const active = intercomStatus?.state && intercomStatus.state !== 'idle';
                try {
                  await api.post('api/intercom_watch', { action: active ? 'stop' : 'start', duration_minutes: 15 });
                  onNotify(active ? 'Слежка остановлена' : 'Слежка запущена на 15 мин', 'ok');
                  if (onRefreshCore) onRefreshCore();
                } catch (e) {
                  onNotify(e.message, 'err');
                }
              }}
            >
              {intercomStatus?.state && intercomStatus.state !== 'idle' ? 'Остановить' : 'Запустить 15 мин'}
            </button>
          </div>
          <SchemaForm fields={INTERCOM_SCHEMA} values={intercomDraft} onChange={setIntercomDraft} />
          <div class="row" style={{ justifyContent: 'flex-end', marginTop: 10 }}>
            <button type="button" class="btn sm primary" onClick={() => onSaveGlobal(intercomDraft)}>Сохранить</button>
          </div>
        </div>
      )}

      {tab === 'schedules' && (
        <div class="card">
          <div class="card-head">
            <div class="card-title">⏰ Задачи планировщика ({schedules.length})</div>
            <button type="button" class="btn sm" onClick={loadSchedules}>↻ Обновить</button>
          </div>
          {schedules.length === 0 && <div class="muted">Нет активных задач.</div>}
          {schedules.map((j) => (
            <div class="field-row" key={j.id}>
              <div style={{ minWidth: 0, flex: 1 }}>
                <div class="row">
                  <span class={`dot ${j.enabled ? 'ok' : ''}`} />
                  <strong>{j.title || j.name || j.id}</strong>
                  <span class="badge">{j.trigger_type || j.kind}</span>
                  <span class="mono muted">{j.cron_expr || j.run_at || ''}</span>
                </div>
                <div class="muted">{j.action_type}: {String(j.prompt || j.tool_name || '').slice(0, 110)}</div>
              </div>
              <div class="row">
                <button type="button" class="btn sm" onClick={() => api.post(`api/schedules/${encodeURIComponent(j.id)}/run`, {}).then(() => onNotify('Задача запущена', 'ok')).catch((e) => onNotify(e.message, 'err'))}>▶</button>
                <button type="button" class="btn sm" onClick={() => api.get(`api/schedules/${encodeURIComponent(j.id)}/runs`).then((r) => setRunsModal({ job: j, runs: r.runs || [] }))}>История</button>
                <button type="button" class="btn sm" onClick={() => api.post(`api/schedules/${encodeURIComponent(j.id)}/toggle`, { enabled: !j.enabled }).then(loadSchedules)}>{j.enabled ? 'Пауза' : 'Вкл'}</button>
                <button type="button" class="btn sm danger" onClick={() => api.del(`api/schedules/${encodeURIComponent(j.id)}`).then(loadSchedules)}>✕</button>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Provider Drawer */}
      <Drawer
        open={Boolean(selectedProv)}
        title={selectedProv?.title || selectedProv?.id || ''}
        subtitle={selectedProv ? `${selectedProv.id} • ${selectedProv.kind}` : ''}
        onClose={() => setSelectedProv(null)}
        footer={
          selectedProv && (
            <>
              <div class="row">
                {selectedProv.kind === 'mcp_http' && (
                  <button
                    type="button"
                    class="btn sm"
                    onClick={() => api.post(`api/providers/${encodeURIComponent(selectedProv.id)}/sync_tools`, {}).then((r) => { onNotify(`Синхронизировано тулзов: ${r.count ?? 'ОК'}`, 'ok'); onRefreshProviders(); }).catch((e) => onNotify(e.message, 'err'))}
                  >
                    ↻ Sync Tools
                  </button>
                )}
                {['builtin.telegram_bot', 'builtin.keenetic', 'builtin.yandex_maps', 'builtin.homelab'].includes(selectedProv.id) && (
                  <button type="button" class="btn sm" onClick={() => testProvider(selectedProv.id)}>🧪 Тест</button>
                )}
              </div>
              <div class="row">
                <button type="button" class="btn sm" onClick={() => setSelectedProv(null)}>Отмена</button>
                <button type="button" class="btn sm primary" onClick={saveProvider}>Сохранить</button>
              </div>
            </>
          )
        }
      >
        {selectedProv && (
          <div>
            <div class="field">
              <label class="field-label">Название</label>
              <input class="input" value={provTitle} onInput={(e) => setProvTitle(e.currentTarget.value)} />
            </div>
            {maPlayers.length > 0 && (() => {
              let parsed = {};
              try { parsed = JSON.parse(provConfigJson || '{}'); } catch {}
              const curDef = parsed.default_player || '';
              return (
                <div class="field">
                  <label class="field-label">🎵 Плеер по умолчанию (Music Assistant)</label>
                  <select
                    class="select"
                    value={curDef}
                    onChange={(e) => {
                      const updated = { ...parsed, default_player: e.currentTarget.value };
                      setProvConfigJson(JSON.stringify(updated, null, 2));
                    }}
                  >
                    <option value="">— Не выбран —</option>
                    {maPlayers.map((pl) => (
                      <option key={pl.player_id} value={pl.player_id}>
                        {pl.name} ({pl.player_id}){pl.available ? '' : ' [недоступен]'}
                      </option>
                    ))}
                  </select>
                </div>
              );
            })()}
            {selectedProv.kind !== 'builtin' && selectedProv.id !== 'mcp.travel' && (() => {
              let parsed = {};
              try { parsed = JSON.parse(provConfigJson || '{}'); } catch {}
              const isMarket = selectedProv.id === 'mcp.marketplaces';
              const smartOn = isMarket ? true : Boolean(parsed.smart_search_enabled);
              const wizardOn = parsed.smart_search_wizard !== false;
              const maxSteps = parsed.smart_search_max_steps ?? 4;
              const maxCalls = parsed.smart_search_max_mcp_calls ?? (isMarket ? 6 : 10);
              const hintVal = typeof parsed.prompt_hint === 'string' ? parsed.prompt_hint : '';
              const patchCfg = (patch) => {
                setProvConfigJson(JSON.stringify({ ...parsed, ...patch }, null, 2));
              };
              return (
                <details class="accordion" open>
                  <summary>
                    <span>🧠 Умный поиск (ReAct)</span>
                    <span>▾</span>
                  </summary>
                  <div class="accordion-body">
                    <div class="field-row">
                      <div style={{ minWidth: 0, flex: 1 }}>
                        <div style={{ fontWeight: 600 }}>Включить умный поиск (ReAct)</div>
                        <div class="field-hint">
                          {isMarket ? 'Для маркетплейсов и Циан включён автоматически.' : 'Оборачивает инструменты этого MCP в ReAct-агент с Serper.'}
                        </div>
                      </div>
                      <label class="switch">
                        <input
                          type="checkbox"
                          checked={smartOn}
                          disabled={isMarket}
                          onChange={(e) => patchCfg({ smart_search_enabled: e.currentTarget.checked })}
                        />
                        <span class="switch-track" />
                      </label>
                    </div>
                    <div class="field-row">
                      <div style={{ minWidth: 0, flex: 1 }}>
                        <div style={{ fontWeight: 600 }}>Уточнять перед поиском (Визард)</div>
                        <div class="field-hint">Кнопки уточнения параметров на широких запросах в Telegram.</div>
                      </div>
                      <label class="switch">
                        <input
                          type="checkbox"
                          checked={wizardOn}
                          onChange={(e) => patchCfg({ smart_search_wizard: e.currentTarget.checked })}
                        />
                        <span class="switch-track" />
                      </label>
                    </div>
                    <div class="grid-2" style={{ gap: '10px', marginTop: '8px' }}>
                      <div class="field">
                        <label class="field-label">Макс. шагов</label>
                        <input
                          class="input"
                          type="number"
                          min="1"
                          max="6"
                          value={maxSteps}
                          onInput={(e) => patchCfg({ smart_search_max_steps: Math.max(1, Math.min(6, Number(e.currentTarget.value) || 4)) })}
                        />
                      </div>
                      <div class="field">
                        <label class="field-label">Макс. вызовов MCP</label>
                        <input
                          class="input"
                          type="number"
                          min="1"
                          max="25"
                          value={maxCalls}
                          onInput={(e) => patchCfg({ smart_search_max_mcp_calls: Math.max(1, Math.min(25, Number(e.currentTarget.value) || 8)) })}
                        />
                      </div>
                    </div>
                    <div class="field" style={{ marginTop: '8px' }}>
                      <label class="field-label">Правила и нюансы поиска (prompt_hint)</label>
                      <textarea
                        class="textarea"
                        rows={4}
                        placeholder="Например: проверять наличие в Москве, учитывать вес и доставку..."
                        value={hintVal}
                        onInput={(e) => patchCfg({ prompt_hint: e.currentTarget.value })}
                      />
                    </div>
                  </div>
                </details>
              );
            })()}
            {(selectedProv.cached_tools || []).length > 0 && (() => {
              let parsed = {};
              try { parsed = JSON.parse(provConfigJson || '{}'); } catch {}
              const disabledSet = new Set(Array.isArray(parsed.disabled_tools) ? parsed.disabled_tools : []);
              const toggleTool = (tName, enabled) => {
                const next = new Set(disabledSet);
                if (enabled) next.delete(tName);
                else next.add(tName);
                const updated = { ...parsed, disabled_tools: Array.from(next) };
                setProvConfigJson(JSON.stringify(updated, null, 2));
              };
              return (
                <details class="accordion" open>
                  <summary>
                    <span>🔧 Инструменты ({(selectedProv.cached_tools || []).length - disabledSet.size} / {(selectedProv.cached_tools || []).length})</span>
                    <span>▾</span>
                  </summary>
                  <div class="accordion-body">
                    {(selectedProv.cached_tools || []).map((t) => {
                      const isOn = !disabledSet.has(t.name);
                      return (
                        <div class="field-row" key={t.name}>
                          <div style={{ minWidth: 0, flex: 1 }}>
                            <div class="mono" style={{ fontWeight: 600 }}>{t.name}</div>
                            {t.description && <div class="field-hint">{String(t.description).slice(0, 120)}</div>}
                          </div>
                          <label class="switch">
                            <input type="checkbox" checked={isOn} onChange={(e) => toggleTool(t.name, e.currentTarget.checked)} />
                            <span class="switch-track" />
                          </label>
                        </div>
                      );
                    })}
                  </div>
                </details>
              );
            })()}
            <div class="field">
              <label class="field-label">Конфигурация (JSON)</label>
              <div class="field-hint">Секреты с маской "***" сохраняются без перезаписи на сервере.</div>
              <textarea class="textarea" rows={14} value={provConfigJson} onInput={(e) => setProvConfigJson(e.currentTarget.value)} />
            </div>
          </div>
        )}
      </Drawer>

      {/* Add MCP Drawer */}
      <Drawer open={mcpAddOpen} title="Добавить внешний MCP-сервер (Streamable HTTP)" onClose={() => setMcpAddOpen(false)}>
        <div class="field">
          <label class="field-label">ID провайдера</label>
          <input class="input" value={newMcp.id} onInput={(e) => setNewMcp({ ...newMcp, id: e.currentTarget.value })} placeholder="mcp.music_assistant" />
        </div>
        <div class="field">
          <label class="field-label">Название</label>
          <input class="input" value={newMcp.title} onInput={(e) => setNewMcp({ ...newMcp, title: e.currentTarget.value })} placeholder="Music Assistant MCP" />
        </div>
        <div class="field">
          <label class="field-label">URL</label>
          <input class="input" value={newMcp.url} onInput={(e) => setNewMcp({ ...newMcp, url: e.currentTarget.value })} placeholder="http://192.168.110.x:8095/mcp" />
        </div>
        <div class="field">
          <label class="field-label">Подсказка для модели (prompt_hint)</label>
          <textarea class="textarea" rows={4} value={newMcp.prompt_hint} onInput={(e) => setNewMcp({ ...newMcp, prompt_hint: e.currentTarget.value })} />
        </div>
        <button
          type="button"
          class="btn primary"
          onClick={async () => {
            try {
              await api.post('api/providers', {
                id: newMcp.id.trim(),
                kind: 'mcp_http',
                title: newMcp.title.trim() || newMcp.id.trim(),
                enabled: true,
                config: { url: newMcp.url.trim(), prompt_hint: newMcp.prompt_hint },
              });
              setMcpAddOpen(false);
              onRefreshProviders();
              onNotify('MCP-сервер добавлен', 'ok');
            } catch (e) {
              onNotify(e.message, 'err');
            }
          }}
        >
          Добавить
        </button>
      </Drawer>

      {/* Schedule Runs Drawer */}
      <Drawer open={Boolean(runsModal)} title={`История: ${runsModal?.job?.title || ''}`} onClose={() => setRunsModal(null)}>
        {(runsModal?.runs || []).length === 0 ? (
          <div class="muted">Запусков пока не было.</div>
        ) : (
          (runsModal?.runs || []).map((r, i) => (
            <div class="field-row" key={i}>
              <div>
                <span class={`badge ${r.status === 'ok' ? 'ok' : 'err'}`}>{r.status}</span>
                <span class="mono muted" style={{ marginLeft: 8 }}>{r.started_at}</span>
                <div class="muted" style={{ marginTop: 4 }}>{r.summary || r.error || ''}</div>
              </div>
            </div>
          ))
        )}
      </Drawer>
    </div>
  );
}
