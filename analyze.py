"""跑一個聯盟的完整分析：球隊強弱、本週對戰勝率、自由球員推薦、每日陣容。

執行：python3 analyze.py leagues/我的聯盟.json
      python3 analyze.py --all          分析 leagues/ 底下所有聯盟
      python3 analyze.py --json         同時輸出給網頁用的 web_data.json

聯盟設定怎麼寫，看 leagues/範例.json 的說明。
"""
import json
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # 讓 python3 -I 也找得到同目錄的 engine

import engine as E  # noqa: E402
LEAGUES = HERE / "leagues"

# 每位球員都試著換掉我陣容裡最弱的這幾個人，取最好的結果
DROP_CANDIDATES = 3


def load_league(path):
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    cfg["categories"] = [E.canon(c) for c in cfg["categories"]]
    unknown = [c for c in cfg["categories"] if c not in E.CATEGORIES]
    if unknown:
        raise SystemExit(f"{path}：不認得的類別 {unknown}。"
                         f"目前支援：{'、'.join(sorted(E.CATEGORIES))}")
    for key in ("my_team", "opponent", "teams"):
        if key not in cfg:
            raise SystemExit(f"{path}：缺少 {key}")
    for key in ("my_team", "opponent"):
        if cfg[key] not in cfg["teams"]:
            raise SystemExit(f"{path}：{key} 寫的「{cfg[key]}」不在 teams 裡")
    cfg.setdefault("roster_slots", 10)
    cfg.setdefault("weekly_adds", None)
    cfg.setdefault("waiver", "none")
    cfg.setdefault("waiver_days", 2)
    cfg.setdefault("recently_dropped", [])
    cfg.setdefault("current_score", None)
    cfg.setdefault("unavailable", [])
    return cfg


def apply_teams(cfg, stats, idx):
    """用 Yahoo 的球員所屬球隊覆蓋 NBA 數據裡的球隊。

    NBA 數據的球隊來自「最近一場比賽」，被交易後還沒上場的人（例如傷癒前）會是舊球隊，
    賽程就會算錯。Yahoo 的資料是即時的。回傳改了哪些人。
    """
    changed = []
    for name, abbr in (cfg.get("player_teams") or {}).items():
        p, _ = idx.find(name)
        if p and p["id"] in stats and stats[p["id"]].team_abbr != abbr:
            changed.append(f"{name} {stats[p['id']].team_abbr}→{abbr}")
            stats[p["id"]].team_abbr = abbr
    return changed


def resolve_rosters(cfg, idx):
    """把名字換成 player_id，並回報對不到的名字。"""
    rosters, problems = {}, []
    for team, names in cfg["teams"].items():
        ids = []
        for n in names:
            p, msg = idx.find(n)
            if p:
                ids.append(p["id"])
                if msg:
                    problems.append(f"  {team}：{msg}")
            else:
                problems.append(f"  {team}：{msg}")
        rosters[team] = ids
    return rosters, problems


def done_totals(roster, stats, sched, cats, slots, past_days, logs_by_day):
    """本週已打完的日子，實際累計了多少。

    沒有 Yahoo 資料時，假設每天都讓當天有比賽、價值最高的人先發。
    這是近似值，真實陣容可能不同。
    """
    total = defaultdict(float)
    for day in past_days:
        pool = []
        for pid in roster:
            b = stats.get(pid)
            if b and sched.plays_on(b.team_abbr, day):
                pool.append((E.player_value(b, cats), pid))
        pool.sort(reverse=True)
        for _, pid in pool[:slots]:
            row = logs_by_day.get((pid, day))
            if not row:
                continue
            reb, ast, pts = row.get("REB") or 0, row.get("AST") or 0, row.get("PTS") or 0
            stl, blk = row.get("STL") or 0, row.get("BLK") or 0
            tens = sum(1 for v in (pts, reb, ast, stl, blk) if v >= 10)
            total["DD"] += 1 if tens >= 2 else 0
            total["TD"] += 1 if tens >= 3 else 0
            for k in ("PTS", "REB", "AST", "STL", "BLK", "TOV", "FG3M",
                      "FGM", "FGA", "FTM", "FTA", "FG3A"):
                total[k] += float(row.get(k) or 0)
    return dict(total)


def evaluate(cats, my_done, my_proj, opp_done, opp_proj):
    """每個類別的預估結果和我贏的機率。"""
    out = []
    for c in cats:
        mine = E.cat_outcome(c, my_done, my_proj[0], my_proj[1])
        theirs = E.cat_outcome(c, opp_done, opp_proj[0], opp_proj[1])
        out.append({"cat": c, "mine": mine, "theirs": theirs,
                    "p": E.win_prob(c, mine, theirs)})
    return out


