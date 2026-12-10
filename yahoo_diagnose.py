"""診斷 403：登入時明確要求 fantasy 讀取權限，再依序測試幾個端點，看是哪一層被擋。

執行：python3 yahoo_diagnose.py
"""
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

import yahoo_connect as Y

# 由淺入深：前面過、後面擋，就知道問題出在哪一層
TESTS = [
    ("game/nba", "讀 NBA 這個遊戲的基本資料（不碰你的個人資料）"),
    ("users;use_login=1/games", "列出你參加過的所有運動"),
    ("users;use_login=1/games;game_keys=nba", "只看 NBA"),
    ("users;use_login=1/games;game_keys=nba/leagues", "列出你的 NBA 聯盟"),
    ("users;use_login=1/games;game_keys=nba/teams", "列出你的 NBA 球隊"),
]


def login(cid, secret):
    params = {
        "client_id": cid,
        "redirect_uri": Y.REDIRECT_URI,
        "response_type": "code",
        "language": "zh-tw",
        "scope": "fspt-r",  # 明確要求 Fantasy Sports 讀取權限
    }
    url = Y.AUTH_URL + "?" + urllib.parse.urlencode(params)
    print("這次登入會明確要求 Fantasy Sports 讀取權限。")
    print("1. 瀏覽器打開 Yahoo 登入頁，登入後按「同意」。")
    print("2. 跳到打不開的 localhost 頁面後，複製網址列的完整網址貼到下面。\n")
    print("如果瀏覽器沒自動打開，手動開這個網址：\n" + url + "\n")
    webbrowser.open(url)
    pasted = input("貼上網址：").strip()
    code = urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query).get("code", [pasted])[0]
    return Y.token_request(cid, secret, {"grant_type": "authorization_code", "code": code})


def probe(tok, path):
    sep = "&" if "?" in path else "?"
    req = urllib.request.Request(Y.API + path + sep + "format=json",
                                 headers={"Authorization": f"Bearer {tok['access_token']}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            detail = json.loads(body)["error"]["description"]
        except Exception:
            detail = body[:200].replace("\n", " ")
        return e.code, detail


def main():
    cid, secret = Y.load_keys()
    tok = login(cid, secret)
    print(f"\n登入成功。Yahoo 回報授權範圍：{tok.get('scope', '(沒有回報)')}\n")
    Y.DATA_DIR.mkdir(exist_ok=True)

    ok_payload = None
    for path, desc in TESTS:
        status, payload = probe(tok, path)
        mark = "通過" if status == 200 else f"擋下 {status}"
        print(f"[{mark}] {desc}")
        print(f"         {path}")
        if status != 200:
            print(f"         → {payload}")
        elif ok_payload is None and "leagues" in path:
            ok_payload = payload
        print()

    if ok_payload:
        (Y.DATA_DIR / "leagues.json").write_text(json.dumps(ok_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        keys = {d["league_key"]: d for d in Y.walk(ok_payload) if "league_key" in d}
        print(f"讀到 {len(keys)} 個聯盟：")
        for k, v in keys.items():
            print(f"  {v.get('name')}　{k}")
        print("\n回到 Claude 說一聲，我接著讀各聯盟的計分類別。")
    else:
        print("聯盟清單還是讀不到。把上面整段貼回 Claude，我依照哪一層被擋繼續判斷。")


if __name__ == "__main__":
    main()
