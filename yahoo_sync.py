"""從 Yahoo 讀聯盟的最新狀態，寫成 leagues/yahoo_*.json 給 analyze.py 用。

讀的東西：計分類別、先發位置數、換人上限、全聯盟陣容、本週對手和目前比分、
自由球員前 100 名、傷兵狀態。每次跑都是當下最新的，不用手動維護。

    python3 yahoo_sync.py              # 同步 LEAGUES 裡的聯盟
    python3 yahoo_sync.py && python3 analyze.py --all --html
"""
import json
import os
import sys
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import yahoo_connect as Y  # noqa: E402

# 要分析的聯盟：用「名字」找，不寫死代碼。Yahoo 每季都會給續約的聯盟新代碼，
# 每次執行都會去問 Yahoo「這個帳號本季有哪些 NBA 聯盟」，名字含下面任一個的就分析。
# 想加別的聯盟，把它名字的一部分加進來（大小寫、表情符號都不影響）。
LEAGUE_NAMES = [
    "can i get a hoyya",
    "熊族俱樂部",
]
# 備用：聯盟改了名字也找得到。Yahoo 會記錄每個聯盟是從哪一個續約來的（renew 欄位），
# 是從下面這些續約來的也算。每季的代碼都記上去，改名也不會斷
KNOWN_KEYS = [
    "466.l.15374", "478.l.51283",   # can i get a hoyya（2025-26、2026-27）
    "466.l.68434", "478.l.51284",   # 熊族俱樂部
]

FA_COUNT = 100                         # 自由球員抓前幾名（Yahoo 一次最多給 25）
OUT_STATUS = {"O", "INJ", "SUSP", "NA"}  # 這週確定不會上場
IL_SLOTS = {"IL", "IL+"}               # 放在傷兵位置的人不能先發
BENCH_SLOTS = {"BN"} | IL_SLOTS