def fmt(cat, value):
    return f"{value:.3f}".lstrip("0") if E.CATEGORIES[cat]["kind"] == "ratio" else f"{value:.0f}"


def bar(p, width=12):
    n = round(p * width)
    return "█" * n + "·" * (width - n)


def analyze(cfg, stats, idx, sched, logs_by_day, verbose=True):
    cats = cfg["categories"]
    slots = cfg["roster_slots"]
    rosters, problems = resolve_rosters(cfg, idx)
    mon, sun, today = E.week_bounds()
    if cfg.get("week_start") and cfg.get("week_end"):
        # Yahoo 的對戰不一定是 7 天（例如 NBA 盃期間兩週併一場）
        mon, sun = date.fromisoformat(cfg["week_start"]), date.fromisoformat(cfg["week_end"])
    span = [mon + timedelta(days=i) for i in range((sun - mon).days + 1)]
    past = [d.isoformat() for d in span if d < today]
    rest = [d.isoformat() for d in span if d >= today]

    # 傷兵（Out、IL 位置）這週不會幫任何人得分：不排進投影、也不推薦撿
    out_ids, out_names = set(), []
    for n in cfg["unavailable"]:
        p, _ = idx.find(n)
        if p:
            out_ids.add(p["id"])
            out_names.append(n)

    owned = {pid for ids in rosters.values() for pid in ids}
    me = [p for p in rosters[cfg["my_team"]] if p not in out_ids]
    opp = [p for p in rosters[cfg["opponent"]] if p not in out_ids]
    my_out = [n for n in cfg["unavailable"] if n in cfg["teams"][cfg["my_team"]]]
    opp_out = [n for n in cfg["unavailable"] if n in cfg["teams"][cfg["opponent"]]]
    if cfg.get("free_agents"):
        # 直接貼 Yahoo 自由球員頁面的名單，最準
        free = []
        fa_note = ("Yahoo 前 100 名・不含傷兵" if cfg.get("_source") == "yahoo"
                   else "你提供的自由球員名單")
        for n in cfg["free_agents"]:
            p, msg = idx.find(n)
            if p and p["id"] in stats and p["id"] not in out_ids:
                free.append(p["id"])
            if msg:
                problems.append(f"  自由球員：{msg}")
    else:
        # 沒給名單就推：所有沒出現在任何陣容裡的球員
        free = [pid for pid in stats if pid not in owned and pid not in out_ids]
        fa_note = f"推估（{len(rosters)} 隊陣容以外的所有球員）"

    if cfg["current_score"]:
        my_done = {k: float(v) for k, v in cfg["current_score"].get("mine", {}).items()}
        opp_done = {k: float(v) for k, v in cfg["current_score"].get("opponent", {}).items()}
        score_source = "Yahoo 即時比分" if cfg.get("_source") == "yahoo" else "你提供的比分"
    else:
        my_done = done_totals(me, stats, sched, cats, slots, past, logs_by_day)
        opp_done = done_totals(opp, stats, sched, cats, slots, past, logs_by_day)
        score_source = "用實際出賽數據推估（假設每天先發最強的人）"

    my_proj = E.project(me, stats, sched, cats, slots, rest)
    opp_proj = E.project(opp, stats, sched, cats, slots, rest)
    base = evaluate(cats, my_done, (my_proj[0], my_proj[1]), opp_done, (opp_proj[0], opp_proj[1]))
    base_sum = sum(x["p"] for x in base)
    base_win = E.majority_prob([x["p"] for x in base])
    base_wtl = E.outcome_probs([x["p"] for x in base])

    # 自由球員：換掉我最弱的幾個人之一，重算
    drops = sorted(me, key=lambda pid: E.player_value(stats[pid], cats))[:DROP_CANDIDATES]
    wait_until = (today + timedelta(days=cfg["waiver_days"])).isoformat()
    dropped_ids = {idx.find(n)[0]["id"] for n in cfg["recently_dropped"] if idx.find(n)[0]}

    recs = []
    for fid in free:
        b = stats[fid]
        avail = {}
        if cfg["waiver"] != "none" and fid in dropped_ids:
            avail[fid] = wait_until
        games = sum(1 for d in rest
                    if sched.plays_on(b.team_abbr, d) and d >= avail.get(fid, d))
        if games == 0:
            continue
        best = None
        for drop in drops:
            trial = [p for p in me if p != drop] + [fid]
            pr = E.project(trial, stats, sched, cats, slots, rest, available=avail)
            cs = evaluate(cats, my_done, (pr[0], pr[1]), opp_done, (opp_proj[0], opp_proj[1]))
            total = sum(x["p"] for x in cs)
            if best is None or total > best["total"]:
                best = {"total": total, "drop": drop, "cats": cs}
        recs.append({
            "id": fid, "name": b.name, "team": b.team_abbr, "games": games,
            "gain": best["total"] - base_sum, "drop": drop_name(best["drop"], stats),
            "per_cat": {x["cat"]: x["p"] - base[i]["p"] for i, x in enumerate(best["cats"])},
            "value": E.player_value(b, cats) - E.player_value(stats[best["drop"]], cats),
            "available": avail.get(fid),
        })
    recs.sort(key=lambda r: -r["gain"])

    # 球隊強弱：各類別在聯盟裡排第幾
    per_team = {}
    for team, ids in rosters.items():
        agg = defaultdict(float)
        for pid in ids:
            b = stats.get(pid)
            if not b:
                continue
            for k in E.COUNT_STATS:
                agg[k] += b.mean.get(k, 0.0)
            for made, att in E.RATIO_PAIRS:
                agg[made] += b.mean.get(made, 0.0)
                agg[att] += b.mean.get(att, 0.0)
        per_team[team] = {c: E.cat_outcome(c, agg, {}, {})[0] for c in cats}
    ranks = {}
    for c in cats:
        mine = per_team[cfg["my_team"]][c]
        better = sum(1 for t, v in per_team.items()
                     if t != cfg["my_team"] and
                     (v[c] < mine if E.CATEGORIES[c].get("low") else v[c] > mine))
        ranks[c] = better + 1

    adds_left = None
    if cfg.get("weekly_adds") is not None:
        adds_left = max(0, cfg["weekly_adds"] - cfg.get("adds_used", {}).get(cfg["my_team"], 0))
    plan = stream_plan(me, recs, adds_left if adds_left is not None else 3, stats, sched, cats, slots,
                       rest, my_done, opp_done, (opp_proj[0], opp_proj[1]), base_sum, today)

    return {"cfg": cfg, "cats": cats, "base": base, "base_sum": base_sum, "base_win": base_win,
            "plan": plan, "adds_left": adds_left,
            "base_wtl": base_wtl,
            "recs": recs, "ranks": ranks, "teams": len(rosters), "days": my_proj[2],
            "rest": rest, "past": past, "score_source": score_source,
            "my_done": my_done, "opp_done": opp_done, "problems": problems,
            "free_count": len(free), "fa_note": fa_note, "stats": stats,
            "my_out": my_out, "opp_out": opp_out,
            "span": (mon.isoformat(), sun.isoformat())}


