"""Yahoo Fantasy 連線測試：登入授權，列出你的 NBA 聯盟，讀出每個聯盟的計分類別與規則。

只用 Python 內建模組，不需要安裝套件。執行：python3 yahoo_connect.py
金鑰存在 .env，登入憑證存在 tokens.json，兩個檔案都只留在這台電腦上。
"""
import base64
import getpass
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENV_FILE = HERE / ".env"
TOKEN_FILE = HERE / "tokens.json"
DATA_DIR = HERE / "data"

REDIRECT_URI = "https://localhost:8080"
AUTH_URL = "https://api.login.yahoo.com/oauth2/request_auth"
TOKEN_URL = "https://api.login.yahoo.com/oauth2/get_token"
API = "https://fantasysports.yahooapis.com/fantasy/v2/"

# 計算引擎認得的類別：Yahoo 的 display_name -> 算法
KNOWN = {
    "FG%": "比率", "FT%": "比率", "3PT%": "比率", "3P%": "比率",
    "3PTM": "累計", "3PM": "累計", "PTS": "累計", "REB": "累計", "AST": "累計",
    "ST": "累計", "STL": "累計", "BLK": "累計", "TO": "越少越好",
    "DD": "門檻", "TD": "門檻",
}


def save_private(path, text):
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)


