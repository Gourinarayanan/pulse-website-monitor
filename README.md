# Pulse — Website Uptime Monitor

Pulse is a full-stack website monitoring dashboard. It records real HTTP checks, shows service health and response-time history, and provides beginner-friendly status explanations.

## Features

- Add, manually check, and remove websites.
- Scheduled UP, SLOW, and DOWN checks with configurable timeouts.
- Per-monitor uptime, last response, HTTP status, and response-time charts.
- Actual SQLite check history with 1-hour, 6-hour, 24-hour, and 7-day chart ranges.
- Light and dark themes, with the selected theme saved in the browser.
- Optional Gemini insights with Groq as a provider fallback and readable rule-based guidance if both AI providers fail.
- Persistent SQLite notification and incident records for DOWN transitions; incidents resolve on UP or SLOW.
- A notification bell in the dashboard header showing recent notifications, unread/active counts, mark-read controls, and per-notification delete actions.
- Automatic alert refresh every 15 seconds; sustained outages can send one reminder per incident.
- A prominent top-right DOWN popup with a brief reason, subtle Web Audio chime, per-incident duplicate suppression, and a saved mute toggle.
- Responsive dashboard with loading, empty, and error states.

## Tech stack

- **Frontend:** React, Vite, Recharts, Lucide icons
- **Backend:** FastAPI, HTTPX, APScheduler
- **Storage:** SQLite, SQLAlchemy
- **AI:** Google Gemini API through `google-genai`; Groq Chat Completions through the existing HTTPX dependency; rule-based fallback

No extra frontend dependencies are required beyond those already listed in `frontend/package.json`.

## Architecture

```text
React dashboard (Vite)
  ├─ GET /api/websites               dashboard summaries and recent checks
  ├─ GET /api/websites/{id}/checks   stored chart history for a selected time range
  ├─ GET /api/notifications          persistent notification feed and unread count
  ├─ PATCH /api/notifications/{id}/read  mark one notification read
  ├─ GET /api/incidents              active and resolved incident history
  ├─ POST /api/websites              add a monitor and run its initial check
  ├─ POST /api/websites/{id}/check   run a manual check
  ├─ DELETE /api/websites/{id}       remove a monitor and its check history
  └─ POST /api/websites/{id}/explain latest result explanation
          │
          ▼
FastAPI ─ HTTPX checks ─ APScheduler ─ SQLAlchemy ─ SQLite
                                ├────── incident and notification records
                                └────── Gemini API, then Groq fallback
```

The database schema remains in `backend/main.py`; SQLAlchemy creates new tables automatically while leaving existing website and check tables intact. Monitoring, charts, incidents, and notifications use persisted SQLite records, not generated data.

## Design choices

- **Separate frontend and API:** React/Vite handles the dashboard while FastAPI owns monitoring, persistence, and AI requests. This keeps provider keys on the backend and makes the API independently testable.
- **SQLite for a simple setup:** the project needs no separate database service, while checks, incidents, and notifications still persist across restarts. A multi-user production deployment should use a managed database and schema migrations.
- **In-process scheduling:** APScheduler avoids adding a separate worker or queue for this single-instance project. A multi-instance deployment would need a scheduler that prevents duplicate monitoring jobs.
- **Polling instead of WebSockets:** the dashboard refreshes alert data every 15 seconds, which is simple to operate for this project and avoids extra real-time infrastructure.
- **Charts show recorded checks:** Recharts visualizes saved SQLite history; the UI does not invent chart points or statistics.
- **Layered AI fallback:** Gemini is tried first, then Groq; if neither returns usable text, deterministic guidance keeps the feature useful during provider outages.

## Requirements

- Python 3.10 or newer
- Node.js and npm
- A Gemini and/or Groq API key for hosted AI-generated explanations; rule-based guidance works without either key

## Installation and startup

### Backend

From the project root in PowerShell:

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
uvicorn main:app --reload --port 8000
```

Edit `backend/.env` as needed. Keep the real file private; `.env` is ignored by Git.

### Frontend

In a second terminal:

```powershell
cd frontend
npm install
Copy-Item .env.example .env
npm run dev
```

Open the Vite URL (normally `http://localhost:5173`). The production frontend uses `https://pulse-website-monitor.onrender.com/api` by default. You can override it with `VITE_API_URL` in Vercel's frontend environment settings or `frontend/.env` for local development. Vite reads this value at build time, so redeploy the frontend after changing it. This variable is public frontend configuration; never put API keys in it.

The backend allows CORS only from `https://pulse-website-monitor.vercel.app` and the local Vite origins `http://localhost:5173` and `http://127.0.0.1:5173`. If the production frontend domain changes, update the explicit origin list in `backend/main.py` and redeploy the backend.

