import axios from 'axios';

const BASE_URL = (import.meta.env?.VITE_API_URL as string | undefined) ?? 'http://localhost:5000/api/v1';
const LEGACY_TOKEN_KEY = 'mediscan_admin_token';

// One-time cleanup: remove only the known legacy auth token key.
try { localStorage.removeItem(LEGACY_TOKEN_KEY); } catch { /* ignore */ }

let csrfToken: string | null = null;
let csrfPromise: Promise<string | null> | null = null;

const api = axios.create({
  baseURL: BASE_URL,
  timeout: 30_000,
  headers: { 'Content-Type': 'application/json' },
  withCredentials: true,
});

export const getCsrfToken = async (): Promise<string | null> => {
  if (csrfToken) return csrfToken;
  if (!csrfPromise) {
    csrfPromise = api.get('/auth/web/csrf')
      .then((res) => {
        const token = res.data?.data?.csrfToken;
        csrfToken = typeof token === 'string' && token.length > 0 ? token : null;
        return csrfToken;
      })
      .finally(() => { csrfPromise = null; });
  }
  return csrfPromise;
};

export const clearCsrfToken = () => { csrfToken = null; };

api.interceptors.request.use(async (config) => {
  const method = (config.method ?? 'get').toLowerCase();
  const unsafe = !['get', 'head', 'options', 'trace'].includes(method);
  if (unsafe) {
    const token = await getCsrfToken();
    if (token) {
      config.headers = config.headers ?? {};
      config.headers['X-CSRF-TOKEN'] = token;
    }
  }
  return config;
});

let refreshPromise: Promise<void> | null = null;

api.interceptors.response.use(
  (res) => res,
  async (err) => {
    const status = err?.response?.status;
    const original = err?.config;
    const url = String(original?.url ?? '');
    const isAuthWeb = url.includes('/auth/web/login') || url.includes('/auth/web/refresh') || url.includes('/auth/web/csrf');
    if (status === 401 && original && !original._retry && !isAuthWeb) {
      original._retry = true;
      try {
        if (!refreshPromise) {
          refreshPromise = (async () => {
            // The cached CSRF token may be bound to an identity whose access
            // cookie has expired. Refresh the token pair as the current
            // (anonymous) identity, then clear it after rotation.
            clearCsrfToken();
            await getCsrfToken();
            await api.post('/auth/web/refresh');
            clearCsrfToken();
          })().finally(() => { refreshPromise = null; });
        }
        await refreshPromise;
        return api(original);
      } catch {
        clearCsrfToken();
        if (window.location.pathname !== '/login') window.location.href = '/login';
      }
    }
    return Promise.reject(err);
  },
);

export default api;
