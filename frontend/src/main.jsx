import React, {useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {
  Activity,
  ArrowUpRight,
  Check,
  CheckCheck,
  CircleAlert,
  Clock3,
  Bell,
  Globe,
  LoaderCircle,
  Moon,
  Plus,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Sun,
  Trash2,
  Volume2,
  VolumeX,
  X,
} from 'lucide-react';
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import {api} from './api.js';
import './style.css';

const RANGES = [
  {id: '1h', label: '1 hour', milliseconds: 60 * 60 * 1000},
  {id: '6h', label: '6 hours', milliseconds: 6 * 60 * 60 * 1000},
  {id: '24h', label: '24 hours', milliseconds: 24 * 60 * 60 * 1000},
  {id: '7d', label: '7 days', milliseconds: 7 * 24 * 60 * 60 * 1000},
];

const STATUS_COLORS = {
  UP: '#23a77a',
  SLOW: '#d58a21',
  DOWN: '#e45d63',
  PENDING: '#8995a8',
};

function getInitialTheme() {
  try {
    const savedTheme = window.localStorage.getItem('pulse-theme');
    if (savedTheme === 'light' || savedTheme === 'dark') return savedTheme;
  } catch {
    // The dashboard still works when browser storage is unavailable.
  }

  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

function getInitialSoundPreference() {
  try {
    const savedPreference = window.localStorage.getItem('pulse-alert-sound');
    return savedPreference === null ? true : savedPreference === 'true';
  } catch {
    return true;
  }
}

function normalizeUrl(input) {
  const value = input.trim();
  if (!value) throw new Error('Enter a website URL.');

  const candidate = /^[a-z][a-z\d+.-]*:\/\//i.test(value) ? value : `https://${value}`;
  let parsed;
  try {
    parsed = new URL(candidate);
  } catch {
    throw new Error('Enter a valid website address, such as example.com.');
  }

  if (!['http:', 'https:'].includes(parsed.protocol) || !parsed.hostname) {
    throw new Error('Use a valid HTTP or HTTPS website address.');
  }
  if (parsed.username || parsed.password) {
    throw new Error('Website URLs cannot include a username or password.');
  }

  return parsed.pathname === '/' && !parsed.search && !parsed.hash
    ? parsed.origin
    : parsed.href;
}

function getWebsiteName(url) {
  try {
    return new URL(url).hostname || url;
  } catch {
    return url || 'Website';
  }
}

function getLatestCheck(site) {
  const checks = Array.isArray(site.checks) ? site.checks : [];
  return checks.reduce((latest, check) => {
    const checkedAt = Date.parse(check.checked_at);
    if (!Number.isFinite(checkedAt)) return latest || check;
    if (!latest || !Number.isFinite(Date.parse(latest.checked_at))) return check;
    return checkedAt >= Date.parse(latest.checked_at) ? check : latest;
  }, null);
}

function formatTime(value, options = {}) {
  if (!value) return '—';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? 'Unknown' : date.toLocaleString(undefined, options);
}

function formatResponseTime(value, missingValue = '—') {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return missingValue;
  if (value > 1000) {
    const hundredths = Math.floor(value / 10 + 0.5);
    return `${(hundredths / 100).toFixed(2)} s`;
  }
  return `${Math.round(value).toLocaleString()} ms`;
}

function getStats(sites) {
  const counts = {UP: 0, SLOW: 0, DOWN: 0, PENDING: 0};
  const checks = [];

  for (const site of sites) {
    const status = String(site.status || 'PENDING').toUpperCase();
    if (Object.hasOwn(counts, status)) counts[status] += 1;
    else counts.PENDING += 1;
    if (Array.isArray(site.checks)) checks.push(...site.checks);
  }

  const recordedChecks = checks.filter((check) => check.status);
  const reachable = recordedChecks.filter((check) => ['UP', 'SLOW'].includes(check.status)).length;
  const validResponseTimes = checks
    .map((check) => check.response_ms)
    .filter((value) => typeof value === 'number' && Number.isFinite(value) && value >= 0);

  return {
    ...counts,
    uptime: recordedChecks.length ? (reachable / recordedChecks.length) * 100 : null,
    averageResponse: validResponseTimes.length
      ? validResponseTimes.reduce((sum, value) => sum + value, 0) / validResponseTimes.length
      : null,
  };
}

function getHealthSummary(stats, unavailable) {
  if (unavailable) {
    return {label: 'Backend unavailable', tone: 'neutral', detail: 'Could not load monitoring data'};
  }
  if (stats.DOWN) {
    return {
      label: 'Service disruption',
      tone: 'down',
      detail: `${stats.DOWN} monitor${stats.DOWN === 1 ? '' : 's'} currently down`,
    };
  }
  if (stats.SLOW) {
    return {
      label: 'Performance degraded',
      tone: 'slow',
      detail: `${stats.SLOW} monitor${stats.SLOW === 1 ? '' : 's'} responding slowly`,
    };
  }
  if (stats.UP) {
    return {label: 'All systems operational', tone: 'up', detail: 'All checked websites are responding'};
  }
  return {label: 'Awaiting first checks', tone: 'neutral', detail: 'Health appears after monitoring starts'};
}

function StatusBadge({status}) {
  const normalized = String(status || 'PENDING').toUpperCase();
  return (
    <span className={`status-badge status-${normalized.toLowerCase()}`}>
      <i aria-hidden="true" />
      {normalized}
    </span>
  );
}

function MetricCard({label, value, caption, icon: Icon, tone = 'neutral'}) {
  return (
    <article className={`metric-card metric-${tone}`}>
      <div className="metric-heading">
        <span>{label}</span>
        <span className="metric-icon"><Icon size={17} aria-hidden="true" /></span>
      </div>
      <strong className="metric-value">{value}</strong>
      <span className="metric-caption">{caption}</span>
    </article>
  );
}

function ChartDot({cx, cy, payload}) {
  if (!Number.isFinite(cx) || !Number.isFinite(cy) || !Number.isFinite(payload?.chartResponseMs)) return null;
  const status = String(payload.status || 'PENDING').toUpperCase();
  return (
    <circle
      cx={cx}
      cy={cy}
      r={status === 'DOWN' ? 5 : 4}
      fill={STATUS_COLORS[status] || STATUS_COLORS.PENDING}
      stroke="var(--surface)"
      strokeWidth={2}
    />
  );
}

function ChartTooltip({active, payload}) {
  if (!active || !payload?.length) return null;
  const check = payload[0].payload;

  return (
    <div className="chart-tooltip">
      <strong>{formatTime(check.checked_at, {dateStyle: 'medium', timeStyle: 'medium'})}</strong>
      <small>Recorded: {check.checked_at}</small>
      <div><span>Response time</span><b>{formatResponseTime(check.chartResponseMs, 'Not recorded')}</b></div>
      <div>
        <span>Status</span>
        <b className={`tooltip-${String(check.status || 'PENDING').toLowerCase()}`}>
          {check.status || 'PENDING'}
        </b>
      </div>
      {check.http_status != null && <div><span>HTTP status</span><b>{check.http_status}</b></div>}
    </div>
  );
}

function ChartLegend() {
  return (
    <div className="chart-legend" aria-label="Chart status legend">
      <span><i className="legend-line" /> Response time</span>
      <span><i className="legend-dot legend-up" /> UP</span>
      <span><i className="legend-dot legend-slow" /> SLOW</span>
      <span><i className="legend-dot legend-down" /> DOWN</span>
    </div>
  );
}

function ResponseChart({site, checks, range, loading, error}) {
  const hasAnyHistory = Array.isArray(site.checks) && site.checks.length > 0;
  const selectedRange = RANGES.find((item) => item.id === range) || RANGES[2];
  const chartData = useMemo(() => {
    const start = Date.now() - selectedRange.milliseconds;
    return checks
      .filter((check) => {
        const checkedAt = Date.parse(check.checked_at);
        return Number.isFinite(checkedAt) && checkedAt >= start;
      })
      .sort((left, right) => Date.parse(left.checked_at) - Date.parse(right.checked_at))
      .map((check) => ({
        ...check,
        chartResponseMs:
          typeof check.response_ms === 'number' &&
          Number.isFinite(check.response_ms) &&
          check.response_ms >= 0
            ? check.response_ms
            : null,
      }));
  }, [checks, selectedRange.milliseconds]);

  const hasResponseData = chartData.some((check) => Number.isFinite(check.chartResponseMs));
  if (error) {
    return <div className="chart-message chart-error"><CircleAlert size={16} /> Could not load check history. Refresh to retry.</div>;
  }
  if (loading && !checks.length) {
    return <div className="chart-message"><LoaderCircle className="spin" size={16} /> Loading recorded history…</div>;
  }
  if (!hasAnyHistory) {
    return <div className="chart-message"><Clock3 size={17} /> Waiting for monitoring data</div>;
  }
  if (!chartData.length) {
    return <div className="chart-message">No checks recorded in the last {selectedRange.label}.</div>;
  }
  if (!hasResponseData) {
    return <div className="chart-message">Checks are recorded, but no valid response times are available.</div>;
  }

  const tickFormat = (value) => formatTime(value, range === '7d'
    ? {month: 'short', day: 'numeric', hour: 'numeric'}
    : {hour: 'numeric', minute: '2-digit'});

  return (
    <>
      <div className="chart-canvas">
        <ResponsiveContainer width="100%" height="100%">
          <AreaChart data={chartData} margin={{top: 10, right: 12, bottom: 0, left: 0}}>
            <defs>
              <linearGradient id={`response-fill-${site.id}`} x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor="#648ff5" stopOpacity={0.2} />
                <stop offset="100%" stopColor="#648ff5" stopOpacity={0.015} />
              </linearGradient>
            </defs>
            <CartesianGrid stroke="var(--chart-grid)" vertical={false} />
            <XAxis
              dataKey="checked_at"
              tickFormatter={tickFormat}
              tick={{fontSize: 10, fill: 'var(--muted)'}}
              tickLine={false}
              axisLine={false}
              minTickGap={24}
              interval="preserveStartEnd"
            />
            <YAxis
              width={58}
              domain={[0, (max) => (max > 0 ? max * 1.15 : 1)]}
              tickFormatter={(value) => `${Math.round(value).toLocaleString()} ms`}
              tick={{fontSize: 10, fill: 'var(--muted)'}}
              tickLine={false}
              axisLine={false}
            />
            <Tooltip content={<ChartTooltip />} cursor={{stroke: 'var(--chart-grid)', strokeDasharray: '3 3'}} />
            <Area
              type="monotone"
              dataKey="chartResponseMs"
              stroke="#648ff5"
              strokeWidth={2}
              fill={`url(#response-fill-${site.id})`}
              connectNulls={false}
              dot={<ChartDot />}
              activeDot={<ChartDot />}
              isAnimationActive={false}
            />
          </AreaChart>
        </ResponsiveContainer>
      </div>
      <ChartLegend />
    </>
  );
}

function WebsiteCard({
  site,
  chartHistory,
  range,
  onCheck,
  onExplain,
  onRemove,
  checking,
  explaining,
  actionError,
  insight,
}) {
  const latest = getLatestCheck(site);
  const status = site.status || latest?.status || 'PENDING';
  const uptime = latest && Number.isFinite(site.uptime_percent) ? `${site.uptime_percent.toFixed(2)}%` : '—';

  return (
    <article className="website-card">
      <div className="website-heading">
        <div className="website-identity">
          <span className="website-icon"><Globe size={19} aria-hidden="true" /></span>
          <div className="website-names">
            <h3 title={getWebsiteName(site.url)}>{getWebsiteName(site.url)}</h3>
            <a href={site.url} target="_blank" rel="noreferrer" title={site.url}>
              {site.url}<ArrowUpRight size={13} aria-hidden="true" />
            </a>
          </div>
        </div>
        <StatusBadge status={status} />
      </div>

      <div className="website-metrics">
        <div><span>Uptime</span><strong>{uptime}</strong></div>
        <div><span>Response</span><strong>{formatResponseTime(latest ? latest.response_ms : site.response_ms)}</strong></div>
        <div><span>HTTP status</span><strong>{latest?.http_status ?? '—'}</strong></div>
        <div><span>Last checked</span><strong>{formatTime(latest?.checked_at, {hour: 'numeric', minute: '2-digit'})}</strong></div>
      </div>

      <div className="chart-heading">
        <div><h4>Response time</h4><span>Recorded checks · {RANGES.find((item) => item.id === range)?.label}</span></div>
      </div>
      <ResponseChart
        site={site}
        checks={chartHistory?.checks || []}
        range={range}
        loading={Boolean(chartHistory?.loading)}
        error={chartHistory?.error}
      />

      {actionError && <p className="site-action-error" role="alert">{actionError}</p>}
      <div className="website-actions">
        <button className="button button-primary button-small" onClick={() => onCheck(site.id)} disabled={checking}>
          {checking ? <LoaderCircle className="spin" size={15} /> : <RefreshCw size={15} />}
          {checking ? 'Checking…' : 'Check now'}
        </button>
        <button className="button button-secondary button-small" onClick={() => onExplain(site.id, latest)} disabled={explaining}>
          {explaining ? <LoaderCircle className="spin" size={15} /> : <Sparkles size={15} />}
          {explaining ? 'Analyzing…' : 'AI insight'}
        </button>
        <button className="button button-quiet button-small remove-action" onClick={() => onRemove(site)} aria-label={`Remove ${getWebsiteName(site.url)}`}>
          <Trash2 size={15} /> Remove
        </button>
      </div>

      {insight && (
        <section className={`insight-panel ${insight.source === 'fallback' ? 'insight-fallback' : ''}`} aria-live="polite">
          <div className="insight-title">
            <span className="insight-icon"><Sparkles size={15} /></span>
            <strong>Monitoring insight</strong>
            <span className="insight-source">
              {insight.source === 'fallback' ? 'Guided insight' : insight.source === 'groq' ? 'Groq' : 'Gemini'}
            </span>
          </div>
          {insight.check && (
            <div className="insight-check">
              <span>For {insight.check.status} check</span>
              <strong>
                {formatTime(insight.check.checked_at, {dateStyle: 'medium', timeStyle: 'medium'})}
                {' · '}
                {formatResponseTime(insight.check.response_ms, 'Not recorded')}
              </strong>
            </div>
          )}
          <p>{insight.text}</p>
        </section>
      )}
    </article>
  );
}

function ConfirmDialog({site, busy, onCancel, onConfirm}) {
  if (!site) return null;
  const name = getWebsiteName(site.url);

  return (
    <div className="dialog-backdrop" onMouseDown={(event) => event.target === event.currentTarget && !busy && onCancel()}>
      <section className="confirm-dialog" role="dialog" aria-modal="true" aria-labelledby="confirm-title">
        <button className="dialog-close" onClick={onCancel} disabled={busy} aria-label="Close dialog"><X size={18} /></button>
        <span className="dialog-icon"><Trash2 size={20} /></span>
        <h2 id="confirm-title">Remove this monitor?</h2>
        <p><strong>{name}</strong> and its stored monitoring history will be removed. This can’t be undone.</p>
        <div className="dialog-actions">
          <button className="button button-secondary" onClick={onCancel} disabled={busy}>Keep monitor</button>
          <button className="button button-danger" onClick={onConfirm} disabled={busy}>
            {busy ? <LoaderCircle className="spin" size={15} /> : <Trash2 size={15} />}
            {busy ? 'Removing…' : 'Remove website'}
          </button>
        </div>
      </section>
    </div>
  );
}

function DownToast({notification, onClose, soundEnabled, soundNeedsGesture, soundError, onEnableSound}) {
  const httpStatus = notification.message?.match(/\bHTTP\s+(\d{3})\b/i)?.[1];
  const reason = useMemo(() => {
    if (httpStatus) {
      const match = notification.message.match(/\bHTTP\s+\d{3}\s*[-–:]?\s*([^.]*)/i);
      return `The server returned HTTP ${httpStatus}${match?.[1]?.trim() ? ` (${match[1].trim()})` : ''}.`;
    }

    const prefix = `${notification.website_name} is DOWN.`;
    const detail = notification.message?.startsWith(prefix)
      ? notification.message.slice(prefix.length).trim()
      : '';
    return detail || 'Pulse could not get a successful response from this website.';
  }, [httpStatus, notification.message, notification.website_name]);

  useEffect(() => {
    const timer = window.setTimeout(() => onClose(notification.id), 7000);
    return () => window.clearTimeout(timer);
  }, [notification.id, onClose]);

  return (
    <article className="down-toast" role="alert">
      <span className="down-toast-icon"><CircleAlert size={25} aria-hidden="true" /></span>
      <div className="down-toast-content">
        <div className="down-toast-heading"><strong>Monitoring alert</strong><span>DOWN</span></div>
        <strong className="down-toast-site">{notification.website_name}</strong>
        <a className="down-toast-url" href={notification.website_url} target="_blank" rel="noreferrer" title={notification.website_url}>
          {notification.website_url}
        </a>
        {httpStatus && <span className="down-toast-http">HTTP {httpStatus}</span>}
        <div className="down-toast-reason">
          <strong>Why this alert?</strong>
          <p>{reason}</p>
        </div>
        <p className="down-toast-description">This website is currently down. Pulse will keep checking it automatically.</p>
        <time dateTime={notification.created_at}>{formatTime(notification.created_at, {dateStyle: 'medium', timeStyle: 'short'})}</time>
        {soundEnabled && soundNeedsGesture && (
          <div className="down-toast-sound-prompt">
            <span>{soundError || 'Allow a browser interaction to enable alert sounds.'}</span>
            <button onClick={onEnableSound}>Enable sound</button>
          </div>
        )}
      </div>
      <button className="down-toast-close" onClick={() => onClose(notification.id)} aria-label="Dismiss down alert">
        <X size={16} />
      </button>
    </article>
  );
}

function NotificationBell({
  notifications,
  unreadCount,
  activeIncidentCount,
  loading,
  error,
  deletingIds,
  onMarkRead,
  onMarkAllRead,
  onDelete,
  onRetry,
}) {
  const [open, setOpen] = useState(false);
  const menuRef = useRef(null);

  useEffect(() => {
    if (!open) return undefined;
    const handlePointerDown = (event) => {
      if (!menuRef.current?.contains(event.target)) setOpen(false);
    };
    const handleKeyDown = (event) => {
      if (event.key === 'Escape') setOpen(false);
    };
    document.addEventListener('pointerdown', handlePointerDown);
    document.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('pointerdown', handlePointerDown);
      document.removeEventListener('keydown', handleKeyDown);
    };
  }, [open]);

  return (
    <div className="notification-menu" ref={menuRef}>
      <button
        className="icon-button notification-trigger"
        onClick={() => setOpen((current) => !current)}
        aria-label={`Notifications${unreadCount ? `, ${unreadCount} unread` : ''}`}
        aria-expanded={open}
        aria-controls="notification-panel"
        title="Notifications"
      >
        <Bell size={17} />
        {unreadCount > 0 && <span className="notification-count">{unreadCount > 99 ? '99+' : unreadCount}</span>}
        {activeIncidentCount > 0 && <span className="notification-active-dot" aria-label={`${activeIncidentCount} active incidents`} />}
      </button>
      {open && (
        <section className="notification-panel" id="notification-panel" aria-label="Notifications">
          <div className="notification-panel-heading">
            <div><h2>Notifications</h2><p>{unreadCount} unread · {activeIncidentCount} active incidents</p></div>
            <button className="text-action" onClick={onMarkAllRead} disabled={!unreadCount}>
              <CheckCheck size={13} /> Mark all read
            </button>
          </div>
          {error ? (
            <div className="notification-panel-message notification-panel-error" role="alert">
              <span>{error}</span><button className="text-action" onClick={onRetry}>Retry</button>
            </div>
          ) : loading ? (
            <div className="notification-panel-message"><LoaderCircle className="spin" size={16} /> Loading notifications…</div>
          ) : !notifications.length ? (
            <div className="notification-panel-message">No notifications yet. New DOWN alerts will appear here.</div>
          ) : (
            <div className="notification-panel-list">
              {notifications.map((notification) => {
                const type = String(notification.type || 'DOWN').toUpperCase();
                const label = type === 'DOWN_REMINDER' ? 'DOWN' : type;
                const icon = type === 'RECOVERED' ? <Check size={15} /> : <CircleAlert size={15} />;
                return (
                  <article
                    className={`notification-entry alert-type-${type.toLowerCase()} ${notification.is_read ? 'notification-read' : ''}`}
                    key={notification.id}
                  >
                    <span className="notification-icon" aria-hidden="true">{icon}</span>
                    <div className="notification-content">
                      <div className="notification-title">
                        <strong>{notification.website_name}</strong>
                        <span className={`alert-type-label alert-label-${type.toLowerCase()}`}>{label}</span>
                      </div>
                      <a className="notification-url" href={notification.website_url} target="_blank" rel="noreferrer">
                        {notification.website_url}
                      </a>
                      <p>{notification.message}</p>
                      <time dateTime={notification.created_at}>
                        {formatTime(notification.created_at, {dateStyle: 'medium', timeStyle: 'short'})}
                      </time>
                    </div>
                    <div className="notification-actions">
                      {!notification.is_read && (
                        <button
                          className="mark-read-button"
                          onClick={() => onMarkRead(notification.id)}
                          aria-label={`Mark ${notification.website_name} notification as read`}
                          title="Mark as read"
                        >
                          <Check size={14} />
                        </button>
                      )}
                      <button
                        className="delete-notification-button"
                        onClick={() => onDelete(notification.id)}
                        disabled={Boolean(deletingIds[notification.id])}
                        aria-label={`Delete ${notification.website_name} notification`}
                        title="Delete notification"
                      >
                        {deletingIds[notification.id]
                          ? <LoaderCircle className="spin" size={14} />
                          : <Trash2 size={14} />}
                      </button>
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </section>
      )}
    </div>
  );
}

function App() {
  const [sites, setSites] = useState([]);
  const [url, setUrl] = useState('');
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [adding, setAdding] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [pageError, setPageError] = useState('');
  const [formMessage, setFormMessage] = useState(null);
  const [fieldError, setFieldError] = useState('');
  const [range, setRange] = useState('24h');
  const [theme, setTheme] = useState(getInitialTheme);
  const [soundEnabled, setSoundEnabled] = useState(getInitialSoundPreference);
  const [soundNeedsGesture, setSoundNeedsGesture] = useState(getInitialSoundPreference);
  const [soundError, setSoundError] = useState('');
  const [downToasts, setDownToasts] = useState([]);
  const [alertsError, setAlertsError] = useState('');
  const [alertNotifications, setAlertNotifications] = useState([]);
  const [alertCounts, setAlertCounts] = useState({unread: 0, active: 0});
  const [deletingNotificationIds, setDeletingNotificationIds] = useState({});
  const [checkingIds, setCheckingIds] = useState({});
  const [explainingIds, setExplainingIds] = useState({});
  const [actionErrors, setActionErrors] = useState({});
  const [insights, setInsights] = useState({});
  const [siteToRemove, setSiteToRemove] = useState(null);
  const [chartHistories, setChartHistories] = useState({});
  const [alertsReady, setAlertsReady] = useState(false);
  const loadSequence = useRef(0);
  const chartHistoriesRef = useRef({});
  const alertsRequestSequenceRef = useRef(0);
  const initialAlertSnapshotTakenRef = useRef(false);
  const seenNotificationIdsRef = useRef(new Set());
  const seenIncidentIdsRef = useRef(new Set());
  const audioContextRef = useRef(null);
  const appStartedAtRef = useRef(Date.now());
  const soundEnabledRef = useRef(soundEnabled);
  const nextSoundAtRef = useRef(0);

  const loadSites = useCallback(async () => {
    const requestId = ++loadSequence.current;
    try {
      const data = await api.getWebsites();
      if (!Array.isArray(data)) throw new Error('The backend returned an unexpected website list.');
      if (requestId !== loadSequence.current) return false;
      setSites(data);
      setPageError('');

      const selectedRange = RANGES.find((item) => item.id === range) || RANGES[2];
      const since = new Date(Date.now() - selectedRange.milliseconds).toISOString();
      const historyRequests = [];
      const nextHistories = {};
      for (const site of data) {
        const latestCheckedAt = getLatestCheck(site)?.checked_at || null;
        const cached = chartHistoriesRef.current[site.id];
        if (cached?.loaded && cached.range === range && cached.latestCheckedAt === latestCheckedAt) {
          nextHistories[site.id] = cached;
          continue;
        }

        nextHistories[site.id] = {
          checks: cached?.checks || [],
          loading: true,
          error: '',
          loaded: false,
          range,
          latestCheckedAt,
        };
        historyRequests.push({site, latestCheckedAt});
      }
      chartHistoriesRef.current = nextHistories;
      setChartHistories(nextHistories);

      const historyResults = await Promise.all(historyRequests.map(async ({site, latestCheckedAt}) => {
        try {
          const checks = await api.getWebsiteChecks(site.id, since);
          if (!Array.isArray(checks)) throw new Error('The backend returned an unexpected check history.');
          return [site.id, {checks, loading: false, error: '', loaded: true, range, latestCheckedAt}];
        } catch (error) {
          return [site.id, {
            checks: chartHistoriesRef.current[site.id]?.checks || [],
            loading: false,
            error: error.message || 'Could not load monitoring history.',
            loaded: false,
            range,
            latestCheckedAt,
          }];
        }
      }));
      if (requestId === loadSequence.current) {
        const updatedHistories = {...chartHistoriesRef.current, ...Object.fromEntries(historyResults)};
        chartHistoriesRef.current = updatedHistories;
        setChartHistories(updatedHistories);
      }
      return true;
    } catch (error) {
      if (requestId !== loadSequence.current) return false;
      setPageError(error.message || 'Could not load websites. Check that the backend is running.');
      return false;
    } finally {
      if (requestId === loadSequence.current) setLoading(false);
    }
  }, [range]);

  const activateAlertSound = useCallback(async () => {
    soundEnabledRef.current = true;
    setSoundEnabled(true);
    try {
      const AudioContextConstructor = window.AudioContext || window.webkitAudioContext;
      if (!AudioContextConstructor) {
        setSoundNeedsGesture(true);
        setSoundError('This browser does not support alert audio.');
        return false;
      }

      const context = audioContextRef.current || new AudioContextConstructor();
      audioContextRef.current = context;
      if (context.state !== 'running') await context.resume();
      if (context.state !== 'running') throw new Error('Audio playback is still blocked by the browser.');

      setSoundNeedsGesture(false);
      setSoundError('');
      return true;
    } catch (error) {
      setSoundNeedsGesture(true);
      setSoundError(error?.name === 'NotAllowedError'
        ? 'Your browser blocked autoplay. Select Enable sound to allow alert audio.'
        : error.message || 'Could not enable sound. Check your browser audio settings.');
      return false;
    }
  }, []);

  const toggleAlertSound = useCallback(() => {
    if (soundEnabled) {
      soundEnabledRef.current = false;
      setSoundEnabled(false);
      setSoundError('');
      return;
    }
    void activateAlertSound();
  }, [activateAlertSound, soundEnabled, soundNeedsGesture]);

  const playDownSound = useCallback(async () => {
    if (!soundEnabledRef.current) return;
    try {
      const AudioContextConstructor = window.AudioContext || window.webkitAudioContext;
      if (!AudioContextConstructor) {
        setSoundNeedsGesture(true);
        setSoundError('This browser does not support alert audio.');
        return;
      }

      const context = audioContextRef.current || new AudioContextConstructor();
      audioContextRef.current = context;
      if (context.state !== 'running') await context.resume();
      if (!soundEnabledRef.current) return;
      if (context.state !== 'running') {
        setSoundNeedsGesture(true);
        setSoundError('Your browser blocked autoplay. Select Enable sound to allow alert audio.');
        return;
      }

      const startAt = Math.max(context.currentTime, nextSoundAtRef.current);
      nextSoundAtRef.current = startAt + 0.48;
      const oscillator = context.createOscillator();
      const volume = context.createGain();
      oscillator.type = 'sine';
      oscillator.frequency.setValueAtTime(660, startAt);
      oscillator.frequency.setValueAtTime(880, startAt + 0.12);
      volume.gain.setValueAtTime(0.0001, startAt);
      volume.gain.exponentialRampToValueAtTime(0.075, startAt + 0.025);
      volume.gain.exponentialRampToValueAtTime(0.0001, startAt + 0.38);
      oscillator.connect(volume);
      volume.connect(context.destination);
      oscillator.start(startAt);
      oscillator.stop(startAt + 0.4);
      setSoundNeedsGesture(false);
      setSoundError('');
    } catch (error) {
      setSoundNeedsGesture(true);
      setSoundError(error?.name === 'NotAllowedError'
        ? 'Your browser blocked autoplay. Select Enable sound to allow alert audio.'
        : error.message || 'Could not play the alert sound. Check your browser audio settings.');
    }
  }, []);

  const dismissDownToast = useCallback((notificationId) => {
    setDownToasts((current) => current.filter((item) => item.id !== notificationId));
  }, []);

  const loadAlerts = useCallback(async () => {
    const requestId = ++alertsRequestSequenceRef.current;
    try {
      const notificationData = await api.getNotifications({limit: 100});
      if (!Array.isArray(notificationData?.notifications)) throw new Error('The backend returned an unexpected alert response.');
      if (requestId !== alertsRequestSequenceRef.current) return false;
      setAlertNotifications(notificationData.notifications);
      setAlertCounts({
        unread: notificationData.unread_count || 0,
        active: notificationData.active_incident_count || 0,
      });
      setAlertsError('');
      setAlertsReady(true);
      return true;
    } catch (error) {
      if (requestId === alertsRequestSequenceRef.current) {
        setAlertsError(error.message || 'Could not load alerts. Check that the backend is running.');
      }
      return false;
    }
  }, []);

  const markNotificationRead = async (id) => {
    try {
      await api.markNotificationRead(id);
      await loadAlerts();
    } catch (error) {
      setAlertsError(error.message || 'Could not mark this notification as read.');
    }
  };

  const markAllNotificationsRead = async () => {
    try {
      await api.markAllNotificationsRead();
      await loadAlerts();
    } catch (error) {
      setAlertsError(error.message || 'Could not mark notifications as read.');
    }
  };

  const deleteNotification = async (id) => {
    setDeletingNotificationIds((current) => ({...current, [id]: true}));
    try {
      await api.deleteNotification(id);
      setAlertNotifications((current) => current.filter((notification) => notification.id !== id));
      await loadAlerts();
    } catch (error) {
      setAlertsError(error.message || 'Could not delete this notification.');
    } finally {
      setDeletingNotificationIds((current) => ({...current, [id]: false}));
    }
  };

  useEffect(() => {
    loadSites();
    const timer = window.setInterval(loadSites, 15000);
    return () => window.clearInterval(timer);
  }, [loadSites]);

  useEffect(() => {
    loadAlerts();
    const timer = window.setInterval(loadAlerts, 15000);
    return () => window.clearInterval(timer);
  }, [loadAlerts]);

  useEffect(() => {
    if (!alertsReady) return;
    const notifications = alertNotifications;
    const newDownNotifications = [];
    if (!initialAlertSnapshotTakenRef.current) {
      for (const notification of notifications) {
        seenNotificationIdsRef.current.add(String(notification.id));
        if (notification.type === 'DOWN') {
          const incidentKey = notification.incident_id == null
            ? `notification:${notification.id}`
            : String(notification.incident_id);
          seenIncidentIdsRef.current.add(incidentKey);
          const createdAt = Date.parse(notification.created_at);
          if (Number.isFinite(createdAt) && createdAt > appStartedAtRef.current) {
            newDownNotifications.push(notification);
          }
        }
      }
      initialAlertSnapshotTakenRef.current = true;
    } else {
      for (const notification of notifications) {
        const notificationKey = String(notification.id);
        if (seenNotificationIdsRef.current.has(notificationKey)) continue;
        seenNotificationIdsRef.current.add(notificationKey);
        if (notification.type !== 'DOWN') continue;

        const incidentKey = notification.incident_id == null
          ? `notification:${notification.id}`
          : String(notification.incident_id);
        if (seenIncidentIdsRef.current.has(incidentKey)) continue;
        seenIncidentIdsRef.current.add(incidentKey);
        newDownNotifications.push(notification);
      }
    }

    if (newDownNotifications.length) {
      setDownToasts((current) => [...newDownNotifications, ...current]);
      for (const notification of newDownNotifications) void playDownSound();
    }
  }, [alertsReady, alertNotifications, playDownSound]);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try {
      window.localStorage.setItem('pulse-theme', theme);
    } catch {
      // The selected theme remains active until this page is closed.
    }
  }, [theme]);

  useEffect(() => {
    soundEnabledRef.current = soundEnabled;
    try {
      window.localStorage.setItem('pulse-alert-sound', String(soundEnabled));
    } catch {
      // The sound preference remains active until this page is closed.
    }
  }, [soundEnabled]);

  useEffect(() => () => {
    if (audioContextRef.current && audioContextRef.current.state !== 'closed') {
      void audioContextRef.current.close();
    }
  }, []);

  const stats = useMemo(() => getStats(sites), [sites]);

  const refresh = async () => {
    setRefreshing(true);
    await Promise.all([loadSites(), loadAlerts()]);
    setRefreshing(false);
  };

  const addWebsite = async (event) => {
    event.preventDefault();
    setFieldError('');
    setFormMessage(null);

    let normalized;
    try {
      normalized = normalizeUrl(url);
    } catch (error) {
      setFieldError(error.message);
      return;
    }

    const duplicate = sites.some((site) => {
      try {
        return normalizeUrl(site.url).toLowerCase() === normalized.toLowerCase();
      } catch {
        return site.url.toLowerCase() === normalized.toLowerCase();
      }
    });
    if (duplicate) {
      setFieldError('This website is already being monitored.');
      return;
    }

    setAdding(true);
    try {
      await api.addWebsite(normalized);
      setUrl('');
      setFormMessage({type: 'success', text: `${getWebsiteName(normalized)} is now being monitored.`});
      await loadSites();
    } catch (error) {
      setFieldError(error.message || 'Could not add this website.');
    } finally {
      setAdding(false);
    }
  };

  const checkWebsite = async (id) => {
    setCheckingIds((current) => ({...current, [id]: true}));
    setActionErrors((current) => ({...current, [id]: ''}));
    try {
      await api.checkWebsite(id);
      await Promise.all([loadSites(), loadAlerts()]);
    } catch (error) {
      setActionErrors((current) => ({...current, [id]: error.message || 'The check could not be completed.'}));
    } finally {
      setCheckingIds((current) => ({...current, [id]: false}));
    }
  };

  const explainWebsite = async (id, check) => {
    setExplainingIds((current) => ({...current, [id]: true}));
    setActionErrors((current) => ({...current, [id]: ''}));
    setInsights((current) => ({...current, [id]: null}));
    try {
      const data = await api.explainWebsite(id, check?.id);
      if (typeof data?.explanation !== 'string' || !data.explanation.trim()) {
        throw new Error('The explanation service returned an empty response.');
      }
      setInsights((current) => ({
        ...current,
        [id]: {text: data.explanation, source: data.source || 'gemini', check: data.check || check},
      }));
    } catch (error) {
      setActionErrors((current) => ({...current, [id]: error.message || 'Could not get an explanation.'}));
    } finally {
      setExplainingIds((current) => ({...current, [id]: false}));
    }
  };

  const removeWebsite = async () => {
    if (!siteToRemove) return;
    setRemoving(true);
    try {
      await api.removeWebsite(siteToRemove.id);
      setSiteToRemove(null);
      setFormMessage({type: 'success', text: `${getWebsiteName(siteToRemove.url)} was removed.`});
      await Promise.all([loadSites(), loadAlerts()]);
    } catch (error) {
      setPageError(error.message || 'Could not remove this website.');
      setSiteToRemove(null);
    } finally {
      setRemoving(false);
    }
  };

  const overallHealth = getHealthSummary(stats, Boolean(pageError && !sites.length));

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <a className="brand" href="#" aria-label="Pulse home">
          <span className="brand-mark"><Activity size={19} /></span>
          <span>pulse<span className="brand-period">.</span></span>
        </a>
        <div className="sidebar-label">WORKSPACE</div>
        <nav className="side-nav" aria-label="Main navigation">
          <a className="nav-item nav-active" href="#overview" aria-current="page"><Activity size={17} /> Overview</a>
          <a className="nav-item" href="#monitors"><Globe size={17} /> Monitors <span className="nav-count">{sites.length}</span></a>
        </nav>
        <div className="sidebar-bottom">
          <span className={`engine-indicator ${pageError ? 'engine-error' : ''}`} />
          <span>{pageError ? 'Backend unavailable' : 'Monitoring API'}</span>
          <span className={`engine-state ${pageError ? 'text-down' : 'text-up'}`}>{pageError ? 'Offline' : 'Live'}</span>
        </div>
      </aside>

      <main className="main-content" id="overview">
        <header className="topbar">
          <div className="breadcrumb"><span>Workspace</span><i>/</i><strong>Overview</strong></div>
          <div className="topbar-actions">
            <span className="updated-label"><span className="live-dot" /> Auto-refresh · 15 sec</span>
            <NotificationBell
              notifications={alertNotifications}
              unreadCount={alertCounts.unread}
              activeIncidentCount={alertCounts.active}
              loading={!alertsReady && !alertsError}
              error={alertsError}
              deletingIds={deletingNotificationIds}
              onMarkRead={markNotificationRead}
              onMarkAllRead={markAllNotificationsRead}
              onDelete={deleteNotification}
              onRetry={loadAlerts}
            />
            <button
              className={`icon-button sound-toggle ${soundNeedsGesture && soundEnabled ? 'sound-needs-gesture' : ''}`}
              onClick={toggleAlertSound}
              aria-label={soundEnabled ? 'Mute alert sound' : 'Unmute alert sound'}
              title={soundEnabled ? 'Mute alert sound' : 'Unmute alert sound'}
              aria-pressed={soundEnabled}
            >
              {soundEnabled ? <Volume2 size={17} /> : <VolumeX size={17} />}
            </button>
            <button
              className="icon-button"
              onClick={() => setTheme((current) => current === 'dark' ? 'light' : 'dark')}
              aria-label={`Switch to ${theme === 'dark' ? 'light' : 'dark'} theme`}
              title={`Switch to ${theme === 'dark' ? 'light' : 'dark'} theme`}
            >
              {theme === 'dark' ? <Sun size={17} /> : <Moon size={17} />}
            </button>
            <button className="button button-secondary refresh-button" onClick={refresh} disabled={refreshing}>
              <RefreshCw className={refreshing ? 'spin' : ''} size={15} />
              <span>{refreshing ? 'Refreshing…' : 'Refresh'}</span>
            </button>
          </div>
        </header>

        <section className="page-heading">
          <div>
            <p className="eyebrow">MONITORING</p>
            <h1>Website overview</h1>
            <p className="page-subtitle">A clear view of your websites, uptime, and response performance.</p>
          </div>
          <div className={`health-pill health-${overallHealth.tone}`}>
            <span className="health-mark">{overallHealth.tone === 'down' || (pageError && !sites.length) ? <CircleAlert size={16} /> : <ShieldCheck size={16} />}</span>
            <span><strong>{overallHealth.label}</strong><small>{overallHealth.detail}</small></span>
          </div>
        </section>

        {pageError && (
          <div className="notice notice-error" role="alert">
            <CircleAlert size={17} />
            <span>{pageError}</span>
            <button onClick={refresh} disabled={refreshing}>Retry</button>
          </div>
        )}
        {alertsError && (
          <div className="notice notice-error" role="alert">
            <CircleAlert size={17} />
            <span>Could not check for new DOWN alerts: {alertsError}</span>
            <button onClick={loadAlerts}>Retry</button>
          </div>
        )}
        {formMessage && (
          <div className={`notice ${formMessage.type === 'success' ? 'notice-success' : 'notice-error'}`} role="status">
            {formMessage.type === 'success' ? <Check size={17} /> : <CircleAlert size={17} />}
            <span>{formMessage.text}</span>
            <button className="notice-dismiss" onClick={() => setFormMessage(null)} aria-label="Dismiss message"><X size={16} /></button>
          </div>
        )}

        <section className="metrics-grid" aria-label="Monitoring summary">
          <MetricCard label="Total monitors" value={loading || (pageError && !sites.length) ? '—' : sites.length} caption="Websites being tracked" icon={Globe} />
          <MetricCard label="Currently up" value={loading || (pageError && !sites.length) ? '—' : stats.UP} caption="Healthy responses" icon={ShieldCheck} tone="up" />
          <MetricCard label="Responding slowly" value={loading || (pageError && !sites.length) ? '—' : stats.SLOW} caption="Above the slow threshold" icon={Clock3} tone="slow" />
          <MetricCard label="Currently down" value={loading || (pageError && !sites.length) ? '—' : stats.DOWN} caption="Unavailable or HTTP error" icon={CircleAlert} tone="down" />
          <MetricCard label="Overall uptime" value={loading || (pageError && !sites.length) || stats.uptime == null ? '—' : `${stats.uptime.toFixed(2)}%`} caption="Recent check sample" icon={Activity} />
          <MetricCard label="Avg. response" value={loading || (pageError && !sites.length) ? '—' : formatResponseTime(stats.averageResponse)} caption="Recent check sample" icon={Clock3} />
        </section>

        <section className="add-monitor-panel" aria-labelledby="add-monitor-title">
          <div className="add-copy">
            <span className="add-icon"><Plus size={19} /></span>
            <div><h2 id="add-monitor-title">Add a website</h2><p>We’ll start checking it as soon as it’s added.</p></div>
          </div>
          <form className="add-form" onSubmit={addWebsite} noValidate>
            <label className="sr-only" htmlFor="website-url">Website URL</label>
            <input
              id="website-url"
              type="text"
              inputMode="url"
              autoComplete="url"
              placeholder="example.com or https://example.com"
              value={url}
              onChange={(event) => {setUrl(event.target.value); setFieldError('');}}
              aria-invalid={Boolean(fieldError)}
              aria-describedby={fieldError ? 'website-form-message' : undefined}
            />
            <button className="button button-primary" type="submit" disabled={adding || !url.trim()}>
              {adding ? <LoaderCircle className="spin" size={16} /> : <Plus size={16} />}
              {adding ? 'Adding monitor…' : 'Add website'}
            </button>
          </form>
          {fieldError && <p className="form-message form-error" id="website-form-message" role="alert">{fieldError}</p>}
        </section>

        <section className="monitors-section" id="monitors">
          <div className="section-heading">
            <div>
              <div className="section-title-row"><h2>Your monitors</h2><span className="count-badge">{loading ? '…' : sites.length}</span></div>
              <p>Each monitor shows its own recorded response history.</p>
            </div>
            <div className="range-control" role="group" aria-label="Chart time range">
              {RANGES.map((item) => (
                <button
                  key={item.id}
                  className={range === item.id ? 'range-active' : ''}
                  onClick={() => setRange(item.id)}
                  aria-pressed={range === item.id}
                >
                  {item.label}
                </button>
              ))}
            </div>
          </div>

          {loading && !sites.length ? (
            <div className="loading-state"><LoaderCircle className="spin" size={21} /><span>Loading your monitors…</span></div>
          ) : pageError && !sites.length ? (
            <div className="empty-state"><span className="empty-icon"><CircleAlert size={22} /></span><h3>Couldn’t load your monitors</h3><p>Check that the backend is running, then use Refresh to try again.</p></div>
          ) : !sites.length ? (
            <div className="empty-state">
              <span className="empty-icon"><Globe size={22} /></span>
              <h3>No websites yet</h3>
              <p>Add your first website above. Pulse will check it immediately and begin recording real monitoring history.</p>
            </div>
          ) : (
            <div className={`website-grid ${sites.length === 1 ? 'website-grid-single' : ''}`}>
              {sites.map((site) => (
                <WebsiteCard
                  key={site.id}
                  site={site}
                  chartHistory={chartHistories[site.id]}
                  range={range}
                  onCheck={checkWebsite}
                  onExplain={explainWebsite}
                  onRemove={setSiteToRemove}
                  checking={Boolean(checkingIds[site.id])}
                  explaining={Boolean(explainingIds[site.id])}
                  actionError={actionErrors[site.id]}
                  insight={insights[site.id]}
                />
              ))}
            </div>
          )}
        </section>

        <footer className="page-footer">
          <span><Activity size={14} /> Pulse monitoring</span>
          <span>Checks run in the background · All times shown in your local timezone</span>
        </footer>
      </main>

      <div className="down-toast-stack" aria-label="Website down alerts">
        {downToasts.map((notification) => (
          <DownToast
            key={notification.id}
            notification={notification}
            onClose={dismissDownToast}
            soundEnabled={soundEnabled}
            soundNeedsGesture={soundNeedsGesture}
            soundError={soundError}
            onEnableSound={activateAlertSound}
          />
        ))}
      </div>

      <ConfirmDialog
        site={siteToRemove}
        busy={removing}
        onCancel={() => !removing && setSiteToRemove(null)}
        onConfirm={removeWebsite}
      />
    </div>
  );
}

createRoot(document.getElementById('root')).render(<App />);
