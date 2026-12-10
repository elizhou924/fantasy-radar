"""ESPN 公開數據：本季逐場 box score 和近期賽程。

stats.nba.com 和 cdn.nba.com 常常擋掉自動抓取（逾時或 403），ESPN 的公開 API
穩定很多。輸出的格式跟 NBA 官方 leaguegamelog 一樣，引擎不用改。

球員 ID 盡量對回 NBA 官方 ID（用名字比對上季資料），這樣上季和本季的數據才接得起來。
對不到的（例如新秀）用 "espn:xxxx"。
"""
import json
import re
import time
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = HERE / "nba" / "espn_cache"
API = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/"

# ESPN 縮寫 → NBA 官方三碼（賽程和引擎都用 NBA 官方的）
ABBR = {"GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "UTAH": "UTA", "WSH": "WAS"}

SUFFIX = re.compile(r"\b(jr|sr|ii|iii|iv|v)\b")


def norm(name):
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z ]", " ", s)
    return " ".join(SUFFIX.sub(" ", s).split())


def get(url, tries=4):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.load(r)
        except Exception as e:      # 網路偶發錯誤就重試
            last = e
            time.sleep(1 + 2 * i)
    raise RuntimeError(f"ESPN 讀取失敗：{url}（{last}）")


def counts_for_fantasy(event):
    """NBA 盃冠軍賽不算例行賽數據，Yahoo 也不計分；八強和四強則照算。"""
    comp = (event.get("competitions") or [{}])[0]
    notes = " ".join(n.get("headline", "") for n in comp.get("notes", []))
    return not ("Cup" in notes and "Championship" in notes)


def scoreboard(day):
    events = get(f"{API}scoreboard?dates={day.strftime('%Y%m%d')}").get("events", [])
    return [e for e in events if counts_for_fantasy(e)]


def games_on(day):
    """某一天（美東日期）的所有比賽：對戰組合、比分、進行到第幾節。給網頁上方的賽事列用。"""
    out = []
    for e in get(f"{API}scoreboard?dates={day.strftime('%Y%m%d')}", tries=2).get("events", []):
        comp = (e.get("competitions") or [{}])[0]
        st = e.get("status", {}).get("type", {})
        side = {}
        for t in comp.get("competitors", []):
            ab = t["team"]["abbreviation"]
            rec = (t.get("records") or [{}])[0].get("summary", "")
            side[t["homeAway"]] = {"abbr": ABBR.get(ab, ab), "logo": ab.lower(),
                                   "score": t.get("score", ""), "record": rec}
        if "home" in side and "away" in side:
            out.append({"id": e.get("id"), "state": st.get("state"), "detail": st.get("shortDetail", ""),
                        "start": e.get("date"), "away": side["away"], "home": side["home"]})
    out.sort(key=lambda g: (g["start"] or "", g["id"] or ""))
    return out


def box(event_id):
    """已經結束的比賽不會再變，存下來，下次就不用再抓。"""
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"{event_id}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    data = get(f"{API}summary?event={event_id}").get("boxscore", {})
    path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    return data


def made_att(s):
    try:
        m, a = s.split("-")
        return int(m), int(a)
    except (ValueError, AttributeError):
        return 0, 0


def as_int(s):
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return 0


def rows_from_box(bx, game_id, day, id_of):
    rows = []
    for team in bx.get("players", []):
        abbr = team["team"]["abbreviation"]
        abbr = ABBR.get(abbr, abbr)
        for block in team.get("statistics", []):
            labels = block.get("names") or block.get("labels") or []
            for a in block.get("athletes", []):
                st = a.get("stats") or []
                if a.get("didNotPlay") or len(st) != len(labels):
                    continue
                v = dict(zip(labels, st))
                mins = as_int(v.get("MIN"))
                if mins <= 0:
                    continue
                fgm, fga = made_att(v.get("FG"))
                tpm, tpa = made_att(v.get("3PT"))
                ftm, fta = made_att(v.get("FT"))
                name = a["athlete"]["displayName"]
                rows.append({
                    "PLAYER_ID": id_of(name, a["athlete"]["id"]), "PLAYER_NAME": name,
                    "TEAM_ABBREVIATION": abbr, "GAME_ID": f"espn:{game_id}", "GAME_DATE": day,
                    "MIN": mins, "FGM": fgm, "FGA": fga, "FG3M": tpm, "FG3A": tpa,
                    "FTM": ftm, "FTA": fta, "REB": as_int(v.get("REB")), "AST": as_int(v.get("AST")),
                    "STL": as_int(v.get("STL")), "BLK": as_int(v.get("BLK")),
                    "TOV": as_int(v.get("TO")), "PTS": as_int(v.get("PTS")),
                })
    return rows


def make_id_map(known_rows):
    """名字 → NBA 官方 ID。同名不同人就放棄對應，避免接錯人的數據。"""
    ids = {}
    for r in known_rows:
        if isinstance(r["PLAYER_ID"], int):
            ids.setdefault(norm(r["PLAYER_NAME"]), set()).add(r["PLAYER_ID"])
    unique = {k: next(iter(v)) for k, v in ids.items() if len(v) == 1}
    return lambda name, espn_id: unique.get(norm(name), f"espn:{espn_id}")


def season_gamelog(start, end, known_rows, log=print):
    """start ~ end（含）每天的比賽，回傳 leaguegamelog 格式的逐場記錄。"""
    id_of = make_id_map(known_rows)
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    with ThreadPoolExecutor(6) as ex:
        boards = list(ex.map(scoreboard, days))
    games = []
    for day, events in zip(days, boards):
        for e in events:
            if (e.get("season") or {}).get("type", 2) != 2:      # 季前賽、季後賽不算
                continue
            if e.get("status", {}).get("type", {}).get("completed"):
                games.append((e["id"], day.isoformat()))
    log(f"    ESPN：{len(days)} 天、{len(games)} 場已結束的比賽")
    with ThreadPoolExecutor(6) as ex:
        boxes = list(ex.map(lambda g: box(g[0]), games))
    rows = []
    for (gid, day), bx in zip(games, boxes):
        rows.extend(rows_from_box(bx, gid, day, id_of))
    return rows


def upcoming(start, days=21):
    """未來幾週的賽程 {球隊: [日期]}。NBA 盃淘汰賽的對手確定後，這裡才會出現。
    只算例行賽（季前賽、季後賽 Yahoo 不計分）。"""
    span = [start + timedelta(days=i) for i in range(days)]
    with ThreadPoolExecutor(6) as ex:
        boards = list(ex.map(scoreboard, span))
    out = {}
    for day, events in zip(span, boards):
        for e in events:
            if (e.get("season") or {}).get("type", 2) != 2:
                continue
            for c in e.get("competitions", [{}])[0].get("competitors", []):
                abbr = c["team"]["abbreviation"]
                out.setdefault(ABBR.get(abbr, abbr), set()).add(day.isoformat())
    return {t: sorted(d) for t, d in out.items()}


def season_schedule(season):
    """整季例行賽賽程（NBA 官方的賽程檔被擋時用）。season 例如 "2027-28"：10/1 ~ 隔年 4/30 每天問一次。"""
    y = int(season[:4])
    start = date(y, 10, 1)
    teams = upcoming(start, (date(y + 1, 4, 30) - start).days + 1)
    dates = sorted({d for ds in teams.values() for d in ds})
    return {"season": season, "teams": teams,
            "first": dates[0] if dates else None, "last": dates[-1] if dates else None}
