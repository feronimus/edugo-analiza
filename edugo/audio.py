"""Getting the recording: SharePoint or Dropbox link -> temporary file -> 16 kHz mono audio."""
from __future__ import annotations

import heapq
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np

from . import UserError, sharepoint
from .config import TMP_DIR

SR = 16000
DROPBOX_HOSTS = ("dropbox.com", "www.dropbox.com", "dl.dropboxusercontent.com", "dl.dropbox.com")


def split_link(text: str) -> tuple[str, str]:
    """"link - password" (also "link password" or "link hasło: password") -> (link, password)."""
    m = re.match(r"\s*(\S+)\s*(.*)", text, re.S)
    if not m:
        return "", ""
    password = re.sub(r"^[-–—:|,;\s]+", "", m[2])
    password = re.sub(r"^(hasło|haslo|password)\s*[:=-]?\s*", "", password, flags=re.I)
    return m[1], password.strip()


def dropbox_direct_url(url: str) -> str:
    """A Dropbox share link with dl=1, which returns the file itself instead of the preview page."""
    url = url.strip()
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not any(p.netloc == h or p.netloc.endswith("." + h) for h in DROPBOX_HOSTS):
        raise UserError("To nie jest link do nagrania. Wklej link z SharePointa (sharepoint.com/…) albo z Dropboxa (dropbox.com/…).")
    q = urllib.parse.parse_qs(p.query, keep_blank_values=True)
    q["dl"] = ["1"]
    return urllib.parse.urlunparse(p._replace(query=urllib.parse.urlencode(q, doseq=True)))


def download(url: str, progress=lambda frac, msg: None, cancel=lambda: False, info: dict | None = None,
             password: str = "") -> Path:
    """Download the recording for an analysis (from SharePoint only its sound).
    The file's own name (the Teams title, with Polish letters) is put in info["filename"] when given."""
    return _download(url, ("audio",), progress, cancel, info, password)[0]


def download_video(url: str, progress=lambda frac, msg: None, cancel=lambda: False, info: dict | None = None,
                   password: str = "") -> Path:
    """Download the whole recording, picture and sound, in its original quality."""
    files = _download(url, ("video", "audio"), progress, cancel, info, password)
    if len(files) == 1:
        return files[0]
    try:
        return _join(*files)
    finally:
        for f in files:
            f.unlink(missing_ok=True)


def _download(url: str, kinds: tuple[str, ...], progress, cancel, info: dict | None,
              password: str = "") -> list[Path]:
    """Trying up to 3 times when the connection drops. SharePoint gives one file per kind of track, Dropbox one file
    with everything."""
    url, pasted = split_link(url)
    password = password or pasted
    if sharepoint.is_sharepoint(url):
        def once():
            return sharepoint.download_tracks(url, password, kinds, progress, cancel, info)
    else:
        direct = dropbox_direct_url(url)

        def once():
            return [_download_once(direct, progress, cancel, info)]
    if shutil.disk_usage(TMP_DIR).free < 1.5e9:
        raise UserError("Za mało wolnego miejsca na dysku (potrzeba ok. 1,5 GB). Zwolnij miejsce i spróbuj ponownie.")
    last_error = None
    for attempt in range(3):
        try:
            return once()
        except UserError:
            raise
        except Exception as e:
            last_error = e
            for _ in range(5 * (attempt + 1)):
                if cancel():
                    raise UserError("Analiza przerwana.")
                time.sleep(1)
            progress(0.0, f"Problem z połączeniem – ponawiam pobieranie ({attempt + 2}/3)…")
    raise UserError(f"Nie udało się pobrać nagrania – sprawdź połączenie z internetem i link ({last_error}).")


def _file_name(content_disposition: str) -> str:
    m = re.search(r"filename\*=UTF-8''([^;]+)", content_disposition or "")
    if m:
        return urllib.parse.unquote(m.group(1))
    m = re.search(r'filename="([^"]+)"', content_disposition or "")
    return m.group(1) if m else ""


