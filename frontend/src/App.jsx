import { h } from 'preact';
import { useCallback, useEffect, useMemo, useState } from 'preact/hooks';
import { api, subscribeEvents } from './api/client';
import { SearchModal } from './components/SearchModal';
import { NAV_SECTIONS, buildSearchIndex } from './schemas/settingsSchemas';
import { DashboardPage } from './pages/DashboardPage';
import { DevicesPage } from './pages/DevicesPage';
import { UsersPage } from './pages/UsersPage';
import { PluginsPage } from './pages/PluginsPage';
import { SystemPage } from './pages/SystemPage';

export function App() {
  const [page, setPage] = useState('dashboard');
  const [pageParams, setPageParams] = useState({});
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [theme, setTheme] = useState(() => localStorage.getItem('porfiriy_theme') || 'dark');
  const [searchOpen, setSearchOpen] = useState(false);
  const [toasts, setToasts] = useState([]);

  const [devices, setDevices] = useState([]);
  const [options, setOptions] = useState({});
  const [canonicalPrompts, setCanonicalPrompts] = useState({});
  const [models, setModels] = useState([]);
  const [providers, setProviders] = useState([]);
  const [cluster, setCluster] = useState({});
  const [quietStatus, setQuietStatus] = useState({});
  const [intercomStatus, setIntercomStatus] = useState({});

  const version = document.querySelector('meta[name="porfiriy-version"]')?.content || '';

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem('porfiriy_theme', theme);
  }, [theme]);

  useEffect(() => {
    const onKey = (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setSearchOpen((v) => !v);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  const notify = useCallback((text, kind = 'info') => {
    const id = Date.now() + Math.random();
    setToasts((prev) => [...prev.slice(-3), { id, text, kind }]);
    setTimeout(() => setToasts((prev) => prev.filter((t) => t.id !== id)), 3600);
  }, []);

  const loadDevices = useCallback(async () => {
    try {
      const r = await api.get('api/devices');
      setDevices(Array.isArray(r) ? r : (r.devices || []));
    } catch {}
  }, []);

  const loadProviders = useCallback(async () => {
    try {
      const r = await api.get('api/providers');
      setProviders(r.providers || (Array.isArray(r) ? r : []));
    } catch {}
  }, []);

  const loadCore = useCallback(async () => {
    const [gRes, cRes, qRes, iRes] = await Promise.all([
      api.get('api/global').catch(() => ({})),
      api.get('api/cluster/status').catch(() => ({})),
      api.get('api/quiet_mode/status').catch(() => ({})),
      api.get('api/intercom_watch').catch(() => ({})),
    ]);
    if (gRes.options) setOptions(gRes.options);
    if (gRes.canonical_prompts) setCanonicalPrompts(gRes.canonical_prompts);
    if (gRes.models) setModels(gRes.models);
    setCluster(cRes.cluster || cRes || {});
    setQuietStatus(qRes || {});
    setIntercomStatus(iRes || {});
  }, []);

  useEffect(() => {
    loadCore();
    loadDevices();
    loadProviders();
    const unsub = subscribeEvents((ev) => {
      if (ev?.device?.mac) {
        setDevices((prev) => {
          const idx = prev.findIndex((d) => d.mac === ev.device.mac);
          if (idx === -1) return [...prev, ev.device];
          const copy = [...prev];
          copy[idx] = { ...copy[idx], ...ev.device };
          return copy;
        });
      }
    });
    return unsub;
  }, [loadCore, loadDevices, loadProviders]);

  const saveGlobal = useCallback(async (patch) => {
    try {
      await api.post('api/global', patch);
      notify('Настройки сохранены', 'ok');
      await loadCore();
    } catch (e) {
      notify(`Ошибка сохранения: ${e.message}`, 'err');
    }
  }, [loadCore, notify]);

  const navigate = useCallback((nextPage, params = {}) => {
    setPage(nextPage);
    setPageParams(params);
    setMobileMenuOpen(false);
  }, []);

  const searchItems = useMemo(() => buildSearchIndex(providers), [providers]);
  const activeNav = NAV_SECTIONS.find((s) => s.id === page) || NAV_SECTIONS[0];
  const siteTag = cluster?.site_title || cluster?.site_id || '';

  return (
    <div class="shell">
      {mobileMenuOpen && <div class="backdrop" onClick={() => setMobileMenuOpen(false)} />}

      {/* HA-style Vertical Sidebar */}
      <aside class={`sidebar ${sidebarCollapsed ? 'collapsed' : ''} ${mobileMenuOpen ? 'mobile-open' : ''}`}>
        <div class="sidebar-brand">
          <div class="logo">⚡</div>
          <div class="brand-text">
            <div>Порфирий</div>
            {version && <div class="muted" style={{ fontSize: 11 }}>v{version}</div>}
          </div>
        </div>

        <nav class="sidebar-nav">
          {NAV_SECTIONS.map((sec) => (
            <button
              key={sec.id}
              type="button"
              class={`nav-item ${page === sec.id ? 'active' : ''}`}
              onClick={() => navigate(sec.id)}
              title={sec.label}
            >
              <span class="ico">{sec.icon}</span>
              <span class="nav-label">{sec.label}</span>
            </button>
          ))}
        </nav>

        <div class="sidebar-foot">
          <button type="button" class="nav-item" onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')} title="Переключить тему">
            <span class="ico">{theme === 'dark' ? '☀️' : '🌙'}</span>
            <span class="nav-label">{theme === 'dark' ? 'Светлая тема' : 'Тёмная тема'}</span>
          </button>
          <button
            type="button"
            class="nav-item desktop-collapse-btn"
            onClick={() => setSidebarCollapsed((v) => !v)}
            title={sidebarCollapsed ? 'Развернуть панель' : 'Свернуть панель'}
          >
            <span class="ico">{sidebarCollapsed ? '»' : '«'}</span>
            <span class="nav-label">Свернуть</span>
          </button>
        </div>
      </aside>

      {/* Main Column */}
      <div class={`main ${sidebarCollapsed ? 'sidebar-collapsed' : ''}`}>
        <header class="topbar">
          <button type="button" class="btn sm icon menu-btn" onClick={() => setMobileMenuOpen(true)} title="Меню">☰</button>
          <div class="topbar-title">
            <span>{activeNav.icon}</span>
            <span>{activeNav.label}</span>
            {siteTag && <span class="badge">{siteTag}</span>}
          </div>
          <div class="topbar-spacer" />
          <button type="button" class="btn sm" onClick={() => setSearchOpen(true)} title="Поиск (Ctrl+K)">
            🔍 <span class="muted" style={{ marginLeft: 4 }}>Ctrl+K</span>
          </button>
        </header>

        <main class="content">
          {page === 'dashboard' && (
            <DashboardPage
              cluster={cluster}
              quietStatus={quietStatus}
              intercomStatus={intercomStatus}
              onNavigate={navigate}
              onNotify={notify}
              onRefreshCore={loadCore}
            />
          )}
          {page === 'devices' && (
            <DevicesPage
              devices={devices}
              options={options}
              onSaveGlobal={saveGlobal}
              onRefreshDevices={loadDevices}
              onNotify={notify}
            />
          )}
          {page === 'users' && (
            <UsersPage
              cluster={cluster}
              devices={devices}
              onNotify={notify}
              onRefreshCore={loadCore}
            />
          )}
          {page === 'plugins' && (
            <PluginsPage
              providers={providers}
              options={options}
              initialProviderId={pageParams.providerId}
              initialTab={pageParams.tab}
              intercomStatus={intercomStatus}
              onRefreshCore={loadCore}
              onSaveGlobal={saveGlobal}
              onRefreshProviders={loadProviders}
              onNotify={notify}
            />
          )}
          {page === 'system' && (
            <SystemPage
              options={options}
              canonicalPrompts={canonicalPrompts}
              models={models}
              cluster={cluster}
              initialTab={pageParams.tab}
              onSaveGlobal={saveGlobal}
              onRefreshCore={loadCore}
              onNotify={notify}
            />
          )}
        </main>
      </div>

      <SearchModal
        open={searchOpen}
        items={searchItems}
        onClose={() => setSearchOpen(false)}
        onSelect={(it) => navigate(it.target.page, it.target)}
      />

      <div class="toast-wrap">
        {toasts.map((t) => (
          <div key={t.id} class={`toast ${t.kind}`}>{t.text}</div>
        ))}
      </div>
    </div>
  );
}
