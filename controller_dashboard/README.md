# Controller dashboard

An optional local web page that shows a controller's apps, buffered samples and stored command
receipts. It only reads: it calls existing `GET` endpoints and has no controls. The controller does
not need it, and nothing starts it for you.

## Run it

You need Python 3.9 or newer and nothing else. From the repository root, with a controller running:

```bash
python -m controller_dashboard
```

Open http://127.0.0.1:8090. Stop it with Ctrl+C.

| Option | Default | Meaning |
|---|---|---|
| `--controller URL` | `http://127.0.0.1:8000` | Controller API address |
| `--port PORT` | `8090` | Local port for the page |

To remove the dashboard, stop it and delete `controller_dashboard/`, `tests/contracts/test_dashboard_*.py`
and `tests/integration/test_dashboard_api.py`. It stores nothing on disk, and the controller does not need a restart.

## What the page can and cannot tell you

- **Nodes are never shown as online or offline.** The controller API does not report registration or
  liveness. Node IDs come from app configuration.
- **"No sample this poll" is normal.** The API shows the newest sample the app has not read yet, and a
  running app keeps emptying that buffer.
- **Samples have no age.** The API gives no sample time, so times are when the dashboard saw a value. A
  paused or stopped app can hold an old sample indefinitely.
- **Success is the node handler's own report.** It does not confirm that a setting changed. Commands that
  are still queued, or were refused before sending, have no receipt.
- **A failed app only reports "stopped".** The page adds the failure count from `/metrics`.
- **Older controllers may lack `/metrics` or command receipts.** The page says so and shows the rest.

## Endpoints used

| Endpoint | Used for | How often |
|---|---|---|
| `/apps` | Apps, states, configured nodes | 5 s |
| `/metrics` | Loop activity, failures, restarts | 5 s |
| `/apps/{app}/measurements` | Buffered samples | 5 s |
| `/apps/{app}/commands?limit=50` | Stored receipts | 5 s for the open app, otherwise 15 s |
| `/apps/{app}/info` | Configured scope | 60 s |

Requests are sent one at a time, at most eight per second, with a 3 second timeout and a 1 MiB limit per
answer. With many apps, a full update therefore takes longer than 5 seconds. All open pages share the same
requests, and checking stops about 30 seconds after the last page is closed or hidden. Failed connections
are retried after 5, 10, 20, 40 and then 60 seconds. After HTTP 401 or 403, data is cleared and checking
stops until you select **Refresh now**.

## Access

The page listens on `127.0.0.1` only, and this cannot be changed. It refuses other host names, cross-site
requests and every method except `GET` and `HEAD`. It has no login, so **anyone who can use this machine can
read the telemetry shown**. Values with credential-like names are hidden, but secrets inside ordinary text
are not recognized. To view it from another device, use an SSH tunnel:

```bash
ssh -L 8090:127.0.0.1:8090 user@host
```

The controller API itself has no authentication. The dashboard does not change that.

## Files

| File | Responsibility |
|---|---|
| `upstream.py` | GET-only client with a fixed list of paths |
| `model.py` | Checks and limits on answers, no I/O |
| `poller.py` | Schedule, retries and in-memory history |
| `server.py` | Local page and JSON snapshot |
| `static/` | HTML, CSS and JavaScript, with no external resources |

Do not add write requests here. Starting apps or sending commands needs its own design for
authentication and authorization.
