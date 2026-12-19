import { h } from 'preact';
import { useEffect, useState } from 'preact/hooks';

export function SearchModal({ open, items, onClose, onSelect }) {
  const [q, setQ] = useState('');

  useEffect(() => {
    if (!open) setQ('');
  }, [open]);

  if (!open) return null;

  const query = q.trim().toLowerCase();
  const filtered = items
    .filter((it) => !query || it.searchText.includes(query))
    .slice(0, 14);

  return (
    <div class="modal-backdrop" onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div class="modal">
        <div style={{ padding: '10px 12px', borderBottom: '1px solid var(--border)' }}>
          <input
            class="input"
            autoFocus
            placeholder="Поиск по настройкам, плагинам, разделам… (например: VAD, тихий, Serper, бэкап)"
            value={q}
            onInput={(e) => setQ(e.currentTarget.value)}
            onKeyDown={(e) => {
              if (e.key === 'Escape') onClose();
              if (e.key === 'Enter' && filtered[0]) {
                onSelect(filtered[0]);
                onClose();
              }
            }}
          />
        </div>
        <div style={{ maxHeight: 360, overflowY: 'auto', padding: 6 }}>
          {filtered.length === 0 && (
            <div class="muted" style={{ padding: 14, textAlign: 'center' }}>Ничего не найдено</div>
          )}
          {filtered.map((it) => (
            <button
              key={it.id}
              type="button"
              class="nav-item"
              style={{ width: '100%', justifyContent: 'space-between' }}
              onClick={() => {
                onSelect(it);
                onClose();
              }}
            >
              <span>
                <strong style={{ color: 'var(--text)' }}>{it.title}</strong>
                {it.hint && <span class="muted"> — {it.hint}</span>}
              </span>
              <span class="badge">{it.section}</span>
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}
