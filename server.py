"""eduGO Analiza - the local web app.

    python server.py --open

Starts on this computer only (127.0.0.1), picks a free port and opens the browser. Starting it a second time just
opens the browser on the copy that is already running.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import uuid
import webbrowser
from pathlib import Path

from edugo import VERSION, UserError, config, diagnostics, downloads, feedback, history, updates
from edugo.analyzer import Analyzer
from edugo.audio import download, download_video, extract_sound, load_audio, split_link
from edugo.results import summarize
from edugo.sharepoint import is_player_address, is_sharepoint

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response

STATIC = Path(__file__).resolve().parent / "static"
PORT_FILE = config.DATA_DIR / "port.txt"
IDLE_MINUTES = float(os.environ.get("EDUGO_IDLE_MINUTES", "5"))    # free the models' memory after this long idle

analyzer = Analyzer()
jobs: dict[str, dict] = {}
queued: "queue.Queue[str]" = queue.Queue()
downloads_queued: "queue.Queue[str]" = queue.Queue()      # "only download" doesn't wait for the analyses
last_activity = time.time()
update_state = {"status": "idle", "message": ""}
app = FastAPI(title="eduGO Analiza", version=VERSION)


def _update(job, stage=None, frac=None, msg=None):
    if stage is not None:
        job["stage"] = stage
    if frac is not None:
        job["progress"] = round(float(frac), 3)
    if msg is not None:
        job["message"] = msg


def _run_jobs():
    global last_activity
    while True:
        job = jobs.get(queued.get())
        last_activity = time.time()
        if not job or job["cancel"]:
            continue
        job["status"] = "running"
        job["started"] = time.time()
        analyzer.stats = {}
        path = None
        try:
            analyzer.set_mode(job["mode"])
            threading.Thread(target=_load_models, daemon=True).start()    # in parallel with the download
            if job["source"] == "url":
                _update(job, "download", 0, "Pobieranie nagrania…")
                info = {}
                path = download(job["url"], lambda f, m: _update(job, "download", f, m), lambda: job["cancel"], info,
                                job["password"])
                if info.get("filename"):
                    job["label"] = history.lesson_name(filename=info["filename"])
            else:
                path = Path(job["file"])
            _update(job, "decode", 0, "Odczyt ścieżki dźwiękowej…")
            audio = load_audio(path)
            job["lesson_min"] = round(len(audio) / 16000 / 60, 1)
            raw = analyzer.analyze(audio, lambda s, f, m: _update(job, s, f, m), lambda: job["cancel"])
            del audio
            job["result"] = summarize(raw)
            job["status"] = "done"
            try:
                history.save(job["id"], job["label"], job["result"])
            except OSError:
                traceback.print_exc()      # the result is still shown, only the history entry is missing
            _update(job, "done", 1, "Gotowe")
        except UserError as e:
            job["status"] = "cancelled" if job["cancel"] else "error"
            job["error"] = str(e)
            job["error_code"] = f"{'memory' if 'pamięci' in str(e) else 'user'}@{job.get('stage')}"
        except MemoryError:
            analyzer.close()
            job["status"] = "error"
            job["error"] = "Za mało pamięci na tym komputerze. Zamknij inne programy i spróbuj ponownie."
            job["error_code"] = f"MemoryError@{job.get('stage')}"
        except Exception as e:
            traceback.print_exc()
            analyzer.close()            # start from fresh workers next time
            job["status"] = "error"
            job["error_code"] = f"{type(e).__name__}@{job.get('stage')}"
            job["error"] = (f"Nieoczekiwany błąd ({type(e).__name__}). Spróbuj ponownie – jeśli błąd się powtórzy, "
                            "uruchom program jeszcze raz.")
        finally:
            if path and Path(path).exists():
                try:
                    Path(path).unlink()     # recordings are never kept
                except OSError:
                    pass
            job["finished"] = time.time()
            last_activity = time.time()
            _log_job(job)


def _run_downloads():
    """One after another: SharePoint refuses connections when there are too many."""
    while True:
        job = jobs.get(downloads_queued.get())
        if job and not job["cancel"]:
            job.update(status="running", started=time.time())
            _update(job, "download", 0, "Pobieranie nagrania…")
            _save_file(job)


def _save_file(job):
    """Only download: the sound or the whole video goes to the chosen folder, nothing is analysed.
    Everything is prepared in the temporary folder, so a failed download leaves no file behind."""
    path, ready, info = None, None, {}
    try:
        get = download_video if job["kind"] == "video" else download
        path = get(job["url"], lambda f, m: _update(job, "download", f, m), lambda: job["cancel"], info,
                   job["password"])
        if info.get("filename"):
            job["label"] = history.lesson_name(filename=info["filename"])
        ready = path if job["kind"] == "video" else extract_sound(path)
        if job["cancel"]:
            raise UserError("Pobieranie przerwane.")
        saved = downloads.put(ready, job["label"], job["folder"])
        _update(job, "done", 1, f"Zapisano: {saved}")
        job["status"] = "done"
    except UserError as e:
        job["status"] = "cancelled" if job["cancel"] else "error"
        job["error"] = "Pobieranie przerwane." if job["cancel"] else str(e)
    except Exception as e:
        traceback.print_exc()
        job["status"] = "error"
        job["error"] = f"Nie udało się zapisać nagrania ({type(e).__name__}). Spróbuj ponownie."
    finally:
        for tmp in (path, ready):
            try:
                if tmp:
                    tmp.unlink(missing_ok=True)
            except OSError:
                pass
        job["finished"] = time.time()


def _log_job(job):
    """One line in the technical log: numbers and codes only, never the lesson's name or link."""
    try:
        _write_log_line(job)
    except Exception:
        traceback.print_exc()           # the log must never stop the next analysis


