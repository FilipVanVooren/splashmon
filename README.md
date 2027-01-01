# splashmon

A terminal monitor for [Splash](https://github.com/incoai/splash) inference
servers — throughput, live sessions, KV and Metal memory — in the spirit of
`strata monitor`, built with [Textual](https://textual.textualize.io/).

Point it at one or more `splash serve` instances and it polls their `/status`
endpoint a couple of times a second, drawing tokens-per-second with history,
the requests currently in flight, and how much KV / Metal / SSD the engine is
holding. Read-only: it never touches your models or queue beyond `GET /status`.

![Overview](docs/screenshot-overview.svg)

## Features

- **TPS that means something.** The engine reports windowed averages;
  splashmon *additionally* derives the live rate by differencing the cumulative
  token counters between polls, so the big number reacts within one poll
  interval instead of waiting for the engine's window to turn over. Both are
  shown (live + avg) with sparkline history.
- **Live sessions.** Every entry of the engine's `active_requests` — id, phase
  (`queued → prefill → decode`), priority, prompt processed/total, generated
  tokens, age — across all monitored servers, oldest first.
- **Memory & KV.** Metal current/peak, KV pool pages (active / prefix cache /
  free) with bars, state cache, SSD tier usage and write rates, weight
  residency, and the memory governor's charge against its limit.
- **Fleet view.** Monitor several servers at once; a summary table ranks them
  by state and throughput, and selecting one drives the other tabs.
- **Latency & speculation.** TTFT and inter-token latency percentiles, plus
  DFlash2 draft-acceptance rate when the model uses speculative decoding.
- **Demo mode.** `--demo` runs the whole UI against simulated servers, so you
  can explore (or screenshot) without a GPU or a model on disk.
- **Web dashboard.** `--web` also serves a single-page dashboard (default
  <http://127.0.0.1:8765>) with per-server cards, live TPS sparklines, KV/Metal
  memory bars and active sessions — no extra dependencies, viewable from any
  browser on the machine (or the LAN with `--web-host 0.0.0.0`).
- **Persistent history.** Every poll is recorded to a local SQLite database,
  so restarting the monitor no longer means starting from scratch: sparklines
  refill from the database on startup, and `splashmon history` summarises days
  or weeks of throughput, latency, queueing and request totals. Stdlib-only —
  no server, no new dependencies.

## Install

Requires Python 3.10+ and a terminal truecolor-ish theme (any modern one).

```bash
# from a checkout
pipx install .          # or: uv tool install .
# development
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
```

## Usage

```bash
splashmon                        # watch http://127.0.0.1:8000
splashmon mac.local:8000         # a server elsewhere on your network
splashmon --url a:8000 --url b:8000   # fleet view over two servers
splashmon --api-key ***        # authenticated server (or set SPLASH_API_KEY)
splashmon --interval 1           # poll every second instead of every 2
splashmon --demo                 # two simulated servers, no splash needed
splashmon --demo 3               # three simulated servers
splashmon --web                  # TUI + web dashboard on :8765
splashmon --web 9000             # dashboard on another port
splashmon --web --web-host 0.0.0.0   # expose the dashboard on your LAN
splashmon history                # last 24 h of recorded metrics, hourly buckets
splashmon history --since 7d     # last week, daily buckets
splashmon history --url mac --csv    # one server, machine-readable CSV
```

URLs may be bare `host:port` or full `http(s)://…` URLs. Splash's UNIX-socket
mode isn't supported yet — run it on TCP.

### Web dashboard

With `--web`, splashmon also serves a single-page dashboard next to the TUI —
no extra dependencies, just Python's stdlib. Each server gets a card with live
decode/prefill tok/s and sparklines, TTFT/ITL percentiles, a KV-cache bar
(active + prefix-cached), Metal/disk/cache stats, request totals and the active
sessions table; the header aggregates the fleet. It polls independently of the
TUI and refreshes in the browser at the poll interval.

![Web dashboard](docs/screenshot-web.png)

```
splashmon --web                     # dashboard on http://127.0.0.1:8765
splashmon --web 9000                # pick a port
splashmon --web --web-host 0.0.0.0 # reachable from other machines
```

### Persistent metrics (SQLite)

While the TUI runs, every poll is written to a local SQLite file — by default
`~/.local/share/splashmon/splashmon.db` (override with `--db PATH` or
`$SPLASHMON_DB`; `--no-db` disables recording). Two tiers keep the file small
enough to keep for years:

- **raw samples** — full per-poll resolution for the last couple of hours
  (`--raw-hours N`, default 2), which is what refills the sparklines after a
  restart;
- **hourly rollups** — averages, peaks and cumulative-counter endpoints per
  server per hour, folded from the raw tier automatically and kept forever
  (`--rollup-days N` to prune).

The database is opened in WAL mode, so `splashmon history` can read it while
the monitor is still writing. The recorder lives in the TUI poll loop; demo
mode never touches the real database.

```
splashmon history                    # last 24 h, hourly buckets, all servers
splashmon history --since 7d         # automatic daily buckets beyond 48 h
splashmon history --group hour       # force hourly buckets
splashmon history --url mac.local    # substring filter on the server URL
splashmon history --csv > hist.csv   # plot it wherever you like
```

Each period row shows sample count, uptime fraction, decode avg/peak tok/s,
prefill avg, TTFT p50 average, peak concurrent sessions, average KV usage and
period-over-period deltas of completed requests and generated tokens. The
database is plain SQLite if you'd rather query it directly:

```bash
sqlite3 ~/.local/share/splashmon/splashmon.db \
  "SELECT * FROM hourly ORDER BY hour DESC LIMIT 10;"
```

### Keys

| Key | Action |
| --- | --- |
| `q` | quit |
| `o` / `s` / `m` / `f` | jump to Overview / Sessions / Memory / Fleet |
| `Tab` | next tab (then arrows move within a table) |
| `Enter` | on Fleet: select that server and open its Overview |
| `r` | force an immediate refresh |
| `p` | pause / resume polling (freezes the view) |

### Views

**Fleet** *(multi-server only)* — one row per server: state, decode/prefill
TPS, session and queue counts, KV pressure, Metal memory, uptime.

![Fleet](docs/screenshot-fleet.svg)

**Overview** *(screenshot above)* — DECODE and PREFILL tiles with live rate,
engine average and sparkline; latency tile (TTFT/ITL p50+p95, draft
acceptance); compact tiles for sessions, queue lanes, KV used, Metal,
prefix-cache hit rate and request totals. The header line names the selected
server, its uptime, pid, thermal and memory pressure.

**Sessions** — the live request table described above. The cursor survives
refreshes, so you can scroll while data streams.

![Sessions](docs/screenshot-sessions.svg)

**Memory** — Metal/GPU, KV pool (with active/cache bars), state cache, SSD
cache tier, weights residency and governor headroom.

![Memory](docs/screenshot-memory.svg)

## How it works

`splashmon` reads exactly one endpoint per server per tick:
[`GET /status`](https://github.com/incoai/splash/blob/main/runtime/engine/Status.cpp),
which Splash renders from its engine snapshot — scheduler phases, KV page
pool, Metal allocations, throughput counters, latency histograms and the list
of active requests. Authentication uses the same bearer key as the API
(`--api-key` / `SPLASH_API_KEY`); a 401 is surfaced as *unauthorized* rather
than a crash, and an unreachable server is shown as offline with its last
known values greyed out until it comes back.

Live TPS is `Δ(decode_output_tokens) / Δt` between consecutive polls; if the
server restarts (counters go backwards) the baseline resets instead of
reporting a nonsense rate.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest            # tests: parser, history math, HTTP source, demo feed, UI pilot, web dashboard, SQLite store, history command
```

Layout:

```
src/splashmon/
  types.py    /status JSON -> typed snapshots (defensive parsing)
  client.py   async httpx poller + URL handling
  demo.py     simulated servers emitting real-shaped payloads
  history.py  sparkline buffers + client-side rate derivation
  db.py       local SQLite time series: raw samples + hourly rollups
  report.py   `splashmon history` aggregates and CSV export
  web.py      optional single-page web dashboard (--web), stdlib-only
  cli.py      argparse entry point
  ui/         Textual app: app, overview, sessions, memory, fleet, widgets
```

The demo feed builds raw `/status`-shaped dictionaries and passes them through
the production parser, so demo mode exercises the same code path as live
monitoring.

## Roadmap / limitations

- UNIX-socket servers (`unix:…`) not supported yet.
- No per-conversation grouping yet — Splash exposes requests, not chat
  sessions, over HTTP; ids are shown as-is.
- Long-lived history lives in the local SQLite db (`splashmon history`);
  in-TUI long-range charts and a Prometheus `/metrics` scrape are still planned.
- No alerting/thresholds yet.