# 換人規劃：一次只看一個動作太短視。這裡用貪婪法排出整週的換人順序：
# 每一步都試「哪天撿誰、丟誰」，挑讓本週多贏最多類別的那一步，直到換人次數用完或沒有幫助。
PLAN_FA = 25          # 只從單次換人效果最好的前 25 位自由球員裡挑，速度才夠
PLAN_MIN_GAIN = 0.05  # 多贏不到 0.05 個類別的換人不值得用掉一次額度


def timeline_eval(base, actions, stats, sched, cats, slots, rest, my_done, opp_done, opp_proj):
    """依換人動作，逐日決定陣容，算本週各類別勝率總和。actions: [(day, add, drop)]"""
    mean, cvar, rvar = defaultdict(float), defaultdict(float), defaultdict(float)
    roster = list(base)
    seg_start = 0
    marks = sorted({a[0] for a in actions if a[0] in rest})
    bounds = [rest.index(d) for d in marks] + [len(rest)]
    applied = 0
    order = sorted(actions, key=lambda a: a[0])
    for end in bounds:
        days = rest[seg_start:end]
        if days:
            m, v, _ = E.project(roster, stats, sched, cats, slots, days)
            for k, x in m.items():
                mean[k] += x
            for k, x in v["count"].items():
                cvar[k] += x
            for k, x in v["ratio"].items():
                rvar[k] += x
        if end < len(rest):
            day = rest[end]
            while applied < len(order) and order[applied][0] == day:
                _, add, drop = order[applied]
                roster = [p for p in roster if p != drop] + [add]
                applied += 1
        seg_start = end
    cs = evaluate(cats, my_done, (dict(mean), {"count": dict(cvar), "ratio": dict(rvar)}),
                  opp_done, opp_proj)
    return sum(x["p"] for x in cs), cs