def load_keys():
    keys = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                keys[k.strip()] = v.strip()
    if keys.get("YAHOO_CLIENT_ID") and keys.get("YAHOO_CLIENT_SECRET"):
        return keys["YAHOO_CLIENT_ID"], keys["YAHOO_CLIENT_SECRET"]
    print("第一次執行：請貼上 Yahoo app 的金鑰（只會存在這台電腦的 .env 檔）")
    cid = input("Client ID: ").strip()
    secret = getpass.getpass("Client Secret（輸入時不會顯示）: ").strip()
    if not cid or not secret:
        sys.exit("沒有輸入金鑰，結束。")
    # 輸入時看不到字，常被貼上好幾次；同一段重複出現就只留一份
    for n in range(1, len(secret) // 2 + 1):
        if len(secret) % n == 0 and secret == secret[:n] * (len(secret) // n):
            secret = secret[:n]
            break
    print(f"收到 Client Secret（{len(secret)} 個字元）")
    save_private(ENV_FILE, f"YAHOO_CLIENT_ID={cid}\nYAHOO_CLIENT_SECRET={secret}\n")
    print("已存到 .env\n")
    return cid, secret


def token_request(cid, secret, fields):
    basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    req = urllib.request.Request(
        TOKEN_URL,
        data=urllib.parse.urlencode({"redirect_uri": REDIRECT_URI, **fields}).encode(),
        headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            tok = json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        sys.exit(f"取得登入憑證失敗（HTTP {e.code}）：{body}\n"
                 "常見原因：Client ID/Secret 貼錯（刪掉 .env 重跑），或 Redirect URI 不是 https://localhost:8080。")
    tok["expires_at"] = time.time() + int(tok.get("expires_in", 3600)) - 60
    save_private(TOKEN_FILE, json.dumps(tok))
    return tok


def login(cid, secret):
    url = AUTH_URL + "?" + urllib.parse.urlencode(
        {"client_id": cid, "redirect_uri": REDIRECT_URI, "response_type": "code", "language": "zh-tw"})
    print("1. 瀏覽器會打開 Yahoo 登入頁，登入後按「同意」。")
    print("2. 接著瀏覽器會跳到一個打不開的 localhost 網頁，這是正常的。")
    print("3. 把那個網頁的完整網址（https://localhost:8080/?code=... 開頭）複製，貼到下面。\n")
    print("如果瀏覽器沒有自動打開，手動打開這個網址：\n" + url + "\n")
    webbrowser.open(url)
    pasted = input("貼上網址：").strip()
    code = urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query).get("code", [pasted])[0]
    return token_request(cid, secret, {"grant_type": "authorization_code", "code": code})


def get_token(cid, secret):
    if TOKEN_FILE.exists():
        tok = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        if time.time() < tok.get("expires_at", 0):
            return tok
        if tok.get("refresh_token"):
            return token_request(cid, secret, {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
    if os.environ.get("CI"):
        sys.exit("在 GitHub 上沒辦法互動登入。請在自己電腦跑 python3 yahoo_diagnose.py 重新登入，"
                 "再更新 GitHub Secrets 裡的 YAHOO_REFRESH_TOKEN。")
    return login(cid, secret)


def api(tok, path):
    sep = "&" if "?" in path else "?"
    req = urllib.request.Request(API + path + sep + "format=json",
                                 headers={"Authorization": f"Bearer {tok['access_token']}"})
    # Yahoo 偶爾回 500 / 逾時：等一下重試，連續 3 次都失敗才放棄
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code >= 500 and attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            sys.exit(f"讀取 {path} 失敗（HTTP {e.code}）：{e.read().decode(errors='replace')[:500]}")
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            sys.exit(f"讀取 {path} 失敗（連線問題）：{e}")


def walk(node):
    """Yahoo 的 JSON 層層包裝，直接走遍整棵樹找需要的欄位。"""
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def merged(node, key):
    """把 Yahoo 拆成多個小 dict 的物件（例如 league: [{...}, {...}]）合併起來。"""
    out = {}
    for d in walk(node):
        if key in d:
            for part in d[key] if isinstance(d[key], list) else [d[key]]:
                if isinstance(part, dict):
                    out.update({k: v for k, v in part.items() if not isinstance(v, (dict, list))})
    return out


def main():
    cid, secret = load_keys()
    tok = get_token(cid, secret)
    DATA_DIR.mkdir(exist_ok=True)

    raw = api(tok, "users;use_login=1/games;game_keys=nba/leagues")
    (DATA_DIR / "leagues.json").write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    leagues = {}
    for d in walk(raw):
        if "league_key" in d:
            leagues[d["league_key"]] = d
    if not leagues:
        sys.exit("登入成功，但這個帳號在本季 NBA 沒有找到聯盟。確認登入的是有加入聯盟的帳號。")

    print(f"\n登入成功，找到 {len(leagues)} 個 NBA 聯盟\n")
    summary = []
    for key, meta in leagues.items():
        s = api(tok, f"league/{key}/settings")
        (DATA_DIR / f"settings_{key}.json").write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
        settings = merged(s, "settings")
        stats = [d for d in walk(s.get("fantasy_content", {}).get("league", [])) if "stat_id" in d and "display_name" in d]
        scored = [x for x in stats if str(x.get("is_only_display_stat", "0")) != "1"]
        print(f"■ {meta.get('name')}（{meta.get('num_teams')} 隊，{meta.get('scoring_type')}，{meta.get('season')} 球季）")
        print(f"  league_key: {key}")
        print(f"  計分類別 {len(scored)} 項：")
        for x in scored:
            name = x["display_name"]
            kind = KNOWN.get(name, "沒見過，會用通用算法")
            direction = "越高越好" if str(x.get("sort_order", "1")) == "1" else "越低越好"
            print(f"    {name:<6} {x.get('name', '')}　→ {kind}（{direction}）")
        waiver = "FAAB" if str(settings.get("uses_faab", "0")) == "1" else settings.get("waiver_type", "?")
        print(f"  Waiver：{waiver}　waiver 天數：{settings.get('waiver_time', '?')}　每週換人上限：{settings.get('max_weekly_adds', settings.get('max_adds', '?'))}")
        print()
        summary.append({"league_key": key, "name": meta.get("name"),
                        "categories": [x["display_name"] for x in scored],
                        "waiver_type": settings.get("waiver_type"), "uses_faab": settings.get("uses_faab"),
                        "waiver_time": settings.get("waiver_time"), "max_weekly_adds": settings.get("max_weekly_adds")})
    (DATA_DIR / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("完成。原始資料存在 data/ 資料夾，回到 Claude 說一聲就可以了。")


if __name__ == "__main__":
    main()
