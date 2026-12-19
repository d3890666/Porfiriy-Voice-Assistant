import { h } from 'preact';

/**
 * Reusable Schema-Driven Form Renderer.
 * Supported field types: toggle, slider, text, secret, number, select, textarea.
 */
export function SchemaForm({ fields, values, onChange }) {
  const setVal = (key, val) => onChange({ ...values, [key]: val });

  return (
    <div>
      {fields.map((f) => {
        const val = values[f.key] !== undefined ? values[f.key] : f.default;

        if (f.type === 'toggle') {
          return (
            <div class="field-row" key={f.key}>
              <div>
                <div class="field-label">{f.label}</div>
                {f.hint && <div class="field-hint">{f.hint}</div>}
              </div>
              <label class="switch">
                <input
                  type="checkbox"
                  checked={Boolean(val)}
                  onChange={(e) => setVal(f.key, e.currentTarget.checked)}
                />
                <span class="switch-track" />
              </label>
            </div>
          );
        }

        if (f.type === 'slider') {
          const min = f.min ?? 0;
          const max = f.max ?? 1;
          const step = f.step ?? 0.05;
          const num = Number(val ?? min);
          const clamp = (n) => Math.round(Math.min(max, Math.max(min, n)) * 1000) / 1000;
          const fmt = f.format ? f.format(num) : String(num);
          return (
            <div class="field" key={f.key}>
              <div class="row" style={{ justifyContent: 'space-between' }}>
                <span class="field-label">{f.label}</span>
                <span class="slider-val">{fmt}</span>
              </div>
              {f.hint && <div class="field-hint">{f.hint}</div>}
              <div class="slider-wrap">
                <button
                  type="button"
                  class="btn sm icon"
                  onClick={() => setVal(f.key, clamp(num - step))}
                  title="Уменьшить"
                >
                  −
                </button>
                <input
                  type="range"
                  min={min}
                  max={max}
                  step={step}
                  value={num}
                  onInput={(e) => setVal(f.key, clamp(Number(e.currentTarget.value)))}
                />
                <button
                  type="button"
                  class="btn sm icon"
                  onClick={() => setVal(f.key, clamp(num + step))}
                  title="Увеличить"
                >
                  +
                </button>
              </div>
            </div>
          );
        }

        if (f.type === 'select') {
          const opts = typeof f.options === 'function' ? f.options(values) : (f.options || []);
          return (
            <div class="field" key={f.key}>
              <label class="field-label">{f.label}</label>
              {f.hint && <div class="field-hint">{f.hint}</div>}
              <select
                class="select"
                value={val ?? ''}
                onChange={(e) => setVal(f.key, e.currentTarget.value)}
              >
                {opts.map((o) => {
                  const ov = typeof o === 'string' ? o : o.value;
                  const ol = typeof o === 'string' ? o : o.label;
                  return <option key={ov} value={ov}>{ol}</option>;
                })}
              </select>
            </div>
          );
        }

        if (f.type === 'textarea') {
          return (
            <div class="field" key={f.key}>
              <label class="field-label">{f.label}</label>
              {f.hint && <div class="field-hint">{f.hint}</div>}
              <textarea
                class="textarea"
                rows={f.rows || 4}
                placeholder={f.placeholder || ''}
                value={val ?? ''}
                onInput={(e) => setVal(f.key, e.currentTarget.value)}
              />
            </div>
          );
        }

        const inputType = f.type === 'secret' ? 'password' : (f.type === 'number' ? 'number' : 'text');
        return (
          <div class="field" key={f.key}>
            <label class="field-label">{f.label}</label>
            {f.hint && <div class="field-hint">{f.hint}</div>}
            <input
              class="input"
              type={inputType}
              placeholder={f.placeholder || ''}
              value={val ?? ''}
              onInput={(e) =>
                setVal(f.key, f.type === 'number' ? Number(e.currentTarget.value) : e.currentTarget.value)
              }
            />
          </div>
        );
      })}
    </div>
  );
}
