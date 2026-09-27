import os
import json
import re
import time
from bs4 import BeautifulSoup
import gspread
import pandas as pd
import requests

# ==========================================
# 1. 安全讀取金鑰並登入 Google Sheets
# ==========================================
print("🔑 正在讀取 GitHub Secrets 中的金鑰...")
# 從環境變數讀取 JSON 字串，轉換成字典
gcp_credentials_json = os.environ.get('GCP_CREDENTIALS')
if not gcp_credentials_json:
    raise ValueError("找不到 GCP_CREDENTIALS 環境變數！請確認 GitHub Secrets 設定。")

creds_dict = json.loads(gcp_credentials_json)
gc = gspread.service_account_from_dict(creds_dict)
print("✅ 機器人授權成功！")

# 你的試算表設定
SHEET_URL = 'https://docs.google.com/spreadsheets/d/1Z8c0DNR2e1_YLraxnvzpEiPkOxjMbuUjI8OPQF8u9dA/edit'
WORKSHEET_GID = 657062464

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
    'Accept-Language': 'zh-TW,zh;q=0.8,en-US;q=0.5,en;q=0.3',
}

# ==========================================
# 2. 內容萃取器與列表解析器 (邏輯不變)
# ==========================================
def extract_real_date(art_soup):
    meta_time = art_soup.find('meta', attrs={'property': 'article:published_time'})
    if meta_time and meta_time.get('content'):
        match = re.search(r'\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}', meta_time['content'])
        if match: return match.group(0).replace('T', ' ')
    meta_time_2 = art_soup.find('meta', attrs={'name': 'pubdate'})
    if meta_time_2 and meta_time_2.get('content'):
        match = re.search(r'\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}', meta_time_2['content'])
        if match: return match.group(0).replace('T', ' ')
    title_tag = art_soup.find('title')
    if title_tag:
        match = re.search(r'\d{4}[-/]\d{2}[-/]\d{2}\s+\d{2}:\d{2}', title_tag.get_text())
        if match: return match.group(0).replace('/', '-')
    return time.strftime('%Y-%m-%d %H:%M')

def extract_article_content(art_soup, source_url):
    content = ""
    try:
        container = None
        if 'ctee.com.tw' in source_url:
            container = art_soup.find(class_=re.compile(r'article-body|article-content|entry-content|news-content|post-content'))
            if not container: container = art_soup.find('article')
        elif 'estate.ltn.com.tw' in source_url:
            container = art_soup.find(class_=re.compile(r'article-body|articlebody'))

        valid_texts = []
        if container:
            for p in container.find_all(['p', 'h3', 'h4']):
                text = p.get_text(strip=True)
                if len(text) > 8 and '延伸閱讀' not in text and '責任編輯' not in text:
                    valid_texts.append(text)
            if not valid_texts:
                for text in container.stripped_strings:
                    if len(text) > 15 and '延伸閱讀' not in text and '責任編輯' not in text:
                        valid_texts.append(text)
            unique_texts = []
            for t in valid_texts:
                if t not in unique_texts: unique_texts.append(t)
            content = '\n'.join(unique_texts)

        if len(content) < 50:
            valid_texts = []
            for p in art_soup.find_all('p'):
                text = p.get_text(strip=True)
                if len(text) > 25 and '延伸閱讀' not in text and '版權所有' not in text and '點我看' not in text and '訂戶專屬' not in text:
                    if text not in valid_texts: valid_texts.append(text)
            content = '\n'.join(valid_texts)
            if len(content) < 50:
                 valid_texts = []
                 for div in art_soup.find_all('div'):
                     if not div.find('div'):
                         text = div.get_text(strip=True)
                         if len(text) > 35 and '延伸閱讀' not in text and '版權所有' not in text:
                             if text not in valid_texts: valid_texts.append(text)
                 content = '\n'.join(valid_texts)
    except Exception:
        pass
    return content

def clean_url(url: str) -> str:
    return url.split('?')[0]

def parse_ltn_news() -> list:
    news_list = []
    url = 'https://estate.ltn.com.tw/news'
    print(f'📰 正在抓取 自由地產天下...')
    try:
        res = requests.get(url, headers=HEADERS, timeout=12)
        res.encoding = 'utf-8'
        if res.status_code == 200:
            soup = BeautifulSoup(res.text, 'html.parser')
            for a in soup.find_all('a', href=True):
                href = a['href']
                if '/article/' in href:
                    title = a.get('title') or a.get_text(strip=True)
                    if title and len(title) > 6:
                        full_url = href if href.startswith('http') else f'https://estate.ltn.com.tw{href}'
                        news_list.append({'來源網站': '自由地產天下', '新聞標題': re.sub(r'〈more〉|\.\.\.|\t|\r|\n', '', title).strip(), '新聞連結': clean_url(full_url)})
    except Exception as e: print(f'   ❌ 自由地產解析失敗：{e}')
    time.sleep(1)
    return news_list

def parse_ctee_news(url: str, channel_name: str, code_prefix: str = None) -> list:
    news_list = []
    print(f'📰 正在抓取 工商時報 ({channel_name})...')
    try:
        res = requests.get(url, headers=HEADERS, timeout=12)
        res.encoding = 'utf-8'
        if res.status_code != 200:
            print(f'   ⚠️ HTTP {res.status_code}，本頁略過')
            return news_list
        soup = BeautifulSoup(res.text, 'html.parser')
        for a in soup.find_all('a', href=True):
            href = a['href']
            if '/news/' not in href:
                continue
            # 有指定分類碼時，只收該分類（房市 = 4306xx）
            if code_prefix and not re.search(rf'-{code_prefix}\d{{2}}(?:\?|$)', href):
                continue
            title = a.get('title') or a.get_text(strip=True)
            if title and len(title) > 6:
                full_url = href if href.startswith('http') else f'https://www.ctee.com.tw{href}'
                news_list.append({'來源網站': f'工商時報 - {channel_name}',
                                  '新聞標題': title.strip(),
                                  '新聞連結': clean_url(full_url)})
        print(f'   ✅ 取得 {len(news_list)} 則')
    except Exception as e:
        print(f'   ❌ 工商時報解析失敗：{e}')
    time.sleep(1)
    return news_list

