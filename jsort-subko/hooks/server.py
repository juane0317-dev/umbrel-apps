"""자막 번역 - Umbrel 앱용 웹 화면. 번역 자체는 subko.py가 한다."""
from __future__ import annotations

import csv
import json
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import subko

CONFIG = subko.STATE_FILE.with_name("config.json")
PAGE = Path(__file__).with_name("index.html")
FILES = subko.STATE_FILE.with_name("files")
MAX_UPLOAD = 5_000_000
MODELS = {"claude-haiku-5-5": "Haiku 5.5 (가장 저렴)", "claude-sonnet-5-6": "Sonnet 5.6 (절반 비용)", "claude-opus-5-6": "Opus 5.6 (최고 품질)"}

lock = threading.RLock()
work = threading.Condition(lock)
config = {"api_key": "", "model": "claude-sonnet-5-6", "dirs": []}
items = {}      # 이름 -> {"name", "title", "ok", "why"}
queue = []      # 기다리는 이름
stopping = False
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


# ---------- 직접 올린 자막 ----------
# files/<번호>.json(이름과 줄 수), <번호>.src(올린 그대로), <번호>.ko.srt(번역한 것)

def file_id(name):
    found = re.fullmatch(r"file:([0-9a-f]{16})", name if isinstance(name, str) else "")
    return found[1] if found and (FILES / f"{found[1]}.json").is_file() else None


def file_info(fid):
    return json.loads((FILES / f"{fid}.json").read_text("utf-8"))


def list_files():
    out = []
    for p in FILES.glob("*.json"):
        try:
            out.append({**file_info(p.stem), "name": f"file:{p.stem}", "done": (FILES / f"{p.stem}.ko.srt").is_file()})
        except (OSError, ValueError):
            pass
    return sorted(out, key=lambda f: f["at"], reverse=True)


def out_name(title):
    """Movie.en.srt -> Movie.ko.srt"""
    stem = re.sub(r"\.srt$", "", title, flags=re.I)
    stem = re.sub(r"[._ -](en|eng|english|ja|jp|jpn|japanese|zh|chi|chs|cht|chinese|es|spa|fr|fre|de|ger|ru|rus)$", "", stem, flags=re.I)
    return stem + ".ko.srt"


def title_of(name):
    fid = file_id(name)
    return file_info(fid)["title"] if fid else Path(name).stem


def upload(title, data):
    """(번호, 오류)"""
    title = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", title).strip()[:200]
    if not title.lower().endswith(".srt"):
        return None, "srt 파일만 넣을 수 있습니다."
    text = subko.decode_any(data)
    cues = subko.parse_srt(text, True)
    if not cues:
        return None, "srt 자막이 아니거나 비어 있습니다."
    if subko.is_korean("\n".join(c[2] for c in cues)):
        return None, "이미 한국어 자막입니다."
    fid = secrets.token_hex(8)
    FILES.mkdir(exist_ok=True)
    (FILES / f"{fid}.src").write_bytes(data)
    info = {"title": title, "lines": len(cues), "at": time.time()}
    (FILES / f"{fid}.json").write_text(json.dumps(info, ensure_ascii=False), "utf-8")
    return f"file:{fid}", ""


def translate_file(fid, progress):
    title, target = file_info(fid)["title"], FILES / f"{fid}.ko.srt"
    cues = subko.parse_srt(subko.decode_any((FILES / f"{fid}.src").read_bytes()), True)
    return run(title, re.sub(r"\.srt$", "", title, flags=re.I), "올린 파일", cues, target, progress)


def run(name, title, why, cues, target, progress):
    """번역해서 저장하고 기록을 남긴다. (저장한 줄 수, 실패 이유)"""
    translator, saved, note = None, 0, ""
    if target.exists():  # 요금을 쓰기 전에 확인한다
        return 0, "한국어 자막 파일이 이미 있습니다."
    try:
        translator = subko.Translator()
        result = translator.translate(title, cues, progress)
        subko.write_srt(target, result)
        translator.forget()
        saved = len(result)
        note = f"{translator.left}줄은 원문 그대로" if translator.left else ""
    except FileExistsError:
        note = "한국어 자막 파일이 이미 있습니다."
    except subko.Stopped:
        note = "멈췄습니다. 다시 번역하면 이어서 합니다."
    except Exception as e:
        note = str(e) or repr(e)
    if translator and (saved or translator.tokens_in):
        subko.add_history(name, why, saved > 0, saved, (translator.tokens_in, translator.tokens_out), note, translator.cost)
    return saved, "" if saved else note