def _download_once(url: str, progress, cancel, info: dict | None = None) -> Path:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 eduGO-analiza"})
    fd, name = tempfile.mkstemp(suffix=".mp4", dir=TMP_DIR)
    os.close(fd)
    path = Path(name)
    try:
        try:
            response = urllib.request.urlopen(req, timeout=60)
        except urllib.error.HTTPError as e:
            if e.code in (400, 403, 404, 410):
                raise UserError("Dropbox nie udostępnia tego pliku (link wygasł, został usunięty albo nie jest "
                                "publiczny). Sprawdź link w arkuszu.") from e
            raise
        with response as resp, open(path, "wb") as out:
            if "text/html" in resp.headers.get("Content-Type", ""):
                raise UserError("Dropbox zwrócił stronę zamiast pliku. Sprawdź, czy plik jest udostępniony "
                                "„każdemu, kto ma link”.")
            if info is not None:
                info["filename"] = _file_name(resp.headers.get("Content-Disposition", ""))
            total = int(resp.headers.get("Content-Length") or 0)
            got = 0
            while chunk := resp.read(1 << 20):
                if cancel():
                    raise UserError("Analiza przerwana.")
                out.write(chunk)
                got += len(chunk)
                msg = f"Pobieranie nagrania… {got / 1e6:.0f} MB" + (f" z {total / 1e6:.0f} MB" if total else "")
                progress(got / total if total else 0.0, msg)
        if path.stat().st_size < 10_000:
            raise UserError("Pobrany plik jest pusty lub uszkodzony.")
        return path
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _join(video: Path, sound: Path) -> Path:
    """Picture and sound in one .mp4 file, unchanged (no re-encoding)."""
    import av
    fd, tmp = tempfile.mkstemp(suffix=".mp4", dir=TMP_DIR)
    os.close(fd)
    try:
        with av.open(str(video)) as v, av.open(str(sound)) as a, av.open(tmp, "w", format="mp4") as out:
            def packets(source, stream):
                copy = out.add_stream_from_template(stream)

                def read():
                    for packet in source.demux(stream):
                        if packet.dts is not None:
                            yield float(packet.dts * packet.time_base), copy, packet
                return read()
            both = [packets(v, v.streams.video[0]), packets(a, a.streams.audio[0])]
            for _, copy, packet in heapq.merge(*both, key=lambda x: x[0]):
                packet.stream = copy
                out.mux(packet)
        return Path(tmp)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def extract_sound(path: str | Path) -> Path:
    """The sound of a recording, unchanged (no re-encoding), as a temporary .m4a file."""
    import av
    fd, tmp = tempfile.mkstemp(suffix=".m4a", dir=TMP_DIR)
    os.close(fd)
    target = Path(tmp)
    try:
        with av.open(str(path)) as src:
            if not src.streams.audio:
                raise UserError("Nagranie nie zawiera ścieżki dźwiękowej.")
            sound = src.streams.audio[0]
            with av.open(tmp, "w", format="mp4") as out:
                copy = out.add_stream_from_template(sound)
                for packet in src.demux(sound):
                    if packet.dts is not None:
                        packet.stream = copy
                        out.mux(packet)
        return target
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def load_audio(path: str | Path) -> np.ndarray:
    """Decode any audio or video file to 16 kHz mono float32 (PyAV bundles its own FFmpeg)."""
    import av
    try:
        container = av.open(str(path))
    except Exception as e:
        raise UserError("Nie da się odczytać pliku nagrania (nieobsługiwany format lub plik uszkodzony).") from e
    with container:
        if not container.streams.audio:
            raise UserError("Nagranie nie zawiera ścieżki dźwiękowej.")
        resampler = av.AudioResampler(format="flt", layout="mono", rate=SR)
        parts = []
        for frame in container.decode(container.streams.audio[0]):
            parts.extend(f.to_ndarray().reshape(-1) for f in resampler.resample(frame))
        parts.extend(f.to_ndarray().reshape(-1) for f in resampler.resample(None))
    if not parts:
        raise UserError("Ścieżka dźwiękowa jest pusta.")
    return np.concatenate(parts).astype(np.float32)
