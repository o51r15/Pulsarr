<div align="center">

<img src="docs/logo.svg" alt="Pulsarr" width="420">

</div>

A self-hosted tracker manager for qBittorrent: it collects public BitTorrent trackers from many lists, tests every one, works out which are best for the torrents you actually have, and keeps only those in qBittorrent.

Adding every tracker you can find makes a torrent client slower, not faster. Pulsarr gives qBittorrent a short list instead, and refreshes it on a schedule.

[![Latest release](https://img.shields.io/github/v/release/o51r15/Pulsarr?color=00d4ff)](https://github.com/o51r15/Pulsarr/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-00d4ff.svg)](LICENSE)
[![Tests](https://github.com/o51r15/Pulsarr/actions/workflows/test.yml/badge.svg)](https://github.com/o51r15/Pulsarr/actions/workflows/test.yml)

![Pulsarr's Stats page: the trackers injected into qBittorrent, with coverage, uptime, latency and score for each](docs/screenshots/stats.png)

## What it does

You point Pulsarr at qBittorrent and give it some tracker lists. On each run it reads the lists, drops the duplicates and the blacklisted ones, and sends every tracker that's left one probe: is it up, how fast does it answer, does it accept torrents it hasn't seen, and how many of *your* torrents does it have seeders for.

The trackers that come out on top are set as qBittorrent's "automatically add these trackers to new downloads" list. Torrents that are stuck with no peers can get them too.

It's built to keep that list right over time rather than to test once: trackers that keep failing are parked for a while, ones that go up and down lose points, and a run on a bad network night doesn't wipe out a good list.

## Features

- One probe per tracker that checks four things: alive, fast, open to new torrents, and carrying your torrents
- A 0 to 100 score for every live tracker, with the breakdown on the Stats page
- Diversity: twenty slots go to twenty different operators, not twenty names for one server
- Works with a VPN container such as Gluetun. Every connection to a tracker goes through it, and the VPN is checked before every run
- Or through a SOCKS5 or HTTP proxy, or directly
- Sources: plain list URLs, whole GitHub repos, web pages, and trackers you type in
- Discovery: finds new tracker lists and shows what's in them before you add one
- A public blacklist of bad trackers, used by default
- Adds trackers to stalled public torrents. One that stays stalled gets a deep scan and keeps only the trackers that have seeders for it. Private torrents are never touched
- Trackers that keep failing sleep for 48 hours, then 7 days, so runs stay short
- A scheduler: daily, weekly, hourly or every so many minutes. A run missed while Pulsarr was off happens when it starts again
- Notifications through ntfy, Pushover or a webhook
- An optional API key for the page and the API
- One small container and one SQLite file. No database server

## Screenshots

Sources are lists of trackers. Pulsarr reads plain list URLs, every list in a GitHub repo, and trackers it finds on a web page:

![The Sources page, with list URLs, GitHub repositories and website scrapes](docs/screenshots/sources.png)

## Install

You need [Docker](https://docs.docker.com/get-started/get-docker/) and a running qBittorrent with its Web UI turned on (Tools › Options › Web UI).

1. Make a new folder for Pulsarr.
2. Save [this file](https://raw.githubusercontent.com/o51r15/Pulsarr/HEAD/docker-compose.sample.yml) in it, with the name `docker-compose.yml`.
3. Make a text file called `.env` next to it, with qBittorrent's address and sign-in:

   ```
   QBT_URL=http://192.168.1.50:8080
   QBT_USER=admin
   QBT_PASS=yourpassword
   ```

   Use the address of the computer qBittorrent runs on, not `localhost`.

4. Open a terminal in that folder and run:

   ```bash
   docker compose up -d
   ```

5. Open **http://localhost:7374** in your browser. If Pulsarr runs on another computer, use that computer's address instead of `localhost`.

Press **Run Now** on the Execution tab. The first run takes under a minute, and the Stats tab then shows what was picked and why.

On a Linux server, steps 1 and 2 are:

```bash
mkdir pulsarr && cd pulsarr
curl -fsSL -o docker-compose.yml https://raw.githubusercontent.com/o51r15/Pulsarr/HEAD/docker-compose.sample.yml
```

### Using a VPN container

If qBittorrent runs behind a VPN container such as Gluetun, add one line to `.env`:

```
VPN_CONTAINER=gluetun
```

That's the name of the running VPN container. From then on every connection to a tracker is made from inside that container's network, and before every run Pulsarr compares the VPN's public address with its own. If it can't prove they're different, it doesn't run. [VPN Setup](https://github.com/o51r15/Pulsarr/wiki/VPN-Setup) on the wiki has the details.

`QBT_URL` stays the address qBittorrent has on your network. Pulsarr doesn't join the VPN itself.

### Other choices

More lines you can put in `.env`:

```
TZ=America/New_York
PORT=7374
PULSARR_API_KEY=pick-something-long
```

To keep Pulsarr from running as root, add the numbers of the user and group that should own its `data` folder (`id` in a terminal shows yours):

```
PUID=1000
PGID=1000
```

`TZ` is your [time zone](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones), so that a schedule for 03:00 means 3 in the morning where you are. Run `docker compose up -d` again afterwards.

### Updating

In the same folder:

```bash
docker compose pull
docker compose up -d
```

`latest` is the newest release. To stay on one release, put its number in the compose file instead, for example `ghcr.io/o51r15/pulsarr:3.1.1`. `dev` is the newest build of the code between releases, for testing.

Coming from version 2? Your sources, schedules and history are brought over the first time version 3 starts. [Upgrading from 2.x](https://github.com/o51r15/Pulsarr/wiki/Upgrading-from-2.x) has the details.

### If it doesn't start

`docker compose logs pulsarr` shows what's wrong. If something else already uses port 7374, set another `PORT`. If a run stops right away, its log on the Execution tab says why: most often it can't sign in to qBittorrent, or the VPN check didn't pass.

## How the best trackers are chosen

Every live tracker gets points for six things:

| What                 | Points | What it means                                                                        |
| -------------------- | ------ | ------------------------------------------------------------------------------------ |
| Coverage             | 35     | How many of a sample of your torrents it has seeders for, next to the best tracker   |
| Stability            | 25     | How reliably it has answered lately, less a penalty for going up and down            |
| qBittorrent feedback | 15     | On how many of your active torrents qBittorrent says it's working                    |
| Latency              | 10     | How fast it answers                                                                  |
| Reputation           | 10     | How many of your source lists carry it                                               |
| Protocol             | 5      | UDP is lighter for you and for the tracker                                           |

Then the list is filled from the top, skipping blacklisted trackers, trackers that refuse torrents they don't know, and second addresses of an operator that's already in. [How Scoring Works](https://github.com/o51r15/Pulsarr/wiki/How-Scoring-Works) explains each part, and the rules you can set.

## Configuration

Most settings are in the app, on the Config tab. The rest are environment variables, which go in `.env`. Only the first three are needed:

| Variable                           | Default | What it does                                                                                       |
| ---------------------------------- | ------- | -------------------------------------------------------------------------------------------------- |
| `QBT_URL`                          |         | qBittorrent's Web UI address, for example `http://192.168.1.50:8080`. Required                     |
| `QBT_USER`, `QBT_PASS`             |         | qBittorrent's username and password. Required                                                      |
| `VPN_CONTAINER`                    |         | The name of your VPN container. Sends all tracker traffic through it                               |
| `TZ`                               | `UTC`   | Your time zone, for schedules                                                                      |
| `PORT`                             | `7374`  | The port the page is on                                                                            |
| `PULSARR_API_KEY`                  |         | A key that the page and the API then ask for                                                       |
| `GITHUB_TOKEN`                     |         | A GitHub token. Lets Discovery and GitHub sources make more requests before GitHub slows them down |
| `NTFY_URL`, `NTFY_TOKEN`           |         | An ntfy topic address such as `https://ntfy.sh/my-topic`, and a token if the topic needs one       |
| `PUSHOVER_USER`, `PUSHOVER_TOKEN`  |         | Pushover's user key and application token                                                          |
| `WEBHOOK_URL`                      |         | An address that gets a JSON message when a run ends                                                |
| `OLLAMA_URL`, `OLLAMA_MODEL`       |         | An [Ollama](https://ollama.com) server and model, for a second opinion on new sources in Discovery |
| `PULSARR_IMAGE`                    |         | The image for the VPN-side helper container, if it shouldn't be the one Pulsarr runs                |

Leaving one empty is the same as leaving it out.

[Configuration](https://github.com/o51r15/Pulsarr/wiki/Configuration) on the wiki covers the settings in the app.

## What it changes in qBittorrent

- The list under Options › BitTorrent › **Automatically add these trackers to new downloads** is replaced with the chosen trackers.
- Public torrents that are stalled, meaning downloading with no progress, get the chosen trackers added. You can widen that to all public torrents or turn it off.
- A public torrent that has been stalled for longer than **Deep Scan After** (6 hours unless you change it) gets a deep scan: Pulsarr asks every live tracker about that torrent's own hash, and the torrent keeps only the trackers that report seeders for it. If no tracker has seeders, the torrent is left as it is.
- Private torrents are never changed, and they're never used in the coverage sample.

Pulsarr remembers which trackers it added to which torrent, and those are the only ones it ever removes. Trackers that came with a torrent, or that you added yourself, stay.

## Documentation

- **[Installation](https://github.com/o51r15/Pulsarr/wiki/Installation)** and **[VPN Setup](https://github.com/o51r15/Pulsarr/wiki/VPN-Setup)**
- **[How Scoring Works](https://github.com/o51r15/Pulsarr/wiki/How-Scoring-Works)**: the probe, the score and how the list is filled
- **[Configuration](https://github.com/o51r15/Pulsarr/wiki/Configuration)**: every setting on the Config tab
- **[Sources](https://github.com/o51r15/Pulsarr/wiki/Sources)** and **[Discovery](https://github.com/o51r15/Pulsarr/wiki/Discovery)**: where trackers come from
- **[FAQ](https://github.com/o51r15/Pulsarr/wiki/FAQ)**
- **[Roadmap](https://github.com/o51r15/Pulsarr/wiki/Roadmap)**: what's planned next, and known gaps

The [wiki](https://github.com/o51r15/Pulsarr/wiki) has the rest, including the scheduler, notifications, backups and the API.

## Requirements

- Docker with Docker Compose, on a 64-bit PC, server or NAS, or a 64-bit ARM board such as a Raspberry Pi 4 or 5
- qBittorrent with the Web UI on. Pulsarr is tested with qBittorrent 5.0. On a version that doesn't say whether a torrent is private, Pulsarr still sets the default tracker list, but leaves existing torrents alone and doesn't sample your library
- Very little memory: under 200 MB

## Help and bug reports

- Something broken, or an idea? [Open an issue](https://github.com/o51r15/Pulsarr/issues). The run log from the Execution tab helps a lot.
- A security problem? [Report it privately](SECURITY.md), not in an issue.
- A question? Ask in [Discussions](https://github.com/o51r15/Pulsarr/discussions). The [FAQ](https://github.com/o51r15/Pulsarr/wiki/FAQ) might have it already.

## Related projects

More tools for Plex, Sonarr, Radarr and home servers are on [projects.sickbot.org](https://projects.sickbot.org/).

## License

[MIT](LICENSE).