def translate(name):
    """성공하면 빈 문자열, 실패하면 이유를 돌려준다."""
    def progress(done, total):
        with lock:
            current.update(done=done, total=total)
            if stopping:
                raise subko.Stopped

    if fid := file_id(name):
        return translate_file(fid, progress)[1]
    video = (root() / name).resolve()
    if root() not in video.parents or not video.is_file():
        return "파일이 없습니다. 목록을 새로고침하세요."
    sidecars = next((s for v, s in subko.find_videos([video.parent]) if v == video), [])
    try:
        source, why = subko.inspect(video, sidecars)
        if not source:
            return why
        cues = subko.load_cues(video, source)
    except Exception as e:
        return str(e) or repr(e)
    saved, note = run(name, video.stem, why, cues, video.with_name(video.stem + ".ko.srt"), progress)
    with lock:
        if name in items and saved:
            items[name].update(ok=False, why="번역 완료")
    return note


def worker():
    global current, stopping
    while True:
        with work:
            while not queue:
                work.wait()
            name = queue.pop(0)
            stopping = False
            current = {"name": name, "title": title_of(name), "done": 0, "total": 0}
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
            "rows": [{"at": r["시각"], "ok": r["결과"] == "완료", "title": re.sub(r"\.\w{2,4}$", "", Path(r["영상"]).name),
                      "model": r["모델"], "lines": r["줄수"], "cost": c, "note": r["비고"]}
                     for r, c in zip(rows, costs)][::-1][:100]}


def snapshot():
    with lock:
        return {"items": list(items.values()), "queue": list(queue), "current": current and {**current, "stopping": stopping},
                "titles": {n: title_of(n) for n in queue}, "files": list_files(),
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
    if not isinstance(dirs, list) or not set(dirs) <= set(all_dirs()):
        return "없는 폴더가 있습니다. 화면을 새로고침하세요."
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
        if not isinstance(names, list) or not names or not all(
                file_id(n) or (n in items and items[n]["ok"]) for n in names):
            return "번역할 수 없는 것이 있습니다. 목록을 새로고침하세요."
        for n in names:
            if n not in queue and not (current and current["name"] == n):
                failed.pop(n, None)
                queue.append(n)
        work.notify()
    return ""


def api_cancel(body):
    """기다리는 것은 빼고, 번역 중인 것은 지금 묻고 있는 묶음까지만 하고 멈춘다."""
    global stopping
    with lock:
        if body.get("name") in queue:
            queue.remove(body["name"])
        elif current and current["name"] == body.get("name"):
            stopping = True
    return ""


def api_remove(body):
    with lock:
        name = body.get("name")
        fid = file_id(name)
        if not fid:
            return "없는 파일입니다."
        if name in queue or (current and current["name"] == name):
            return "번역 중인 파일은 지울 수 없습니다."
        for end in (".json", ".src", ".ko.srt"):
            (FILES / (fid + end)).unlink(missing_ok=True)
        failed.pop(name, None)
    return ""


def api_scan(body):
    start_scan()
    return ""


POST = {"/api/settings": api_settings, "/api/translate": api_translate,
        "/api/cancel": api_cancel, "/api/remove": api_remove, "/api/scan": api_scan}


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
        elif path == "/api/file":
            fid = file_id("file:" + parse_qs(urlsplit(self.path).query).get("id", [""])[0])
            target = FILES / f"{fid}.ko.srt"
            if not fid or not target.is_file():
                return self.reply(404, {"error": "없는 파일입니다."})
            data = b"\xef\xbb\xbf" + target.read_bytes()  # 윈도우 재생기에서 한글이 깨지지 않게
            self.send_response(200)
            self.send_header("Content-Type", "application/x-subrip; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(out_name(file_info(fid)["title"]), safe=""))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.reply(404, {"error": "없는 주소입니다."})

    def do_POST(self):
        # 다른 사이트가 몰래 번역을 시작시키지 못하게, 일반 폼으로는 보낼 수 없는 헤더를 요구한다
        if self.headers.get("X-Subko") != "1":
            return self.reply(403, {"error": "허용되지 않은 요청입니다."})
        if self.path.split("?")[0] == "/api/upload":
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 < size <= MAX_UPLOAD:
                self.close_connection = True
                return self.reply(400, {"error": "파일이 비어 있거나 너무 큽니다 (5MB까지)."})
            title = parse_qs(urlsplit(self.path).query).get("name", [""])[0]
            name, error = upload(title, self.rfile.read(size))
            return self.reply(400 if error else 200, {"error": error, "name": name})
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
