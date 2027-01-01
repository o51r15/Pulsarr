# Pulsarr

Keeps qBittorrent supplied with a short list of the **best** public trackers: the ones that actually have peers for your torrents, stay up, and answer quickly. Runs on a schedule or on demand.

Adding every tracker you can find to a torrent slows the client down. Pulsarr collects candidates from many sources, tests each one, scores them, and sets only the top few in qBittorrent.

---

## Quick Start

**1. Create a `docker-compose.yml`:**

```yaml
services:
  pulsarr:
    image: ghcr.io/o51r15/pulsarr:latest
    container_name: pulsarr
    restart: unless-stopped
    ports:
      - "7374:7374"
    volumes:
      - ./data:/app/data
      - /var/run/docker.sock:/var/run/docker.sock
    environment:
      - QBT_URL=http://192.168.1.x:8080
      - QBT_USER=admin
      - QBT_PASS=yourpassword
```

**2. Start it:** `docker compose up -d`

**3. Open the GUI:** `http://<your-host-ip>:7374` and hit **Run Now** on the Execution tab.

---

## VPN Setup (optional)

If qBittorrent runs behind a VPN container such as Gluetun, add one variable:

```yaml
environment:
  - VPN_CONTAINER=gluetun      # name of your running VPN container
```

Pulsarr itself stays on the normal Docker network and reaches qBittorrent by its LAN address. What changes:

- **Every connection to a tracker** (DNS lookup, probe, scrape) is made from a short-lived container started inside the VPN container's network namespace. Nothing tracker-bound leaves from Pulsarr's own network.
- **Before every run**, the public IP seen from inside the VPN container is compared with Pulsarr's own public IP. The run proceeds only when both are known and they differ. If the VPN container is unreachable, has no connectivity, or shows the same address as the host, the run is refused before any tracker is contacted. Both addresses are shown on the Config tab.

Source lists (GitHub, list URLs, scraped pages) and qBittorrent are not trackers and are reached directly.

> The Docker socket mount (`/var/run/docker.sock`) is what lets Pulsarr start those worker containers. It is only needed in VPN mode. Anyone who can reach Pulsarr's port can drive it, so keep the port on your LAN and consider setting `PULSARR_API_KEY`.

---

## What "best" means

Each run, every candidate tracker gets one probe:

1. **Is it alive, and how fast?** A real protocol exchange, timed. HTTP trackers must answer with a tracker response; a web page or an error code is "down".
2. **Is it open?** Many listed trackers only serve torrents they already know. Pulsarr sends a harmless "stopped" announce for a random torrent to find out.
3. **Does it have your torrents?** Pulsarr asks the tracker (a *scrape*) how many seeders it has for a sample of torrents.

The live trackers are then scored 0-100:

| Component | Weight | Meaning |
|---|---|---|
| Coverage | 35 | Share of the sampled torrents this tracker has seeders for, relative to the best tracker |
| Stability | 25 | Recent uptime (newest results count most), less a penalty for flapping |
| qBittorrent feedback | 15 | Share of your active torrents on which qBittorrent reports this tracker as working |
| Latency | 10 | Reply time |
| Reputation | 10 | How many of your source lists carry it |
| Protocol | 5 | UDP is lighter for both sides (optional) |

A component with no data for a tracker is left out and the rest are rescaled, so a new tracker is not punished for having no history with you. The exception is coverage: a tracker that will not answer scrapes is assumed to be half as good as the typical tracker, so it cannot outrank one that is proven to carry your torrents.

Selection then takes the top trackers, subject to:

