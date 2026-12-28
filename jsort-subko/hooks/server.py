"""자막 번역 - Umbrel 앱용 웹 화면. 번역 자체는 subko.py가 한다."""
from __future__ import annotations

import csv
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import subko

CONFIG = subko.STATE_FILE.with_name("config.json")
PAGE = Path(__file__).with_name("index.html")
MODELS = {"claude-sonnet-5-6": "Sonnet 5.6 (절반 비용)", "claude-opus-5-6": "Opus 5.6 (최고 품질)"}

lock = threading.RLock()
work = threading.Condition(lock)
config = {"api_key": "", "model": "claude-sonnet-5-6", "dirs": []}
items = {}      # 이름 -> {"name", "title", "ok", "why"}
queue = []      # 기다리는 이름
current = None  # {"name", "title", "done", "total"}
failed = {}     # 이름 -> 실패 이유 (이번 실행 동안)
scan = {"running": False, "at": 0, "error": ""}


def root():
    return subko.MEDIA_ROOT.resolve()


def load_config():
    try:
        config.update(json.loads(CONFIG.read_text("utf-8")))
    except FileNotFoundError:
        pass


def save_config():
    tmp = CONFIG.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False)
    tmp.replace(CONFIG)


def all_dirs():
    out = []
    for a in sorted(p for p in root().iterdir() if p.is_dir() and not p.name.startswith(".")):
        out.append(a.name)
        try:
            out += sorted(f"{a.name}/{b.name}" for b in a.iterdir() if b.is_dir() and not b.name.startswith("."))
        except OSError:
            pass
    return out


def describe(video, sidecars):
    try:
        source, why = subko.inspect(video, sidecars)
    except (subko.FileError, OSError, ValueError) as e:
        source, why = None, str(e)
    name = str(video.relative_to(root()))
    return {"name": name, "title": video.stem, "ok": bool(source), "why": why}


def start_scan():
    with lock:
        if scan["running"] or not config["dirs"]:
            return
        scan.update(running=True, error="")
    threading.Thread(target=do_scan, daemon=True).start()


def do_scan():
    found, error = {}, ""
    try:
        dirs = [d for d in ((root() / n).resolve() for n in config["dirs"]) if d.is_dir() and root() in d.parents]
        for video, sidecars in subko.find_videos(dirs):
            item = describe(video, sidecars)
            found[item["name"]] = item
    except Exception as e:
        error = f"목록을 읽지 못했습니다: {e}"
    with lock:
        if not error:
            items.clear()
            items.update(found)
        scan.update(running=False, at=time.time(), error=error)


def translate(name):
    """성공하면 빈 문자열, 실패하면 이유를 돌려준다."""
    video = (root() / name).resolve()
    if root() not in video.parents or not video.is_file():
        return "파일이 없습니다. 목록을 새로고침하세요."
    sidecars = next((s for v, s in subko.find_videos([video.parent]) if v == video), [])
    translator, source, why, saved, note = None, None, "", 0, ""

    def progress(done, total):
        with lock:
            current.update(done=done, total=total)

    try:
        source, why = subko.inspect(video, sidecars)
        if not source:
            return why
        cues = subko.load_cues(video, source)
        progress(0, len(cues))
        translator = subko.Translator()
        result = translator.translate(video.stem, cues, progress)
        subko.write_srt(video.with_name(video.stem + ".ko.srt"), result)
        saved = len(result)
    except FileExistsError:
        note = "한국어 자막 파일이 이미 있습니다."
    except Exception as e:
        note = str(e) or repr(e)
    if translator:
        subko.add_history(name, why, saved > 0, saved, (translator.tokens_in, translator.tokens_out), note)
    with lock:
        if name in items and saved:
            items[name].update(ok=False, why="번역 완료")
    return note


def worker():
    global current
    while True:
        with work:
            while not queue:
                work.wait()
            name = queue.pop(0)
            current = {"name": name, "title": Path(name).stem, "done": 0, "total": 0}
            subko.MODEL = config["model"]
            os.environ["ANTHROPIC_API_KEY"] = config["api_key"]
        subko.log(f"번역 시작: {name}")
        try:
            note = translate(name)
        except Exception as e:
            note = repr(e)
        subko.log(f"번역 끝: {name} {note}")
        with lock:
            if note:
                failed[name] = note
            current = None


