#!/usr/bin/env python3
"""从网易云音乐抓取某位艺人的全部发行与歌词，生成歌词库（.lrc / .txt / index.md）。

用法：python3 -I scripts/fetch_lyrics.py [--artist 郁乐队] [--out lyrics]
"""

import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = "https://music.163.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Referer": "https://music.163.com/",
    "Cookie": "os=pc; appver=2.9.7",
}
TZ = timezone(timedelta(hours=8))
DELAY = 0.3
# lv=1 / kv=1 对较新的歌返回空歌词，必须用 -1
LYRIC_PARAMS = {"os": "pc", "lv": -1, "kv": -1, "tv": -1}
STAMP = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?(?:-\d+)?\]")
TAG = re.compile(r"^\[[a-zA-Z]+:[^\]]*\]$")
CREDIT = re.compile(r"[^：:]{1,20}[：:].*")
CREDIT_LINE = re.compile(r"^[^：:，。！？；、\s]{1,16}(?:\s*[/&＆]\s*[^：:，。！？；、\s]{1,16})*\s*[：:]")
INSTRUMENTAL_TITLE = re.compile(r"器乐|Instrumental|Intro|Outro|前奏|间奏|伴奏", re.I)


def api(path, params=None) -> dict:
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    attempt = 0
    while True:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("code") != 200:
                raise RuntimeError(f"code {data.get('code')}")
            time.sleep(DELAY)
            return data
        except (OSError, ValueError, RuntimeError):
            attempt += 1
            if attempt == 3:
                raise
            time.sleep(3 * attempt)


def day(ms):
    return datetime.fromtimestamp(ms / 1000, TZ).strftime("%Y-%m-%d")