def stream_plan(me, recs, adds_left, stats, sched, cats, slots, rest, my_done, opp_done, opp_proj,
                base_sum, today):
    if not adds_left or not rest or not recs:
        return []
    # 美東傍晚之後當天的比賽多半開打了，今天撿人只能從明天開始算
    now = datetime.now(ZoneInfo("America/New_York"))
    first_ok = rest[0] if now.hour < 18 or rest[0] != today.isoformat() else (rest[1] if len(rest) > 1 else None)
    if first_ok is None:
        return []
    pool = [r["id"] for r in recs[:PLAN_FA]]
    keep_out = sorted(me, key=lambda pid: E.player_value(stats[pid], cats))[:DROP_CANDIDATES]
    actions, plan, cur = [], [], base_sum
    added = []
    for _ in range(adds_left):
        best = None
        drops = keep_out + [a for a in added if a not in [x[2] for x in actions]]
        live = {p for p in me}
        for d, a, x in sorted(actions, key=lambda t: t[0]):   # 只照日期排；球員 id 有數字也有字串，不能拿來比
            live.discard(x)
            live.add(a)
        for fid in pool:
            if fid in live or any(fid == a[2] for a in actions):
                continue
            b = stats[fid]
            for day in rest:
                if day < first_ok or not sched.plays_on(b.team_abbr, day):
                    continue
                for drop in drops:
                    # 丟的人要在那天之前還在陣容裡，而且串流的人至少要先打過一天
                    if drop in added:
                        add_day = next(d for d, a, _ in actions if a == drop)
                        if day <= add_day:
                            continue
                    elif drop in [x[2] for x in actions]:
                        continue
                    trial = actions + [(day, fid, drop)]
                    total, _ = timeline_eval(me, trial, stats, sched, cats, slots, rest,
                                             my_done, opp_done, opp_proj)
                    if best is None or total > best[0]:
                        best = (total, day, fid, drop)
                # 越早撿越多場；同一人只要試他的第一個可用比賽日
                break
        if not best or best[0] - cur < PLAN_MIN_GAIN:
            break
        total, day, fid, drop = best
        actions.append((day, fid, drop))
        added.append(fid)
        b = stats[fid]
        plan.append({"day": day, "add": b.name, "team": b.team_abbr,
                     "games": sum(1 for d in rest if d >= day and sched.plays_on(b.team_abbr, d)),
                     "drop": drop_name(drop, stats), "streamer": drop in added,
                     "gain": total - cur, "total": total})
        cur = total
    if plan:
        _, cs = timeline_eval(me, actions, stats, sched, cats, slots, rest, my_done, opp_done, opp_proj)
        plan_wtl = E.outcome_probs([x["p"] for x in cs])
        return {"steps": plan, "total": cur, "wtl": plan_wtl,
                "cats": {x["cat"]: x["p"] for x in cs}}
    return []


def drop_name(pid, stats):
    b = stats.get(pid)
    return b.name if b else str(pid)