def _write_log_line(job):
    st = analyzer.stats or {}
    entry = {"outcome": job["status"], "mode": job.get("mode"), "lesson_min": job.get("lesson_min"),
             "total_min": round((job["finished"] - job["started"]) / 60, 1),
             "error": job.get("error_code") if job["status"] == "error" else None,
             "workers_start": st.get("workers_start"), "workers_end": st.get("workers_end"),
             "ram_free_start_gb": st.get("ram_free_start_gb"), "ram_free_min_gb": st.get("ram_free_min_gb"),
             "worker_peak_gb": st.get("worker_peak_gb"), "restarts": st.get("restarts"),
             "restart_reasons": ", ".join(st.get("restart_reasons") or [])}
    diagnostics.record(entry)
    print(time.strftime("%Y-%m-%d %H:%M:%S"), "analysis", json.dumps(entry, ensure_ascii=False), flush=True)


def _free_memory_when_idle():
    global last_activity
    while True:
        time.sleep(10)
        if any(j["status"] in ("queued", "running") for j in jobs.values()):
            last_activity = time.time()
        elif analyzer.pool is not None and time.time() - last_activity > IDLE_MINUTES * 60:
            analyzer.close()


def _load_models():
    """Load the models when an analysis starts, not when the program opens, so an open but unused program takes
    almost no memory."""
    try:
        analyzer.load()
    except Exception:
        traceback.print_exc()           # the analysis loads again and shows a clear message if it still fails


def _new_job(**fields) -> dict:
    job = {"id": uuid.uuid4().hex[:12], "status": "queued", "stage": "queued", "progress": 0.0,
           "message": "W kolejce…", "cancel": False, "created": time.time(), **fields}
    jobs[job["id"]] = job
    (downloads_queued if job.get("kind") else queued).put(job["id"])
    return job


def _public(job) -> dict:
    out = {k: job.get(k) for k in ("id", "status", "stage", "progress", "message", "error", "kind")}
    if job.get("started"):
        out["elapsed_s"] = round((job.get("finished") or time.time()) - job["started"], 1)
    out["queue_position"] = sum(1 for j in jobs.values() if j["status"] == "queued" and j["created"] < job["created"]
                                and bool(j.get("kind")) == bool(job.get("kind")))
    if job.get("result"):
        out["result"] = job["result"]
    return out


def _job(jid: str) -> dict:
    if jid not in jobs:
        raise HTTPException(404, "Nie znaleziono tej analizy (być może program został uruchomiony ponownie).")
    return jobs[jid]


NO_CACHE = {"Cache-Control": "no-cache"}   # after an update the browser must not mix old and new scripts


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers=NO_CACHE)


MEDIA_TYPES = {".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".png": "image/png",
               ".ico": "image/x-icon", ".svg": "image/svg+xml"}   # set here: Windows may map .js to text/plain


@app.get("/static/{name:path}")
def static_file(name: str):
    p = (STATIC / name).resolve()
    if STATIC not in p.parents or not p.is_file():
        raise HTTPException(404)
    return FileResponse(p, media_type=MEDIA_TYPES.get(p.suffix.lower()), headers=NO_CACHE)


@app.get("/api/health")
def health():
    return {"app": "edugo", "version": VERSION, "models_loaded": analyzer.pool is not None,
            "workers": analyzer.workers}


