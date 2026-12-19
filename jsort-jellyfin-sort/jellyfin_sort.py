#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Jellyfin 미디어 자동 정리 스크립트 (Umbrel용)

영상 파일을 파일 이름으로 판단해서 아래 구조로 옮겨 줍니다.

  대상폴더/
    Movies/
      인터스텔라 (2014)/인터스텔라 (2014).mkv
    TV_OTT/
      무빙/Season 01/무빙 S01E01.mkv

같은 이름의 자막 파일(.srt .smi .ass 등)도 영상과 함께 옮겨집니다.

사용법
  미리보기(파일을 옮기지 않고 결과만 출력):
    python3 jellyfin_sort.py 원본폴더 대상폴더

  실제로 옮기기:
    python3 jellyfin_sort.py 원본폴더 대상폴더 --run

  정리 + Jellyfin 라이브러리 자동 등록:
    python3 jellyfin_sort.py 원본폴더 대상폴더 --run --api-key 키값

  예)
    python3 jellyfin_sort.py /home/umbrel/umbrel/home/Downloads \\
        /home/umbrel/umbrel/home/Downloads/Media --run --api-key abc123...

  API 키 만들기: Jellyfin → 대시보드 → API 키 → + (이름: 정리스크립트)
  대상 폴더는 Jellyfin이 볼 수 있는 폴더(보통 Downloads) 안이어야 합니다.