Production compilation:

```powershell
npm run build
```

## Configuration

The backend reads `backend/.env`:

| Variable | Default | Description |
| --- | --- | --- |
| `CHECK_INTERVAL_SECONDS` | `60` | Scheduled interval. Values below 15 are clamped to 15 seconds. |
| `REQUEST_TIMEOUT_SECONDS` | `10` | Maximum time for an HTTP request. Must be greater than zero. |
| `SLOW_THRESHOLD_MS` | `1000` | A successful response at or above this value is SLOW. Zero or greater. |
| `DOWN_ALERT_AFTER_SECONDS` | `300` | Delay before one reminder is created for a continuous DOWN incident. Evaluated at the next monitoring check; must be greater than zero. |
| `DATABASE_URL` | `sqlite:///./uptime.db` | SQLAlchemy database URL. The default database path is relative to the backend working directory. |
| `GEMINI_API_KEY` | unset | Optional secret used only by the backend for AI explanations. |
| `GEMINI_MODEL` | `gemini-3.6-flash` | Gemini model tried first when a key is configured. |
| `GROQ_API_KEY` | unset | Optional secret for the Groq fallback when Gemini is unavailable or fails. |
| `GROQ_MODEL` | `openai/gpt-oss-20b` | Groq model used after Gemini fails or is not configured. |
| `LOG_LEVEL` | `INFO` | Backend log verbosity. |

These defaults preserve the original 60-second interval, 10-second timeout, and 1000 ms slow threshold. The backend supports `http://` and `https://` monitors.

## Monitoring and uptime rules

- HTTP 200–399 is reachable. It is **UP** below `SLOW_THRESHOLD_MS` and **SLOW** at or above it.
- HTTP 400 or above is **DOWN**.
- Timeouts and connection failures are **DOWN**. Timeouts record elapsed time; failures before a response may have no response time or HTTP code. TLS certificate verification failures identify an expired certificate when the underlying error provides that detail.
- Redirects are followed before the final HTTP status is classified.
- A manual check and a scheduled check for the same monitor share an in-flight check instead of starting duplicate overlapping requests.
- Per-monitor uptime is calculated from its latest 500 saved checks. UP and SLOW count as reachable; DOWN counts as unavailable. A monitor with no checks has no observed failures yet and reports 100% in the existing API field.
- Dashboard overall uptime aggregates the returned recent check samples. The average response is calculated from valid response times in those samples.
- The overview endpoint returns recent checks for dashboard summaries. Chart ranges query stored SQLite history directly and are limited to the most recent seven days.

## DOWN popup alerts

- A DOWN check creates one active incident and one DOWN notification. Further DOWN checks update the incident's latest error details without generating duplicate notifications.
- A new DOWN notification creates a prominent top-right popup with the website, URL, HTTP status when available, a short reason, and timestamp. It attempts one short Web Audio chime. The popup closes after seven seconds or can be dismissed. Only new DOWN notifications trigger it; UP, SLOW, recoveries, and DOWN reminders do not.
- The first UP or SLOW check after an active incident resolves it silently. Notifications and incident records remain stored in SQLite and are available from the header notification bell; Pulse has no separate Alerts/Incidents page section.
- If an incident remains DOWN for `DOWN_ALERT_AFTER_SECONDS`, the next check after that delay creates one reminder for that incident. It does not create a reminder on every check.
- Incidents and notifications are saved in SQLite and survive page refreshes and backend restarts. Removing a monitor keeps alert records and website name/URL snapshots while detaching them from the deleted monitor.
- The dashboard polls alert data every 15 seconds. Manual Check Now refreshes alerts immediately after the check completes. Sound defaults to enabled and the mute preference is saved in browser storage. If autoplay is blocked, use the popup's Enable sound control. These alerts are in-dashboard only; no email or SMTP service is used.
- Existing check history is not replayed into incidents when the feature is first installed; incidents begin with checks recorded after deployment.

## Charts and dashboard

Each website has its own responsive Recharts response-time chart. The time-range controls request actual stored checks for the selected window; missing response times are shown as gaps and are never fabricated. Tooltips show the recorded timestamp, response time, status, and HTTP status when available. UP, SLOW, and DOWN checks use distinct markers.

The theme toggle follows the operating-system preference initially and remembers a later selection in browser local storage.

## AI explanations

The backend uses the requested saved check for the explanation. The response includes a deterministic summary of the exact status, HTTP code (if available), response time (if recorded), and timestamp. Gemini and Groq are instructed not to repeat measured values, and measurement claims are filtered from model prose so they cannot contradict the displayed measurement.