@app.post("/api/jobs")
async def create_job(url: str = Form(""), password: str = Form(""), kind: str = Form(""),
                     mode: str = Form("balanced"), file: UploadFile | None = File(None)):
    if mode not in ("full", "balanced", "light"):
        mode = "balanced"
    if file is not None and file.filename:
        dst = config.TMP_DIR / f"upload_{uuid.uuid4().hex}{Path(file.filename).suffix[:8]}"
        with open(dst, "wb") as f:
            while chunk := await file.read(1 << 20):
                f.write(chunk)
        return _public(_new_job(source="file", file=str(dst), label=history.lesson_name(filename=file.filename),
                                mode=mode))
    if url.strip():
        link, pasted = split_link(url)      # the password may also be pasted after the link
        if is_player_address(link):
            raise HTTPException(400, "To jest adres skopiowany z paska przeglądarki. Wklej oryginalny link z arkusza "
                                     "(zawiera „/:v:/”).")
        folder = downloads.folder() if kind in ("sound", "video") else None
        if kind in ("sound", "video") and folder is None:
            raise HTTPException(409, "Najpierw wybierz folder na pobrane pliki w Ustawieniach.")
        label = "nagranie" if is_sharepoint(link) else history.lesson_name(url=link)
        return _public(_new_job(source="url", url=link, password=password.strip() or pasted, label=label, mode=mode,
                                kind=kind if kind in ("sound", "video") else None, folder=folder))
    raise HTTPException(400, "Podaj link do nagrania albo wybierz plik.")


@app.get("/api/jobs")
def list_jobs():
    """Analyses started since the program was started, newest first (for the progress badge and the queue)."""
    out = []
    for job in sorted(jobs.values(), key=lambda j: j["created"], reverse=True):
        item = _public(job)
        item.pop("result", None)
        item["label"] = job.get("label", "")
        out.append(item)
    return out


@app.get("/api/jobs/{jid}")
def get_job(jid: str):
    return _public(_job(jid))


@app.post("/api/jobs/{jid}/cancel")
def cancel_job(jid: str):
    job = _job(jid)
    if job["status"] in ("queued", "running"):
        job["cancel"] = True
        if job["status"] == "queued":
            job["status"] = "cancelled"
            job["error"] = "Pobieranie przerwane." if job.get("kind") else "Analiza przerwana."
    return {"ok": True}


@app.get("/api/history")
def history_list():
    return history.listing()


@app.get("/api/history/{hid}")
def history_item(hid: str):
    item = history.get(hid)
    if not item:
        raise HTTPException(404, "Nie ma takiej analizy w historii.")
    return item


@app.post("/api/history/{hid}/teacher")
def history_teacher(hid: str, teacher: str = Form("")):
    history.set_teacher(hid, teacher)
    return {"ok": True}


@app.delete("/api/history/{hid}")
def history_delete(hid: str):
    history.delete(hid)
    return {"ok": True}


@app.get("/api/download-folder")
def download_folder():
    return {"folder": str(downloads.folder() or "")}


@app.post("/api/download-folder")
def download_folder_choose(use: str = Form("")):
    """use=system: the computer's Downloads folder; otherwise the system's folder window is shown."""
    try:
        chosen = downloads.use_system_folder() if use == "system" else downloads.pick()
    except UserError as e:
        raise HTTPException(400, str(e))
    return {"folder": str(chosen or "")}


@app.post("/api/open-data")
def open_data_folder():
    """Show the folder with the history, models and log in Explorer / Finder."""
    path = str(config.DATA_DIR)
    try:
        if sys.platform == "win32":
            os.startfile(path)
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])
    except OSError:
        raise HTTPException(500, f"Nie udało się otworzyć folderu: {path}")
    return {"ok": True, "path": path}


@app.get("/api/update")
def update_check(force: bool = False):
    return {**updates.check(force), **update_state}


def _install_update():
    try:
        update_state.update(status="running", message="Pobieranie nowej wersji…")
        updates.install(lambda m: update_state.update(message=m))
        update_state.update(status="restarting", message="Uruchamianie nowej wersji…")
        analyzer.close()
        updates.restart(int(PORT_FILE.read_text().strip()))
        time.sleep(1.5)                 # let the browser receive the last status
        os._exit(0)
    except UserError as e:
        update_state.update(status="error", message=str(e))
    except Exception:
        traceback.print_exc()
        update_state.update(status="error", message="Aktualizacja się nie udała. Spróbuj później.")


@app.post("/api/update")
def update_install():
    if any(j["status"] in ("queued", "running") for j in jobs.values()):
        raise HTTPException(409, "Poczekaj, aż skończą się trwające analizy.")
    if update_state["status"] not in ("running", "restarting"):
        threading.Thread(target=_install_update, daemon=True).start()
    return update_state


