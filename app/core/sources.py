"""
sources.py — Tracker source management (GitHub repos, website scrapes, manual entries)
and discovery candidates.

Stored in the database. Each operation changes only its own rows, so adding a
repo in the GUI while a discovery run is in progress cannot be overwritten by
that run (and vice versa). Raw list URLs live in AppConfig.tracker_urls.
"""

from __future__ import annotations

import secrets

from pydantic import BaseModel, Field

from .. import db


class GithubRepo(BaseModel):
    id: str = Field(default_factory=lambda: secrets.token_hex(4))
    url: str
    label: str = ""


class WebsiteScrape(BaseModel):
    id: str = Field(default_factory=lambda: secrets.token_hex(4))
    url: str
    label: str = ""


class DiscoveryCandidate(BaseModel):
    url:             str
    raw_url:         str = ""
    source_type:     str            # "raw_list" | "github_repo" | "website_scrape"
    label:           str = ""
    stars:           int | None = None
    last_commit:     str | None = None
    discovered_date: str = ""


class DiscoveryState(BaseModel):
    last_github_run:        str | None = None
    minimum_interval_days:  int = 7
    candidates:             list[DiscoveryCandidate] = []
    dismissed:              list[str] = []


class TrackerSources(BaseModel):
    github_repos:    list[GithubRepo]      = []
    website_scrape:  list[WebsiteScrape]   = []
    manual:          list[str]             = []
    discovery:       DiscoveryState        = DiscoveryState()


def load_sources() -> TrackerSources:
    src = db.query("SELECT id, kind, url, label FROM sources ORDER BY pos, rowid")
    return TrackerSources(
        github_repos=[GithubRepo(id=r["id"], url=r["url"], label=r["label"]) for r in src if r["kind"] == "github_repo"],
        website_scrape=[WebsiteScrape(id=r["id"], url=r["url"], label=r["label"]) for r in src if r["kind"] == "website_scrape"],
        manual=[r["url"] for r in db.query("SELECT url FROM manual_trackers ORDER BY pos, rowid")],
        discovery=DiscoveryState(
            last_github_run=db.get_meta("last_github_run"),
            minimum_interval_days=int(db.get_meta("minimum_interval_days", "7") or 7),
            candidates=[
                DiscoveryCandidate(**dict(r))
                for r in db.query(
                    "SELECT url, raw_url, source_type, label, stars, last_commit, discovered_date "
                    "FROM candidates ORDER BY rowid"
                )
            ],
            dismissed=[r["url"] for r in db.query("SELECT url FROM dismissed ORDER BY rowid")],
        ),
    )


def _add_source(kind: str, url: str, label: str) -> None:
    with db.tx() as c:
        c.execute(
            "INSERT OR IGNORE INTO sources(id, kind, url, label) VALUES(?, ?, ?, ?)",
            (secrets.token_hex(4), kind, url, label or url),
        )


def _remove_source(kind: str, source_id: str) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM sources WHERE kind = ? AND id = ?", (kind, source_id))


def add_github_repo(url: str, label: str = "") -> TrackerSources:
    _add_source("github_repo", url, label)
    return load_sources()


def remove_github_repo(repo_id: str) -> TrackerSources:
    _remove_source("github_repo", repo_id)
    return load_sources()


def add_website_scrape(url: str, label: str = "") -> TrackerSources:
    _add_source("website_scrape", url, label)
    return load_sources()


def remove_website_scrape(scrape_id: str) -> TrackerSources:
    _remove_source("website_scrape", scrape_id)
    return load_sources()


def set_manual(trackers: list[str]) -> TrackerSources:
    cleaned = list(dict.fromkeys(t.strip() for t in trackers if isinstance(t, str) and t.strip()))
    with db.tx() as c:
        c.execute("DELETE FROM manual_trackers")
        c.executemany(
            "INSERT INTO manual_trackers(url, pos) VALUES(?, ?)",
            [(u, i) for i, u in enumerate(cleaned)],
        )
    return load_sources()


# ---------------------------------------------------------------------------
# Discovery candidate management
# ---------------------------------------------------------------------------

def known_source_urls(sources: TrackerSources, tracker_urls: list[str]) -> set[str]:
    """All URLs already configured as sources, across every source type."""
    known = set(tracker_urls)
    known.update(r.url for r in sources.github_repos)
    known.update(s.url for s in sources.website_scrape)
    return known


def add_candidate(candidate: DiscoveryCandidate) -> bool:
    """Adds a pending candidate. Returns False if it was already pending or dismissed."""
    with db.tx() as c:
        if c.execute("SELECT 1 FROM dismissed WHERE url = ?", (candidate.url,)).fetchone():
            return False
        cur = c.execute(
            "INSERT OR IGNORE INTO candidates(url, raw_url, source_type, label, stars, last_commit, discovered_date) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (candidate.url, candidate.raw_url, candidate.source_type, candidate.label,
             candidate.stars, candidate.last_commit, candidate.discovered_date),
        )
        return cur.rowcount > 0


def remove_candidate(url: str) -> TrackerSources:
    with db.tx() as c:
        c.execute("DELETE FROM candidates WHERE url = ?", (url,))
    return load_sources()


def approve_candidate(candidate: DiscoveryCandidate) -> TrackerSources:
    """
    Moves a candidate from the pending list into the matching source type.
    raw_list candidates go into AppConfig.tracker_urls instead; the router
    handles that and then calls remove_candidate().
    """
    with db.tx() as c:
        if candidate.source_type in ("github_repo", "website_scrape"):
            c.execute(
                "INSERT OR IGNORE INTO sources(id, kind, url, label) VALUES(?, ?, ?, ?)",
                (secrets.token_hex(4), candidate.source_type, candidate.url, candidate.label or candidate.url),
            )
        c.execute("DELETE FROM candidates WHERE url = ?", (candidate.url,))
    return load_sources()


def dismiss_candidate(url: str) -> TrackerSources:
    with db.tx() as c:
        c.execute("INSERT OR IGNORE INTO dismissed(url) VALUES(?)", (url,))
        c.execute("DELETE FROM candidates WHERE url = ?", (url,))
    return load_sources()


def clear_dismissed() -> TrackerSources:
    with db.tx() as c:
        c.execute("DELETE FROM dismissed")
    return load_sources()


def set_last_github_run(iso_ts: str) -> None:
    db.set_meta("last_github_run", iso_ts)