def history():
    try:
        with open(subko.HISTORY_FILE, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
    except FileNotFoundError:
        return {"rows": [], "total": 0, "average": None}
    costs = [float(r["예상비용($)"] or 0) for r in rows]
    done = [c for c, r in zip(costs, rows) if r["결과"] == "완료"]
    return {"total": sum(costs), "average": sum(done) / len(done) if done else None,
            "rows": [{"at": r["시각"], "ok": r["결과"] == "완료", "title": Path(r["영상"]).stem,
                      "model": r["모델"], "lines": r["줄수"], "cost": c, "note": r["비고"]}
                     for r, c in zip(rows, costs)][::-1][:100]}


def snapshot():
    with lock:
        return {"items": list(items.values()), "queue": list(queue), "current": current and dict(current),
                "failed": dict(failed), "scan": dict(scan), "history": history(), "models": MODELS,
                "settings": {"has_key": bool(config["api_key"]), "model": config["model"],
                             "dirs": config["dirs"], "all_dirs": all_dirs()}}


def check_key(key, model):
    """요금이 들지 않는 요청으로 키를 확인한다."""
    import anthropic
    try:
        anthropic.Anthropic(api_key=key, max_retries=1, timeout=20).models.retrieve(model)
    except anthropic.AuthenticationError:
        return "API 키가 올바르지 않습니다."
    except anthropic.APIError as e:
        return f"API 키를 확인하지 못했습니다: {e}"
    return ""


def api_settings(body):
    key, model, dirs = str(body.get("api_key") or "").strip(), body.get("model"), body.get("dirs")
    if model not in MODELS:
        return "모델을 고르세요."
    if not isinstance(dirs, list) or not dirs or not set(dirs) <= set(all_dirs()):
        return "번역할 폴더를 하나 이상 고르세요."
    if key and (error := check_key(key, model)):
        return error
    with lock:
        changed = dirs != config["dirs"]
        config.update(model=model, dirs=dirs, **({"api_key": key} if key else {}))
        save_config()
        if changed:
            items.clear()
    start_scan()
    return ""


def api_translate(body):
    names = body.get("names")
    with work:
        if not config["api_key"]:
            return "설정에서 API 키를 먼저 넣으세요."
        if not isinstance(names, list) or not names or not all(n in items and items[n]["ok"] for n in names):
            return "번역할 수 없는 영상이 있습니다. 목록을 새로고침하세요."
        for n in names:
            if n not in queue and not (current and current["name"] == n):
                failed.pop(n, None)
                queue.append(n)
        work.notify()
    return ""


def api_cancel(body):
    with lock:
        if body.get("name") in queue:
            queue.remove(body["name"])
    return ""


def api_scan(body):
    start_scan()
    return ""


POST = {"/api/settings": api_settings, "/api/translate": api_translate,
        "/api/cancel": api_cancel, "/api/scan": api_scan}


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, kind="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            self.reply(200, PAGE.read_bytes(), "text/html")
        elif path == "/api/state":
            self.reply(200, snapshot())
        else:
            self.reply(404, {"error": "없는 주소입니다."})

    def do_POST(self):
        # 다른 사이트가 몰래 번역을 시작시키지 못하게, 일반 폼으로는 보낼 수 없는 헤더를 요구한다
        if self.headers.get("X-Subko") != "1":
            return self.reply(403, {"error": "허용되지 않은 요청입니다."})
        action = POST.get(self.path)
        if not action:
            return self.reply(404, {"error": "없는 주소입니다."})
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1_000_000)) or "{}")
            error = action(body) if isinstance(body, dict) else "잘못된 요청입니다."
        except ValueError:
            error = "잘못된 요청입니다."
        self.reply(400 if error else 200, {"error": error})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    load_config()
    start_scan()
    threading.Thread(target=worker, daemon=True).start()
    port = int(os.environ.get("PORT") or 8080)
    subko.log(f"자막 번역 앱 시작 (포트 {port})")
    ThreadingHTTPServer(("", port), Handler).serve_forever()
