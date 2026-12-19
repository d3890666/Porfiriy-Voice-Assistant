import { h } from 'preact';
import { useEffect } from 'preact/hooks';

export function Drawer({ open, title, subtitle, onClose, footer, children }) {
  useEffect(() => {
    if (!open) return;
    const onKey = (e) => { if (e.key === 'Escape') onClose?.(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  if (!open) return null;
  return (
    <div class="drawer-backdrop" onClick={(e) => { if (e.target === e.currentTarget) onClose?.(); }}>
      <div class="drawer" role="dialog" aria-modal="true">
        <div class="drawer-head">
          <div>
            <div style={{ fontWeight: 700, fontSize: 15 }}>{title}</div>
            {subtitle && <div class="muted">{subtitle}</div>}
          </div>
          <button type="button" class="btn sm icon" onClick={onClose} title="Закрыть">✕</button>
        </div>
        <div class="drawer-body">{children}</div>
        {footer && <div class="drawer-foot">{footer}</div>}
      </div>
    </div>
  );
}

export function DirtyBar({ count, saving, onSave, onReset }) {
  if (!count) return null;
  return (
    <div class="dirty-bar">
      <span style={{ fontSize: 13, fontWeight: 600 }}>Изменений: {count}</span>
      <button type="button" class="btn sm" disabled={saving} onClick={onReset}>Отменить</button>
      <button type="button" class="btn sm primary" disabled={saving} onClick={onSave}>
        {saving ? 'Сохранение…' : 'Сохранить'}
      </button>
    </div>
  );
}
