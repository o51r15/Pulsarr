# Security

## Reporting a problem

Found a way to get into Pulsarr, or to make it do or show something it shouldn't? Please [report it privately](https://github.com/o51r15/Pulsarr/security/advisories/new) instead of opening an issue. Only the maintainer can read it there.

It helps to include:

- the version (`/api/ping` shows it) and how you run Pulsarr: direct, with `VPN_CONTAINER`, or through a proxy
- what someone could do with it
- the steps to make it happen

Leave out passwords, tokens and your own IP addresses. If the problem isn't sensitive, a [normal issue](https://github.com/o51r15/Pulsarr/issues/new/choose) is fine.

Pulsarr is a hobby project by one person. Reports are read and taken seriously, but there is no guaranteed answer time and no bug bounty. Once a fix is out, the problem is described in the release notes, with credit to you if you want it.

A problem in qBittorrent, Gluetun, Docker or another program that Pulsarr works with belongs with that project. Do report it here too if Pulsarr uses it in an unsafe way.

## Supported versions

Only the [latest release](https://github.com/o51r15/Pulsarr/releases/latest) gets fixes. There are no fixes for older versions, so update first and check whether the problem is still there.

## Running it safely

Pulsarr is made for your own network.

- **Don't open its port to the internet.** To reach it from outside, use a VPN, or a reverse proxy with HTTPS and its own sign-in. Pulsarr itself speaks plain HTTP.
- **Set `PULSARR_API_KEY` if other people share your network.** Without it, anyone who can open the page can start runs, change sources and change what is sent to qBittorrent.
- **The Docker socket is powerful.** With `/var/run/docker.sock` mounted, whoever controls Pulsarr can start containers on the host. It is only needed when you use `VPN_CONTAINER`; leave the mount out otherwise.
- **Check the VPN panel.** With `VPN_CONTAINER` set, Pulsarr compares the VPN's public address with its own before every run and refuses to run if it cannot prove they differ. The Config tab shows the last result.
- **Keep the data folder private.** `config.json` can hold a proxy address with its password.
- **Only add sources you trust.** Pulsarr validates every tracker address it reads, but a source decides which trackers get tested.
- **Read a run log before you post it.** In VPN mode it contains your home IP address and your VPN's.