def report(a):
    cfg, cats = a["cfg"], a["cats"]
    n = len(cats)
    print("=" * 66)
    print(f"{cfg['name']}　{cfg['my_team']} vs {cfg['opponent']}")
    print(f"對戰期間 {a['span'][0]} ~ {a['span'][1]}　剩 {len(a['rest'])} 天　{n} 個類別　"
          f"自由球員 {a['free_count']} 人（{a['fa_note']}）")
    print("=" * 66)

    if a["problems"]:
        print("\n名字對應需要確認（這些人沒有被算進去）：")
        print("\n".join(a["problems"]))

    w, t, l = a["base_wtl"]
    print(f"\n預估最終 {a['base_sum']:.1f}–{n - a['base_sum']:.1f}　"
          f"贏過半 {w * 100:.0f}%" + (f"　平手 {t * 100:.0f}%" if n % 2 == 0 else "") + f"　輸過半 {l * 100:.0f}%")
    print(f"目前比分來源：{a['score_source']}")
    if a["my_out"] or a["opp_out"]:
        print(f"傷兵不計入：我方 {'、'.join(a['my_out']) or '無'}　對手 {'、'.join(a['opp_out']) or '無'}")
    print()

    print(f"{'類別':<6}{'我 目前':>10}{'對手 目前':>11}{'我 預估':>10}{'對手 預估':>11}  勝率")
    for x in a["base"]:
        c = x["cat"]
        md = E.cat_outcome(c, a["my_done"], {}, {})[0]
        od = E.cat_outcome(c, a["opp_done"], {}, {})[0]
        print(f"{c:<7}{fmt(c, md):>9}{fmt(c, od):>11}{fmt(c, x['mine'][0]):>11}"
              f"{fmt(c, x['theirs'][0]):>11}  {bar(x['p'])} {x['p'] * 100:3.0f}%")

    enough = a["teams"] >= 4
    print(f"\n球隊強弱（{a['teams']} 隊中排第幾）")
    if not enough:
        print("  只填了 {} 隊，這個排名參考價值低。要看真正的強弱，"
              "把全聯盟每一隊的陣容都填進 teams。".format(a["teams"]))
    for c in cats:
        r = a["ranks"][c]
        mark = ""
        if enough:
            mark = "強" if r <= 3 else ("弱" if r >= a["teams"] - 2 else "")
        print(f"  {c:<7}第 {r:>2} 名  {bar(1 - (r - 1) / a['teams'])} {mark}")

    print(f"\n本週最值得撿的自由球員")
    print(f"{'':3}{'球員':<24}{'隊':<5}{'剩餘場次':>6}{'多贏類別':>10}  理由")
    for i, r in enumerate(a["recs"][:12], 1):
        gains = sorted(r["per_cat"].items(), key=lambda kv: -kv[1])
        # 寫成「勝率+N%」而不是「+N%」，免得 TO 這種越少越好的類別看起來像反過來
        up = [f"{c} 勝率+{v * 100:.0f}%" for c, v in gains[:2] if v > .02]
        down = [f"{c} 勝率{v * 100:.0f}%" for c, v in gains[-1:] if v < -.03]
        why = "、".join(up + down) or "小幅補強"
        wait = f"（{r['available']} 後才能用）" if r["available"] else ""
        print(f"{i:>2} {r['name']:<24}{r['team']:<5}{r['games']:>5}{r['gain']:>+10.3f}  "
              f"{why}{wait}　丟：{r['drop']}")

    print(f"\n每日陣容（先發 {cfg['roster_slots']} 位）")
    for d in a["days"]:
        diff = d["playing"] - cfg["roster_slots"]
        tag = f"浪費 {diff} 場" if diff > 0 else (f"空 {-diff} 格" if diff < 0 else "剛好")
        wd = "一二三四五六日"[datetime.strptime(d["day"], "%Y-%m-%d").weekday()]
        bench = ("　坐板凳：" + "、".join(drop_name(p, a["stats"]) for p in d["benched"])) if d["benched"] else ""
        print(f"  {d['day']}（{wd}）有比賽 {d['playing']:>2} 人　{tag}{bench}")
    print()


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    want_json = "--json" in sys.argv
    want_html = "--html" in sys.argv
    if "--all" in sys.argv or not args:
        # 底線開頭的是範本，不分析
        paths = sorted(p for p in LEAGUES.glob("*.json") if not p.name.startswith("_"))
        if not paths:
            raise SystemExit("leagues/ 沒有聯盟設定檔。先看 leagues/範例.json")
    else:
        paths = [Path(p) for p in args]

    print("載入 NBA 數據…")
    stats, players, idx = E.load_stats()
    sched = E.Schedule()
    cur = json.loads((E.NBA / f"gamelog_{E.CURRENT_SEASON}.json").read_text(encoding="utf-8"))
    logs_by_day = {(r["PLAYER_ID"], r["GAME_DATE"]): r for r in cur}
    print(f"  {len(stats)} 位球員　本季已打 {len({r['GAME_DATE'] for r in cur})} 天\n")

    leagues = []
    for p in paths:
        cfg = load_league(p)
        moved = apply_teams(cfg, stats, idx)
        if moved:
            print(f"依 Yahoo 更新所屬球隊：{'、'.join(moved)}")
        a = analyze(cfg, stats, idx, sched, logs_by_day)
        report(a)
        leagues.append(league_shape(cfg, a, every_team(cfg, stats, idx, sched, logs_by_day), stats, idx))
        leagues[-1]["currentWeek"] = cfg.get("current_week")
        leagues[-1]["futureWeeks"] = future_weeks(cfg, stats, idx, sched)

    if want_json or want_html:
        payload = {"generated": datetime.now(ZoneInfo("Asia/Taipei")).isoformat(timespec="seconds"),
                   "leagues": leagues, "games": today_games(), "nbaSched": nba_sched(sched, leagues)}
        if want_json:
            path = HERE / "web_data.json"
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"已輸出 {path.name}")
        if want_html:
            tpl = (HERE / "report_template.html").read_text(encoding="utf-8")
            html = tpl.replace("__DATA__", json.dumps(payload, ensure_ascii=False))
            path = HERE / "report.html"
            path.write_text(html, encoding="utf-8")
            # site/ 只放網頁本身，要公開（GitHub Pages）的就是這個資料夾，金鑰和憑證不會跟著出去
            site = HERE / "site"
            site.mkdir(exist_ok=True)
            (site / "index.html").write_text(html, encoding="utf-8")
            # 網頁開著時會定期讀這個小檔案，發現有新版本就自動更新
            (site / "version.json").write_text(json.dumps({"generated": payload["generated"]}), encoding="utf-8")
            print(f"已輸出 {path.name} 和 site/index.html，直接用瀏覽器打開就好")


