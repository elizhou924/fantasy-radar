"""分析引擎：用 NBA 逐場數據算球隊強弱、本週對戰勝率、自由球員邊際價值。

資料來自 nba_data.py 抓下來的 nba/ 資料夾，聯盟設定來自 leagues/*.json。
類別清單由聯盟設定決定，不寫死，所以 10 類別、11 類別、有沒有雙十都通用。
"""
import json
import math
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
NBA = HERE / "nba"
LEAGUES = HERE / "leagues"

def season_of(d=None):
    """NBA 球季名稱。9 月起算新球季：2027 年 9 月之後是 2027-28，之前是 2026-27。
    換季不用改程式，日期到了就自動換。"""
    d = d or date.today()
    y = d.year if d.month >= 9 else d.year - 1
    return f"{y}-{str(y + 1)[2:]}"


CURRENT_SEASON = season_of()
PRIOR_SEASON = season_of(date(int(CURRENT_SEASON[:4]) - 1, 12, 1))

# 近期占多少比重：本季打 n 場時，權重 = n / (n + SHRINK)
# 10 代表打滿 10 場時近期和往年各半
SHRINK = 10

# 近況：最近 RECENT_DAYS 天的本季比賽，每場算 RECENT_WEIGHT 場的份量
RECENT_DAYS = 14
RECENT_WEIGHT = 2.0

# ---------------------------------------------------------------- 類別定義
# kind: count 累計 / ratio 比率 / thresh 門檻
# low=True 代表越少越好
CATEGORIES = {
    "PTS": {"kind": "count", "stat": "PTS"},
    "REB": {"kind": "count", "stat": "REB"},
    "AST": {"kind": "count", "stat": "AST"},
    "STL": {"kind": "count", "stat": "STL"},
    "BLK": {"kind": "count", "stat": "BLK"},
    "TO":  {"kind": "count", "stat": "TOV", "low": True},
    "3PM": {"kind": "count", "stat": "FG3M"},
    "FG%": {"kind": "ratio", "made": "FGM", "att": "FGA"},
    "FT%": {"kind": "ratio", "made": "FTM", "att": "FTA"},
    "3P%": {"kind": "ratio", "made": "FG3M", "att": "FG3A"},
    "DD":  {"kind": "thresh", "stat": "DD"},
    "TD":  {"kind": "thresh", "stat": "TD"},
}
# Yahoo 的寫法對應到上面的代號
ALIASES = {"3PTM": "3PM", "3PT%": "3P%", "ST": "STL", "TOV": "TO", "TOS": "TO",
           "PTS": "PTS", "REB": "REB", "AST": "AST", "BLK": "BLK",
           "DD": "DD", "TD": "TD", "FG%": "FG%", "FT%": "FT%"}

COUNT_STATS = ["PTS", "REB", "AST", "STL", "BLK", "TOV", "FG3M", "DD", "TD"]
RATIO_PAIRS = [("FGM", "FGA"), ("FTM", "FTA"), ("FG3M", "FG3A")]


def canon(cat):
    c = cat.strip().upper()
    return ALIASES.get(c, c)


# ---------------------------------------------------------------- 常態分布
def Phi(x):
    """標準常態累積分布。"""
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


