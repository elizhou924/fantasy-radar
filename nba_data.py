"""抓 NBA 官方數據：逐場記錄、賽程、傷病狀態，存成本機快取。

執行：python3 nba_data.py            # 抓缺的、更新今天的
      python3 nba_data.py --refresh  # 全部重抓

只用 Python 內建模組。資料存在 nba/ 資料夾：
  nba/gamelog_<上季>.json    上季逐場（抓一次就不會變）
  nba/gamelog_<本季>.json    本季逐場（每天更新）
  球季依今天日期自動判斷（9 月起算新球季），見 engine.season_of
  nba/schedule.json          本季賽程
  nba/players.json           球員 ID、球隊、位置
"""
import gzip
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
OUT = HERE / "nba"

sys.path.insert(0, str(HERE))
from engine import CURRENT_SEASON, PRIOR_SEASON  # noqa: E402  依日期自動判斷，換季不用改

STATS = "https://stats.nba.com/stats/"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
    "Referer": "https://www.nba.com/",
    "Origin": "https://www.nba.com",
    "x-nba-stats-origin": "stats",
    "x-nba-stats-token": "true",
    "Accept": "application/json, text/plain, */*",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "en-US,en;q=0.9",
}

# stats.nba.com 時好時壞，逾時和 5xx 都要重試
def fetch(url, tries=5, timeout=90):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body)
        except Exception as e:
            last = e
            if i < tries - 1:
                wait = 2 + 3 * i
                print(f"    第 {i + 1} 次失敗（{type(e).__name__}），{wait} 秒後重試")
                time.sleep(wait)
    raise RuntimeError(f"連續 {tries} 次失敗：{type(last).__name__} {last}")


def table(payload, index=0):
    """把 resultSets 的 headers + rowSet 轉成 dict 清單。"""
    rs = payload["resultSets"][index] if "resultSets" in payload else payload["resultSet"]
    cols = rs["headers"]
    return [dict(zip(cols, row)) for row in rs["rowSet"]]


def save(name, data):
    OUT.mkdir(exist_ok=True)
    path = OUT / name
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    size = path.stat().st_size / 1_048_576
    print(f"    存成 nba/{name}（{size:.1f} MB）")


def load(name):
    path = OUT / name
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return None


def get_gamelog(season):
    url = (f"{STATS}leaguegamelog?Counter=1000&DateFrom=&DateTo=&Direction=DESC&LeagueID=00"
           f"&PlayerOrTeam=P&Season={season}&SeasonType=Regular+Season&Sorter=DATE")
    rows = table(fetch(url))
    keep = ("PLAYER_ID", "PLAYER_NAME", "TEAM_ABBREVIATION", "GAME_ID", "GAME_DATE", "MIN",
            "FGM", "FGA", "FG3M", "FG3A", "FTM", "FTA", "REB", "AST", "STL", "BLK", "TOV", "PTS")
    return [{k: r.get(k) for k in keep} for r in rows]


def get_players(season):
    url = (f"{STATS}commonallplayers?IsOnlyCurrentSeason=1&LeagueID=00&Season={season}")
    rows = table(fetch(url, tries=1, timeout=15))   # 非必要資料，被擋就別等
    return [{"id": r["PERSON_ID"], "name": r["DISPLAY_FIRST_LAST"],
             "team": r.get("TEAM_ABBREVIATION") or "FA",
             "from": r.get("FROM_YEAR"), "to": r.get("TO_YEAR")} for r in rows]


def get_schedule(season):
    """用 cdn.nba.com 的靜態賽程，比 stats API 穩定。回傳 {球隊: [比賽日期]}。

    球季初每隊只會有 80 場：NBA Cup 的淘汰賽也算例行賽，但對戰隊伍要到 12 月
    才決定，在賽程裡是 TBD，所以抓不到隊名。這是正常的，不是漏抓。
    """
    data = fetch("https://cdn.nba.com/static/json/staticData/scheduleLeagueV2_1.json", tries=2, timeout=30)
    tag = season[:4]  # 2026-27 -> 2026
    by_team = {}
    dates = set()
    for gd in data["leagueSchedule"]["gameDates"]:
        for g in gd["games"]:
            # 只要例行賽（gameId 開頭 002），排除季前賽和明星賽
            if not str(g.get("gameId", "")).startswith("002"):
                continue
            day = g["gameDateTimeEst"][:10]
            if not day.startswith(tag) and not day.startswith(str(int(tag) + 1)):
                continue
            dates.add(day)
            for side in ("homeTeam", "awayTeam"):
                abbr = g[side].get("teamTricode")
                if abbr:
                    by_team.setdefault(abbr, []).append(day)
    for t in by_team:
        by_team[t] = sorted(set(by_team[t]))
    return {"season": season, "teams": by_team,
            "first": min(dates) if dates else None, "last": max(dates) if dates else None}


def get_injuries():
    """傷病：用本季最近 10 天有沒有上場當作近似，真正的傷病報告要另外接。"""
    return {"note": "尚未接傷病來源，先用近期出賽狀況近似", "players": {}}