"""

import argparse
import os
import re
import shutil
import sys
import time
from datetime import datetime

VIDEO_EXT = {".mkv", ".mp4", ".avi", ".mov", ".wmv", ".m4v", ".ts", ".webm", ".mpg", ".mpeg", ".flv"}
SUB_EXT = {".srt", ".smi", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup"}

# 제목에서 지울 화질·코덱·출처 태그
JUNK = re.compile(
    r"\b(2160p|1080p|1080i|720p|576p|480p|4k|uhd|hdr10?\+?|hdr|dv|dovi|sdr|"
    r"web[-. ]?dl|webrip|web|bluray|blu[-. ]?ray|bdrip|brrip|dvdrip|hdtv|hdrip|remux|"
    r"x26[45]|h[ .]?26[45]|hevc|avc|xvid|divx|10bit|8bit|"
    r"aac[0-9.]*|ac3|eac3|ddp?[0-9.]*|dts(-hd)?|truehd|atmos|flac|mp3|"
    r"nf|amzn|dsnp|hmax|atvp|tving|wavve|coupang|"
    r"proper|repack|extended|unrated|limited|internal|uncut|complete|"
    r"korean|kor|eng|multi|dual|sub|subs|자막|"
    r"next|nf\.?web)\b",
    re.IGNORECASE,
)

# 에피소드 패턴 (위에서부터 순서대로 검사)
EPISODE_PATTERNS = [
    re.compile(r"[Ss](\d{1,2})[ ._-]?[Ee](\d{1,3})"),        # S01E02, s1e2, S01.E02
    re.compile(r"(?<![0-9])(\d{1,2})x(\d{2,3})(?![0-9])"),    # 1x02
    re.compile(r"[Ss]eason[ ._-]?(\d{1,2}).*?[Ee]p?(?:isode)?[ ._-]?(\d{1,3})", re.IGNORECASE),
]
# 시즌 없이 회차만 있는 경우 → 시즌 1로 처리 (한국 방송 파일: 무빙.E01.231122.720p)
EPISODE_ONLY = [
    re.compile(r"(?<![A-Za-z0-9])[Ee][Pp]?(\d{1,3})(?![0-9])"),  # E01, EP01
    re.compile(r"(\d{1,3})\s*[회화]"),                          # 1회, 1화
]
SEASON_KR = re.compile(r"(?:시즌|season)\s*(\d{1,2})", re.IGNORECASE)

YEAR = re.compile(r"(?<![0-9])(19[3-9]\d|20[0-4]\d)(?![0-9])")


def clean_title(text):
    """파일 이름 앞부분을 사람이 읽을 수 있는 제목으로 정리"""
    text = re.sub(r"\[[^\]]*\]|\{[^}]*\}", " ", text)      # [그룹명] {태그} 제거
    text = re.sub(r"\([^)]*\)", " ", text)                  # (괄호) 제거 (연도는 따로 뽑음)
    text = re.sub(r"[()\[\]{}]", " ", text)                 # 짝이 안 맞는 괄호 제거
    text = text.replace(".", " ").replace("_", " ")
    text = JUNK.sub(" ", text)
    text = re.sub(r"(?<![0-9])\d{6}(?![0-9])", " ", text)   # 231122 같은 방송 날짜 제거
    text = re.sub(r"\s*-\s*$", "", text)
    text = re.sub(r"[-–]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -_.")
    # 윈도우/SMB에서 못 쓰는 문자 제거
    text = re.sub(r'[\\/:*?"<>|]', "", text)
    return text.strip()


def parse(name):
    """파일 이름(확장자 제외)을 분석해서 종류/제목/연도/시즌/회차를 돌려줌"""
    # 1) 시즌+회차 패턴
    for pat in EPISODE_PATTERNS:
        m = pat.search(name)
        if m:
            season, ep = int(m.group(1)), int(m.group(2))
            head = name[: m.start()]
            return make_show(head, season, ep)

    # 2) 회차만 있는 패턴 (시즌 1, 단 '시즌2' 표기가 있으면 그 값 사용)
    for pat in EPISODE_ONLY:
        m = pat.search(name)
        if m:
            head = name[: m.start()]
            season = 1
            ms = SEASON_KR.search(head)
            if ms:
                season = int(ms.group(1))
                head = head[: ms.start()]
            if clean_title(YEAR.sub(" ", head)):     # 앞에 제목이 있어야 시리즈로 인정
                return make_show(head, season, int(m.group(1)))

    # 3) 나머지는 영화
    years = YEAR.findall(name)
    year = None
    head = name
    if years:
        # 제목 자체가 숫자인 경우(예: 1917, 2012)를 고려해 마지막 연도를 개봉연도로 사용
        year = years[-1]
        idx = name.rfind(year)
        head = name[:idx] or name[idx + 4 :]
    title = clean_title(head) or clean_title(name) or name
    return {"type": "movie", "title": title, "year": year}


def make_show(head, season, ep):
    year = None
    m = YEAR.search(head)
    if m and clean_title(head[: m.start()]):
        year = m.group(1)
        head = head[: m.start()]
    head = SEASON_KR.sub(" ", head)
    title = clean_title(head) or "Unknown Show"
    return {"type": "show", "title": title, "year": year, "season": season, "episode": ep}


MOVIE_DIR = "Movies"
SHOW_DIR = "TV_OTT"
OLD_SHOW_DIRS = ["Shows"]   # 예전 이름 (자동으로 새 이름으로 바꿈)
R_MOVIE_DIR = "Movies_19"   # 제한등급 영화
R_SHOW_DIR = "TV_OTT_19"    # 제한등급 시리즈


def destination(info, ext, target):
    if info["type"] == "movie":
        folder = f'{info["title"]} ({info["year"]})' if info["year"] else info["title"]
        base = R_MOVIE_DIR if os.path.isdir(os.path.join(target, R_MOVIE_DIR, folder)) else MOVIE_DIR
        return os.path.join(target, base, folder, folder + ext)
    show = f'{info["title"]} ({info["year"]})' if info["year"] else info["title"]
    season = f'Season {info["season"]:02d}'
    fname = f'{info["title"]} S{info["season"]:02d}E{info["episode"]:02d}{ext}'
    # 이미 제한등급으로 분류된 시리즈면 새 회차도 그쪽으로
    base = R_SHOW_DIR if os.path.isdir(os.path.join(target, R_SHOW_DIR, show)) else SHOW_DIR
    return os.path.join(target, base, show, season, fname)


def find_subtitles(video_path):
    """영상과 이름이 같은 자막 파일 찾기 (무빙.E01.srt, 무빙.E01.ko.srt 등)"""
    folder = os.path.dirname(video_path)
    base = os.path.splitext(os.path.basename(video_path))[0]
    subs = []
    try:
        for f in os.listdir(folder):
            stem, ext = os.path.splitext(f)
            if ext.lower() in SUB_EXT and (stem == base or stem.startswith(base + ".")):
                lang = stem[len(base):]          # ".ko" 같은 언어 표시 유지
                subs.append((os.path.join(folder, f), lang + ext.lower()))
    except OSError:
        pass
    return subs


def is_sample(path, name):
    try:
        small = os.path.getsize(path) < 100 * 1024 * 1024
    except OSError:
        small = False
    return small and re.search(r"\bsample\b", name, re.IGNORECASE)


# ─────────────────────────────────────────────────────────────
# Jellyfin 라이브러리 자동 등록
# ─────────────────────────────────────────────────────────────
UMBREL_ROOT = "/home/umbrel/umbrel"
COMPOSE_CANDIDATES = [
    UMBREL_ROOT + "/app-data/jellyfin/docker-compose.yml",
    UMBREL_ROOT + "/app-data/jellyfin/docker-compose.yaml",
]


def read_volume_map():
    """Umbrel Jellyfin 앱 설정에서 '서버 경로 → Jellyfin 내부 경로' 목록을 읽음"""
    mapping = []
    for path in COMPOSE_CANDIDATES:
        try:
            with open(path, encoding="utf-8") as fp:
                text = fp.read()
        except OSError:
            continue
        text = (text.replace("${UMBREL_ROOT}", UMBREL_ROOT)
                    .replace("${APP_DATA_DIR}", UMBREL_ROOT + "/app-data/jellyfin"))
        for m in re.finditer(r"^\s*-\s*['\"]?(/[^:'\"\s]+):(/[^:'\"\s]+)", text, re.MULTILINE):
            mapping.append((m.group(1).rstrip("/"), m.group(2).rstrip("/")))
        break
    return mapping


def to_jellyfin_path(host_path, mapping, manual):
    """서버의 실제 경로를 Jellyfin(도커) 안에서 보이는 경로로 바꿈"""
    if manual:
        host_prefix, inner_prefix = manual.split("=", 1)
        mapping = [(host_prefix.rstrip("/"), inner_prefix.rstrip("/"))]
    best = None
    for host, inner in mapping:
        if host_path == host or host_path.startswith(host + "/"):
            if best is None or len(host) > len(best[0]):
                best = (host, inner)
    if best is None:
        return None
    return best[1] + host_path[len(best[0]):]


def from_jellyfin_path(inner_path, mapping, manual):
    """Jellyfin(도커) 안의 경로를 서버의 실제 경로로 되돌림"""
    if manual:
        host_prefix, inner_prefix = manual.split("=", 1)
        mapping = [(host_prefix.rstrip("/"), inner_prefix.rstrip("/"))]
    best = None
    for host, inner in mapping:
        if inner_path == inner or inner_path.startswith(inner + "/"):
            if best is None or len(inner) > len(best[1]):
                best = (host, inner)
    if best is None:
        return None
    return best[0] + inner_path[len(best[1]):]


# 관람등급 문자열 → 나이
RATING_WORDS = [
    (r"제한\s*상영|restricted\s*screening|\bx{1,3}\b|nc-?17|\br18\b|\badult", 19),
    (r"청소년\s*관람\s*불가|청불|미성년", 19),
    (r"tv-?ma", 17),
    (r"^(?:us-)?r$|\brated\s*r\b", 17),
    (r"tv-?14", 14),
    (r"pg-?13", 13),
    (r"tv-?pg|^(?:us-)?pg$", 10),
    (r"tv-?y7", 7),
    (r"전체|^all$|^(?:us-)?g$|tv-?g|tv-?y\b", 0),
]


def rating_age(rating):
    """'KR-18', '15', '청소년관람불가', 'R', 'TV-MA' 같은 등급을 나이 숫자로 바꿈. 모르면 None"""
    if not rating:
        return None
    r = rating.strip().lower()
    r2 = re.sub(r"^[a-z]{2}-", "", r)          # 'kr-18' → '18'
    for pat, age in RATING_WORDS:
        if re.search(pat, r) or re.search(pat, r2):
            return age
    m = re.search(r"(\d{1,2})", r2)
    if m:
        return int(m.group(1))
    return None


def move_merge(src, dst):
    """폴더(또는 파일)를 옮기되, 대상 폴더가 이미 있으면 안의 파일만 합침"""
    if os.path.isfile(src):
        if os.path.exists(dst):
            return False
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
        return True
    if not os.path.exists(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
        return True
    for root, dirs, files in os.walk(src):
        for f in files:
            s_ = os.path.join(root, f)
            d_ = os.path.join(dst, os.path.relpath(s_, src))
            if not os.path.exists(d_):
                os.makedirs(os.path.dirname(d_), exist_ok=True)
                shutil.move(s_, d_)
    shutil.rmtree(src, ignore_errors=True)
    return True


def sort_by_rating(args, target, key, mapping, existing):
    """Jellyfin이 받아온 관람등급을 보고 제한등급 작품을 제한 폴더로 옮김"""
    import urllib.error
    limit = args.restrict_age
    print(f"\n=== 관람등급 확인 ({limit}세 이상 → 제한 폴더) ===")
    pairs = [
        (os.path.join(target, MOVIE_DIR), os.path.join(target, R_MOVIE_DIR), "Movie"),
        (os.path.join(target, SHOW_DIR), os.path.join(target, R_SHOW_DIR), "Series"),
    ]
    count = 0
    no_rating = 0
    for normal_dir, restricted_dir, itype in pairs:
        inner_root = to_jellyfin_path(normal_dir, mapping, args.map)
        if not inner_root:
            continue
        libs = [lib for lib in existing if inner_root in (lib.get("Locations") or [])]
        for lib in libs:
            try:
                res = jf_request(args.url, key, "GET", "/Items", params={
                    "ParentId": lib.get("ItemId"), "Recursive": "true",
                    "IncludeItemTypes": itype, "Fields": "Path,OfficialRating",
                    "EnableImages": "false"}) or {}
            except (urllib.error.HTTPError, OSError) as e:
                print(f"[{lib.get('Name')}] 작품 목록을 가져오지 못했습니다: {e}")
                continue
            for item in res.get("Items") or []:
                path = item.get("Path") or ""
                if not path.startswith(inner_root + "/"):
                    continue
                age = rating_age(item.get("OfficialRating"))
                if age is None:
                    no_rating += 1
                    continue
                if age < limit:
                    continue
                # 이 앱이 정리한 구조: Movies/작품폴더/파일, TV_OTT/작품폴더
                rel = path[len(inner_root) + 1:]
                top = rel.split("/", 1)[0]
                host_src = from_jellyfin_path(inner_root + "/" + top, mapping, args.map)
                if not host_src or not os.path.exists(host_src):
                    continue
                host_dst = os.path.join(restricted_dir, top)
                kind = "영화" if itype == "Movie" else "시리즈"
                print(f"[제한등급 {kind}] {item.get('Name')} ({item.get('OfficialRating')})\n    → {os.path.relpath(host_dst, target)}")
                if args.run:
                    try:
                        if move_merge(host_src, host_dst):
                            count += 1
                    except OSError as e:
                        print(f"    !! 실패: {e}")
                else:
                    count += 1
    if no_rating:
        print(f"(아직 등급 정보가 없는 작품 {no_rating}개는 다음 실행 때 다시 확인합니다)")
    if not count:
        print("새로 옮길 제한등급 작품이 없습니다.")
    return count


def jf_request(url, key, method, path, params=None, body=None):
    import json
    import urllib.parse
    import urllib.request
    full = url.rstrip("/") + path
    if params:
        full += "?" + urllib.parse.urlencode(params, doseq=True)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(full, data=data, method=method)
    req.add_header("Authorization", f'MediaBrowser Token="{key}"')
    req.add_header("X-Emby-Token", key)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        return json.loads(raw) if raw.strip() else None


def register_libraries(args, target, moved=0):
    import urllib.error
    print("\n=== Jellyfin 라이브러리 등록 ===")
    key = args.api_key or os.environ.get("JELLYFIN_API_KEY")
    if not key:
        print("API 키가 없어 건너뜁니다. --api-key 키값 을 붙여 주세요.")
        return

    mapping = read_volume_map()
    libraries = [
        (args.movie_lib, "movies", os.path.join(target, MOVIE_DIR)),
        (args.show_lib, "tvshows", os.path.join(target, SHOW_DIR)),
    ]
    restricted_libs = [
        (args.restrict_movie_lib, "movies", os.path.join(target, R_MOVIE_DIR)),
        (args.restrict_show_lib, "tvshows", os.path.join(target, R_SHOW_DIR)),
    ]

    try:
        existing = jf_request(args.url, key, "GET", "/Library/VirtualFolders") or []
    except urllib.error.HTTPError as e:
        print(f"Jellyfin 접속 실패 ({e.code}). API 키를 확인하세요.")
        return
    except OSError as e:
        print(f"Jellyfin에 연결할 수 없습니다: {e}\n  --url 주소를 확인하세요. (지금: {args.url})")
        return

    changed = False

    # 이름이 바뀐 예전 폴더 경로를 Jellyfin 라이브러리에서 빼기
    for old_host in getattr(args, "renamed_from", []):
        old_inner = to_jellyfin_path(old_host, mapping, args.map)
        if not old_inner:
            continue
        for lib in existing:
            if old_inner in (lib.get("Locations") or []):
                if not args.run:
                    print(f"[{lib.get('Name')}] 예전 경로 제거 예정: {old_inner}")
                    continue
                try:
                    jf_request(args.url, key, "DELETE", "/Library/VirtualFolders/Paths",
                               params={"name": lib.get("Name"), "path": old_inner,
                                       "refreshLibrary": "false"})
                    lib["Locations"].remove(old_inner)
                    print(f"[{lib.get('Name')}] 예전 경로 제거: {old_inner}")
                    changed = True
                except urllib.error.HTTPError as e:
                    print(f"[{lib.get('Name')}] 예전 경로 제거 실패 ({e.code})")

    # 관람등급 보고 제한 폴더로 옮기기
    rmoved = 0
    if args.restrict_age:
        rmoved = sort_by_rating(args, target, key, mapping, existing)
        moved += rmoved if args.run else 0

    for name, ctype, host_dir in libraries + restricted_libs:
        if args.run and not os.path.isdir(host_dir):
            continue
        if (name, ctype, host_dir) in restricted_libs and not os.path.isdir(host_dir) and not rmoved:
            continue
        inner = to_jellyfin_path(host_dir, mapping, args.map)
        if inner is None:
            print(f"[{name}] Jellyfin이 볼 수 있는 경로를 찾지 못했습니다: {host_dir}")
            if mapping:
                print("  Jellyfin에 연결된 폴더:")
                for h, i in mapping:
                    if not h.startswith(UMBREL_ROOT + "/app-data"):
                        print(f"    {h}  →  {i}")
                print("  대상 폴더를 위 폴더 안으로 지정하거나, --map 서버경로=내부경로 를 붙이세요.")
            else:
                print("  --map 서버경로=내부경로 를 붙여 주세요. 예) --map /home/umbrel/umbrel/home/Downloads=/downloads")
            continue

        # 이미 같은 경로가 등록된 라이브러리가 있으면 건너뜀
        if any(inner in (lib.get("Locations") or []) for lib in existing):
            print(f"[{name}] 이미 등록됨: {inner}")
            continue

        same_name = next((lib for lib in existing if lib.get("Name") == name), None)
        if not args.run:
            what = "폴더 추가" if same_name else "새로 만들기"
            print(f"[{name}] ({ctype}) {what} 예정: {inner}")
            continue

        try:
            if same_name:
                jf_request(args.url, key, "POST", "/Library/VirtualFolders/Paths",
                           params={"refreshLibrary": "false"},
                           body={"Name": name, "PathInfo": {"Path": inner}})
                print(f"[{name}] 기존 라이브러리에 폴더 추가: {inner}")
            else:
                options = {
                    "PreferredMetadataLanguage": "ko",
                    "MetadataCountryCode": "KR",
                    "EnableRealtimeMonitor": True,
                    "PathInfos": [{"Path": inner}],
                }
                if ctype == "movies":
                    options["AutomaticallyAddToCollection"] = True
                jf_request(args.url, key, "POST", "/Library/VirtualFolders",
                           params={"name": name, "collectionType": ctype,
                                   "paths": [inner], "refreshLibrary": "false"},
                           body={"LibraryOptions": options})
                print(f"[{name}] 라이브러리 생성: {inner}")
            changed = True
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")[:200]
            print(f"[{name}] 등록 실패 ({e.code}) {detail}")
            print("  Jellyfin 안에서 이 경로가 보이지 않을 수 있습니다. --map 값을 확인하세요.")

    # 새 파일을 반영하도록 전체 라이브러리 스캔
    if args.run and (changed or moved):
        try:
            jf_request(args.url, key, "POST", "/Library/Refresh")
            print("라이브러리 스캔을 시작했습니다. 몇 분 뒤 Jellyfin에서 확인하세요.")
        except OSError as e:
            print(f"스캔 요청 실패: {e}")
    elif args.run:
        print("새로 정리된 파일이 없어 스캔은 생략합니다.")


def main():
    global SHOW_DIR
    ap = argparse.ArgumentParser(description="Jellyfin용 영화/시리즈 자동 정리")
    ap.add_argument("source", help="정리할 영상이 있는 폴더 (하위 폴더 포함)")
    ap.add_argument("target", help="Movies / TV_OTT 폴더를 만들 위치")
    ap.add_argument("--run", action="store_true", help="실제로 옮기기 (없으면 미리보기만)")
    ap.add_argument("--copy", action="store_true", help="옮기지 않고 복사하기")
    ap.add_argument("--keep-empty", action="store_true", help="정리 후 빈 폴더를 지우지 않기")
    ap.add_argument("--api-key", help="Jellyfin API 키 (넣으면 라이브러리 자동 등록)")
    ap.add_argument("--url", default="http://localhost:8096", help="Jellyfin 주소 (기본 http://localhost:8096)")
    ap.add_argument("--map", help="경로 변환 직접 지정: 서버경로=Jellyfin내부경로")
    ap.add_argument("--movie-lib", default="영화", help="영화 라이브러리 이름 (기본: 영화)")
    ap.add_argument("--show-lib", default="시리즈", help="시리즈 라이브러리 이름 (기본: 시리즈)")
    ap.add_argument("--show-dir", default=SHOW_DIR, help="시리즈를 모을 폴더 이름 (기본: TV_OTT)")
    ap.add_argument("--restrict-age", type=int, default=0,
                    help="이 나이 이상 등급(예: 18=청소년관람불가)은 제한 폴더로 옮김 (0=끄기)")
    ap.add_argument("--restrict-movie-lib", default="영화(19)", help="제한등급 영화 라이브러리 이름")
    ap.add_argument("--restrict-show-lib", default="시리즈(19)", help="제한등급 시리즈 라이브러리 이름")
    ap.add_argument("--min-age", type=int, default=0,
                    help="최근 N분 안에 바뀐 파일은 건너뜀 (업로드·다운로드 중인 파일 보호, 자동 실행 때 10 권장)")
    args = ap.parse_args()

    source = os.path.abspath(args.source)
    target = os.path.abspath(args.target)
    if not os.path.isdir(source):
        sys.exit(f"원본 폴더가 없습니다: {source}")

    SHOW_DIR = args.show_dir

    # 예전 시리즈 폴더(Shows)를 새 이름으로 바꾸기
    renamed_from = []
    for old in OLD_SHOW_DIRS:
        old_path = os.path.join(target, old)
        new_path = os.path.join(target, SHOW_DIR)
        if old != SHOW_DIR and os.path.isdir(old_path):
            if os.path.exists(new_path):
                print(f"※ {old} 폴더와 {SHOW_DIR} 폴더가 둘 다 있습니다. {old} 안의 파일은 직접 옮겨 주세요.")
            else:
                print(f"[폴더 이름 변경] {old} → {SHOW_DIR}")
                if args.run:
                    os.rename(old_path, new_path)
                renamed_from.append(old_path)
    args.renamed_from = renamed_from

    mode = "실행" if args.run else "미리보기"
    print(f"=== Jellyfin 정리 [{mode}] ===")
    print(f"원본: {source}")
    print(f"대상: {target}\n")

    log_lines = []
    moved = skipped = 0
    action = shutil.copy2 if args.copy else shutil.move

    for root, dirs, files in os.walk(source):
        # 이미 정리된 대상 폴더는 다시 건드리지 않음
        dirs[:] = [d for d in dirs
                   if not os.path.abspath(os.path.join(root, d)).startswith(
                       tuple(os.path.join(target, d) for d in [MOVIE_DIR, SHOW_DIR, R_MOVIE_DIR, R_SHOW_DIR] + OLD_SHOW_DIRS))
                   and not d.startswith(".")]
        for f in sorted(files):
            stem, ext = os.path.splitext(f)
            if ext.lower() not in VIDEO_EXT:
                continue
            src = os.path.join(root, f)
            if is_sample(src, stem):
                continue
            if args.min_age:
                try:
                    if time.time() - os.path.getmtime(src) < args.min_age * 60:
                        print(f"[대기-아직 올라가는 중] {f}")
                        continue
                except OSError:
                    continue

            info = parse(stem)
            dst = destination(info, ext.lower(), target)
            if os.path.abspath(src) == os.path.abspath(dst):
                continue

            kind = "영화" if info["type"] == "movie" else "시리즈"
            rel_dst = os.path.relpath(dst, target)
            if os.path.exists(dst):
                print(f"[건너뜀-이미있음] {f}\n    → {rel_dst}")
                skipped += 1
                continue

            print(f"[{kind}] {f}\n    → {rel_dst}")
            pairs = [(src, dst)]
            for sub_path, suffix in find_subtitles(src):
                sub_dst = os.path.splitext(dst)[0] + suffix
                if not os.path.exists(sub_dst):
                    print(f"    + 자막 {os.path.basename(sub_path)}")
                    pairs.append((sub_path, sub_dst))

            if args.run:
                try:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    for s, d in pairs:
                        action(s, d)
                        log_lines.append(f"{s}\t->\t{d}")
                    moved += 1
                except OSError as e:
                    print(f"    !! 실패: {e}")
                    skipped += 1
            else:
                moved += 1

    # 빈 폴더 정리 (원본 폴더 자체는 남김)
    if args.run and not args.copy and not args.keep_empty:
        for root, dirs, files in os.walk(source, topdown=False):
            if root == source or root == target or root.startswith(target + os.sep):
                continue
            try:
                leftover = [x for x in os.listdir(root)
                            if not x.lower().endswith((".nfo", ".txt", ".jpg", ".png", ".url"))]
                if not leftover:
                    shutil.rmtree(root)
            except OSError:
                pass

    print(f"\n정리 대상 {moved}개, 건너뜀 {skipped}개")
    if args.run and log_lines:
        log_path = os.path.join(target, f"정리기록_{datetime.now():%Y%m%d_%H%M%S}.txt")
        with open(log_path, "w", encoding="utf-8") as fp:
            fp.write("\n".join(log_lines))
        print(f"기록 파일: {log_path}")
    if args.api_key or os.environ.get("JELLYFIN_API_KEY"):
        register_libraries(args, target, moved if args.run else 0)
    if not args.run:
        print("\n※ 미리보기입니다. 결과가 맞으면 끝에 --run 을 붙여 다시 실행하세요.")


if __name__ == "__main__":
    main()