Pulse tries Gemini first when `GEMINI_API_KEY` is configured, with a 15-second request timeout, then tries Groq if Gemini is unavailable, fails, or returns unusable text. Groq requests use a 20-second timeout. If neither provider succeeds (or neither key is configured), Pulse returns a rule-based explanation with likely causes and next checks. This includes a specific expired-certificate explanation when the monitor receives that TLS error. The insight label identifies whether the text came from **Gemini**, **Groq**, or the **Guided insight** fallback. API keys stay on the backend; request failures log the provider, exception type, and HTTP status code when available, never credentials or raw provider payloads. The same check details are sent to whichever AI provider handles the request.

Set `GEMINI_API_KEY` in `backend/.env` for the primary provider. For the fallback, create a key through the [Groq Console](https://console.groq.com/keys) and set `GROQ_API_KEY`; model names are configurable with `GEMINI_MODEL` and `GROQ_MODEL`. The default Groq model is `openai/gpt-oss-20b`, with low reasoning effort and a bounded completion length for concise insight text. Restart FastAPI after changing either key. Provider availability, access, and quota depend on the respective accounts and services.

### AI tools used

- **Google Gemini API** (`gemini-3.6-flash` by default) is the primary language model.
- **Groq API** (`openai/gpt-oss-20b` by default) is tried when Gemini is unavailable, times out, or returns unusable text.
- **Pulse's rule-based guidance** is the final fallback; it can explain common results such as an expired SSL certificate without either provider.

Both AI providers receive the selected check details so their explanation refers to the same status, timestamp, and result shown in the dashboard. Provider keys belong only in `backend/.env`, never in frontend code or screenshots.

## What I would improve next

- Add login and per-user monitor ownership before exposing the dashboard to multiple users.
- Move production data to PostgreSQL with explicit schema migrations, retention rules, and backups.
- Run checks from multiple regions and add maintenance windows or configurable alert policies to reduce false alarms.
- Add an external scheduler/worker for multi-instance deployments so checks cannot run twice.
- Expand browser-level tests and operational metrics for dashboard responsiveness, provider failures, and alert delivery.

## API

- `GET /api/health` — backend health.
- `GET /api/websites` — websites, status, uptime, and recent checks.
- `GET /api/websites/{id}/checks?since=<ISO timestamp>` — stored check history since the requested time, capped to the last seven days.
- `GET /api/notifications?unread_only=false&limit=20` — recent notifications, unread count, and active-incident count.
- `PATCH /api/notifications/{id}/read` — mark one notification as read.
- `DELETE /api/notifications/{id}` — delete one notification without deleting its incident.
- `POST /api/notifications/read-all` — mark all notifications as read.
- `GET /api/incidents?status=all|active|resolved` — incident history with duration and error details.
- `GET /api/incidents/active` — active incidents.
- `POST /api/websites` — add `{ "url": "https://example.com" }` and run an initial check.
- `POST /api/websites/{id}/check` — run or join an in-flight manual/scheduled check.
- `DELETE /api/websites/{id}` — remove the website and its history.
- `POST /api/websites/{id}/explain` — explain the selected check using Gemini, Groq, or rule-based guidance.

## Tests

Backend API and monitoring behavior tests use the project virtual environment and an isolated temporary SQLite database:

```powershell
cd backend
.\.venv\Scripts\python.exe -m unittest test_main.py
```

Frontend production build:

```powershell
cd frontend
npm run build
```

## Troubleshooting

- **Dashboard says the backend is offline:** start FastAPI on port 8000 and confirm `http://localhost:8000/api/health` returns `{"ok":true}`.
- **Browser reports a CORS error:** use the configured local Vite origin (`localhost:5173` or `127.0.0.1:5173`) or update the backend's explicit allowed origins.
- **A website cannot be added:** enter a valid HTTP(S) hostname. Bare hostnames are treated as HTTPS; duplicates are rejected.
- **Charts show no checks in a selected range:** that monitor has no saved checks within the selected time window, or its check history request failed. Use Refresh and check the backend status.
- **AI shows a Guided insight:** Gemini and Groq are not configured or their requests failed. Check backend configuration, `GEMINI_MODEL` and `GROQ_MODEL`, key validity, provider access, network connectivity, and quota. Restart FastAPI after changing `.env`. Never paste either key into frontend code or share it in screenshots.
- **A website is DOWN:** a single check only measures the monitored URL from the machine running Pulse. Retry and monitor other relevant pages before concluding the whole site is unavailable.
- **Alerts are missing:** confirm the backend is running and allow the next monitoring check to observe a status transition. Alerts are not backfilled from checks recorded before the incident feature was installed.

Monitoring requests originate from the backend machine. Only monitor websites you are authorized to check, and avoid unnecessarily aggressive intervals.