# Yahoo 球隊縮寫 → NBA 官方三碼（只列不一樣的）
TEAM_ABBR = {"GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "PHO": "PHX", "UTAH": "UTA", "WSH": "WAS"}

# Yahoo stat_id → 分析程式用的欄位
COUNT_IDS = {"10": "FG3M", "9": "FG3A", "12": "PTS", "15": "REB", "16": "AST",
             "17": "STL", "18": "BLK", "19": "TOV", "27": "DD", "28": "TD"}
PAIR_IDS = {"9004003": ("FGM", "FGA"), "9007006": ("FTM", "FTA")}

LEAGUE_DIR = HERE / "leagues"


def flat(node):
    """把 Yahoo 拆成一堆小 dict 的物件攤平（同名欄位取第一個）。"""
    out = {}
    for d in Y.walk(node):
        for k, v in d.items():
            if not isinstance(v, (dict, list)) and k not in out:
                out[k] = v
    return out


def players_in(node):
    out = []
    for x in Y.walk(node):
        if "player" not in x or not isinstance(x["player"], list):
            continue
        p = x["player"]
        meta = flat(p[0])
        full = next((d["full"] for d in Y.walk(p[0]) if "full" in d), None)
        slot = None
        for d in Y.walk(p[1:]):
            if "selected_position" in d:
                slot = next((z["position"] for z in Y.walk(d["selected_position"]) if "position" in z), None)
        status = meta.get("status")
        out.append({"name": full, "team": meta.get("editorial_team_abbr"),
                    "status": status if isinstance(status, str) else "",
                    "pos": meta.get("display_position") or "",
                    "slot": slot, "key": meta.get("player_key"),
                    "cant_cut": str(meta.get("is_undroppable", "0")) == "1"})
    return out


def team_stats(team_node):
    raw = {}
    for d in Y.walk(team_node):
        if "stat" in d and isinstance(d["stat"], dict):
            raw[str(d["stat"]["stat_id"])] = d["stat"].get("value")
    out = {}
    for sid, key in COUNT_IDS.items():
        if sid in raw:
            out[key] = num(raw[sid])
    for sid, (made, att) in PAIR_IDS.items():
        if sid in raw and raw[sid] and "/" in str(raw[sid]):
            m, a = str(raw[sid]).split("/")
            out[made], out[att] = num(m), num(a)
    return out


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0          # Yahoo 沒有數據時給 "-" 或空字串


def future_weeks(tok, key, meta, settings, names):
    """之後每一週（只到例行賽最後一週；季後賽對手要打完才知道）的對戰組合和日期。"""
    try:
        cur = int(meta.get("current_week") or 0)
        last = int(meta.get("end_week") or 0)
        if str(settings.get("uses_playoff", "0")) == "1" and settings.get("playoff_start_week"):
            last = int(settings["playoff_start_week"]) - 1
        out = []
        for wk in range(cur + 1, last + 1):
            sb = Y.api(tok, f"league/{key}/scoreboard;week={wk}")
            ms, start, end = [], None, None
            for x in Y.walk(sb):
                if "matchup" in x and isinstance(x["matchup"], dict):
                    m = x["matchup"]
                    start, end = m.get("week_start"), m.get("week_end")
                    sides = [t["team"] for t in Y.walk(m) if "team" in t and isinstance(t["team"], list)]
                    keys = [flat(t[0]).get("team_key") for t in sides]
                    if len(sides) == 2 and all(k in names for k in keys):
                        ms.append({"a": names[keys[0]], "b": names[keys[1]]})
            if ms and start and end:
                out.append({"week": wk, "start": start, "end": end, "matchups": ms})
        return out
    except Exception as e:      # noqa: BLE001
        print(f"  之後幾週的對戰抓取失敗（不影響本週分析）：{e}")
        return []


def market_ranks(tok, key):
    """已被選走的球員在 Yahoo 的排名：季前排名（OR，大家心中的身價）和本季實際排名（AR）。
    交易建議用來判斷「這筆交易對方會不會接受」。回傳 {球員: [OR, AR]}"""
    out = {}
    for i, sort in enumerate(["OR", "AR"]):
        rank = 0
        for start in range(0, 500, 25):
            page = players_in(Y.api(tok, f"league/{key}/players;status=T;sort={sort};start={start};count=25"))
            for p in page:
                rank += 1
                out.setdefault(p["name"], [None, None])[i] = rank
            if len(page) < 25:
                break
    return out


def standings(tok, key, names):
    """目前戰績：每一類贏一次算一勝（Yahoo 的 head-to-head 類別制），只含已經打完的週次。"""
    try:
        r = Y.api(tok, f"league/{key}/standings")
        out = {}
        for x in Y.walk(r):
            if "team" not in x or not isinstance(x["team"], list):
                continue
            k = flat(x["team"][0]).get("team_key")
            ts = next((d["team_standings"] for d in Y.walk(x["team"]) if "team_standings" in d), None)
            if k in names and isinstance(ts, dict):
                ot = ts.get("outcome_totals") or {}
                out[names[k]] = [int(num(ot.get("wins"))), int(num(ot.get("losses"))),
                                 int(num(ot.get("ties"))), int(num(ts.get("rank")))]
        return out
    except Exception as e:      # noqa: BLE001
        print(f"  戰績抓取失敗（季後賽機率會先不顯示）：{e}")
        return {}


def sync(tok, key, my_team_key):
    s = Y.api(tok, f"league/{key}/settings")
    meta = Y.merged(s, "league")
    settings = Y.merged(s, "settings")
    stats = [d for d in Y.walk(s) if "stat_id" in d and "display_name" in d]
    cats = [x["display_name"] for x in stats if str(x.get("is_only_display_stat", "0")) != "1"]
    slots = sum(int(d.get("count", 0)) for d in Y.walk(s)
                if "position" in d and "count" in d and d["position"] not in BENCH_SLOTS)
    # 陣容位置（PG/SG/G/SF/PF/F/C/Util…），檢查交易後位置排不排得滿
    positions = [[d["position"], int(d.get("count", 0))] for d in Y.walk(s)
                 if "position" in d and "count" in d and d["position"] not in BENCH_SLOTS and isinstance(d["position"], str)]
    wtime = int(settings.get("waiver_time") or 0)
    waiver = "faab" if str(settings.get("uses_faab", "0")) == "1" else ("none" if wtime == 0 else "rolling")

    # 全聯盟陣容：球隊強弱排名要看每一隊
    r = Y.api(tok, f"league/{key}/teams/roster")
    names, teams, unavailable, questionable, nba_team, adds_used = {}, {}, [], [], {}, {}
    pinfo = {}      # 球員名 → [Yahoo 傷病狀態, 守備位置, 陣容位置]
    key_name, cant_cut = {}, []
    for x in Y.walk(r):
        if "team" not in x or not isinstance(x["team"], list):
            continue
        tmeta = flat(x["team"][0])
        tname = tmeta["name"]
        if tname in teams:                       # 隊名撞名時加上編號區分
            tname = f"{tname} ({tmeta['team_key'].split('.')[-1]})"
        names[tmeta["team_key"]] = tname
        roster = players_in(x["team"][1:])
        teams[tname] = [p["name"] for p in roster]
        # 這週已經用掉幾次換人（Yahoo 的 roster_adds）
        ra = next((d["roster_adds"] for d in Y.walk(x["team"][0]) if "roster_adds" in d), None)
        adds_used[tname] = int(num(ra.get("value"))) if isinstance(ra, dict) else 0
        for p in roster:
            key_name[p["key"]] = p["name"]
            if p["cant_cut"]:
                cant_cut.append(p["name"])
            nba_team[p["name"]] = p["team"]
            pinfo[p["name"]] = [p["status"], p["pos"], p["slot"] or ""]
            if p["status"] in OUT_STATUS or p["slot"] in IL_SLOTS:
                unavailable.append(p["name"])
            elif p["status"]:
                questionable.append(f"{p['name']}（{p['status']}）")

    # 本週對戰：全聯盟每一場都存，網頁上每一隊都能看自己的分析
    sb = Y.api(tok, f"league/{key}/scoreboard")
    mine, matchups = None, []
    for x in Y.walk(sb):
        if "matchup" in x and isinstance(x["matchup"], dict):
            m = x["matchup"]
            sides = [t["team"] for t in Y.walk(m) if "team" in t and isinstance(t["team"], list)]
            keys = [flat(t[0]).get("team_key") for t in sides]
            if len(sides) == 2 and all(k in names for k in keys):
                matchups.append({"a": names[keys[0]], "b": names[keys[1]],
                                 "score_a": team_stats(sides[0]), "score_b": team_stats(sides[1])})
            if my_team_key in keys and mine is None:
                mine = (m, sides, keys)
    if not mine:
        # 季後賽被淘汰或輪空：自己沒有對戰，就先用這週的第一場當預設畫面，其他隊照常分析
        if not matchups:
            print(f"■ {meta.get('name')}：這週沒有任何對戰（休賽或還沒開打），略過\n")
            return False
        for x in Y.walk(sb):
            if "matchup" in x and isinstance(x["matchup"], dict):
                m = x["matchup"]
                sides = [t["team"] for t in Y.walk(m) if "team" in t and isinstance(t["team"], list)]
                keys = [flat(t[0]).get("team_key") for t in sides]
                if len(sides) == 2 and all(k in names for k in keys):
                    mine = (m, sides, keys)
                    my_team_key = keys[0]
                    print(f"  你這週沒有對戰，預設畫面改用 {names[my_team_key]}")
                    break
    m, sides, keys = mine
    me_i = keys.index(my_team_key)
    opp_key = keys[1 - me_i]

    # 自由球員（Yahoo 排名前 N），傷兵直接排除
    fas = []
    for start in range(0, FA_COUNT, 25):
        page = players_in(Y.api(tok, f"league/{key}/players;status=A;sort=AR;start={start};count=25"))
        if not page:
            break
        fas.extend(page)
    free = [p["name"] for p in fas if p["status"] not in OUT_STATUS]
    for p in fas:
        nba_team[p["name"]] = p["team"]
        pinfo.setdefault(p["name"], [p["status"], p["pos"], ""])
    # 球員目前在哪一隊以 Yahoo 為準：被交易後還沒上場的人，NBA 數據裡還是舊球隊
    nba_team = {n: TEAM_ABBR.get(t.upper(), t.upper()) for n, t in nba_team.items() if t}

    future = future_weeks(tok, key, meta, settings, names)
    stand = standings(tok, key, names)
    # 季後賽每一週的日期：算球員季後賽有幾場比賽
    po_weeks = []
    if str(settings.get("uses_playoff", "0")) == "1":
        ps, pe = int(num(settings.get("playoff_start_week"))), int(num(meta.get("end_week")))
        gw = Y.api(tok, f"game/{key.split('.')[0]}/game_weeks")
        for d in Y.walk(gw):
            if "game_week" in d:
                w = flat(d["game_week"])
                if ps <= int(num(w.get("week"))) <= pe:
                    po_weeks.append([int(num(w["week"])), w["start"], w["end"]])
    ranks = market_ranks(tok, key)
    # 這個聯盟的選秀順位：朋友之間談交易常拿「第幾輪選的」來比身價
    draft = {}
    for d in Y.walk(Y.api(tok, f"league/{key}/draftresults")):
        if "draft_result" in d:
            x = flat(d["draft_result"])
            n = key_name.get(x.get("player_key"))
            if n and x.get("round"):
                draft[n] = [int(num(x["round"])), int(num(x["pick"]))]
    uses_po = str(settings.get("uses_playoff", "0")) == "1"

    cfg = {
        "_source": "yahoo",
        "_synced": datetime.now(ZoneInfo("Asia/Taipei")).isoformat(timespec="seconds"),
        "_league_key": key,
        "name": meta.get("name"),
        "categories": cats,
        "roster_slots": slots,
        "weekly_adds": int(settings["max_weekly_adds"]) if settings.get("max_weekly_adds") else None,
        "waiver": waiver,
        "waiver_days": wtime,
        "recently_dropped": [],
        "week_start": m.get("week_start"),
        "week_end": m.get("week_end"),
        "my_team": names[my_team_key],
        "opponent": names[opp_key],
        "teams": teams,
        "free_agents": free,
        "unavailable": sorted(set(unavailable)),
        "questionable": questionable,
        "current_score": {"mine": team_stats(sides[me_i]), "opponent": team_stats(sides[1 - me_i])},
        "matchups": matchups,
        "adds_used": adds_used,
        "player_info": pinfo,
        "player_teams": nba_team,
        "current_week": int(meta.get("current_week") or 0),
        "future_weeks": future,
        "standings": stand,
        "market_ranks": ranks,
        "draft": draft,
        "cant_cut": sorted(set(cant_cut)),
        "positions": positions,
        "playoff_weeks": sorted(po_weeks),
        "trade_end": meta.get("trade_end_date") or settings.get("trade_end_date"),
        "playoff_teams": int(num(settings.get("num_playoff_teams"))) if uses_po else 0,
        "playoff_start": int(num(settings.get("playoff_start_week"))) if uses_po else 0,
    }
    path = LEAGUE_DIR / f"yahoo_{key.split('.')[-1]}.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"■ {cfg['name']}　{cfg['my_team']} vs {cfg['opponent']}")
    print(f"  對戰 {cfg['week_start']} ~ {cfg['week_end']}　{len(matchups)} 場對戰　{len(teams)} 隊陣容　"
          f"自由球員 {len(free)} 人（另有 {len(fas) - len(free)} 位傷兵排除）")
    print(f"  傷兵不計入 {len(cfg['unavailable'])} 人　出賽存疑 {len(questionable)} 人")
    print(f"  → {path.relative_to(HERE)}\n")
    return True


def norm(s):
    """比對聯盟名字用：只留文字和數字、轉小寫，表情符號和空白不影響。"""
    return "".join(ch for ch in unicodedata.normalize("NFKC", s or "").lower() if ch.isalnum())


def find_leagues(tok):
    """這個帳號「本季」的 NBA 聯盟裡，要分析的那些：[(league_key, 我的 team_key, 名字)]。"""
    r = Y.api(tok, "users;use_login=1/games;game_keys=nba/leagues")
    leagues = [d for d in Y.walk(r) if "league_key" in d and "name" in d]
    mine = Y.api(tok, "users;use_login=1/games;game_keys=nba/teams")
    my_team = {}
    for d in Y.walk(mine):
        if "team_key" in d:
            my_team[d["team_key"].rsplit(".t.", 1)[0]] = d["team_key"]
    want = [norm(n) for n in LEAGUE_NAMES]
    known = {k.replace(".l.", "_") for k in KNOWN_KEYS}
    out, seen = [], set()
    for lg in leagues:
        key = lg["league_key"]
        if key in seen:
            continue
        hit = any(w and w in norm(lg["name"]) for w in want) or key in KNOWN_KEYS or lg.get("renew") in known
        if not hit:
            continue
        seen.add(key)
        if key not in my_team:
            print(f"跳過 {lg['name']}（{key}）：你在這個聯盟沒有球隊")
            continue
        if lg.get("draft_status") != "postdraft":
            print(f"跳過 {lg['name']}（{key}）：還沒選秀，新球季開打後會自動開始分析")
            continue
        out.append((key, my_team[key], lg["name"]))
    return out


def main():
    cid, secret = Y.load_keys()
    tok = Y.get_token(cid, secret)
    LEAGUE_DIR.mkdir(exist_ok=True)

    found = find_leagues(tok)
    print(f"本季找到 {len(found)} 個要分析的聯盟：{'、'.join(n for _, _, n in found) or '（無）'}\n")
    # 換季時舊的聯盟檔案要清掉，不然會把上一季的聯盟也算進去
    keep = {f"yahoo_{k.split('.')[-1]}.json" for k, _, _ in found}
    active = 0
    for key, team_key, _ in found:
        if sync(tok, key, team_key):
            active += 1
    if active:
        for p in LEAGUE_DIR.glob("yahoo_*.json"):
            if p.name not in keep:
                p.unlink()
    # 給 GitHub Actions 看：休賽季沒有東西可以分析，就不更新網站（網頁會停在最後一次的結果）
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh:
        with open(gh, "a", encoding="utf-8") as f:
            f.write(f"active={1 if active else 0}\n")
    if not active:
        print("目前沒有進行中的聯盟（休賽季或新球季還沒開打），網站維持最後一次的結果。")
        return
    print("完成。接著跑：python3 analyze.py --all --html")


if __name__ == "__main__":
    main()
