"""把試算表裡「建議收／備選」的新聞，自動追加到 @日報 資料夾的月份文件（例如 2026_Q4_10日報）。
只動「當月」文件；找不到文件、API 沒開、沒權限，都只會印出原因，不會影響試算表更新。"""
import os
import re
import time
import pandas as pd
from google.oauth2 import service_account
from google.auth.transport.requests import AuthorizedSession

SCOPES = ['https://www.googleapis.com/auth/documents', 'https://www.googleapis.com/auth/drive']
SECTION_OF_BUCKET = {'經濟與政府': '政府政策', '交易與分析': '市場動態'}
SECTION_ORDER = ['政府政策', '市場動態']
TOPIC_ORDER = ['政府政策', '政府建設', '經濟趨勢', '不動產交易', '民間投資', '其他']
MAX_BODY_CHARS = 6000   # 單則內文最長寫入字數（避免異常長的頁面）


def doc_name_for(month_str: str) -> str:
    """'2026-10' -> '2026_Q4_10日報'"""
    y, m = month_str.split('-')
    return f"{y}_Q{(int(m) - 1) // 3 + 1}_{m}日報"


# 文件不接受、或會被 Docs 自動吃掉的字元：\r（會被併掉，導致長度算錯、整批寫入 HTTP 400）、其他控制字元、私用區、單獨的代理字元
_BAD_CHARS = re.compile('[\x00-\x08\x0b-\x1f\x7f\u2028\u2029\ufeff\ue000-\uf8ff\ud800-\udfff]')


def clean_text(s: str) -> str:
    s = str(s).replace('\r\n', '\n').replace('\r', '\n')
    return _BAD_CHARS.sub('', s)


def _u16(s: str) -> int:
    return len(s.encode('utf-16-le')) // 2


def _doc_text(doc: dict) -> str:
    out = []
    for el in doc.get('body', {}).get('content', []):
        for pe in el.get('paragraph', {}).get('elements', []):
            out.append(pe.get('textRun', {}).get('content', ''))
    return ''.join(out)


def build_block(rows: pd.DataFrame, existing_text: str):
    """回傳 (全文, [(start, end, 'bold'|'title')])；位置是相對於區塊開頭的 UTF-16 位置。"""
    text, styles = '', []

    def add(s, style=None):
        nonlocal text
        s = clean_text(s)
        start = _u16(text)
        text += s
        if style:
            styles.append((start, _u16(text), style))

    rows = rows.copy()
    rows['_day'] = rows['發布日期'].astype(str).str[:10]
    for day, g in rows.sort_values('_day').groupby('_day'):
        head = '【' + day.replace('-', '/') + '】'
        if head in existing_text:
            head = head[:-1] + ' 補充】'
        add(head + '\n\n', 'bold')
        for sec in SECTION_ORDER:
            gs = g[g['大類'].map(SECTION_OF_BUCKET) == sec].copy()
            if gs.empty:
                continue
            gs['_t'] = gs['子主題'].map(lambda t: TOPIC_ORDER.index(t) if t in TOPIC_ORDER else 99)
            gs['_l'] = (gs['等級'] != '建議收').astype(int)
            gs = gs.sort_values(['_t', '_l', '發布日期'])
            add('❱ ' + sec + '\n\n', 'bold')
            for _, r in gs.iterrows():
                tag = ('〔備選〕' if r['等級'] == '備選' else '') + (f"〔{r['子主題']}〕" if r['子主題'] and r['子主題'] != '其他' else '')
                src = str(r['來源網站']).split(' - ')[0]
                body = str(r['新聞內文'])[:MAX_BODY_CHARS].strip()
                add(f"{tag}{r['新聞標題']}\n", 'bold')
                add(f"【 {src} 】\n\n")
                if body:
                    add(body + '\n\n')
    return text, styles


AUTO_START_MONTH = '2026-10'   # 這個月（含）以後才自動寫入；更早月份的日報是人工完成的，不碰
MAX_AGE_DAYS = 3   # 只補寫最近 3 天（爬蟲重新標記的範圍）發布的新聞；更早的新聞事後被等級複核升級，也不回頭塞進舊日期的日報


