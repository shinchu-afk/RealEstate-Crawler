"""Gemini 基礎標註：每則新聞補上分類、重要度、縣市、公司、金額、一句話重點。

分工原則：Gemini 只「標註」，不刪除、不篩掉任何一則；挑選與深度分析由 Claude 做。
金鑰放在 GitHub Secrets 的 GEMINI_API_KEY；沒有金鑰時整段略過，不影響爬蟲。
"""
import json
import os
import re
import time

import requests

TAG_COLS = ['G分類', 'G重要度', 'G縣市', 'G公司', 'G金額(億)', 'G重點']
CATEGORIES = ['大型交易/標售/資產活化', '聯開/TOD/公共建設招商(都更)', '商場/零售',
              '擴廠/工業地產/AIDC/能源(物流)', '房市指標', '總經/利率/法規', '不相關']
MODELS = [m for m in [os.environ.get('GEMINI_MODEL', '').strip(),
                      'gemini-2.5-flash', 'gemini-flash-latest', 'gemini-2.0-flash'] if m]
BATCH = 40          # 一次送幾則
PAUSE = 7           # 每批之間停幾秒（免費額度每分鐘次數有限）

PROMPT = """你是商用不動產市場研究助理，替台灣的商仲公司（買賣商辦、廠房、土地）做新聞基礎標註。
下面每則新聞有編號、標題、內文前段。請逐則輸出 JSON 陣列，每則一個物件，欄位：
- id：照抄編號
- cat：從這些分類挑一個最貼切的：{cats}
  （判斷基準：跟商用不動產買賣、開發、產業用地需求、房市量價、資金利率政策有關的才歸類；娛樂、社會、個股漲跌、一般消費等選「不相關」）
- imp：重要度 1～3（3＝有具體金額或面積的交易／標售／擴廠、官方統計數據、重大政策；2＝有參考價值的動態或分析；1＝泛泛評論、廣告感、重複報導）
- city：主要涉及的縣市＋行政區，例如「台北市大直」「桃園市龜山」，全國性或海外填「全國」「海外」，看不出填空字串
- org：主要公司或機構名稱，多個用頓號分隔，最多 3 個，沒有填空字串
- amt：文中最主要的新台幣金額，換算成「億」的數字（例：81 億→81；3,663 億→3663；1.34 兆→13400；8500 萬→0.85）；外幣、沒有金額填 null
- key：一句話重點，25 字以內，寫事實不寫評論
只輸出 JSON 陣列，不要其他文字。

新聞：
{items}"""


def _call(api_key, text):
    last = None
    for model in MODELS:
        url = f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
        body = {'contents': [{'parts': [{'text': text}]}],
                'generationConfig': {'temperature': 0.1, 'responseMimeType': 'application/json'}}
        for attempt in range(3):
            try:
                r = requests.post(url, params={'key': api_key}, json=body, timeout=90)
            except Exception as e:
                last = f'{model} 連線失敗：{e}'
                time.sleep(5)
                continue
            if r.status_code == 404:
                last = f'{model} 不存在'
                break
            if r.status_code in (429, 500, 503):
                last = f'{model} HTTP {r.status_code}'
                time.sleep(20 * (attempt + 1))
                continue
            if r.status_code != 200:
                raise RuntimeError(f'{model} HTTP {r.status_code}：{r.text[:300]}')
            data = r.json()
            try:
                out = data['candidates'][0]['content']['parts'][0]['text']
            except (KeyError, IndexError):
                last = f'{model} 回應沒有內容：{str(data)[:200]}'
                break
            out = re.sub(r'^```(?:json)?|```$', '', out.strip()).strip()
            return model, json.loads(out)
    raise RuntimeError(last or 'Gemini 呼叫失敗')


def tag_dataframe(df, max_rows=400, dry_run=False):
    """對還沒標註的列（新的優先）補上 TAG_COLS。回傳 (df, 標註筆數)。"""
    api_key = os.environ.get('GEMINI_API_KEY', '').strip()
    for c in TAG_COLS:
        if c not in df.columns:
            df[c] = ''
    if not api_key:
        print('🤖 Gemini 標註：沒有設定 GEMINI_API_KEY，略過')
        return df, 0
    todo = df.index[df['G分類'].astype(str).str.strip() == ''].tolist()
    # 新的優先（df 已依發布日期新到舊排序）
    todo = todo[: (20 if dry_run else max_rows)]
    if not todo:
        print('🤖 Gemini 標註：沒有待標註的新聞')
        return df, 0
    print(f'🤖 Gemini 標註：待標 {int((df["G分類"].astype(str).str.strip() == "").sum())} 筆，本次處理 {len(todo)} 筆')
    done, used = 0, ''
    for s in range(0, len(todo), BATCH):
        chunk = todo[s:s + BATCH]
        items = []
        for k, i in enumerate(chunk):
            body = re.sub(r'\s+', ' ', str(df.at[i, '新聞內文'] or ''))[:350]
            items.append(f'[{k}] 標題：{df.at[i, "新聞標題"]}\n內文：{body}')
        try:
            used, res = _call(api_key, PROMPT.format(cats='、'.join(CATEGORIES), items='\n\n'.join(items)))
        except Exception as e:
            print(f'⚠️ Gemini 標註中斷（已完成 {done} 筆，其餘下次再補）：{str(e)[:300]}')
            break
        for o in res if isinstance(res, list) else []:
            try:
                i = chunk[int(o.get('id'))]
            except (TypeError, ValueError, IndexError):
                continue
            cat = str(o.get('cat', '')).strip()
            if cat not in CATEGORIES:
                cat = next((c for c in CATEGORIES if cat and (cat in c or c in cat)), '不相關' if not cat else cat)
            amt = o.get('amt')
            df.at[i, 'G分類'] = cat
            df.at[i, 'G重要度'] = str(o.get('imp', '') or '')
            df.at[i, 'G縣市'] = str(o.get('city', '') or '')
            df.at[i, 'G公司'] = str(o.get('org', '') or '')
            df.at[i, 'G金額(億)'] = '' if amt in (None, '', 'null') else str(amt)
            df.at[i, 'G重點'] = str(o.get('key', '') or '')
            done += 1
        if dry_run:
            for i in chunk:
                print(f"   [{df.at[i, 'G分類']}|{df.at[i, 'G重要度']}|{df.at[i, 'G縣市']}|{df.at[i, 'G公司']}|"
                      f"{df.at[i, 'G金額(億)']}] {df.at[i, '新聞標題'][:40]} → {df.at[i, 'G重點']}")
        if s + BATCH < len(todo):
            time.sleep(PAUSE)
    print(f'🤖 Gemini 標註完成 {done} 筆（模型 {used}）')
    return df, done
