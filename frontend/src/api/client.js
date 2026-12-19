/**
 * Ingress-safe HTTP + SSE API client for Porfiriy Backend (`./api/...`).
 */

export function apiUrl(path) {
  const clean = path.startsWith('/') ? path.slice(1) : path;
  return `./${clean}`;
}

export async function apiRequest(path, { method = 'GET', body, isFormData = false, raw = false } = {}) {
  const headers = {};
  let payload = body;
  if (body !== undefined && !isFormData && typeof body !== 'string') {
    headers['Content-Type'] = 'application/json';
    payload = JSON.stringify(body);
  }
  const resp = await fetch(apiUrl(path), {
    method,
    headers,
    body: payload,
    cache: 'no-store',
  });
  if (raw) return resp;
  const text = await resp.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { raw: text };
  }
  if (!resp.ok) {
    const msg = data.error || data.message || `HTTP ${resp.status}`;
    throw new Error(msg);
  }
  return data;
}

export const api = {
  get: (path) => apiRequest(path),
  post: (path, body) => apiRequest(path, { method: 'POST', body }),
  patch: (path, body) => apiRequest(path, { method: 'PATCH', body }),
  del: (path, body) => apiRequest(path, { method: 'DELETE', body }),
  upload: (path, formData) => apiRequest(path, { method: 'POST', body: formData, isFormData: true }),
};

export function subscribeEvents(onMessage) {
  let es = null;
  let closed = false;
  let retryTimer = null;

  const connect = () => {
    if (closed) return;
    es = new EventSource(apiUrl('api/events'));
    es.onmessage = (ev) => {
      try {
        onMessage(JSON.parse(ev.data));
      } catch {
        // ignore heartbeat
      }
    };
    es.onerror = () => {
      try { es.close(); } catch {}
      if (!closed) retryTimer = setTimeout(connect, 3000);
    };
  };
  connect();

  return () => {
    closed = true;
    clearTimeout(retryTimer);
    try { es?.close(); } catch {}
  };
}