def clock(ms):
    minute, second = divmod(ms // 1000, 60)
    return f"{minute}:{second:02d}"


def safe(name):
    return re.sub(r"\s+", " ", re.sub(r"[/\\\0]", "／", name)).strip(" .")


def find_artist(name):
    artists = api("/api/search/get/web", {"s": name, "type": 100, "limit": 10})["result"]["artists"]
    hit = next((a for a in artists if a["name"] == name), None)
    if not hit:
        sys.exit(f"未找到艺人：{name}")
    return hit["id"]


def load_album(album_id, keep=None):
    """keep 给定时只保留其中的歌曲，并把专辑标记为合辑。"""
    data = api(f"/api/v1/album/{album_id}")
    album = data["album"]
    return {
        "id": album_id,
        "name": album["name"],
        "type": "合辑" if keep else {"Single": "单曲"}.get(album["type"], album["type"]),
        "date": day(album["publishTime"]),
        "company": album.get("company"),
        "songs": [s for s in data["songs"] if not keep or s["id"] in keep],
    }


def stray_albums(artist_id, name, known):
    """署名本艺人、却不在其发行列表里的歌（多收录在群星合辑中），按所属专辑归并。"""
    found = {}
    offset = 0
    while True:
        params = {"s": name, "type": 1, "limit": 100, "offset": offset}
        songs = (api("/api/search/get/web", params).get("result") or {}).get("songs") or []
        for song in songs:
            if song["id"] not in known and any(a["id"] == artist_id for a in song["artists"]):
                found.setdefault(song["album"]["id"], set()).add(song["id"])
        if len(songs) < 100:
            break
        offset += 100
    return [load_album(album_id, keep) for album_id, keep in sorted(found.items())]


def collect(artist_id, name):
    params = {"limit": 200, "offset": 0}
    releases = [load_album(a["id"]) for a in api(f"/api/artist/albums/{artist_id}", params)["hotAlbums"]]
    known = {s["id"] for r in releases for s in r["songs"]}
    releases += stray_albums(artist_id, name, known)
    releases.sort(key=lambda r: (r["date"], r["id"]))
    return releases


def kind(release):
    if release["type"] == "合辑":
        return "compilation"
    return "album" if release["type"] in ("专辑", "EP") else "single"


def release_dir(release):
    if kind(release) == "album":
        return Path(f"{release['date'][:4]} {safe(release['name'])}（{release['type']}）")
    folder = "合辑" if kind(release) == "compilation" else "单曲"
    return Path(folder) / f"{release['date']} {safe(release['name'])}"


def lyric_rows(text):
    """→ [(毫秒, 文本)]，去掉 LRC 元信息标签和空行；无时间轴的行毫秒为 None。"""
    rows = []
    for line in text.splitlines():
        if TAG.match(line.strip()):
            continue
        ms, pos = None, 0
        while match := STAMP.match(line, pos):
            ms = (int(match[1]) * 60 + int(match[2])) * 1000 + int((match[3] or "0").ljust(3, "0"))
            pos = match.end()
        if body := line[pos:].strip():
            if body.rstrip("：:") != "歌词正文":  # 网易云歌词编辑器的分节标记，不是歌词
                rows.append((ms, body))
    return rows


def classify(data, title):
    """→ ('ok' | 'pure_music' | 'missing')，原文行，译文行。"""
    rows = lyric_rows((data.get("lrc") or {}).get("lyric") or "")
    trans = lyric_rows((data.get("tlyric") or {}).get("lyric") or "")
    # 器乐版只会返回“纯音乐，请欣赏”，或开头几秒的制作信息
    only_credits = rows and all(ms is not None and ms <= 10_000 and CREDIT.fullmatch(text) for ms, text in rows)
    if data.get("pureMusic") or data.get("nolyric") or "纯音乐，请欣赏" in [t for _, t in rows]:
        return "pure_music", rows, trans
    if only_credits:
        return ("pure_music" if INSTRUMENTAL_TITLE.search(title) else "missing"), rows, trans
    return ("ok" if rows else "missing"), rows, trans


def render_txt(song, release, number, rows, trans):
    trans_by_ms = {ms: text for ms, text in trans if ms is not None}
    body = []
    for ms, text in rows:
        body.append(text)
        if ms in trans_by_ms:
            body.append("译：" + trans_by_ms[ms])
    artists = "/".join(a["name"] for a in song["ar"])
    return "\n".join([f"《{song['name']}》", f"{artists} · {release['name']}（{release['type']}，{release['date']}）第 {number} 首", "", *body, ""])


def fetch_release(out, release):
    folder = out / release_dir(release)
    stems = set()
    tracks = []
    for index, song in enumerate(release["songs"], 1):
        number = int(song["no"] or index) if kind(release) == "compilation" else index
        data = api("/api/song/lyric", LYRIC_PARAMS | {"id": song["id"]})
        status, rows, trans = classify(data, song["name"])
        track = {
            "song": song,
            "number": number,
            "status": status,
            "translated": bool(trans),
            "lines": [text for _, text in rows if not CREDIT_LINE.match(text) and not text.startswith("<")],
        }
        if status == "ok":
            folder.mkdir(parents=True, exist_ok=True)
            stem = f"{number:02d} {safe(song['name'])}"
            if stem in stems:
                stem += f" ({song['id']})"
            stems.add(stem)
            base = f"{release_dir(release)}/{stem}"
            (folder / f"{stem}.lrc").write_text(data["lrc"]["lyric"], encoding="utf-8")
            (folder / f"{stem}.txt").write_text(render_txt(song, release, number, rows, trans), encoding="utf-8")
            track.update(txt=f"{base}.txt", lrc=f"{base}.lrc")
        tracks.append(track)
    release["tracks"] = tracks


def write_lines(path, releases):
    """把全部歌词按歌分块写进一个文件，对话时一次读完即可。

    不含制作信息、译文和歌名（歌与歌之间只用 --- 隔开）；重复的行只留第一次出现的那条
    （副歌反复、单曲版与专辑版相同的行都算重复），没有独有歌词的歌不再单列。
    """
    blocks, seen = [], set()
    for release in releases:
        for track in release["tracks"]:
            if track["status"] != "ok":
                continue
            fresh = []
            for text in track["lines"]:
                if text not in seen:
                    seen.add(text)
                    fresh.append(text)
            if fresh:
                blocks.append("\n".join(fresh))
    path.write_text("\n\n---\n\n".join(blocks) + "\n", encoding="utf-8")


def write_index(path, artist, releases, now):
    count = lambda status: sum(t["status"] == status for r in releases for t in r["tracks"])
    total = sum(len(r["tracks"]) for r in releases)
    lines = [
        f"# {artist} 歌词索引",
        "",
        f"- 来源：网易云音乐，抓取于 {now:%Y-%m-%d}",
        f"- {len(releases)} 个发行、{total} 个曲目：{count('ok')} 首有歌词，{count('pure_music')} 首纯音乐"
        + (f"，{count('missing')} 首暂无歌词" if count("missing") else ""),
        "",
    ]
    for title, group in (("专辑 / EP", "album"), ("单曲", "single"), ("合辑", "compilation")):
        lines.append(f"## {title}")
        lines.append("")
        for release in (r for r in releases if kind(r) == group):
            meta = [release["date"]] + ([release["company"]] if release["company"] else [])
            lines += [
                f"### {release_dir(release).name}",
                "",
                " · ".join(meta + [f"[网易云专辑页]({BASE}/album?id={release['id']})"]),
                "",
                "| # | 歌曲 | 时长 | 歌词 |",
                "|---|---|---|---|",
            ]
            for track in release["tracks"]:
                song = track["song"]
                title = song["name"].replace("|", "\\|")
                if track["status"] == "ok":
                    lyric = " · ".join(f"[{label}](<{track[label]}>)" for label in ("txt", "lrc"))
                    if track["translated"]:
                        lyric += " · 含译文"
                else:
                    lyric = "纯音乐" if track["status"] == "pure_music" else "暂无歌词"
                lines.append(f"| {track['number']} | {title} | {clock(song['dt'])} | {lyric} |")
            lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="抓取某位艺人在网易云音乐上的全部发行与歌词")
    parser.add_argument("--artist", default="郁乐队")
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parent.parent / "lyrics")
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    artist_id = find_artist(args.artist)
    releases = collect(artist_id, args.artist)
    for release in releases:
        fetch_release(args.out, release)
        stats = Counter(t["status"] for t in release["tracks"])
        report = f"有歌词 {stats['ok']}，纯音乐 {stats['pure_music']}"
        print(f"{release_dir(release)}: {report}" + (f"，暂无歌词 {stats['missing']}" if stats["missing"] else ""))
    write_index(args.out / "index.md", args.artist, releases, datetime.now(TZ))
    write_lines(args.out / "lines.txt", releases)


if __name__ == "__main__":
    main()