def nba_sched(sched, leagues):
    """每日出賽日曆用：本週開始到最後一個預估週次，每支 NBA 球隊哪幾天有比賽。"""
    starts = [L["span"][0] for L in leagues if L.get("span")]
    if not starts:
        return {}
    d0 = min(starts)
    return {t: [d for d in days if d >= d0] for t, days in sched.by_team.items()}


def today_games():
    """美東今天的 NBA 賽事和比分（抓不到不影響其他功能）。"""
    try:
        import espn_data
        today = E.today_et()
        # 今天沒比賽（例如 NBA 盃休兵日）就往後找下一個比賽日
        for i in range(4):
            day = today + timedelta(days=i)
            games = espn_data.games_on(day)
            if games:
                return {"today": today.isoformat(), "day": day.isoformat(), "list": games}
        return {"today": today.isoformat(), "day": today.isoformat(), "list": []}
    except Exception as e:      # noqa: BLE001
        print(f"今日賽事抓取失敗（不影響分析）：{e}")
        return {"today": E.today_et().isoformat(), "day": E.today_et().isoformat(), "list": []}


def future_weeks(cfg, stats, idx, sched):
    """之後每一週的對戰預估：用現在的陣容 + 那一週的 NBA 賽程，整週都是預估（沒有已打完的部分）。

    傷兵：下一週先不算確定缺陣（O）和放在 IL 的人；再之後的週次假設他們會回來，
    只用出賽率打折。陣容之後的異動（撿人、交易）當然算不到。
    """
    weeks = cfg.get("future_weeks") or []
    if not weeks:
        return []
    cats, slots = cfg["categories"], cfg["roster_slots"]
    rosters, _ = resolve_rosters(cfg, idx)
    out_ids = {idx.find(n)[0]["id"] for n in cfg.get("unavailable", []) if idx.find(n)[0]}
    out = []
    for i, w in enumerate(weeks):
        d0, d1 = date.fromisoformat(w["start"]), date.fromisoformat(w["end"])
        days = [(d0 + timedelta(days=k)).isoformat() for k in range((d1 - d0).days + 1)]
        cache = {}

        def proj(team):
            if team not in cache:
                ids = [p for p in rosters.get(team, []) if not (i == 0 and p in out_ids)]
                m, v, detail = E.project(ids, stats, sched, cats, slots, days)
                cache[team] = (m, v, sum(d["started"] for d in detail))
            return cache[team]

        ms = []
        for m in w["matchups"]:
            if m["a"] not in rosters or m["b"] not in rosters:
                continue
            pa, pb = proj(m["a"]), proj(m["b"])
            base = evaluate(cats, {}, (pa[0], pa[1]), {}, (pb[0], pb[1]))
            ps = [x["p"] for x in base]
            ms.append({"a": m["a"], "b": m["b"],
                       "pA": [round(x, 4) for x in ps],
                       "expA": round(sum(ps), 3),
                       "wtlA": [round(x, 4) for x in E.outcome_probs(ps)],
                       "a_val": [round(x["mine"][0], 4) for x in base],
                       "b_val": [round(x["theirs"][0], 4) for x in base],
                       "gamesA": pa[2], "gamesB": pb[2]})
        out.append({"week": w["week"], "start": w["start"], "end": w["end"], "matchups": ms})
    return out