def parse_udn_news(url: str, channel_name: str) -> list:
    news_list = []
    print(f'📰 正在抓取 經濟日報 ({channel_name})...')
    try:
        res = requests.get(url, headers=HEADERS, timeout=12)
        res.encoding = 'utf-8'
        if res.status_code == 200:
            soup = BeautifulSoup(res.text, 'html.parser')
            for a in soup.find_all('a', href=True):
                href = a['href']
                if '/story/' in href:
                    title = a.get('title') or a.get_text(strip=True)
                    if title and len(title) > 6:
                        full_url = href if href.startswith('http') else f'https://money.udn.com{href}'
                        news_list.append({'來源網站': f'經濟日報 - {channel_name}', '新聞標題': title, '新聞連結': clean_url(full_url)})
    except Exception as e: print(f'   ❌ 經濟日報解析失敗：{e}')
    time.sleep(1)
    return news_list

# ==========================================
# 3. 執行抓取與合併現有資料
# ==========================================
all_raw_news = []
all_raw_news.extend(parse_ltn_news())
all_raw_news.extend(parse_ctee_news('https://www.ctee.com.tw/livenews/house', '房市即時', '4306'))
all_raw_news.extend(parse_ctee_news('https://www.ctee.com.tw/house', '房市', '4306'))
all_raw_news.extend(parse_ctee_news('https://www.ctee.com.tw/policy', '要聞'))
all_raw_news.extend(parse_udn_news('https://money.udn.com/money/cate/5593', '房產焦點'))
all_raw_news.extend(parse_udn_news('https://money.udn.com/money/cate/5591', '產業'))

df_raw = pd.DataFrame(all_raw_news)
if df_raw.empty:
    print('⚠️ 未抓取到新資料。')
    exit()

df_raw.drop_duplicates(subset=['新聞連結'], keep='first', inplace=True)
df_raw.reset_index(drop=True, inplace=True)

include_pattern = r'(廠房|廠辦|商辦|辦公|土地|工業區|科學園區|重劃區|都更|危老|標售|產專區|半導體|AI|擴廠|科技|壽險|捷運聯開|TOD|信義區|北士科|物流|億元|法拍|成交|建商|開發|房市|地產|政策|建設)'
exclude_pattern = r'(驗屋|裝潢|家具|小資|首購|爛尾樓|居家|風水|格局|開箱|房貸族|凶宅|民俗)'
is_ltn = df_raw['來源網站'] == '自由地產天下'
keep_mask = (is_ltn | df_raw['新聞標題'].str.contains(include_pattern, regex=True, na=False)) & ~df_raw['新聞標題'].str.contains(exclude_pattern, regex=True, na=False)

df_filtered = df_raw[keep_mask].copy()
print(f'🎯 精選出 {len(df_filtered)} 筆，開始抓內文...')
print(df_filtered['來源網站'].value_counts().to_string())

pub_dates, news_contents = [], []
for idx, row in df_filtered.iterrows():
    pub_date = time.strftime('%Y-%m-%d %H:%M')
    content = ""
    for attempt in range(2):
        try:
            art_res = requests.get(row['新聞連結'], headers=HEADERS, timeout=10)
            art_res.encoding = 'utf-8'
            if art_res.status_code == 200:
                art_soup = BeautifulSoup(art_res.text, 'html.parser')
                pub_date = extract_real_date(art_soup)
                content = extract_article_content(art_soup, row['新聞連結'])
                if len(content) >= 20: break
        except Exception: pass
        time.sleep(1.5)
    pub_dates.append(pub_date)
    news_contents.append(content)
    time.sleep(0.3)

df_filtered['發布日期'] = pub_dates
df_filtered['新聞內文'] = news_contents
df_filtered = df_filtered[['發布日期', '來源網站', '新聞標題', '新聞內文', '新聞連結']]

# ==========================================
# 4. 直接讀取試算表舊資料並合併去重
# ==========================================
print(f'☁️ 正在讀取 Google 試算表現有資料以進行合併去重...')
worksheet = gc.open_by_url(SHEET_URL).get_worksheet_by_id(WORKSHEET_GID)
existing_data = worksheet.get_all_values()

if existing_data:
    df_old = pd.DataFrame(existing_data[1:], columns=existing_data[0])
    if '新聞連結' in df_old.columns:
        df_old['新聞連結'] = df_old['新聞連結'].apply(lambda x: str(x).split('?')[0])
else:
    df_old = pd.DataFrame()

df_combined = pd.concat([df_filtered, df_old], ignore_index=True)
df_combined.drop_duplicates(subset=['新聞連結'], keep='first', inplace=True)

if '發布日期' in df_combined.columns:
    df_combined.sort_values(by='發布日期', ascending=False, inplace=True)

print(f'☁️ 準備將 {len(df_combined)} 筆資料同步覆蓋至 Google 試算表...')
worksheet.clear()
df_combined = df_combined.fillna('')
data_to_write = [df_combined.columns.values.tolist()] + df_combined.values.tolist()
worksheet.update(data_to_write)
print(f'🎉 成功！試算表已完成自動更新。')
