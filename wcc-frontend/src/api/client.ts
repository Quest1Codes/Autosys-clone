import axios from 'axios';

function redirectToLogin() {
  const next = encodeURIComponent(window.location.pathname + window.location.search);
  window.location.href = `/api/v1/auth/login?next=${next}`;
}

function handleUnauthorized(err: unknown) {
  if (axios.isAxiosError(err) && err.response?.status === 401) {
    redirectToLogin();
  }
  return Promise.reject(err);
}

// The main app server (port 9000 in dev, same origin via nginx otherwise).
export const api = axios.create({
  baseURL: '/api/v1',
  headers: { 'Content-Type': 'application/json' },
});
api.interceptors.response.use((res) => res, handleUnauthorized);

// The WCC read-only dashboard backend. Both clients share the one
// wcc_session cookie the browser already attaches to same-origin requests
// -- there is no token to add here any more.
export const wccApi = axios.create({
  baseURL: '/api/wcc',
  headers: { 'Content-Type': 'application/json' },
});
wccApi.interceptors.response.use((res) => res, handleUnauthorized);

// The server explains refusals in `detail` (e.g. "Real run history has been
// imported ..."); axios's own message is only "Request failed with status
// code 409", which tells the user nothing.
export function apiErrorMessage(err: unknown, fallback = 'Request failed'): string {
  if (axios.isAxiosError(err)) {
    const detail = err.response?.data?.detail;
    if (typeof detail === 'string' && detail) return detail;
    if (Array.isArray(detail) && detail.length) {
      return detail.map((d: { msg?: string }) => d.msg ?? String(d)).join('; ');
    }
    if (err.response?.status === 403) return 'Your role does not allow this (operator or admin required).';
  }
  return err instanceof Error && err.message ? err.message : fallback;
}
