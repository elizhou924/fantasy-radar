# 聯盟設定怎麼填

每個聯盟一個 `.json` 檔，放在這個資料夾。檔名隨便取，中文也可以。
照著 `_範本.json` 複製一份來改最快。

Yahoo API 核准之前，這些要手動填；核准之後會自動讀取，這些欄位就不用了。

---

## 必填

| 欄位 | 說明 |
|---|---|
| `name` | 聯盟名稱，顯示用 |
| `categories` | 計分類別。照 Yahoo 聯盟設定頁上的順序抄 |
| `my_team` | 你的隊名，要跟 `teams` 裡的 key 一樣 |
| `opponent` | 本週對手的隊名 |
| `teams` | 每隊的陣容，球員用英文名字 |

### categories 支援的寫法

```
PTS  REB  AST  STL  BLK  TO   3PM  FG%  FT%  3P%  DD  TD
```

Yahoo 的寫法也認得，會自動轉換：`3PTM` → `3PM`、`3PT%` → `3P%`、`ST` → `STL`、`TOV` → `TO`。

你的兩個聯盟分別是：

- **聯盟一**：`["FG%","FT%","3P%","3PM","PTS","REB","AST","STL","BLK","TO"]`
- **聯盟二**：9 類別加雙十，例如 `["FG%","FT%","3PM","PTS","REB","AST","STL","BLK","TO","DD"]`

### 球員名字

打英文名字就好，不用管重音和標點：

- `Jokic`、`Nikola Jokic`、`Nikola Jokić` 都對得到
- 只打姓氏也可以，例如 `Dončić` 打成 `Doncic`、`Luka` 都行
- 同名同姓或對不到的，程式會列出來讓你確認，不會默默猜錯

---

## 選填

| 欄位 | 預設 | 說明 |
|---|---|---|
| `roster_slots` | 10 | 每天的先發位置數，**不含板凳和 IL** |
| `free_agents` | 無 | 自由球員名單。不填就推估 |
| `current_score` | 無 | 本週目前比分 |
| `waiver` | `"none"` | `none` 先搶先贏／`rolling` 順位制／`faab` 競標 |
| `waiver_days` | 2 | 被丟的球員要等幾天 |
| `recently_dropped` | `[]` | 還在 waiver 中的球員 |
| `weekly_adds` | 無 | 每週換人上限，顯示用 |

### free_agents：強烈建議填

不填的話，程式假設「沒出現在任何陣容裡的球員」都是自由球員。這表示你要把**全聯盟每一隊的陣容**都貼進 `teams`，否則別隊的球員會被當成可以撿。

填了的話，只要 `teams` 裡有你自己和對手就夠了。

最快的做法：打開 Yahoo 的 Players 頁面，篩選 Available，依排名排序，把前 50～80 個名字複製下來。一頁就夠。

### current_score：建議填

不填的話，程式會用實際出賽數據推估本週已經打完那幾天的累計，但它**不知道你每天實際排了誰**，只能假設你每天都先發最強的。如果你漏排過陣容，推估就會偏高。

Yahoo 的對戰頁面直接看得到目前比分，照抄最準。用原始數據，不是百分比：

```json
"current_score": {
  "mine":     {"FGM": 120, "FGA": 260, "FTM": 48, "FTA": 60,
               "FG3M": 32, "FG3A": 88, "PTS": 320, "REB": 110,
               "AST": 70, "STL": 18, "BLK": 12, "TOV": 36, "DD": 3},
  "opponent": {"FGM": 115, "FGA": 250, "FTM": 52, "FTA": 65,
               "FG3M": 28, "FG3A": 80, "PTS": 310, "REB": 125,
               "AST": 62, "STL": 21, "BLK": 15, "TOV": 33, "DD": 4}
}
```

沒有雙十的聯盟就不用填 `DD`。

---

## 執行

```
python3 nba_data.py                    # 更新 NBA 數據，每天跑一次
python3 analyze.py leagues/我的聯盟.json   # 分析單一聯盟
python3 analyze.py --all               # 分析全部
python3 analyze.py --all --json        # 同時輸出網頁用的資料
```

每週只要改三個地方：`opponent`、陣容有變動的球員、`current_score`。
