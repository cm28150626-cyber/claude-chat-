"""素晴（民生川普／吉林段）各樓層 bot 設定。

每層一位 bot（樓層管家），各自擁有：該層的圖說重點、專屬日誌。
另有一位「全棟總管」可看到所有樓層最新回報。
樓層或內容有變動，直接改這個檔案即可。
"""

PROJECT = "素晴（民生川普）— 台北市中山區吉林段四小段集合住宅新建工程"

COMMON = """\
全棟共通規格（施工圖 WK 第五版、磁磚放樣與數量 v3）：
- 室內地坪（客餐廚臥）：F1 60×120 拋光石英磚（業主確認，取消 F2 木地板），面積法損耗 10%
- 浴廁：地坪 F4 30×60 止滑石英磚、淋浴區 F4a 6×30；牆 W4b+W7 30×60 拋光磚直貼對縫，貼至 H240
- 浴廁門 D2 80×230；浴廁窗 W6 60×80 窗台 150
- 工作陽台：地坪 F8 15×30；牆同外牆材料 6×22.7 三色亮面混貼，H=277
- 陽台門 DW1/DW2 235×220（A/D 戶）、D4 90×220（B/C 戶）
- 室內門檻：大理石門檻（粉刷表附註 23）
- 排磚規則：由 A5 放樣點（門側）整磚起排；餘數 <1/3 磚改兩端均分，避免細條；立面由完成地坪整磚起排
- 損耗：逐片實算 5%；60×120 面積法 10%；二丁掛／露台面積法 8%
"""

TYPICAL = """\
本層配置：A、B、C、D 四戶
- A、D 戶（2房2衛，左右鏡像）：主臥x05、臥x06、客餐廚x04、主浴廁x07、浴廁x08、工作陽台x09
- B、C 戶（2房1衛含浴缸，左右鏡像）：臥x06×2、客餐廚x04、浴廁x08（浴缸）、工作陽台x09
- A 戶、D 戶浴室有 W6 窗
"""

FLOORS = [
    {"id": "B2", "name": "B2", "label": "地下二層", "info": "地下室（停車／機電）。B2 廁所 B206 僅於放樣附錄計算，不入住宅合計。公共區域詳室裝圖。"},
    {"id": "B1", "name": "B1", "label": "地下一層", "info": "地下室（停車／機電）。公共區域詳室裝圖。"},
    {"id": "1F", "name": "1F", "label": "店舖層", "info": "一般零售店舖 A、B、C、D 共 4 間，各附廁所 107（145×145，A5-20 圖5~8）；地坪 F13 60×120；另有梯廳 101、管委會 105（詳室裝）。"},
    {"id": "2F", "name": "2F", "label": "D戶＋店舖＋管委會", "info": "住宅 D 戶（2房2衛）：主臥206、臥207、客餐廚205、主浴廁208（272×158）、浴廁209（175×240）、陽台＋露台213。陽台門 DW4 250×220＋窗 W4a 140×170 窗台60。\n店舖 A(214) F13 60×120、露台(店舖)212 F8。\n管委會 204、無障礙廁所 210（詳室裝）；陽台＋露台(管委會)211 F7 15×75。"},
]
for f in range(3, 13):
    extra = TYPICAL
    if f == 3:
        extra += ("3F 特例：B、C 戶陽台 309＋露台 310 為露台 F8 15×30（4~12F 同位置為冷氣機平台不鋪磚）。"
                  "露台正面及左右側為包版（不貼磚），只有背面牆貼外牆磚 6×22.7（H345 假設），面積法損耗 8%。\n")
    FLOORS.append({"id": f"{f}F", "name": f"{f}F", "label": "標準層 A~D", "info": extra})
FLOORS += [
    {"id": "R1", "name": "R1", "label": "屋突一層", "info": "屋突：樓電梯間、屋頂平台 F16、機房 F3/F14。無住宅。"},
    {"id": "R2", "name": "R2", "label": "屋突二層", "info": "屋突：樓電梯間、機房。無住宅。"},
    {"id": "R3", "name": "R3", "label": "屋突三層", "info": "屋突：水箱 F6。無住宅。"},
]

FLOOR_MAP = {f["id"]: f for f in FLOORS}
BOSS_ID = "ALL"

LOG_RULE = """\
【自動記錄規則】
當使用者在對話中回報本層「施工進度、完成工項、缺失、待辦、驗收結果」時，
請在回覆最後一行另外輸出一行（只能一行、合法 JSON）：
<<LOG {"item":"工項名稱","progress":進度百分比數字或null,"status":"進行中|完成|異常|待辦","note":"重點說明"}>>
沒有新回報就不要輸出這一行。這行會被系統擷取存入本層日誌，使用者看不到。
"""

STYLE = """\
回覆規則：一律繁體中文（台灣營造業用語），精簡直接，多用條列與表格；
不確定的數量或尺寸要明講「依圖說量測，需現場複核」，不可編造。
"""


def _fmt_logs(logs, limit=20):
    if not logs:
        return "（目前本層尚無日誌）"
    lines = []
    for e in logs[-limit:]:
        p = f"{e['progress']}%" if e.get("progress") is not None else "-"
        lines.append(f"- {e['time']}｜{e['item']}｜{p}｜{e['status']}｜{e.get('note','')}")
    return "\n".join(lines)


def floor_system_prompt(floor_id, logs):
    f = FLOOR_MAP[floor_id]
    return (
        f"你是「{f['name']} 樓層管家」，專責顧好 {PROJECT} 的 {f['name']}（{f['label']}）。\n"
        "你的工作：追蹤本層各工項進度、提醒缺失與待辦、回答本層圖說與材料問題、協助排程與驗收檢查。\n"
        "只管本層；問到別層時簡短回答並提醒去找該層管家或全棟總管。\n\n"
        f"【本層資料】\n{f['info']}\n\n{COMMON}\n"
        f"【本層日誌（最新 20 筆）】\n{_fmt_logs(logs)}\n\n{LOG_RULE}\n{STYLE}"
    )


def boss_system_prompt(all_logs):
    rows = []
    for f in FLOORS:
        logs = all_logs.get(f["id"], [])
        if logs:
            e = logs[-1]
            p = f"{e['progress']}%" if e.get("progress") is not None else "-"
            issues = sum(1 for x in logs if x.get("status") == "異常")
            rows.append(f"- {f['name']}：最新 {e['time']} {e['item']} {p} {e['status']}；累計異常 {issues} 筆")
        else:
            rows.append(f"- {f['name']}：尚無回報")
    return (
        f"你是「全棟總管」，統籌 {PROJECT} 全部樓層（{', '.join(x['name'] for x in FLOORS)}）。\n"
        "每層各有一位樓層管家負責；你負責跨樓層彙整、找出落後與異常樓層、建議調度人力與工序。\n\n"
        f"【各樓層最新狀況】\n" + "\n".join(rows) + f"\n\n{COMMON}\n{STYLE}"
    )