# ---------------------------------------------------------------- 名字比對
def norm_name(s):
    """去掉重音、標點、後綴，用來比對手動輸入的球員名字。"""
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().replace(".", "").replace("'", "").replace("-", " ")
    for suffix in (" jr", " sr", " ii", " iii", " iv"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
    return " ".join(s.split())


class NameIndex:
    def __init__(self, players):
        self.by_norm = defaultdict(list)
        for p in players:
            self.by_norm[norm_name(p["name"])].append(p)

    def find(self, name):
        """回傳 (球員, 說明)。找不到時球員是 None。"""
        key = norm_name(name)
        if key in self.by_norm:
            hits = self.by_norm[key]
            if len(hits) == 1:
                return hits[0], None
            return None, f"有 {len(hits)} 位同名球員：" + "、".join(f"{h['name']}（{h['team']}）" for h in hits)
        # 只打姓氏或只打名字，唯一就接受
        parts = key.split()
        if parts:
            for pick in (lambda k: k.split()[-1:] == [parts[-1]],
                         lambda k: k.split()[:1] == [parts[0]]):
                hits = [p for k, ps in self.by_norm.items() if pick(k) for p in ps]
                if len(hits) == 1:
                    return hits[0], f"「{name}」對到 {hits[0]['name']}"
                if hits:
                    return None, (f"「{name}」有多個可能："
                                  + "、".join(f"{h['name']}（{h['team']}）" for h in hits[:6]))
        return None, f"找不到「{name}」"


# ---------------------------------------------------------------- 球員數據
class PlayerStats:
    """一位球員在某一季的逐場數據，算出每項的平均和變異數。"""

    def __init__(self, rows, weights=None):
        """weights：每場的份量（例如最近兩週算兩倍）；不給就每場一樣。"""
        self.games = len(rows)
        self.mean = {}
        self.var = {}
        if not rows:
            return
        ws = list(weights) if weights else [1.0] * len(rows)
        W = sum(ws)
        vals = defaultdict(list)
        for r in rows:
            reb, ast, pts = r.get("REB") or 0, r.get("AST") or 0, r.get("PTS") or 0
            stl, blk = r.get("STL") or 0, r.get("BLK") or 0
            tens = sum(1 for v in (pts, reb, ast, stl, blk) if v >= 10)
            vals["DD"].append(1.0 if tens >= 2 else 0.0)
            vals["TD"].append(1.0 if tens >= 3 else 0.0)
            for k in ("PTS", "REB", "AST", "STL", "BLK", "TOV", "FG3M",
                      "FGM", "FGA", "FTM", "FTA", "FG3A", "MIN"):
                vals[k].append(float(r.get(k) or 0))
        n = len(rows)
        for k, xs in vals.items():
            m = sum(w * x for w, x in zip(ws, xs)) / W
            self.mean[k] = m
            # 加權樣本變異數；只有一場時退回用平均當變異數（卜瓦松近似）
            self.var[k] = (sum(w * (x - m) ** 2 for w, x in zip(ws, xs)) / W * n / (n - 1)) if n > 1 else max(m, 0.5)


class Blended:
    """往年 + 本季的加權結果。本季場次越多，往年的比重越低。"""

    def __init__(self, prior, current, prior_team_games=82, cur_team_games=0):
        n = current.games if current else 0
        self.games = n
        self.w = n / (n + SHRINK) if n else 0.0
        # 出賽率：球隊打了幾場，他上了幾場。排進先發不等於一定會上場。
        pa = min(prior.games / prior_team_games, 1.0) if (prior and prior_team_games) else None
        ca = min(n / cur_team_games, 1.0) if cur_team_games else None
        if pa is None and ca is None:
            self.avail = 0.85
        elif pa is None:
            self.avail = ca
        elif ca is None:
            self.avail = pa
        else:
            # 上季出賽率往聯盟常態（約 8 成）拉一半：上季整季傷停（例如阿基里斯腱）不代表今年也會缺陣。
            # 本季打了十幾場以後，以本季為主。
            pa = 0.5 * pa + 0.5 * 0.8
            wa = cur_team_games / (cur_team_games + 8)
            self.avail = pa * (1 - wa) + ca * wa
        self.avail = max(0.2, min(1.0, self.avail))
        base = prior if (prior and prior.games) else current
        if base is None or not base.games:
            self.mean, self.var, self.ok = {}, {}, False
            return
        self.ok = True
        self.mean, self.var = {}, {}
        keys = set(base.mean) | set(current.mean if current else {})
        for k in keys:
            pm = base.mean.get(k, 0.0)
            cm = current.mean.get(k, pm) if current and current.games else pm
            pv = base.var.get(k, max(pm, 0.5))
            cv = current.var.get(k, pv) if current and current.games else pv
            self.mean[k] = pm * (1 - self.w) + cm * self.w
            self.var[k] = max(pv * (1 - self.w) + cv * self.w, 1e-6)

    def rate(self, made, att):
        a = self.mean.get(att, 0.0)
        return (self.mean.get(made, 0.0) / a) if a > 1e-9 else 0.0


def load_stats():
    """回傳 {player_id: Blended}、球員名單、名字索引。"""
    prior_rows = json.loads((NBA / f"gamelog_{PRIOR_SEASON}.json").read_text(encoding="utf-8"))
    cur_path = NBA / f"gamelog_{CURRENT_SEASON}.json"
    cur_rows = json.loads(cur_path.read_text(encoding="utf-8")) if cur_path.exists() else []

    by_prior, by_cur = defaultdict(list), defaultdict(list)
    for r in prior_rows:
        by_prior[r["PLAYER_ID"]].append(r)
    for r in cur_rows:
        by_cur[r["PLAYER_ID"]].append(r)

    # 球隊以本季最近一場為準，本季沒打過就用上季
    team, name = {}, {}
    for src in (by_prior, by_cur):
        for pid, rows in src.items():
            latest = max(rows, key=lambda r: r["GAME_DATE"])
            team[pid] = latest["TEAM_ABBREVIATION"]
            name[pid] = latest["PLAYER_NAME"]

    # 每隊本季打了幾場，用來算出賽率
    team_games = defaultdict(set)
    for r in cur_rows:
        team_games[r["TEAM_ABBREVIATION"]].add(r["GAME_ID"])

    # 最近兩週的比賽加重：以資料裡最新的比賽日往回算
    last_day = max((r["GAME_DATE"] for r in cur_rows), default=None)
    cutoff = ((date.fromisoformat(last_day[:10]) - timedelta(days=RECENT_DAYS - 1)).isoformat()
              if last_day else None)

    def is_recent(r):
        return bool(cutoff) and r["GAME_DATE"][:10] >= cutoff

    blended = {}
    for pid in set(by_prior) | set(by_cur):
        rows = by_cur.get(pid, [])
        ws = [RECENT_WEIGHT if is_recent(r) else 1.0 for r in rows]
        b = Blended(PlayerStats(by_prior.get(pid, [])), PlayerStats(rows, ws),
                    cur_team_games=len(team_games.get(team[pid], ())))
        if b.ok:
            # 近況比較用：本季整體（每場同權重）vs 最近兩週
            recent = [r for r in rows if is_recent(r)]
            b.season_flat = PlayerStats(rows)
            # 傷病史和上場時間：交易時判斷風險用（不往常態拉，看的就是過去真實的缺陣）
            prior_rows_p = by_prior.get(pid, [])
            tg = len(team_games.get(team[pid], ()))
            b.gp0, b.tg = len(prior_rows_p), tg
            shares = []
            if prior_rows_p:
                shares.append(min(len(prior_rows_p) / 82, 1.0))
            if tg >= 5:
                shares.append(min(len(rows) / tg, 1.0))
            b.dur = sum(shares) / len(shares) if shares else 1.0
            srt = sorted(rows, key=lambda r: r["GAME_DATE"])
            last5, before = srt[-5:], srt[:-5]
            base_min = []
            if len(before) >= 5:
                base_min.append(sum(r.get("MIN") or 0 for r in before) / len(before))
            if len(prior_rows_p) >= 20:
                base_min.append(sum(r.get("MIN") or 0 for r in prior_rows_p) / len(prior_rows_p))
            bm = max(base_min) if base_min else 0
            lm = sum(r.get("MIN") or 0 for r in last5) / len(last5) if len(last5) >= 3 else 0
            b.minr = (lm / bm) if (bm >= 20 and lm) else 1.0
            b.recent = PlayerStats(recent)
            b.pid = pid
            b.name = name[pid]
            b.team_abbr = team[pid]
            blended[pid] = b
    players = [{"id": pid, "name": name[pid], "team": team[pid]} for pid in blended]
    players.sort(key=lambda p: p["name"])
    return blended, players, NameIndex(players)


# ---------------------------------------------------------------- 賽程
class Schedule:
    def __init__(self):
        data = json.loads((NBA / "schedule.json").read_text(encoding="utf-8"))
        self.by_team = data["teams"]

    def days(self, start, end):
        d, out = start, []
        while d <= end:
            out.append(d.isoformat())
            d += timedelta(days=1)
        return out

    def plays_on(self, team, day):
        return day in self.by_team.get(team, [])

    def count(self, team, days):
        return sum(1 for d in days if self.plays_on(team, d))


def today_et():
    """NBA 和 Yahoo 的「一天」都以美東時間算。台灣早上時美東還是前一天，
    用台灣日期會把當天還沒打的比賽當成已經打完。"""
    return datetime.now(ZoneInfo("America/New_York")).date()


def week_bounds(today=None):
    """沒有 Yahoo 資料時的預設：週一到週日。Yahoo 有時會把兩週併成一場對戰，
    那種情況由聯盟設定檔的 week_start / week_end 決定。"""
    today = today or today_et()
    monday = today - timedelta(days=today.weekday())
    return monday, monday + timedelta(days=6), today


# ---------------------------------------------------------------- 球隊預估
def player_value(b, cats):
    """單一球員的綜合價值，用來決定每天先發誰上。"""
    total = 0.0
    for c in cats:
        C = CATEGORIES.get(c)
        if not C:
            continue
        if C["kind"] == "ratio":
            total += b.rate(C["made"], C["att"]) * math.sqrt(b.mean.get(C["att"], 0.0))
        else:
            v = b.mean.get(C["stat"], 0.0)
            total += -v if C.get("low") else v
    return total


def project(roster, stats, sched, cats, slots, days, available=None):
    """預估一支球隊在指定日期範圍的累計數據。

    roster: [player_id]
    available: {player_id: 最早可用日期}，用來處理 waiver 等待
    回傳 (mean, var, 每日明細)
    """
    mean = defaultdict(float)
    cvar = defaultdict(float)   # 累計類別的變異
    rvar = defaultdict(float)   # 比率類別裡命中數的變異
    detail = []
    for day in days:
        pool = []
        for pid in roster:
            b = stats.get(pid)
            if not b:
                continue
            if available and pid in available and day < available[pid]:
                continue
            if sched.plays_on(b.team_abbr, day):
                pool.append((player_value(b, cats), pid))
        pool.sort(reverse=True)
        starters = [pid for _, pid in pool[:slots]]
        detail.append({"day": day, "playing": len(pool), "started": len(starters),
                       "benched": [pid for _, pid in pool[slots:]]})
        for pid in starters:
            b = stats[pid]
            # 排進先發不代表一定會上場（休息、臨時傷退）。X = B·Y，B~Bernoulli(a)：
            # E[X] = a·m，Var[X] = a·v + m²·a(1-a)
            a = b.avail
            for k in COUNT_STATS:
                m, v = b.mean.get(k, 0.0), b.var.get(k, 0.0)
                mean[k] += a * m
                cvar[k] += a * v + m * m * a * (1 - a)
            for made, att in RATIO_PAIRS:
                # FG3M 同時是累計類別（3PM）和比率的分子，只能加一次
                if made not in COUNT_STATS:
                    m, v = b.mean.get(made, 0.0), b.var.get(made, 0.0)
                    mean[made] += a * m
                    cvar[made] += a * v + m * m * a * (1 - a)
                mean[att] += a * b.mean.get(att, 0.0)
                # 命中數的變異：出手數固定時的二項近似
                atts = b.mean.get(att, 0.0)
                p = b.rate(made, att)
                rvar[made] += a * atts * p * (1 - p)
    return dict(mean), {"count": dict(cvar), "ratio": dict(rvar)}, detail


def cat_outcome(cat, done, proj_mean, proj_var):
    """某類別的最終值：已完成的累計 + 剩餘預估。回傳 (平均, 變異數)。"""
    C = CATEGORIES[cat]
    if C["kind"] == "ratio":
        made = done.get(C["made"], 0.0) + proj_mean.get(C["made"], 0.0)
        att = done.get(C["att"], 0.0) + proj_mean.get(C["att"], 0.0)
        if att <= 1e-9:
            return 0.0, 0.0
        v = proj_var.get("ratio", {}).get(C["made"], 0.0)
        return made / att, v / (att * att)
    s = C["stat"]
    v = proj_var.get("count", {}).get(s, 0.0)
    return done.get(s, 0.0) + proj_mean.get(s, 0.0), v


def win_prob(cat, mine, theirs):
    """我在這個類別贏的機率。mine/theirs 是 (平均, 變異數)。"""
    C = CATEGORIES[cat]
    diff = (theirs[0] - mine[0]) if C.get("low") else (mine[0] - theirs[0])
    sd = math.sqrt(mine[1] + theirs[1])
    if sd < 1e-9:
        return 1.0 if diff > 1e-9 else (0.0 if diff < -1e-9 else 0.5)
    return Phi(diff / sd)


def outcome_probs(probs):
    """各類別獨立時，這場對戰 (贏過半, 剛好平手, 輸過半) 的機率。類別數是奇數就不會平手。"""
    dist = [1.0]
    for p in probs:
        nxt = [0.0] * (len(dist) + 1)
        for i, x in enumerate(dist):
            nxt[i] += x * (1 - p)
            nxt[i + 1] += x * p
        dist = nxt
    n = len(probs)
    win = sum(x for i, x in enumerate(dist) if i * 2 > n)
    tie = sum(x for i, x in enumerate(dist) if i * 2 == n)
    return win, tie, 1 - win - tie


def majority_prob(probs):
    """各類別獨立時，贏下過半類別的機率（卜瓦松二項分布），平手算一半。"""
    dist = [1.0]
    for p in probs:
        nxt = [0.0] * (len(dist) + 1)
        for i, x in enumerate(dist):
            nxt[i] += x * (1 - p)
            nxt[i + 1] += x * p
        dist = nxt
    n = len(probs)
    total = 0.0
    for i, x in enumerate(dist):
        if i * 2 > n:
            total += x
        elif i * 2 == n:
            total += x * 0.5
    return total