def every_team(cfg, stats, idx, sched, logs_by_day):
    """聯盟裡每一隊都當一次「我」，各自跟本週對手算一遍。

    只有從 Yahoo 同步的聯盟才有全聯盟的對戰和比分；手動填的聯盟只算你自己那隊。
    """
    if not cfg.get("matchups"):
        return None
    out = {}
    for m in cfg["matchups"]:
        for me, opp, mine, theirs in ((m["a"], m["b"], m["score_a"], m["score_b"]),
                                      (m["b"], m["a"], m["score_b"], m["score_a"])):
            c = dict(cfg, my_team=me, opponent=opp,
                     current_score={"mine": mine, "opponent": theirs})
            out[me] = analyze(c, stats, idx, sched, logs_by_day)
    return out


# 網頁上的交易分析、長期補強在瀏覽器裡即時算，需要每位球員的每場平均和變異數
P_COUNT = ["PTS", "REB", "AST", "STL", "BLK", "TOV", "FG3M", "DD", "TD"]
P_RATIO = ["FGM", "FGA", "FTM", "FTA", "FG3A"]
P_COLS = ["avail", "out", "val", "gp"] + P_COUNT + P_RATIO + ["v" + k for k in P_COUNT] + ["gp0", "tg", "dur", "minr"]


def player_table(cfg, stats, idx):
    out_set = set(cfg.get("unavailable", []))
    names = {n for ns in cfg["teams"].values() for n in ns} | set(cfg.get("free_agents") or [])
    cats = cfg["categories"]
    table = {}
    for n in names:
        p, _ = idx.find(n)
        b = stats.get(p["id"]) if p else None
        if not b:
            continue
        row = [round(b.avail, 3), 1 if n in out_set else 0, round(E.player_value(b, cats), 2), b.games]
        row += [round(b.mean.get(k, 0.0), 3) for k in P_COUNT + P_RATIO]
        row += [round(b.var.get(k, 0.0), 3) for k in P_COUNT]
        row += [getattr(b, "gp0", 0), getattr(b, "tg", 0), round(getattr(b, "dur", 1.0), 2), round(getattr(b, "minr", 1.0), 2)]
        table[n] = [b.team_abbr] + row
    return table


TREND_MIN_RECENT = 3     # 最近兩週至少打幾場才判斷近況
TREND_MIN_SEASON = 6     # 本季至少打幾場
TREND_CUT = 0.30         # 近況分數超過這個值才標「HOT / COLD」


def trend_scores(cfg, stats, idx, names):
    """近況分數：最近兩週 vs 本季整體，在聯盟各類別上平均差了幾個標準差（正＝變好）。
    比率類別用「命中數 - 聯盟命中率 × 出手數」當貢獻，出手多又準才算數。"""
    cats = [c for c in cfg["categories"] if c in E.CATEGORIES]
    bs = {}
    for n in names:
        p, _ = idx.find(n)
        b = stats.get(p["id"]) if p else None
        if b and getattr(b, "season_flat", None) and b.season_flat.games:
            bs[n] = b
    if not bs:
        return {}
    lg = {}
    for c in cats:
        C = E.CATEGORIES[c]
        if C["kind"] == "ratio":
            mk = sum(b.season_flat.mean.get(C["made"], 0) for b in bs.values())
            at = sum(b.season_flat.mean.get(C["att"], 0) for b in bs.values())
            lg[c] = mk / at if at else 0

    def contrib(ps, c):
        C = E.CATEGORIES[c]
        if C["kind"] == "ratio":
            return ps.mean.get(C["made"], 0) - lg[c] * ps.mean.get(C["att"], 0)
        v = ps.mean.get(C["stat"], 0)
        return -v if C.get("low") else v

    sd = {}
    for c in cats:
        xs = [contrib(b.season_flat, c) for b in bs.values()]
        m = sum(xs) / len(xs)
        sd[c] = max((sum((x - m) ** 2 for x in xs) / len(xs)) ** 0.5, 1e-6)
    out = {}
    for n, b in bs.items():
        r = b.recent
        if r.games < TREND_MIN_RECENT or b.season_flat.games < TREND_MIN_SEASON:
            continue
        score = sum((contrib(r, c) - contrib(b.season_flat, c)) / sd[c] for c in cats) / len(cats)
        dmin = r.mean.get("MIN", 0) - b.season_flat.mean.get("MIN", 0)
        out[n] = (round(score, 2), round(dmin, 1), r.games)
    return out


def player_info(cfg, idx, ptable, stats=None):
    """網頁顯示用：頭像 ID（NBA 官方 ID 或 espn:xxx）、Yahoo 傷病狀態、守備位置、是否在傷兵位置、
    近況 [分數, 上場時間增減, 最近兩週場數]（沒資料就是 0）。"""
    info = cfg.get("player_info", {})
    trends = trend_scores(cfg, stats, idx, ptable) if stats else {}
    out = {}
    for n in ptable:
        p, _ = idx.find(n)
        st, pos, slot = (info.get(n) or ["", "", ""])
        t = trends.get(n)
        tr = list(t) if t and abs(t[0]) >= TREND_CUT else 0
        out[n] = [str(p["id"]) if p else "", st or "", pos or "", 1 if slot in ("IL", "IL+") else 0, tr]
    return out