- blacklisted hosts are excluded (ngosang's public blacklist by default);
- closed trackers that have none of your torrents are excluded;
- your minimum score and maximum latency, if set;
- **diversity**: one tracker per operator (same /24 network or same base domain) before a second from the same operator, so twenty slots are twenty different servers;
- if fewer than *Keep Current List Below* qualify (for example on a bad network night), qBittorrent's existing list is left alone.

### The coverage sample

By default the sample is up to 60 of your **public** torrents in qBittorrent (unfinished ones first). Private torrents are never included. In VPN mode the hashes are only ever sent through the VPN. On the Config tab you can instead supply your own list of hashes or magnet links, or turn coverage off.

---

## What gets changed in qBittorrent

- The **"Automatically add these trackers to new downloads"** list is replaced with the selected trackers. Torrents added afterwards get them.
- **Existing torrents** (Config tab, *Existing Torrents*): by default the selected trackers are also added to public torrents that are *stalled* (downloading with no peers). You can widen that to all public torrents or turn it off.
- **Private torrents are never modified.** A torrent is only touched when qBittorrent explicitly reports it as not private.

Pulsarr only adds trackers to existing torrents; it does not remove any.

---

## Environment Variables

| Variable | Required | Description |
|---|---|---|
| `QBT_URL` | Yes | qBittorrent Web UI URL, e.g. `http://192.168.1.x:8080` |
| `QBT_USER` | Yes | qBittorrent username |
| `QBT_PASS` | Yes | qBittorrent password |
| `VPN_CONTAINER` | No | Name of your VPN container (e.g. `gluetun`). Routes all tracker traffic through it. |
| `TZ` | No | Time zone for schedules, e.g. `America/New_York`. Defaults to UTC. |
| `PULSARR_API_KEY` | No | When set, the GUI and API require this key (`X-Api-Key` header, or entered once in the browser). |
| `PULSARR_IMAGE` | No | Image used for the worker containers in VPN mode. Defaults to the image Pulsarr itself is running. |
| `GITHUB_TOKEN` | No | GitHub personal access token. Raises the API rate limit for source discovery. |
| `NTFY_URL` | No | Full ntfy topic URL, e.g. `https://ntfy.sh/my-topic`. |
| `NTFY_TOKEN` | No | Access token for a protected ntfy topic. |
| `PUSHOVER_USER` / `PUSHOVER_TOKEN` | No | Pushover credentials. |
| `WEBHOOK_URL` | No | A URL to POST a JSON payload to on run completion. |
| `OLLAMA_URL` / `OLLAMA_MODEL` | No | An Ollama instance and model, e.g. `http://192.168.1.x:11434` and `gemma4:latest`. Adds a model's opinion when you preview a new source in Discovery. Not used for tracker scoring. |

Everything else (limits, coverage, sources, notification toggles, proxy) is set on the Config tab and stored in the data volume.

---

## Tabs

| Tab | What it does |
|---|---|
| **Execution** | Run Now / Abort, live log, run history |
| **Config** | Connection mode and VPN status, injection rules, environment status |
| **Sources** | Tracker source lists (URLs, GitHub repos, website scrapes, manual entries) |
| **Stats** | Per-tracker score, coverage, uptime, latency; which trackers are injected and why others are not |
| **Discovery** | Find new tracker sources, preview their quality, approve or dismiss |
| **Scheduler** | Automatic runs (daily, weekly, hourly, or a fixed interval) |

Only one run happens at a time. A run that came due while Pulsarr was stopped fires once when it starts again.

---

## Connection Modes

| Mode | How to use | UDP trackers |
|---|---|---|
| **Direct** | Default | Probed |
| **VPN container** | Set `VPN_CONTAINER` | Probed, through the VPN |
| **SOCKS5 / HTTP proxy** | Config tab | Skipped (proxies cannot carry UDP); nothing is resolved or connected outside the proxy |

---

## Data and Persistence

```
data/
├── config.json               Settings (editable from the GUI)
├── pulsarr.db                Sources, schedules, run log, per-tracker history, sleep state, scores
└── tracker-source-cache.json GitHub SHA cache (avoids redundant API calls)
```

Back this directory up to keep your sources and history.

**Upgrading from 2.x:** on first start the old JSON files (`tracker-sources.json`, `schedules.json`, `tracker-history.json`, `tracker-sleep.json`, `tracker-scores.json`) are imported into `pulsarr.db` and renamed to `*.imported`. Nothing is deleted. Schedule times were UTC in 2.x; they now follow `TZ` (still UTC if you do not set it).

---

## Development

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest
PULSARR_DATA_DIR=./data uvicorn app.main:app --port 7374
```
