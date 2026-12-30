import { h } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';
import { api } from '../api/client';

const POSE_STEPS = [
  { id: 'front', icon: '😐', title: 'Смотрите прямо в камеру', hint: 'Держите лицо по центру круга при хорошем свете' },
  { id: 'left', icon: '👈', title: 'Плавно поверните голову влево', hint: 'Примерно на 20–30°, глаза видны в камере' },
  { id: 'right', icon: '👉', title: 'Плавно поверните голову вправо', hint: 'Примерно на 20–30°, без резких движений' },
  { id: 'up', icon: '👆', title: 'Чуть поднимите подбородок вверх', hint: 'Имитация взгляда на высокую камеру домофона' },
  { id: 'down', icon: '👇', title: 'Чуть наклоните голову вниз', hint: 'Завершаем сбор ракурсов' },
];

const POSE_LABELS = {
  front: 'Анфас',
  left: 'Влево',
  right: 'Вправо',
  up: 'Вверх',
  down: 'Вниз',
  extra: 'Доп.',
  photo: 'Фото',
};

export function FaceScannerModal({ open, user, onClose, onCompleted, onNotify }) {
  const [mode, setMode] = useState('camera'); // camera | video
  const [camSupported, setCamSupported] = useState(true);
  const [camReady, setCamReady] = useState(false);
  const [camError, setCamError] = useState('');
  const [scanning, setScanning] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [uploadHint, setUploadHint] = useState('');
  const [stepIdx, setStepIdx] = useState(0);
  const [capturedCount, setCapturedCount] = useState(0);
  const [replaceExisting, setReplaceExisting] = useState(false);
  const [result, setResult] = useState(null);

  const videoRef = useRef(null);
  const streamRef = useRef(null);
  const scanTimerRef = useRef(null);
  const framesRef = useRef([]);

  const stopCamera = () => {
    clearInterval(scanTimerRef.current);
    scanTimerRef.current = null;
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((t) => {
        try { t.stop(); } catch {}
      });
      streamRef.current = null;
    }
    if (videoRef.current) {
      try { videoRef.current.srcObject = null; } catch {}
    }
    setCamReady(false);
  };

  useEffect(() => {
    if (!open) {
      stopCamera();
      setScanning(false);
      setUploading(false);
      setUploadHint('');
      setStepIdx(0);
      setCapturedCount(0);
      setResult(null);
      setCamError('');
      return;
    }

    const supported = Boolean(navigator?.mediaDevices?.getUserMedia);
    setCamSupported(supported);
    if (!supported) {
      setMode('video');
      setCamError('Браузер ограничивает прямой доступ к камере по HTTP. Используйте запись короткого видео с телефона — это так же точно.');
      return;
    }
    setMode('camera');
  }, [open]);

  useEffect(() => {
    if (!open || mode !== 'camera' || result) {
      stopCamera();
      return;
    }
    let cancelled = false;
    setCamError('');
    setCamReady(false);

    (async () => {
      try {
        const stream = await navigator.mediaDevices.getUserMedia({
          video: { facingMode: 'user', width: { ideal: 720 }, height: { ideal: 720 } },
          audio: false,
        });
        if (cancelled) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
        streamRef.current = stream;
        if (videoRef.current) {
          videoRef.current.srcObject = stream;
          await videoRef.current.play();
        }
        setCamReady(true);
      } catch (err) {
        if (!cancelled) {
          const msg = err?.message || 'Нет доступа к камере';
          setCamError(`Не удалось открыть камеру (${msg}). Переключились на загрузку короткого видео.`);
          setMode('video');
        }
      }
    })();

    return () => {
      cancelled = true;
      stopCamera();
    };
  }, [open, mode, result]);

  if (!open || !user) return null;

  const encodeSourceToB64 = (src, vw, vh, maxDim = 560, quality = 0.80) => {
    if (!vw || !vh) return null;
    const scale = Math.min(1, maxDim / Math.max(vw, vh));
    const cw = Math.max(1, Math.round(vw * scale));
    const ch = Math.max(1, Math.round(vh * scale));
    const canvas = document.createElement('canvas');
    canvas.width = cw;
    canvas.height = ch;
    const ctx = canvas.getContext('2d');
    if (!ctx) return null;
    ctx.drawImage(src, 0, 0, cw, ch);
    return canvas.toDataURL('image/jpeg', quality);
  };

  const grabFrameB64 = () => {
    const vid = videoRef.current;
    if (!vid || !vid.videoWidth || !vid.videoHeight) return null;
    return encodeSourceToB64(vid, vid.videoWidth, vid.videoHeight, 560, 0.80);
  };

  const extractFramesFromVideoFile = async (file, targetCount = 15, timeoutMs = 12000) => {
    const url = URL.createObjectURL(file);
    const vid = document.createElement('video');
    vid.muted = true;
    vid.playsInline = true;
    vid.preload = 'auto';
    vid.src = url;
    try {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error('video metadata timeout')), timeoutMs);
        vid.onloadedmetadata = () => { clearTimeout(timer); resolve(); };
        vid.onerror = () => { clearTimeout(timer); reject(new Error('video decode error')); };
      });
      const dur = Number(vid.duration);
      if (!Number.isFinite(dur) || dur <= 0.2 || !vid.videoWidth || !vid.videoHeight) {
        throw new Error('invalid video duration');
      }
      const frames = [];
      const deadline = Date.now() + timeoutMs;
      const start = dur * 0.05;
      const end = dur * 0.95;
      const count = Math.max(3, Math.min(targetCount, Math.round(dur * 3)));
      for (let i = 0; i < count; i++) {
        if (Date.now() > deadline) break;
        const t = count === 1 ? dur * 0.5 : start + ((end - start) * i) / (count - 1);
        await new Promise((resolve, reject) => {
          const left = Math.max(500, deadline - Date.now());
          const timer = setTimeout(() => reject(new Error('seek timeout')), Math.min(3000, left));
          vid.onseeked = () => { clearTimeout(timer); resolve(); };
          vid.onerror = () => { clearTimeout(timer); reject(new Error('seek error')); };
          vid.currentTime = t;
        });
        const f = encodeSourceToB64(vid, vid.videoWidth, vid.videoHeight, 560, 0.80);
        if (f) frames.push(f);
      }
      return frames;
    } finally {
      try { vid.removeAttribute('src'); vid.load(); } catch {}
      URL.revokeObjectURL(url);
    }
  };

  const loadImageAsB64 = (file) => new Promise((resolve) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      const b64 = encodeSourceToB64(img, img.naturalWidth || img.width, img.naturalHeight || img.height, 560, 0.82);
      URL.revokeObjectURL(url);
      resolve(b64);
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      resolve(null);
    };
    img.src = url;
  });

  const uploadFrames = async (frames) => {
    setUploading(true);
    try {
      const res = await api.post(`api/users/${encodeURIComponent(user.id)}/face/scan`, {
        frames_b64: frames,
        replace: replaceExisting,
      });
      setResult(res);
      stopCamera();
      onNotify?.(`Лицо отсканировано: +${res.accepted} кадров (всего шаблонов: ${res.total_templates})`, 'ok');
      onCompleted?.(res);
    } catch (e) {
      onNotify?.(`Ошибка сканирования: ${e.message}`, 'err');
      setCamError(e.message);
    } finally {
      setUploading(false);
      setScanning(false);
    }
  };

  const startGuidedScan = () => {
    if (!camReady || scanning || uploading) return;
    framesRef.current = [];
    setCapturedCount(0);
    setStepIdx(0);
    setResult(null);
    setCamError('');
    setScanning(true);

    const totalFrames = POSE_STEPS.length * 3; // 15 frames (~10.5s)
    let tick = 0;

    scanTimerRef.current = setInterval(() => {
      const frame = grabFrameB64();
      if (frame) {
        framesRef.current.push(frame);
      }
      tick += 1;
      setCapturedCount(tick);
      const nextStep = Math.min(POSE_STEPS.length - 1, Math.floor(tick / 3));
      setStepIdx(nextStep);

      if (tick >= totalFrames) {
        clearInterval(scanTimerRef.current);
        scanTimerRef.current = null;
        const collected = framesRef.current.slice();
        if (collected.length === 0) {
          setScanning(false);
          setCamError('Не удалось захватить кадры с камеры');
          return;
        }
        uploadFrames(collected);
      }
    }, 700);
  };

  const handleVideoSelected = async (file) => {
    if (!file || uploading) return;
    setUploading(true);
    setUploadHint('⏳ Нарезаю кадры из видео в браузере...');
    setCamError('');
    setResult(null);
    try {
      let extracted = [];
      try {
        extracted = await extractFramesFromVideoFile(file, 15, 12000);
      } catch {
        extracted = [];
      }
      let res;
      if (extracted.length >= 3) {
        setUploadHint(`⏳ Анализирую ${extracted.length} кадров (ArcFace)...`);
        res = await api.post(`api/users/${encodeURIComponent(user.id)}/face/scan`, {
          frames_b64: extracted,
          replace: replaceExisting,
        });
      } else {
        setUploadHint('⏳ Загружаю видео на сервер (до 64 МБ)...');
        const fd = new FormData();
        fd.append('file', file);
        fd.append('replace', replaceExisting ? '1' : '0');
        res = await api.upload(`api/users/${encodeURIComponent(user.id)}/face/scan`, fd);
      }
      setResult(res);
      onNotify?.(`Видео обработано: +${res.accepted} кадров (всего шаблонов: ${res.total_templates})`, 'ok');
      onCompleted?.(res);
    } catch (e) {
      onNotify?.(`Ошибка обработки видео: ${e.message}`, 'err');
      setCamError(e.message);
    } finally {
      setUploading(false);
      setUploadHint('');
    }
  };

  const handlePhotosSelected = async (fileList) => {
    const files = Array.from(fileList || []).slice(0, 15);
    if (!files.length || uploading) return;
    setUploading(true);
    setUploadHint(`⏳ Сжимаю ${files.length} фото...`);
    setCamError('');
    setResult(null);
    try {
      const frames = (await Promise.all(files.map(loadImageAsB64))).filter(Boolean);
      if (!frames.length) {
        throw new Error('Не удалось прочитать выбранные фото');
      }
      setUploadHint(`⏳ Анализирую ${frames.length} фото (ArcFace)...`);
      const res = await api.post(`api/users/${encodeURIComponent(user.id)}/face/scan`, {
        frames_b64: frames,
        replace: replaceExisting,
      });
      setResult(res);
      onNotify?.(`Фото обработаны: +${res.accepted} кадров (всего шаблонов: ${res.total_templates})`, 'ok');
      onCompleted?.(res);
    } catch (e) {
      onNotify?.(`Ошибка обработки фото: ${e.message}`, 'err');
      setCamError(e.message);
    } finally {
      setUploading(false);
      setUploadHint('');
    }
  };

  const totalTarget = POSE_STEPS.length * 3;
  const pct = Math.min(100, Math.round((capturedCount / totalTarget) * 100));
  const ringRadius = 112;
  const ringCircumference = 2 * Math.PI * ringRadius;
  const ringOffset = ringCircumference * (1 - pct / 100);
  const currentStep = POSE_STEPS[stepIdx] || POSE_STEPS[0];

  return (
    <div
      style={{
        position: 'fixed',
        inset: 0,
        zIndex: 1200,
        background: 'rgba(10, 14, 24, 0.72)',
        backdropFilter: 'blur(6px)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: 16,
      }}
      onClick={(e) => {
        if (e.target === e.currentTarget && !uploading) onClose();
      }}
    >
      <div
        class="card"
        style={{
          width: '100%',
          maxWidth: 440,
          maxHeight: '92vh',
          overflowY: 'auto',
          padding: 18,
          display: 'grid',
          gap: 12,
        }}
      >
        <div class="row" style={{ justifyContent: 'space-between', alignItems: 'center' }}>
          <div>
            <div class="card-title">🪪 Сканер лица: {user.name}</div>
            <div class="muted" style={{ fontSize: 12 }}>Как Face ID — 5 ракурсов для высокой точности и защиты</div>
          </div>
          <button type="button" class="btn sm" disabled={uploading} onClick={onClose}>✕</button>
        </div>

        {!result && (
          <div class="tabs" style={{ marginBottom: 0 }}>
            <button
              type="button"
              class={`tab ${mode === 'camera' ? 'active' : ''}`}
              disabled={!camSupported || scanning || uploading}
              onClick={() => setMode('camera')}
            >
              📷 Камера (live)
            </button>
            <button
              type="button"
              class={`tab ${mode === 'video' ? 'active' : ''}`}
              disabled={scanning || uploading}
              onClick={() => setMode('video')}
            >
              📹 Видео / файл
            </button>
          </div>
        )}

        {camError && (
          <div
            style={{
              padding: '8px 10px',
              borderRadius: 8,
              background: 'rgba(245, 158, 11, 0.14)',
              border: '1px solid rgba(245, 158, 11, 0.35)',
              fontSize: 12,
            }}
          >
            {camError}
          </div>
        )}

        {!result && mode === 'camera' && (
          <div style={{ display: 'grid', justifyItems: 'center', gap: 12 }}>
            <div style={{ position: 'relative', width: 248, height: 248, display: 'grid', placeItems: 'center' }}>
              <video
                ref={videoRef}
                muted
                playsInline
                autoPlay
                style={{
                  width: 212,
                  height: 212,
                  borderRadius: '50%',
                  objectFit: 'cover',
                  transform: 'scaleX(-1)',
                  background: '#0f172a',
                  border: '2px solid rgba(255,255,255,0.12)',
                }}
              />
              <svg
                width="248"
                height="248"
                viewBox="0 0 248 248"
                style={{ position: 'absolute', inset: 0, transform: 'rotate(-90deg)', pointerEvents: 'none' }}
              >
                <circle
                  cx="124"
                  cy="124"
                  r={ringRadius}
                  fill="none"
                  stroke="rgba(148,163,184,0.22)"
                  strokeWidth="8"
                />
                <circle
                  cx="124"
                  cy="124"
                  r={ringRadius}
                  fill="none"
                  stroke={scanning ? '#22c55e' : '#3b82f6'}
                  strokeWidth="8"
                  strokeLinecap="round"
                  strokeDasharray={ringCircumference}
                  strokeDashoffset={ringOffset}
                  style={{ transition: 'stroke-dashoffset 0.35s ease' }}
                />
              </svg>
            </div>

            <div style={{ textAlign: 'center', minHeight: 54 }}>
              {uploading ? (
                <>
                  <div style={{ fontWeight: 600 }}>⏳ Обрабатываю 15 кадров (ArcFace)...</div>
                  <div class="muted" style={{ fontSize: 12 }}>Отбираю самые резкие ракурсы и удаляю дубли</div>
                </>
              ) : scanning ? (
                <>
                  <div style={{ fontWeight: 700, fontSize: 16 }}>
                    {currentStep.icon} {currentStep.title}
                  </div>
                  <div class="muted" style={{ fontSize: 12 }}>
                    {currentStep.hint} • {capturedCount}/{totalTarget}
                  </div>
                </>
              ) : (
                <>
                  <div style={{ fontWeight: 600 }}>Готово к сканированию (~10 сек)</div>
                  <div class="muted" style={{ fontSize: 12 }}>Следуйте подсказкам: прямо → влево → вправо → вверх → вниз</div>
                </>
              )}
            </div>

            <label class="row" style={{ fontSize: 12, gap: 6, cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={replaceExisting}
                disabled={scanning || uploading}
                onChange={(e) => setReplaceExisting(e.currentTarget.checked)}
              />
              <span>Заменить прошлый скан (снимите галочку, чтобы досканировать в шапке/очках)</span>
            </label>

            <button
              type="button"
              class="btn primary"
              style={{ width: '100%' }}
              disabled={!camReady || scanning || uploading}
              onClick={startGuidedScan}
            >
              {uploading ? 'Анализирую...' : scanning ? `Сканирование ${pct}%...` : 'Начать сканирование'}
            </button>
          </div>
        )}

        {!result && mode === 'video' && (
          <div style={{ display: 'grid', gap: 12 }}>
            <div
              style={{
                padding: 12,
                borderRadius: 10,
                background: 'rgba(59, 130, 246, 0.08)',
                border: '1px solid rgba(59, 130, 246, 0.22)',
                fontSize: 13,
                lineHeight: 1.45,
              }}
            >
              <strong>Как записать идеальный скан (5–8 сек):</strong>
              <ol style={{ margin: '6px 0 0 18px', padding: 0 }}>
                <li>Встаньте лицом к свету (не спиной к окну).</li>
                <li>Медленно поверните голову: прямо → влево → вправо → чуть вверх → чуть вниз.</li>
                <li>При желании позже дозапишите 5 сек в шапке или очках.</li>
              </ol>
            </div>

            <label class="row" style={{ fontSize: 12, gap: 6, cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={replaceExisting}
                disabled={uploading}
                onChange={(e) => setReplaceExisting(e.currentTarget.checked)}
              />
              <span>Заменить прошлый скан (иначе — дополнит существующий)</span>
            </label>

            <label class="btn primary" style={{ textAlign: 'center', cursor: uploading ? 'wait' : 'pointer' }}>
              {uploading ? (uploadHint || '⏳ Обрабатываю...') : '📹 Снять видео камерой телефона / выбрать файл'}
              <input
                type="file"
                accept="video/*"
                capture="user"
                disabled={uploading}
                style={{ display: 'none' }}
                onChange={(e) => {
                  const file = e.currentTarget.files?.[0];
                  e.currentTarget.value = '';
                  handleVideoSelected(file);
                }}
              />
            </label>

            <label class="btn sm" style={{ textAlign: 'center', cursor: uploading ? 'wait' : 'pointer' }}>
              📸 Или выбрать 3–10 фото с телефона
              <input
                type="file"
                accept="image/*"
                multiple
                disabled={uploading}
                style={{ display: 'none' }}
                onChange={(e) => {
                  const files = Array.from(e.currentTarget.files || []);
                  e.currentTarget.value = '';
                  handlePhotosSelected(files);
                }}
              />
            </label>
          </div>
        )}

        {result && (
          <div style={{ display: 'grid', gap: 10 }}>
            <div
              style={{
                padding: 12,
                borderRadius: 10,
                background: 'rgba(34, 197, 94, 0.12)',
                border: '1px solid rgba(34, 197, 94, 0.35)',
              }}
            >
              <div style={{ fontWeight: 700, fontSize: 15 }}>✅ Сканирование завершено!</div>
              <div class="muted" style={{ fontSize: 12, marginTop: 4 }}>
                Модель: <span class="mono">{result.model}</span> • Принято: <strong>{result.accepted}</strong> (отсеяно: {result.rejected})
                • Всего шаблонов: <strong>{result.total_templates}</strong> • Резкость: <strong>{result.avg_sharpness}</strong>
              </div>
            </div>

            <div class="row" style={{ flexWrap: 'wrap', gap: 6 }}>
              {Object.entries(result.poses || {}).map(([pose, cnt]) => (
                <span class="badge ok" key={pose}>
                  {POSE_LABELS[pose] || pose}: {cnt}
                </span>
              ))}
            </div>

            <div class="row" style={{ justifyContent: 'flex-end', gap: 8 }}>
              <button
                type="button"
                class="btn sm"
                onClick={() => {
                  setResult(null);
                  setCapturedCount(0);
                  setStepIdx(0);
                  setReplaceExisting(false);
                }}
              >
                Досканировать ещё (шапка/очки)
              </button>
              <button type="button" class="btn sm primary" onClick={onClose}>Готово</button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
