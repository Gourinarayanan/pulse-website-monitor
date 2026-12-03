const DEFAULT_API_BASE = import.meta.env.PROD
  ? 'https://pulse-website-monitor.onrender.com/api'
  : 'http://localhost:8000/api';
const API_BASE = (import.meta.env.VITE_API_URL || DEFAULT_API_BASE).replace(/\/+$/, '');

async function request(path, options) {
  const response = await fetch(`${API_BASE}${path}`, options);
  if (response.status === 204) return null;

  const contentType = response.headers.get('content-type') || '';
  let data;
  if (contentType.includes('application/json')) {
    data = await response.json();
  } else {
    data = await response.text();
  }

  if (!response.ok) {
    const detail = data && typeof data === 'object' ? data.detail : null;
    const message = Array.isArray(detail)
      ? detail.map((item) => item.msg).filter(Boolean).join(' ')
      : detail || (typeof data === 'string' && data) || 'The request could not be completed.';
    throw new Error(message);
  }

  return data;
}

export const api = {
  getWebsites: () => request('/websites'),
  getWebsiteChecks: (id, since) => request(`/websites/${id}/checks?since=${encodeURIComponent(since)}`),
  getNotifications: ({unreadOnly = false, limit = 20} = {}) => {
    const params = new URLSearchParams({unread_only: String(unreadOnly), limit: String(limit)});
    return request(`/notifications?${params.toString()}`);
  },
  markNotificationRead: (id) => request(`/notifications/${id}/read`, {method: 'PATCH'}),
  deleteNotification: (id) => request(`/notifications/${id}`, {method: 'DELETE'}),
  markAllNotificationsRead: () => request('/notifications/read-all', {method: 'POST'}),
  getIncidents: (status = 'all') => request(`/incidents?status=${encodeURIComponent(status)}`),
  addWebsite: (url) => request('/websites', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({url}),
  }),
  removeWebsite: (id) => request(`/websites/${id}`, {method: 'DELETE'}),
  checkWebsite: (id) => request(`/websites/${id}/check`, {method: 'POST'}),
  explainWebsite: (id, checkId) => request(
    `/websites/${id}/explain${checkId == null ? '' : `?check_id=${encodeURIComponent(checkId)}`}`,
    {method: 'POST'},
  ),
};
