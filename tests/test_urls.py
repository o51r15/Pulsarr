import pytest

from app.core import urls


@pytest.mark.parametrize("raw, expected", [
    ("udp://tracker.example.org:6969/announce", "udp://tracker.example.org:6969/announce"),
    ("  UDP://Tracker.Example.ORG:6969/announce\r", "udp://tracker.example.org:6969/announce"),
    ("http://tracker.example.org/announce", "http://tracker.example.org/announce"),
    ("https://t.example.org:443/announce?key=1", "https://t.example.org:443/announce?key=1"),
    ("wss://t.example.org:443/", "wss://t.example.org:443/"),
    ('http://t.example.org:80/announce",', "http://t.example.org:80/announce"),
    ("http://1.2.3.4:8080/announce", "http://1.2.3.4:8080/announce"),
])
def test_valid_urls_are_normalized(raw, expected):
    assert urls.normalize(raw) == expected


@pytest.mark.parametrize("raw", [
    "udp://h.example:99999/announce",      # port out of range — used to crash the whole run
    "udp://h.example:abc/announce",
    "http://h.example:80:81/a",
    "udp://h.example:6969announce",
    "http://a]b.example:80/announce",
    "http://user@[::1/x",
    "udp://:6969/announce",
    "udp://h.example/announce",            # UDP needs a port
    "udp://h.example:0/announce",
    "ftp://h.example:21/x",
    "http://user:pw@h.example/announce",
    "http://h.example/');alert(1);//",     # quote: never reaches the GUI
    "http://h.example/<script>",
    "http://h..example/announce",
    "http://-bad.example/announce",
    "not a url",
    "",
    "http://" + "a" * 600 + ".example/announce",
])
def test_invalid_urls_are_dropped(raw):
    assert urls.classify(raw) == (None, urls.INVALID)


@pytest.mark.parametrize("raw", ["udp://[2001:db8::1]:6969/announce", "http://[::1]/announce"])
def test_ipv6_is_reported_separately(raw):
    assert urls.classify(raw) == (None, urls.IPV6)


def test_normalize_many_counts():
    valid, ipv6, invalid = urls.normalize_many([
        "udp://a.example:1/announce", "UDP://A.example:1/announce",
        "udp://[::1]:1/announce", "udp://b.example:99999/announce", None,
    ])
    assert valid == {"udp://a.example:1/announce"}
    assert (ipv6, invalid) == (1, 2)


def test_repo_blacklist_files_are_not_tracker_lists():
    from app.core.collect import _is_tracker_list_path
    assert _is_tracker_list_path("trackers_best.txt") and _is_tracker_list_path("lists/All.TXT")
    assert not _is_tracker_list_path("blacklist.txt") and not _is_tracker_list_path("README.md")