@app.get("/api/feedback")
def feedback_enabled():
    return {"enabled": feedback.enabled()}


@app.get("/api/diagnostics")
def diagnostics_info():
    """This computer and the technical log of the last analyses (shown before it is added to a report)."""
    return {"system": diagnostics.system(), "workers": analyzer.workers, "text": diagnostics.summary()}


@app.post("/api/feedback")
def feedback_send(text: str = Form(""), technical: str = Form("1")):
    try:
        feedback.send(text, diagnostics.summary() if technical == "1" else "")
    except UserError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/api/jobs/{jid}/wyniki.csv")
def export_csv(jid: str):
    job = jobs.get(jid)
    if job is None:                         # an analysis from the history, after the program was restarted
        item = history.get(jid)
        if not item:
            raise HTTPException(404, "Nie ma takiej analizy.")
        job = {"result": item["result"], "label": item["name"]}
    if not job.get("result"):
        raise HTTPException(409, "Analiza jeszcze trwa.")
    r = job["result"]
    t, s, lesson = r["teacher"], r["students"], r["lesson"]
    rows = [["nagranie", job.get("label", "")],
            ["dlugosc_min", round(r["duration_s"] / 60, 1)],
            ["nauczyciel_angielski_skala_metodyka_%", (r.get("methodologist") or {}).get("teacher_pct")],
            ["nauczyciel_angielski_od_przejscia_na_angielski_%", (r.get("methodologist") or {}).get("measured_from_turn")],
            ["lekcja_przechodzi_na_angielski_od_min", (r.get("methodologist") or {}).get("from_minute")],
            ["lekcja_angielski_%", lesson["en_pct"]], ["lekcja_polski_%", lesson["pl_pct"]],
            ["nauczyciel_angielski_%", t["en_pct"]], ["nauczyciel_polski_%", t["pl_pct"]],
            ["uczniowie_angielski_%", s["en_pct"]], ["uczniowie_polski_%", s["pl_pct"]],
            ["nauczyciel_udzial_w_mowie_%", lesson["teacher_talk_pct"]],
            ["uczniowie_udzial_w_mowie_%", lesson["students_talk_pct"]],
            ["uczniowie_udzial_w_angielskim_%", lesson["students_share_of_english_pct"]],
            ["nagrania_odtwarzane_min", round(lesson["recordings_s"] / 60, 1)],
            ["wersja", r["version"]]]
    buf = io.StringIO()
    csv.writer(buf, delimiter=";").writerows(
        [[k, str(v).replace(".", ",") if isinstance(v, float) else v] for k, v in rows])
    return Response("﻿" + buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="edugo_{jid}.csv"'})


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


_instance_lock = None


def _only_copy() -> bool:
    """Only one copy may run. A lock file is held for the whole life of the program, so a second start (a double
    click, or a click while the first copy is still starting) can't start a second set of models."""
    global _instance_lock
    f = open(config.DATA_DIR / "instance.lock", "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _instance_lock = f
    return True


def _running_copy() -> str | None:
    try:
        port = int(PORT_FILE.read_text().strip())
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as r:
            if json.load(r).get("app") == "edugo":
                return f"http://127.0.0.1:{port}/"
    except Exception:
        pass
    return None


def main():
    if sys.stdout is None or not sys.stdout.isatty():     # started from the icon (Windows or Mac): log to a file
        sys.stdout = sys.stderr = open(config.DATA_DIR / "server.log", "a", encoding="utf-8", buffering=1)
    parser = argparse.ArgumentParser()
    parser.add_argument("--open", action="store_true", help="open the browser when ready")
    args, _ = parser.parse_known_args()       # options from other versions are ignored, never fatal

    if not _only_copy():                     # another copy is running or still starting: show that one
        for _ in range(240):
            url = _running_copy()
            if url:
                if args.open:
                    webbrowser.open(url)
                return
            time.sleep(0.5)
        return
    port = int(os.environ.get("EDUGO_PORT", "8765"))
    while not _port_free(port):
        port += 1
    PORT_FILE.write_text(str(port))
    for target in (_run_jobs, _run_downloads, _free_memory_when_idle):
        threading.Thread(target=target, daemon=True).start()
    if args.open:
        def open_when_ready():
            for _ in range(100):
                if not _port_free(port):
                    webbrowser.open(f"http://127.0.0.1:{port}/")
                    return
                time.sleep(0.1)
        threading.Thread(target=open_when_ready, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
