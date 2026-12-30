"""Getting a Teams recording from a SharePoint link, with or without a password.

The sharing page is opened the way a browser does it (the password is sent to the same form), and then the
recording is read from the same stream the web player uses. Sound and picture are separate there, so an analysis only
downloads the sound (about 27 MB per hour).
"""
from __future__ import annotations

import html
import http.client
import http.cookiejar
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import UserError
from .config import TMP_DIR

AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
         "Chrome/140.0.0.0 Safari/537.36")
CONNECTIONS = 8          # more is not faster, and the server starts refusing
TRIES = 5
NS = {"m": "urn:mpeg:DASH:schema:MPD:2011"}


def is_sharepoint(url: str) -> bool:
    p = urllib.parse.urlparse(url)
    return p.scheme == "https" and (p.hostname or "").endswith(".sharepoint.com")


def is_player_address(url: str) -> bool:
    """The address of an already opened recording, copied from the browser's address bar. It doesn't contain the
    sharing code, so SharePoint asks for an account instead of the password."""
    p = urllib.parse.urlparse(url)
    return is_sharepoint(url) and not re.match(r"/:\w:/", p.path) and "share=" not in p.query


def _open_page(url: str, password: str) -> str:
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    opener.addheaders = [("User-Agent", AGENT)]

    def load(address, data=None):
        try:
            with opener.open(address, data, timeout=60) as r:
                return r.url, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 404, 410):
                raise UserError("SharePoint nie udostępnia tego nagrania (link wygasł, został usunięty albo wymaga "
                                "zalogowania). Sprawdź link w arkuszu.") from e
            raise

    address, page = load(url)
    if 'name="txtPassword"' not in page:
        return page
    if not password:
        raise UserError("To nagranie jest chronione hasłem. Wpisz hasło obok linku.")
    fields = {}
    for tag in re.findall(r'<input type="hidden"[^>]*>', page):
        name, value = re.search(r'name="([^"]*)"', tag), re.search(r'value="([^"]*)"', tag)
        if name:
            fields[name[1]] = html.unescape(value[1]) if value else ""
    fields.update(__EVENTTARGET="btnSubmitPassword", txtPassword=password)
    action = re.search(r'<form[^>]*action="([^"]*)"', page)
    target = urllib.parse.urljoin(address, html.unescape(action[1])) if action else address
    if not is_sharepoint(target):
        raise UserError("SharePoint nie pokazał nagrania. Sprawdź, czy link otwiera się w przeglądarce.")
    _, page = load(target, urllib.parse.urlencode(fields).encode())
    if 'name="txtPassword"' in page:
        raise UserError("Hasło do nagrania jest nieprawidłowe. Sprawdź hasło w arkuszu.")
    return page


def _parts(page: str, kinds: tuple[str, ...]) -> tuple[str, list[list[str]]]:
    """The recording's file name and, for each kind of track (audio, video), the addresses of its parts in order."""
    m = re.search(r"g_fileInfo\s*=\s*(?=\{)", page)
    file = json.JSONDecoder().raw_decode(page, m.end())[0] if m else {}
    if not file.get(".transformUrl"):
        raise UserError("SharePoint nie pokazał nagrania. Sprawdź, czy link otwiera się w przeglądarce.")
    p = urllib.parse.urlparse(file[".transformUrl"])
    q = dict(urllib.parse.parse_qsl(p.query))
    q.update(cTag=file.get(".ctag", ""), action="Access", part="index", format="dash", useScf="True",
             pretranscode="0", transcodeahead="0")
    address = urllib.parse.urlunparse(p._replace(path="/transform/videomanifest", query=urllib.parse.urlencode(q)))
    with urllib.request.urlopen(urllib.request.Request(address, headers={"User-Agent": AGENT}), timeout=60) as r:
        root = ET.fromstring(r.read())
    base = root.findtext("m:BaseURL", "", NS)
    tracks = []
    for kind in kinds:
        track = next((a for a in root.iterfind(".//m:AdaptationSet", NS) if a.get("contentType") == kind), None)
        if track is None:
            raise UserError("Nagranie nie zawiera ścieżki dźwiękowej." if kind == "audio" else "Nagranie nie zawiera obrazu.")
        tracks.append(_track_parts(base, track))
    return file.get("name", ""), tracks


def _track_parts(base: str, track: ET.Element) -> list[str]:
    # "...copy" is the original, not converted by the server
    quality = max(track.iterfind("m:Representation", NS),
                  key=lambda r: (r.get("id", "").endswith("copy"), int(r.get("bandwidth", 0)))).get("id")
    template = track.find("m:SegmentTemplate", NS)
    times, t = [], 0
    for s in template.iterfind(".//m:S", NS):
        t = int(s.get("t", t))
        for _ in range(int(s.get("r", 0)) + 1):
            times.append(t)
            t += int(s.get("d"))
    first, media = (base + template.get(k).replace("$RepresentationID$", quality) for k in ("initialization", "media"))
    return [first] + [media.replace("$Time$", str(t)) for t in times]


def download_tracks(url: str, password: str, kinds: tuple[str, ...], progress, cancel,
                    info: dict | None = None) -> list[Path]:
    """One temporary file per kind of track ("audio", "video"), in the same order."""
    name, tracks = _parts(_open_page(url, password), kinds)
    if info is not None:
        info["filename"] = name
    local = threading.local()          # one open connection per thread: much faster than a new one per part
    failed = threading.Event()

    def fetch(address: str) -> bytes:
        p = urllib.parse.urlsplit(address)
        for attempt in range(TRIES):
            if cancel():
                raise UserError("Analiza przerwana.")
            if failed.is_set():
                raise ConnectionError("przerwane")
            try:
                if getattr(local, "connection", None) is None:
                    local.connection = http.client.HTTPSConnection(p.netloc, timeout=30)
                local.connection.request("GET", f"{p.path}?{p.query}", headers={"User-Agent": AGENT})
                r = local.connection.getresponse()
                data = r.read()
                if r.status == 200:
                    return data
                error = f"HTTP {r.status}"
            except (OSError, http.client.HTTPException) as e:
                error = type(e).__name__
                local.connection = None
            time.sleep(1 + 2 * attempt)
        failed.set()
        raise ConnectionError(error)

    paths: list[Path] = []
    total = sum(len(parts) for parts in tracks)
    try:
        with ThreadPoolExecutor(CONNECTIONS) as pool:
            try:
                got = done = 0
                for parts in tracks:
                    fd, tmp = tempfile.mkstemp(suffix=".mp4", dir=TMP_DIR)
                    paths.append(Path(tmp))
                    with os.fdopen(fd, "wb") as out:
                        for i in range(0, len(parts), 64):      # in batches, so a slow disk can't fill the memory
                            for data in pool.map(fetch, parts[i:i + 64]):
                                out.write(data)
                                got += len(data)
                                done += 1
                                progress(done / total, f"Pobieranie nagrania… {got / 1e6:.0f} MB")
            except BaseException:
                failed.set()           # the other threads stop at once
                raise
        return paths
    except BaseException:
        for path in paths:
            path.unlink(missing_ok=True)
        raise