def _write_month(s, df, mask, month_str):
    """把 mask 內、屬於 month_str 的列寫進該月文件。回傳已寫入（含已存在）的 index 集合。"""
    name = doc_name_for(month_str)
    todo = df[mask]
    r = s.get('https://www.googleapis.com/drive/v3/files', params={
        'q': f"name='{name}' and mimeType='application/vnd.google-apps.document' and trashed=false",
        'fields': 'files(id,name)', 'supportsAllDrives': 'true', 'includeItemsFromAllDrives': 'true'})
    if r.status_code != 200:
        print(f'📝 日報：查詢 Drive 失敗 HTTP {r.status_code}（可能 Drive API 沒啟用）：{r.text[:200]}')
        return set()
    files = r.json().get('files', [])
    if not files:
        print(f'📝 日報：找不到「{name}」（請先在 @日報 建好空白文件並分享給機器人為編輯者），{len(todo)} 則先留著，之後補寫')
        return set()
    doc_id = files[0]['id']
    r = s.get(f'https://docs.googleapis.com/v1/documents/{doc_id}')
    if r.status_code != 200:
        print(f'📝 日報：讀取「{name}」失敗 HTTP {r.status_code}（可能 Docs API 沒啟用）：{r.text[:200]}')
        return set()
    doc = r.json()
    existing = _doc_text(doc)
    # 保險：標題已在文件裡的就不再寫（避免標記遺失時重複）
    new_rows = todo[~todo['新聞標題'].astype(str).map(lambda t: t in existing)]
    if new_rows.empty:
        print(f'📝 日報：「{name}」內容都已存在')
        return set(todo.index)
    text, styles = build_block(new_rows, existing)
    base = doc['body']['content'][-1]['endIndex'] - 1
    reqs = [{'insertText': {'location': {'index': base}, 'text': text}},
            {'updateTextStyle': {'range': {'startIndex': base, 'endIndex': base + _u16(text)},
                                 'textStyle': {'bold': False}, 'fields': 'bold'}}]
    for a, b, _st in styles:
        reqs.append({'updateTextStyle': {'range': {'startIndex': base + a, 'endIndex': base + b},
                                         'textStyle': {'bold': True}, 'fields': 'bold'}})
    r = s.post(f'https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate', json={'requests': reqs})
    if r.status_code != 200:
        # 印出錯誤訊息本身（整段 JSON 會被 GitHub 遮成 ***，看不到原因）
        try:
            msg = r.json().get('error', {}).get('message', '')
        except Exception:
            msg = r.text[:300]
        print(f'📝 日報：寫入「{name}」失敗 HTTP {r.status_code}：{msg.replace("{", "(").replace("}", ")")}')
        # 備援：只插入文字、不設粗體，避免一個格式錯誤讓整批新聞都寫不進去
        r = s.post(f'https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate', json={'requests': reqs[:1]})
        if r.status_code != 200:
            print(f'📝 日報：改用純文字寫入也失敗 HTTP {r.status_code}，{len(new_rows)} 則留到下次')
            return set()
        print(f'📝 日報：已改用純文字（無粗體）寫入 {len(new_rows)} 則到「{name}」')
        return set(todo.index)
    print(f'📝 日報：已寫入 {len(new_rows)} 則到「{name}」')
    return set(todo.index)


def write_to_daily_doc(df: pd.DataFrame, creds_dict: dict) -> set:
    """依每則新聞自己的發布月份，寫進對應月份的文件（有缺就補）。回傳已成功寫入的 df index 集合。
    任何錯誤只印出原因，不影響試算表更新。"""
    written = set()
    try:
        need = ['發布日期', '來源網站', '新聞標題', '新聞內文', '大類', '子主題', '等級']
        if not all(c in df.columns for c in need):
            return written
        cur_month = time.strftime('%Y-%m')
        month_col = df['發布日期'].astype(str).str[:7]
        base_mask = df['等級'].isin(['建議收', '備選'])
        if '已入日報' in df.columns:
            base_mask &= df['已入日報'].astype(str).isin(['', 'nan'])
        base_mask &= (month_col >= AUTO_START_MONTH) & (month_col <= cur_month)
        cutoff = time.strftime('%Y-%m-%d', time.gmtime(time.time() + 8 * 3600 - MAX_AGE_DAYS * 86400))
        _bf = os.environ.get('BACKFILL_FROM', '').strip()
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', _bf):
            cutoff = min(cutoff, _bf)
            print(f'📝 日報：補寫模式，從 {_bf} 起還沒寫入的都補上')
        base_mask &= df['發布日期'].astype(str).str[:10] >= cutoff
        months = sorted(month_col[base_mask].unique())
        if not months:
            print('📝 日報：沒有需要新增的新聞')
            return written
        creds = service_account.Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
        s = AuthorizedSession(creds)
        for mon in months:
            written |= _write_month(s, df, base_mask & (month_col == mon), mon)
    except Exception as e:
        print(f'📝 日報：發生例外，略過（不影響試算表）：{e}')
    return written