def league_shape(cfg, mine, teams, stats=None, idx=None):
    """網頁用：聯盟共用的設定 + 每一隊各自的分析 + 本週所有對戰的總覽。"""
    cats = cfg["categories"]
    ptable = player_table(cfg, stats, idx) if stats is not None else {}
    teams = teams or {cfg["my_team"]: mine}
    pairs = cfg.get("matchups") or [{"a": cfg["my_team"], "b": cfg["opponent"]}]
    return {
        "name": cfg["name"], "owner": cfg["my_team"], "cats": cats,
        "kinds": {c: E.CATEGORIES[c]["kind"] for c in cats},
        "low": [c for c in cats if E.CATEGORIES[c].get("low")],
        "slots": cfg["roster_slots"], "weeklyAdds": cfg["weekly_adds"], "waiver": cfg["waiver"],
        "span": mine["span"], "source": cfg.get("_source", "manual"), "synced": cfg.get("_synced"),
        "teamCount": len(cfg["teams"]),
        "matchups": [{"a": m["a"], "b": m["b"],
                      "expA": teams[m["a"]]["base_sum"] if m["a"] in teams else None,
                      "wtlA": [round(x, 4) for x in teams[m["a"]]["base_wtl"]] if m["a"] in teams else None,
                      "pA": [round(x["p"], 4) for x in teams[m["a"]]["base"]] if m["a"] in teams else None}
                     for m in pairs],
        "teams": {name: web_shape(a) for name, a in teams.items()},
        "rosters": cfg["teams"], "freeAgents": [n for n in (cfg.get("free_agents") or []) if n in ptable],
        "pcols": P_COLS, "players": ptable, "pinfo": player_info(cfg, idx, ptable, stats),
        "standings": cfg.get("standings") or {}, "ranks": cfg.get("market_ranks") or {}, "draft": cfg.get("draft") or {}, "cantCut": cfg.get("cant_cut") or [], "positions": cfg.get("positions") or [], "poWeeks": cfg.get("playoff_weeks") or [], "tradeEnd": cfg.get("trade_end") or "", "playoffTeams": cfg.get("playoff_teams") or 0,
        "playoffStart": cfg.get("playoff_start") or 0,
    }


def web_shape(a):
    """單一隊伍的分析，聯盟共用的欄位放在 league_shape。"""
    cats = a["cats"]
    return {
        "myTeam": a["cfg"]["my_team"], "opponent": a["cfg"]["opponent"],
        "expected": a["base_sum"], "winProb": a["base_win"],
        "wtl": [round(x, 4) for x in a["base_wtl"]],
        "matchup": [{"cat": x["cat"], "p": x["p"],
                     "mine": x["mine"][0], "theirs": x["theirs"][0],
                     "mineNow": E.cat_outcome(x["cat"], a["my_done"], {}, {})[0],
                     "theirsNow": E.cat_outcome(x["cat"], a["opp_done"], {}, {})[0]}
                    for x in a["base"]],
        "ranks": a["ranks"], "teams": a["teams"],
        "rankUseful": a["teams"] >= 4,
        "days": [{"day": d["day"], "playing": d["playing"], "benched": len(d["benched"])}
                 for d in a["days"]],
        "recs": [{k: (round(r[k], 4) if isinstance(r[k], float) else r[k])
                  for k in ("name", "team", "games", "gain", "drop", "value")}
                 | {"per_cat": {c: round(v, 4) for c, v in r["per_cat"].items()}}
                 for r in a["recs"][:15]],
        "scoreSource": a["score_source"], "faNote": a["fa_note"],
        "faCount": a["free_count"], "problems": a["problems"],
        "myOut": a["my_out"], "oppOut": a["opp_out"],
        "addsLeft": a["adds_left"],
        "plan": ({"steps": [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in st.items()}
                            for st in a["plan"]["steps"]],
                  "total": round(a["plan"]["total"], 4), "wtl": [round(x, 4) for x in a["plan"]["wtl"]],
                  "cats": {c: round(v, 4) for c, v in a["plan"]["cats"].items()}}
                 if a["plan"] else None),
    }


if __name__ == "__main__":
    main()
