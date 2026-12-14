#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
网易云「每日推荐」-> Apple Music 曲目匹配 -> 输出手机端可直接消费的清单

产出（仓库根目录下）：
  daily/YYYY-MM-DD.q.txt   每行一个检索串「歌名 歌手」，供 iOS 快捷指令逐行读取
  daily/YYYY-MM-DD.txt     每行「歌名 - 歌手 - 专辑」，可粘进 ClipTunes / TuneMyMusic 的文本导入
  raw/YYYY-MM-DD.json      结构化数据，日后改做全自动写入时复用

环境变量：
  NETEASE_COOKIE  必填，网易云网页登录后的 cookie 串
  NCM_API_BASE    默认 http://127.0.0.1:3000（本地 ncm-api 地址）
  STOREFRONT      默认 cn（Apple Music 商店区域）
"""

import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

CN_TZ = timezone(timedelta(hours=8))
API = os.environ.get("NCM_API_BASE", "http://127.0.0.1:3000").rstrip("/")
COOKIE = (os.environ.get("NETEASE_COOKIE") or "").strip()
STOREFRONT = os.environ.get("STOREFRONT", "cn").strip() or "cn"
ROOT = Path(__file__).resolve().parent.parent

UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")

NAME_OK = 0.85      # 歌名相似度下限
ARTIST_OK = 0.55    # 歌手相似度下限
DUR_TOL = 6.0       # 时长容差（秒）


def fail(msg: str) -> None:
    print(f"[FAIL] {msg}", file=sys.stderr)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(f"### 日推导出失败\n\n{msg}\n")
    sys.exit(1)


def get_json(url: str, tries: int = 3, wait: float = 2.0):
    last = None
    for i in range(tries):
        try:
            req = Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            last = exc
            if i + 1 < tries:
                time.sleep(wait * (i + 1))
    raise RuntimeError(str(last))


QUALIFIERS = ("live", "remaster", "remastered", "acoustic", "instrumental",
              "demo", "cover", "karaoke", "mono", "stereo", "edit")


def full_norm(text: str) -> str:
    """保留括号内容与版本限定词，只做大小写和标点归一。"""
    s = unicodedata.normalize("NFKC", text or "").lower()
    s = re.sub(r"[·・\-—_/\\、,，.。!！?？'\"“”‘’&+|~]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def base_norm(text: str) -> str:
    """剥掉括号注释、feat 与版本限定词，用于跨平台命名差异兜底。"""
    s = full_norm(text)
    s = re.sub(r"[（(\[【].*?[)）\]】]", " ", s)
    s = re.sub(r"\b(feat|ft|featuring|version)\b", " ", s)
    s = re.sub(r"\b(" + "|".join(QUALIFIERS) + r")\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def qualifiers(text: str) -> set:
    t = full_norm(text)
    return {q for q in QUALIFIERS if re.search(rf"\b{q}", t)}


def name_similarity(src: str, dst: str) -> float:
    """原版与现场版、remaster 版必须能区分，否则靠时长决胜太偶然。"""
    score = max(sim(full_norm(src), full_norm(dst)), sim(base_norm(src), base_norm(dst)) * 0.97)
    q_src, q_dst = qualifiers(src), qualifiers(dst)
    if q_src and q_dst and not (q_src & q_dst):
        score -= 0.12
    elif q_src and not q_dst:
        score -= 0.10
    elif q_dst and not q_src:
        score -= 0.05
    return score


def sim(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def artist_sim(raw_artist: str, candidate: str) -> float:
    parts = [p for p in re.split(r"[/&,、;；]", raw_artist or "") if p.strip()]
    if not parts:
        parts = [raw_artist or ""]
    return max(sim(base_norm(p), base_norm(candidate)) for p in parts)


def pick_songs(data: dict) -> list:
    body = data.get("data") if isinstance(data.get("data"), dict) else data
    return body.get("dailySongs") or body.get("recommend") or []


def fetch_daily() -> list:
    if not COOKIE:
        fail("缺少 NETEASE_COOKIE 环境变量，无法取每日推荐。")
    query = urlencode({"cookie": COOKIE, "timestamp": int(time.time() * 1000)})
    try:
        data = get_json(f"{API}/recommend/songs?{query}")
    except Exception as exc:  # noqa: BLE001
        fail(f"调用网易云接口失败（ncm-api 是否已启动？）：{exc}")

    code = data.get("code")
    songs = pick_songs(data)
    if not songs:
        fail(f"未取到每日推荐数据（code={code}），多半是 cookie 失效，请更新 NETEASE_COOKIE。"
             f"返回片段：{json.dumps(data, ensure_ascii=False)[:300]}")
    print(f"取到 {len(songs)} 首每日推荐")
    return songs


def flatten(song: dict) -> dict:
    artists = song.get("ar") or song.get("artists") or []
    names = [a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name")]
    album_obj = song.get("al") or song.get("album") or {}
    album = album_obj.get("name", "") if isinstance(album_obj, dict) else str(album_obj or "")
    duration = song.get("dt") or song.get("duration") or 0
    try:
        duration = int(duration)
    except (TypeError, ValueError):
        duration = 0
    return {
        "id": song.get("id"),
        "name": (song.get("name") or "").strip(),
        "artists": names,
        "artist": " / ".join(names),
        "album": (album or "").strip(),
        "duration_ms": duration,
    }


def match_apple(song: dict) -> dict:
    term = f"{song['name']} {song['artists'][0] if song['artists'] else ''}".strip()
    if not term:
        return {}
    query = urlencode({
        "term": term,
        "country": STOREFRONT,
        "media": "music",
        "entity": "song",
        "limit": 5,
    })
    try:
        res = get_json(f"https://itunes.apple.com/search?{query}", tries=2)
    except Exception:  # noqa: BLE001
        return {}

    best, best_score = None, 0.0
    for cand in res.get("results", []):
        name_score = name_similarity(song["name"], cand.get("trackName", ""))
        artist_score = artist_sim(song["artist"], cand.get("artistName", ""))
        if name_score < NAME_OK or artist_score < ARTIST_OK:
            continue
        dur_diff = 0.0
        if song["duration_ms"] and cand.get("trackTimeMillis"):
            dur_diff = abs(song["duration_ms"] / 1000.0 - cand["trackTimeMillis"] / 1000.0)
            if dur_diff > DUR_TOL:
                continue
        score = name_score * 0.6 + artist_score * 0.3 + max(0.0, 1 - dur_diff / 12) * 0.1
        if score > best_score:
            best, best_score = cand, score

    if not best:
        return {}
    return {
        "title": best.get("trackName", ""),
        "artist": best.get("artistName", ""),
        "album": best.get("collectionName", ""),
        "url": best.get("trackViewUrl", ""),
        "score": round(best_score, 3),
    }


def main() -> int:
    today = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    songs = [flatten(s) for s in fetch_daily()]
    songs = [s for s in songs if s["name"]]

    matched_count = 0
    q_lines, txt_lines, records = [], [], []
    for idx, song in enumerate(songs, 1):
        match = match_apple(song)
        if match:
            matched_count += 1
        artist_main = song["artists"][0] if song["artists"] else ""
        query_line = re.sub(r"[\t\r\n]+", " ", f"{match.get('title') or song['name']} {match.get('artist') or artist_main}").strip()
        q_lines.append(query_line)
        label = "OK " if match else "-- "
        txt_lines.append(f"{label}{song['name']} - {song['artist']} - {song['album']}".rstrip(" -"))
        records.append({**song, "apple": match})
        print(f"[{idx:02d}/{len(songs)}] {'命中' if match else '未匹配'}  {song['name']} - {song['artist']}")
        time.sleep(0.6)

    (ROOT / "daily").mkdir(exist_ok=True)
    (ROOT / "raw").mkdir(exist_ok=True)

    q_path = ROOT / "daily" / f"{today}.q.txt"
    t_path = ROOT / "daily" / f"{today}.txt"
    j_path = ROOT / "raw" / f"{today}.json"

    q_path.write_text("\n".join(q_lines) + "\n", encoding="utf-8")
    t_path.write_text("\n".join(txt_lines) + "\n", encoding="utf-8")
    j_path.write_text(json.dumps({
        "date": today,
        "storefront": STOREFRONT,
        "total": len(songs),
        "matched": matched_count,
        "songs": records,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    rate = matched_count / len(songs) * 100 if songs else 0
    print(f"\n{ today }  共 {len(songs)} 首，预匹配 {matched_count} 首（{rate:.0f}%）")
    print(f"清单：{q_path.relative_to(ROOT)}  {t_path.relative_to(ROOT)}")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(f"## {today} 每日推荐\n\n")
            f.write(f"- 共 {len(songs)} 首，预匹配 {matched_count} 首（{rate:.0f}%）\n")
            f.write(f"- 清单：`daily/{today}.q.txt`（供快捷指令）、`daily/{today}.txt`（供 ClipTunes 文本导入）\n")
            miss = [f"{r['name']} - {r['artist']}" for r in records if not r["apple"]]
            if miss:
                f.write(f"\n未预匹配 {len(miss)} 首，快捷指令会走模糊搜索兜底：\n\n")
                for m in miss:
                    f.write(f"- {m}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