def summarize(name, rows):
    if not rows:
        print(f"    {name}：沒有資料")
        return
    dates = sorted({r["GAME_DATE"] for r in rows})
    games = len({r["GAME_ID"] for r in rows})
    players = len({r["PLAYER_ID"] for r in rows})
    print(f"    {name}：{len(rows)} 筆　{games} 場比賽　{players} 位球員　{dates[0]} ~ {dates[-1]}")


def main():
    refresh = "--refresh" in sys.argv
    OUT.mkdir(exist_ok=True)
    print(f"今天 {date.today()}　上季 {PRIOR_SEASON}　本季 {CURRENT_SEASON}\n")

    # 上季：打完就不會變，抓過就不用再抓
    name = f"gamelog_{PRIOR_SEASON}.json"
    rows = None if refresh else load(name)
    if rows:
        print(f"上季逐場：用現有快取")
    else:
        # 換季後的第一次：上季就是剛結束的那季。先用 ESPN 重建（快取裡大多已經有了），
        # 失敗才試 NBA 官方（stats.nba.com 常擋雲端主機）
        print(f"上季逐場：抓取中（整季資料，約 2 萬多筆）")
        try:
            import espn_data
            y = int(PRIOR_SEASON[:4])
            known = []
            for f in OUT.glob("gamelog_*.json"):
                known += load(f.name) or []
            rows = espn_data.season_gamelog(date(y, 10, 1), date(y + 1, 4, 30), known_rows=known)
            if not rows:
                raise RuntimeError("ESPN 沒有資料")
        except Exception as e:      # noqa: BLE001
            print(f"    ESPN 重建失敗（{e}），改用 NBA 官方")
            rows = get_gamelog(PRIOR_SEASON)
        save(name, rows)
    summarize("上季", rows)

    # 本季：每天都在變，每次都重抓。stats.nba.com 常常擋自動抓取，預設改用 ESPN；
    # 想用 NBA 官方的話加 --nba-stats
    name = f"gamelog_{CURRENT_SEASON}.json"
    today_et = datetime.now(ZoneInfo("America/New_York")).date()
    print(f"\n本季逐場：抓取中")
    cur = None
    if "--nba-stats" in sys.argv:
        try:
            cur = get_gamelog(CURRENT_SEASON)
        except RuntimeError as e:
            print(f"    NBA 官方抓取失敗（{e}），改用 ESPN")
    if cur is None:
        import espn_data
        old = load(name) or []
        first = min((r["GAME_DATE"] for r in old), default=None) or f"{CURRENT_SEASON[:4]}-10-01"
        end = today_et - timedelta(days=1)
        # 新球季還沒開打時（9、10 月）本季就是空的，分析會先全部用上季數據
        cur = espn_data.season_gamelog(date.fromisoformat(first), end, known_rows=rows + old) \
            if end >= date.fromisoformat(first) else []
    save(name, cur)
    summarize("本季", cur)

    # 球員名單：引擎沒用到，抓不到就算了
    print("\n球員名單：抓取中")
    try:
        players = get_players(CURRENT_SEASON)
        save("players.json", players)
        print(f"    {len(players)} 位球員")
    except RuntimeError as e:
        print(f"    略過（{e}）")

    # 賽程：NBA 官方整季賽程 + ESPN 未來三週（補上 NBA 盃淘汰賽這種原本是 TBD 的場次）
    print("\n賽程：抓取中")
    try:
        sched = get_schedule(CURRENT_SEASON)
        if not sched["teams"]:
            raise RuntimeError("NBA 官方還沒有本季賽程")
    except RuntimeError as e:
        sched = load("schedule.json")
        if sched and sched.get("season") == CURRENT_SEASON and sched.get("teams"):
            print(f"    NBA 官方抓取失敗（{e}），用現有快取")
        else:
            # 換季後快取是上一季的：改用 ESPN 每天的賽程拼出整季（大約 200 次查詢，之後會留在快取裡）
            print(f"    NBA 官方抓取失敗（{e}），快取不是本季的，改用 ESPN 重建整季賽程")
            import espn_data
            sched = espn_data.season_schedule(CURRENT_SEASON)
    try:
        import espn_data
        for team, days in espn_data.upcoming(today_et).items():
            sched["teams"][team] = sorted(set(sched["teams"].get(team, [])) | set(days))
        print("    已用 ESPN 補上未來三週")
    except RuntimeError as e:
        print(f"    ESPN 未來賽程失敗（{e}）")
    save("schedule.json", sched)
    teams = sched["teams"]
    if teams:
        counts = {t: len(d) for t, d in teams.items()}
        print(f"    {len(teams)} 隊　{sched['first']} ~ {sched['last']}　每隊 {min(counts.values())}-{max(counts.values())} 場")
        today = date.today().isoformat()
        week_end = (date.today() + timedelta(days=6)).isoformat()
        wk = {t: sum(1 for d in ds if today <= d <= week_end) for t, ds in teams.items()}
        hot = sorted(wk.items(), key=lambda x: -x[1])[:5]
        print(f"    未來 7 天場次最多：{'、'.join(f'{t} {n} 場' for t, n in hot)}")
    else:
        print("    沒有讀到賽程，可能是球季標記不同，需要檢查")

    print("\n完成。資料在 nba/ 資料夾。")


if __name__ == "__main__":
    main()
