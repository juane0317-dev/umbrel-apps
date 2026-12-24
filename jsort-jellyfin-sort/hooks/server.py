#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Jellyfin 자동정리 - Umbrel 앱용 웹 화면 + 주기 실행기

- 설정한 주기마다 jellyfin_sort.py 를 실행합니다.
- 웹 화면에서 API 키, Jellyfin 주소, 실행 주기를 바꾸고 기록을 볼 수 있습니다.
"""

import html
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG_DIR = "/config"
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
LOG_PATH = os.path.join(CONFIG_DIR, "run.log")
SCRIPT = "/app/jellyfin_sort.py"
MAX_LOG_LINES = 3000

DEFAULTS = {
    "api_key": "",
    "url": "http://jellyfin_server_1:8096",
    "interval_min": 30,
    "min_age": 10,
    "source": "/data",
    "target": "/data/Media",
    "map": "/data=/downloads",
    "movie_lib": "영화",
    "show_lib": "시리즈",
    "restrict_age": 18,
    "restrict_movie_lib": "영화(19)",
    "restrict_show_lib": "시리즈(19)",
    "enabled": True,
}

state = {"running": False, "last_run": None, "next_run": time.time() + 60, "error": ""}
trigger = threading.Event()
lock = threading.Lock()


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fp:
            cfg.update(json.load(fp))
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(cfg, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


def append_log(text):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    lines = []
    try:
        with open(LOG_PATH, encoding="utf-8") as fp:
            lines = fp.read().splitlines()
    except OSError:
        pass
    lines.extend(text.rstrip("\n").splitlines())
    lines = lines[-MAX_LOG_LINES:]
    with open(LOG_PATH, "w", encoding="utf-8") as fp:
        fp.write("\n".join(lines) + "\n")


def read_log(n=400):
    try:
        with open(LOG_PATH, encoding="utf-8") as fp:
            return "\n".join(fp.read().splitlines()[-n:])
    except OSError:
        return "(아직 기록이 없습니다)"


def run_sort(preview=False):
    cfg = load_config()
    with lock:
        if state["running"]:
            return
        state["running"] = True
    try:
        cmd = [sys.executable, "-u", SCRIPT, cfg["source"], cfg["target"],
               "--min-age", str(int(cfg["min_age"])),
               "--url", cfg["url"], "--map", cfg["map"],
               "--movie-lib", cfg["movie_lib"], "--show-lib", cfg["show_lib"],
               "--restrict-age", str(int(cfg.get("restrict_age") or 0)),
               "--restrict-movie-lib", cfg["restrict_movie_lib"],
               "--restrict-show-lib", cfg["restrict_show_lib"]]
        if not preview:
            cmd.append("--run")
        env = dict(os.environ)
        if cfg["api_key"]:
            env["JELLYFIN_API_KEY"] = cfg["api_key"]
        if not preview:
            os.makedirs(cfg["target"], exist_ok=True)
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=3600)
            result = (out.stdout or "") + (out.stderr or "")
        except Exception as e:  # noqa
            result = f"실행 오류: {e}"
        kind = "미리보기" if preview else "자동정리"
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # 정리할 것이 없던 자동 실행은 한 줄만 남김
        state["error"] = ""
        if not preview and "정리 대상 0개" in result and "실패" not in result and "라이브러리 생성" not in result \
                and "폴더 이름 변경" not in result and "경로" not in result \
                and "[제한등급" not in result:
            append_log(f"[{stamp}] {kind}: 새 파일 없음")
        else:
            append_log(f"\n===== [{stamp}] {kind} =====\n{result}")
        state["last_run"] = stamp
    finally:
        state["running"] = False


def scheduler():
    while True:
        cfg = load_config()
        interval = max(1, int(cfg.get("interval_min") or 30)) * 60
        now = time.time()
        if trigger.is_set() or (cfg.get("enabled", True) and now >= state["next_run"]):
            trigger.clear()
            try:
                run_sort()
            except Exception as e:  # noqa
                state["error"] = f"정리 실행 오류: {e}"
                print(state["error"], flush=True)
                state["running"] = False
            state["next_run"] = time.time() + interval
        time.sleep(5)


def test_connection(cfg):
    try:
        req = urllib.request.Request(cfg["url"].rstrip("/") + "/System/Info")
        req.add_header("X-Emby-Token", cfg["api_key"])
        req.add_header("Authorization", f'MediaBrowser Token="{cfg["api_key"]}"')
        with urllib.request.urlopen(req, timeout=10) as r:
            info = json.loads(r.read())
        if not isinstance(info, dict):
            info = {}
        libs_req = urllib.request.Request(cfg["url"].rstrip("/") + "/Library/VirtualFolders")
        libs_req.add_header("X-Emby-Token", cfg["api_key"])
        with urllib.request.urlopen(libs_req, timeout=10) as r:
            libs = json.loads(r.read()) or []
        lines = [f"✅ 연결 성공: {info.get('ServerName')} (Jellyfin {info.get('Version')})", "등록된 라이브러리:"]
        for lib in libs:
            lines.append(f"  - {lib.get('Name')}: {', '.join(lib.get('Locations') or [])}")
        return "\n".join(lines)
    except urllib.error.HTTPError as e:
        return f"❌ 접속은 됐지만 거부됨 ({e.code}). API 키를 확인하세요."
    except Exception as e:  # noqa
        return (f"❌ 연결 실패: {e}\nJellyfin 주소를 확인하세요. 터미널에서\n"
                "  sudo docker ps | grep jellyfin\n으로 컨테이너 이름을 확인해 http://이름:8096 으로 넣으면 됩니다.")


PAGE = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Jellyfin 자동정리</title>
<style>
 body{{font-family:system-ui,-apple-system,'Malgun Gothic',sans-serif;margin:0;background:#101418;color:#e6e6e6}}
 main{{max-width:860px;margin:0 auto;padding:24px}}
 h1{{font-size:22px;margin:0 0 4px}} .sub{{color:#9aa4ad;margin:0 0 20px}}
 .card{{background:#1a2027;border:1px solid #2a323b;border-radius:12px;padding:18px;margin-bottom:16px}}
 label{{display:block;font-size:13px;color:#9aa4ad;margin:10px 0 4px}}
 input[type=text],input[type=number],input[type=password]{{width:100%;box-sizing:border-box;padding:9px 10px;border-radius:8px;border:1px solid #333d47;background:#0d1115;color:#fff;font-size:14px}}
 .row{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}
 button{{background:#7b5cff;color:#fff;border:0;border-radius:8px;padding:10px 16px;font-size:14px;cursor:pointer;margin:12px 8px 0 0}}
 button.gray{{background:#33404c}}
 pre{{white-space:pre-wrap;word-break:break-all;background:#0d1115;border-radius:8px;padding:12px;font-size:12.5px;max-height:520px;overflow:auto;margin:0}}
 .status{{display:flex;gap:18px;flex-wrap:wrap;font-size:14px}} .status b{{color:#fff}}
 .msg{{background:#16324a;border-radius:8px;padding:10px 12px;margin-bottom:16px;white-space:pre-wrap}}
 details summary{{cursor:pointer;color:#9aa4ad;margin-top:12px}}
</style></head><body><main>
<h1>Jellyfin 자동정리</h1>
<p class="sub">Downloads의 영상을 Media/Movies, Media/TV_OTT(시리즈별·시즌별)로 정리하고 Jellyfin에 등록합니다.<br>
관람등급이 제한 기준 이상이면 Media/Movies_19, Media/TV_OTT_19 로 옮겨 별도 라이브러리로 등록합니다.</p>
{message}
<div class="card status">
 <div>상태: <b>{status}</b></div>
 <div>마지막 실행: <b>{last}</b></div>
 <div>다음 실행: <b>{next}</b></div>
</div>
<form class="card" method="post" action="/save">
 <label>Jellyfin API 키 (Jellyfin → 대시보드 → API 키 → +) — <b>{key_note}</b></label>
 <input type="password" name="api_key" value="{api_key}" placeholder="여기에 API 키 붙여넣기">
 <div class="row">
  <div><label>실행 주기 (분)</label><input type="number" min="1" name="interval_min" value="{interval_min}"></div>
  <div><label>최근 N분 안에 올린 파일은 대기 (업로드 중 보호)</label><input type="number" min="0" name="min_age" value="{min_age}"></div>
 </div>
 <div class="row">
  <div><label>영화 라이브러리 이름</label><input type="text" name="movie_lib" value="{movie_lib}"></div>
  <div><label>시리즈 라이브러리 이름</label><input type="text" name="show_lib" value="{show_lib}"></div>
 </div>
 <label>제한등급 기준 (Jellyfin이 받아온 관람등급으로 판단)</label>
 <select name="restrict_age" style="width:100%;padding:9px 10px;border-radius:8px;border:1px solid #333d47;background:#0d1115;color:#fff;font-size:14px">
  <option value="0" {ra0}>끄기 (제한 폴더로 옮기지 않음)</option>
  <option value="18" {ra18}>청소년 관람불가 (18세 이상)</option>
  <option value="17" {ra17}>청소년 관람불가 + 미국 R등급 (17세 이상)</option>
  <option value="15" {ra15}>15세 이상</option>
  <option value="12" {ra12}>12세 이상</option>
 </select>
 <div class="row">
  <div><label>제한 영화 라이브러리 이름</label><input type="text" name="restrict_movie_lib" value="{restrict_movie_lib}"></div>
  <div><label>제한 시리즈 라이브러리 이름</label><input type="text" name="restrict_show_lib" value="{restrict_show_lib}"></div>
 </div>
 <label><input type="checkbox" name="enabled" {enabled}> 자동 실행 켜기</label>
 <details><summary>고급 설정</summary>
  <label>Jellyfin 주소</label><input type="text" name="url" value="{url}">
  <label>경로 변환 (이 앱의 경로=Jellyfin 안의 경로)</label><input type="text" name="map" value="{map}">
  <label>정리 결과 폴더 (이 앱 기준, /data = Downloads)</label><input type="text" name="target" value="{target}">
 </details>
 <button type="submit">저장</button>
</form>
<div class="card">
 <form method="post" action="/run" style="display:inline"><button>지금 정리하기</button></form>
 <form method="post" action="/preview" style="display:inline"><button class="gray">미리보기</button></form>
 <form method="post" action="/test" style="display:inline"><button class="gray">Jellyfin 연결 테스트</button></form>
 <form method="get" action="/" style="display:inline"><button class="gray">새로고침</button></form>
</div>
<div class="card"><pre>{log}</pre></div>
</main></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _page(self, message=""):
        cfg = load_config()
        esc = lambda v: html.escape(str(v), quote=True)  # noqa
        nxt = "-"
        if cfg.get("enabled", True):
            nxt = datetime.fromtimestamp(state["next_run"]).strftime("%H:%M:%S")
        body = PAGE.format(
            message=(f'<div class="msg">{esc(message)}</div>' if message else "")
                    + (f'<div class="msg">⚠ {esc(state["error"])}</div>' if state["error"] else ""),
            status="정리 중..." if state["running"] else ("대기 중" if cfg.get("enabled", True) else "자동 실행 꺼짐"),
            last=esc(state["last_run"] or "-"), next=nxt,
            api_key=esc(cfg["api_key"]),
            key_note=("저장됨 ✔ (바꿀 때만 다시 입력)" if cfg["api_key"] else "아직 없음"), interval_min=esc(cfg["interval_min"]),
            min_age=esc(cfg["min_age"]), movie_lib=esc(cfg["movie_lib"]), show_lib=esc(cfg["show_lib"]),
            enabled="checked" if cfg.get("enabled", True) else "",
            restrict_movie_lib=esc(cfg["restrict_movie_lib"]),
            restrict_show_lib=esc(cfg["restrict_show_lib"]),
            **{f"ra{a}": ("selected" if int(cfg.get("restrict_age") or 0) == a else "") for a in (0, 18, 17, 15, 12)},
            url=esc(cfg["url"]), map=esc(cfg["map"]), target=esc(cfg["target"]),
            log=esc(read_log()),
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, msg=""):
        self.send_response(303)
        self.send_header("Location", "/?msg=" + urllib.parse.quote(msg) if msg else "/")
        self.end_headers()

    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        self._page(q.get("msg", [""])[0])

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True)
        f = lambda k, d="": form.get(k, [d])[0].strip()  # noqa
        path = urllib.parse.urlparse(self.path).path
        if path == "/save":
            cfg = load_config()
            cfg["api_key"] = f("api_key")
            for k in ("interval_min", "min_age", "restrict_age"):
                try:
                    cfg[k] = max(0, int(f(k, str(cfg[k]))))
                except ValueError:
                    pass
            cfg["interval_min"] = max(1, cfg["interval_min"])
            for k in ("movie_lib", "show_lib", "restrict_movie_lib", "restrict_show_lib", "url", "map", "target"):
                if f(k):
                    cfg[k] = f(k)
            cfg["enabled"] = "enabled" in form
            try:
                save_config(cfg)
            except OSError as e:
                self._redirect(f"❌ 저장 실패: {e}")
                return
            state["next_run"] = time.time() + cfg["interval_min"] * 60
            self._redirect("저장했습니다. 다음부터는 API 키를 다시 넣을 필요가 없습니다.")
        elif path == "/run":
            trigger.set()
            self._redirect("정리를 시작했습니다. 잠시 뒤 새로고침하세요.")
        elif path == "/preview":
            threading.Thread(target=run_sort, kwargs={"preview": True}, daemon=True).start()
            self._redirect("미리보기를 시작했습니다. 잠시 뒤 새로고침하세요. (파일은 옮기지 않습니다)")
        elif path == "/test":
            self._redirect(test_connection(load_config()))
        else:
            self._redirect()


def drop_privileges():
    """root로 시작했으면 설정 폴더 권한을 맞춘 뒤 umbrel 사용자(1000)로 바꿈"""
    if os.getuid() != 0:
        return
    os.makedirs(CONFIG_DIR, exist_ok=True)
    for root, dirs, files in os.walk(CONFIG_DIR):
        for name in [root] + [os.path.join(root, x) for x in dirs + files]:
            try:
                os.chown(name, 1000, 1000)
            except OSError:
                pass
    os.setgroups([])
    os.setgid(1000)
    os.setuid(1000)
    os.environ["HOME"] = "/tmp"


if __name__ == "__main__":
    drop_privileges()
    if not os.path.exists(CONFIG_PATH):
        try:
            save_config(load_config())
        except OSError as e:
            print("설정 저장 실패:", e)
    threading.Thread(target=scheduler, daemon=True).start()
    print("Jellyfin 자동정리 시작: 포트 8080")
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
