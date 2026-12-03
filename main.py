import os
import json
import re
import time
from bs4 import BeautifulSoup
import gspread
import pandas as pd
import requests
import xml.etree.ElementTree as ET
from news_filter import classify, pick_daily, is_haofang
from doc_writer import write_to_daily_doc
from grade_rules import grade_title, CRAWLER_TAG
from gemini_tagger import tag_dataframe, TAG_COLS

# curl_cffi 為選用：有安裝就在被 Cloudflare 擋（403）時自動改用它重試
try:
    from curl_cffi import requests as cffi_requests
    HAS_CFFI = True
except ImportError:
    HAS_CFFI = False

# ==========================================
# 0. 可調整參數
# ==========================================
# 內文篩選：關鍵字清單（偏商用不動產）
INCLUDE_KEYWORDS = [
    '廠房', '廠辦', '商辦', '辦公大樓', '商用不動產', '不動產', '土地', '地上權',
    '工業區', '科學園區', '產業園區', '產專區', '重劃區', '都更', '危老',
    '標售', '標租', '擴廠', '設廠', '壽險', '聯開', 'TOD', '物流', '倉儲',
    '法拍', '建商', '推案', '實價登錄', '土建融', '建築融資', '北士科',
]
# 標題出現這些字就不收
EXCLUDE_TITLE = r'(?:驗屋|裝潢|家具|風水|格局|開箱|凶宅|民俗)'
# 內文至少命中幾個「不同」關鍵字才收（標題命中任一個就直接收）
MIN_CONTENT_HITS = 2
# 試算表只保留最近幾天的資料；0 = 全部保留
KEEP_DAYS = 0
# 等級規則（grade_rules.py）從這天起套用；與 Apps Script 等級複核.gs 的 START_DATE 相同
GRADE_START_DATE = '2026-10-01'
# 只有這些台灣時段的執行會寫入 @日報 文件（其他時段只更新試算表，避免日報被切成很多段「補充」）
# 2026-12-03 起停用：日報改由 Claude 每天早上挑選後寫入（@日報 當月文件＋總表「Claude精選」分頁），機器人只負責爬蟲與試算表
# 要恢復機器人寫日報，改回 set(range(6, 12)) | set(range(20, 24))
DOC_WRITE_HOURS = set()
# 測試模式：只抓、只印統計，不寫原始分頁、不寫日報、不覆蓋試算表（workflow 手動執行時可勾選）
DRY_RUN = os.environ.get('DRY_RUN', '').lower() in ('1', 'true', 'yes')

# ==========================================
# 1. 安全讀取金鑰並登入 Google Sheets
# ==========================================
print("🔑 正在讀取 GitHub Secrets 中的金鑰...")
gcp_credentials_json = os.environ.get('GCP_CREDENTIALS')
if not gcp_credentials_json:
    raise ValueError("找不到 GCP_CREDENTIALS 環境變數！請確認 GitHub Secrets 設定。")

creds_dict = json.loads(gcp_credentials_json)
gc = gspread.service_account_from_dict(creds_dict)
print("✅ 機器人授權成功！")
print(f"   curl_cffi 備援：{'已啟用' if HAS_CFFI else '未安裝（僅使用 requests）'}")

SHEET_URL = 'https://docs.google.com/spreadsheets/d/1Z8c0DNR2e1_YLraxnvzpEiPkOxjMbuUjI8OPQF8u9dA/edit'
WORKSHEET_GID = 657062464

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
    'Accept-Language': 'zh-TW,zh;q=0.8,en-US;q=0.5,en;q=0.3',
}

# ==========================================
# 2. 共用抓取函式
# ==========================================
PAGE_CACHE = {}   # 成功抓過的頁面暫存，避免同一篇文章抓兩次

def fetch(url: str, timeout: int = 12):
    """先用 requests；遇到 403 且有 curl_cffi 時，改用模擬瀏覽器重試。回傳 (status_code, text)"""
    if url in PAGE_CACHE:
        return 200, PAGE_CACHE[url]
    res = requests.get(url, headers=HEADERS, timeout=timeout)
    res.encoding = 'utf-8'
    status, text = res.status_code, res.text
    if status == 403 and HAS_CFFI:
        try:
            res2 = cffi_requests.get(url, impersonate='chrome', timeout=timeout)
            res2.encoding = 'utf-8'
            status, text = res2.status_code, res2.text
        except Exception:
            pass
    if status == 200:
        PAGE_CACHE[url] = text
    return status, text

def is_cloudflare_block(status: int, text: str) -> bool:
    return status == 403 and 'Just a moment' in text[:500]

def clean_url(url: str) -> str:
    return url.split('?')[0]

# 經濟日報（聯合報系）頁面的固定雜訊：整行含下列字樣就刪掉
BOILERPLATE_MARKERS = [
    '系統會依照您的裝置自動切換深淺模式',
    '聯合報系著作權所有',
    '歡迎用「轉貼」或「分享」的方式轉傳文章連結',
    '此為訂戶獨享',
    '本站使用元件之台股行情',
    '本站元件所提供之金融資訊',
    '升級付費方案，即可暢讀',      # 中時新聞網
]

# 出現這些字樣：該行與其後所有行都刪掉（自由地產天下文末的 App 廣告＋推薦文章標題）
TAIL_MARKERS = ['現在用APP看新聞', '保證天天中獎', '不用抽 不用搶']   # 最後一個是自由財經文末廣告

def clean_body(text) -> str:
    if not isinstance(text, str) or not text:
        return text if isinstance(text, str) else ''
    keep = []
    for ln in text.split('\n'):
        if any(t in ln for t in TAIL_MARKERS):
            break                      # 這行之後是 App 廣告與「推薦閱讀」標題，整段不要
        if ln.strip() and not any(k in ln for k in BOILERPLATE_MARKERS):
            keep.append(ln)
    return '\n'.join(keep)

# ==========================================
# 3. 內容萃取器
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
        elif 'cna.com.tw' in source_url:
            container = art_soup.find(class_=re.compile(r'paragraph|centralContent'))
        elif 'udn.com' in source_url:
            container = art_soup.find(class_=re.compile(r'article-content__editor|article-body|story_body'))
        elif 'ettoday.net' in source_url:
            container = art_soup.find(class_=re.compile(r'^story$|e_content|part_area'))
        elif 'chinatimes.com' in source_url:
            container = art_soup.find(class_=re.compile(r'article-body'))
        elif 'ec.ltn.com.tw' in source_url:
            # 頁面上有好幾個 class="text" 的區塊，取段落最多的那個才是內文
            _cands = art_soup.find_all('div', class_='text')
            container = max(_cands, key=lambda d: len(d.find_all('p')), default=None)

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

# ==========================================
# 4. 列表解析器
# ==========================================
def parse_ltn_news() -> list:
    news_list = []
    url = 'https://estate.ltn.com.tw/news'
    print('📰 正在抓取 自由地產天下...')
    try:
        status, text = fetch(url)
        if status != 200:
            print(f'   ⚠️ HTTP {status}{"（Cloudflare 驗證）" if is_cloudflare_block(status, text) else ""}，本頁略過')
            return news_list
        soup = BeautifulSoup(text, 'html.parser')
        for a in soup.find_all('a', href=True):
            href = a['href']
            if '/article/' in href:
                title = a.get('title') or a.get_text(strip=True)
                if title and len(title) > 6:
                    full_url = href if href.startswith('http') else f'https://estate.ltn.com.tw{href}'
                    news_list.append({'來源網站': '自由地產天下',
                                      '新聞標題': re.sub(r'〈more〉|\.\.\.|\t|\r|\n', '', title).strip(),
                                      '新聞連結': clean_url(full_url)})
        print(f'   ✅ 取得 {len(news_list)} 則')
    except Exception as e:
        print(f'   ❌ 自由地產解析失敗：{e}')
    time.sleep(1)
    return news_list

def parse_ctee_news(url: str, channel_name: str, code_prefix: str = None) -> list:
    """工商時報網頁列表；code_prefix 可指定分類碼（房市 = 4306）"""
    news_list = []
    print(f'📰 正在抓取 工商時報 ({channel_name})...')
    try:
        status, text = fetch(url)
        if status != 200:
            print(f'   ⚠️ HTTP {status}{"（Cloudflare 驗證）" if is_cloudflare_block(status, text) else ""}，本頁略過')
            return news_list
        soup = BeautifulSoup(text, 'html.parser')
        for a in soup.find_all('a', href=True):
            href = a['href']
            if '/news/' not in href:
                continue
            if code_prefix and not re.search(rf'-{code_prefix}\d{{2}}(?:\?|$)', href):
                continue
            title = a.get('title') or a.get_text(strip=True)
            if title and len(title) > 6:
                full_url = href if href.startswith('http') else f'https://www.ctee.com.tw{href}'
                news_list.append({'來源網站': f'工商時報 - {channel_name}',
                                  '新聞標題': re.sub(r'\s+', ' ', title).strip(),
                                  '新聞連結': clean_url(full_url)})
        print(f'   ✅ 取得 {len(news_list)} 則')
    except Exception as e:
        print(f'   ❌ 工商時報解析失敗：{e}')
    time.sleep(1)
    return news_list

def harvest_ctee_links(seed_urls: list, channel_name: str, code_prefix: str = '4306',
                       max_seeds: int = 8) -> list:
    """房市列表頁被 Cloudflare 擋，但文章頁沒有被擋：
    進入已知的房市文章，從側欄／延伸閱讀收集其他同分類文章連結"""
    news_list = []
    seen = set(seed_urls)
    seeds = seed_urls[:max_seeds]
    print(f'📰 正在從 {len(seeds)} 篇工商房市文章收集延伸連結...')
    for seed in seeds:
        try:
            status, text = fetch(seed, timeout=10)
            if status != 200:
                continue
            soup = BeautifulSoup(text, 'html.parser')
            for a in soup.find_all('a', href=True):
                href = a['href']
                if '/news/' not in href:
                    continue
                if not re.search(rf'-{code_prefix}\d{{2}}(?:\?|$)', href):
                    continue
                full_url = clean_url(href if href.startswith('http') else f'https://www.ctee.com.tw{href}')
                if full_url in seen:
                    continue
                title = a.get('title') or a.get_text(strip=True)
                if not title or len(title) <= 6:
                    continue
                seen.add(full_url)
                news_list.append({'來源網站': f'工商時報 - {channel_name}',
                                  '新聞標題': re.sub(r'\s+', ' ', title).strip(),
                                  '新聞連結': full_url})
        except Exception:
            pass
        time.sleep(0.5)
    print(f'   ✅ 取得 {len(news_list)} 則')
    return news_list

def parse_ctee_live(path: str, channel_name: str) -> list:
    """工商時報「即時新聞」各版面；列表頁被擋（403）或沒東西時，改抓該版面的 RSS（最新 15 則）。
    兩者都失敗只會略過並印出原因，不會讓整支程式出錯。"""
    news_list = []
    seen = set()
    print(f'📰 正在抓取 工商時報即時 ({channel_name})...')
    try:
        status, text = fetch(f'https://www.ctee.com.tw/livenews/{path}')
        if status == 200:
            soup = BeautifulSoup(text, 'html.parser')
            for a in soup.find_all('a', href=True):
                href = a['href']
                if '/news/' not in href or not re.search(r'-\d{6}(?:\?|$)', href):
                    continue
                full_url = clean_url(href if href.startswith('http') else f'https://www.ctee.com.tw{href}')
                title = a.get('title') or a.get_text(strip=True)
                if full_url in seen or not title or len(title) <= 6:
                    continue
                seen.add(full_url)
                news_list.append({'來源網站': f'工商時報 - {channel_name}',
                                  '新聞標題': re.sub(r'\s+', ' ', title).strip(),
                                  '新聞連結': full_url})
        else:
            print(f'   ⚠️ 列表頁 HTTP {status}{"（Cloudflare 驗證）" if is_cloudflare_block(status, text) else ""}')
        if not news_list:
            status2, text2 = fetch(f'https://www.ctee.com.tw/rss_web/livenews/{path}')
            if status2 == 200:
                root = ET.fromstring(text2.encode('utf-8'))
                for item in root.iter('item'):
                    title = (item.findtext('title') or '').strip()
                    link = clean_url((item.findtext('link') or '').strip())
                    if link and title and len(title) > 6 and link not in seen:
                        seen.add(link)
                        news_list.append({'來源網站': f'工商時報 - {channel_name}',
                                          '新聞標題': re.sub(r'\s+', ' ', title),
                                          '新聞連結': link})
                print(f'   ↪ 改用 RSS')
            else:
                print(f'   ⚠️ RSS 也失敗 HTTP {status2}，本版略過')
        print(f'   ✅ 取得 {len(news_list)} 則')
    except Exception as e:
        print(f'   ❌ 工商時報即時 {channel_name} 解析失敗：{e}')
    time.sleep(1)
    return news_list

def parse_list_page(url: str, source_label: str, link_re: str, base: str, extra_ok=None) -> list:
    """通用列表頁解析：抓出符合 link_re 的文章連結。被擋或失敗只略過，不影響其他來源。"""
    news_list, seen = [], set()
    print(f'📰 正在抓取 {source_label}...')
    try:
        status, text = fetch(url)
        if status != 200:
            print(f'   ⚠️ HTTP {status}{"（Cloudflare 驗證）" if is_cloudflare_block(status, text) else ""}，本頁略過')
            return news_list
        soup = BeautifulSoup(text, 'html.parser')
        for a in soup.find_all('a', href=True):
            href = a['href']
            if not re.search(link_re, href):
                continue
            full_url = clean_url(href if href.startswith('http') else base + href)
            title = a.get('title') or a.get_text(strip=True)
            title = re.sub(r'\s+', ' ', title or '').strip()
            if full_url in seen or len(title) <= 6:
                continue
            seen.add(full_url)
            news_list.append({'來源網站': source_label, '新聞標題': title, '新聞連結': full_url})
        print(f'   ✅ 取得 {len(news_list)} 則')
    except Exception as e:
        print(f'   ❌ {source_label} 解析失敗：{e}')
    time.sleep(1)
    return news_list

def parse_udn_news(url: str, channel_name: str) -> list:
    news_list = []
    print(f'📰 正在抓取 經濟日報 ({channel_name})...')
    try:
        status, text = fetch(url)
        if status != 200:
            print(f'   ⚠️ HTTP {status}{"（Cloudflare 驗證）" if is_cloudflare_block(status, text) else ""}，本頁略過')
            return news_list
        soup = BeautifulSoup(text, 'html.parser')
        for a in soup.find_all('a', href=True):
            href = a['href']
            if '/story/' in href:
                title = a.get('title') or a.get_text(strip=True)
                if title and len(title) > 6:
                    full_url = href if href.startswith('http') else f'https://money.udn.com{href}'
                    news_list.append({'來源網站': f'經濟日報 - {channel_name}',
                                      '新聞標題': title.strip(),
                                      '新聞連結': clean_url(full_url)})
        print(f'   ✅ 取得 {len(news_list)} 則')
    except Exception as e:
        print(f'   ❌ 經濟日報解析失敗：{e}')
    time.sleep(1)
    return news_list

# ==========================================
# 5. 執行抓取
# ==========================================
all_raw_news = []
all_raw_news.extend(parse_ltn_news())
# 工商房市：/house 與 /livenews 列表頁被 Cloudflare 擋，改從首頁房市區塊＋文章頁側欄收集
ctee_home_house = parse_ctee_news('https://www.ctee.com.tw/', '房市(首頁)', '4306')
all_raw_news.extend(ctee_home_house)
all_raw_news.extend(harvest_ctee_links([n['新聞連結'] for n in ctee_home_house], '房市(延伸)'))
all_raw_news.extend(parse_ctee_news('https://www.ctee.com.tw/policy', '要聞'))
# 工商時報即時新聞各版面（2026-10 新增，補抓金融、產業、證券、稅法等）
for _path, _name in [('policy', '即時要聞'), ('finance', '即時金融'), ('industry', '即時產業'),
                     ('stock', '即時證券'), ('p-tax', '即時稅法'), ('house', '即時房市')]:
    all_raw_news.extend(parse_ctee_live(_path, _name))
# 中央社產經、ETtoday 房產雲（2026-10 新增）
all_raw_news.extend(parse_list_page('https://www.cna.com.tw/list/aie.aspx', '中央社 - 產經',
                                    r'/news/\w+/\d{12}\.aspx', 'https://www.cna.com.tw'))
all_raw_news.extend(parse_list_page('https://house.ettoday.net/latestnews.php', 'ETtoday房產雲 - 最新',
                                    r'(?:house\.ettoday\.net)?/news/\d{6,8}(?:\?|$)', 'https://house.ettoday.net'))
all_raw_news.extend(parse_list_page('https://house.ettoday.net/', 'ETtoday房產雲 - 首頁',
                                    r'(?:house\.ettoday\.net)?/news/\d{6,8}(?:\?|$)', 'https://house.ettoday.net'))
all_raw_news.extend(parse_udn_news('https://money.udn.com/money/cate/5593', '房產焦點'))
all_raw_news.extend(parse_udn_news('https://money.udn.com/money/cate/5591', '產業'))
# 聯合新聞網 房地產（2026-11 新增，補聯合報紙本與地方房市新聞）：最新文章、房產新訊、區域觀測站
for _url, _name in [('https://house.udn.com/house/rank/newest', '最新'),
                    ('https://house.udn.com/house/cate/123589', '房產新訊'),
                    ('https://house.udn.com/house/cate/123590', '區域觀測站')]:
    all_raw_news.extend(parse_list_page(_url, f'聯合新聞網房地產 - {_name}',
                                        r'(?:house\.udn\.com)?/house/story/\d+/\d+', 'https://house.udn.com'))

# ---- 2026-12 補漏：對照 11 月人工日報，補上沒在爬的媒體與版面（各網址都先用 source-probe 測過能連）----
# 工商時報：紙本房市版、即時科技、即時總覽（列表頁不能翻頁，只能多加版面）
all_raw_news.extend(parse_ctee_news('https://www.ctee.com.tw/house', '房市(紙本)'))
for _path, _name in [('tech', '即時科技'), ('global', '即時總覽')]:
    all_raw_news.extend(parse_ctee_live(_path, _name))
# 經濟日報：全站「即時新聞」前 3 頁（涵蓋所有分類），再加要聞、國際、金融
for _p in (1, 2, 3):
    all_raw_news.extend(parse_udn_news(f'https://money.udn.com/rank/newest/1001/0/{_p}', f'最新(第{_p}頁)'))
for _cate, _name in [('10846', '要聞'), ('5588', '國際'), ('12017', '金融')]:
    all_raw_news.extend(parse_udn_news(f'https://money.udn.com/money/cate/{_cate}', _name))
# 自由財經（ec.ltn.com.tw）：首頁、財經政策、國際財經、證券產業
for _url, _name in [('https://ec.ltn.com.tw/', '首頁'),
                    ('https://ec.ltn.com.tw/list/strategy', '財經政策'),
                    ('https://ec.ltn.com.tw/list/international', '國際財經'),
                    ('https://ec.ltn.com.tw/list/securities', '證券產業')]:
    all_raw_news.extend(parse_list_page(_url, f'自由財經 - {_name}',
                                        r'(?:ec\.ltn\.com\.tw)?/article/(?:breakingnews|paper)/\d+', 'https://ec.ltn.com.tw'))
# 中時新聞網：財經即時、財經總覽（含紙本財經）前 3 頁
all_raw_news.extend(parse_list_page('https://www.chinatimes.com/realtimenews/260410?chdtv', '中時新聞網 - 財經即時',
                                    r'(?:www\.chinatimes\.com)?/realtimenews/\d{14}-\d{6}', 'https://www.chinatimes.com'))
for _p in (1, 2, 3):
    all_raw_news.extend(parse_list_page(f'https://www.chinatimes.com/money/total?page={_p}&chdtv', '中時新聞網 - 財經總覽',
                                        r'(?:www\.chinatimes\.com)?/(?:realtimenews|newspapers)/\d{14}-\d{6}',
                                        'https://www.chinatimes.com'))

df_raw = pd.DataFrame(all_raw_news)
if df_raw.empty:
    print('⚠️ 未抓取到新資料。')
    exit()

df_raw.drop_duplicates(subset=['新聞連結'], keep='first', inplace=True)
# 聯合報系同一篇文章會同時出現在 money.udn.com（經濟日報）與 house.udn.com，網址不同但文章編號相同：只留先出現的
def udn_story_id(u):
    m = re.search(r'udn\.com/.*/story/\d+/(\d+)', str(u))
    return m.group(1) if m else None
_ids = df_raw['新聞連結'].map(udn_story_id)
_dup = _ids.notna() & _ids.duplicated(keep='first')
df_raw = df_raw[~_dup]
df_raw.reset_index(drop=True, inplace=True)

# ---- 先讀試算表：已經有內文的新聞不再重抓（大幅縮短執行時間）----
print('☁️ 正在讀取 Google 試算表現有資料...')
worksheet = gc.open_by_url(SHEET_URL).get_worksheet_by_id(WORKSHEET_GID)
existing_data = worksheet.get_all_values()
known_urls = set()
if existing_data and '新聞連結' in existing_data[0] and '新聞內文' in existing_data[0]:
    _ci, _bi = existing_data[0].index('新聞連結'), existing_data[0].index('新聞內文')
    for _row in existing_data[1:]:
        if len(_row) > max(_ci, _bi) and len(_row[_bi]) >= 20:
            known_urls.add(str(_row[_ci]).split('?')[0])
# ---- 原始資料分頁：每次抓到的新聞（不論有沒有通過篩選）都記一筆，之後調整篩選規則時有完整資料可以回頭看 ----
RAW_TAB = '原始_全部抓到'
RAW_HEADER = ['抓取時間', '發布日期', '來源網站', '新聞標題', '新聞連結', '篩選結果', '未入選原因', '內文前300字']
raw_ws = None
try:
    _sh = worksheet.spreadsheet
    try:
        raw_ws = _sh.worksheet(RAW_TAB)
    except gspread.exceptions.WorksheetNotFound:
        if DRY_RUN:
            raise RuntimeError('測試模式不建立新分頁')
        raw_ws = _sh.add_worksheet(title=RAW_TAB, rows=1000, cols=len(RAW_HEADER))
        raw_ws.append_row(RAW_HEADER, value_input_option='RAW')
        print(f'🆕 已建立分頁「{RAW_TAB}」')
    # 原始分頁裡已有內文的連結，也不用再抓（未入選的新聞不必每次重抓內文、重新判斷）
    _raw_links = raw_ws.col_values(5)[1:]
    _raw_body = raw_ws.col_values(8)[1:]
    _raw_known = {str(u).split('?')[0] for u, b in zip(_raw_links, _raw_body + [''] * len(_raw_links)) if len(b) >= 20}
    print(f'📒 原始分頁已有 {len(_raw_links)} 筆（其中 {len(_raw_known)} 筆有內文，略過不重抓）')
    known_urls |= _raw_known
except Exception as e:
    print(f'⚠️ 原始分頁讀取失敗，本次不寫原始資料：{e}')
    raw_ws = None

_before = len(df_raw)
_known_udn ={udn_story_id(u) for u in known_urls} - {None}
_seen_udn = df_raw['新聞連結'].map(lambda u: (udn_story_id(u) in _known_udn) and str(u).split('?')[0] not in known_urls)
if _seen_udn.sum():
    print(f'   聯合報系同篇文章已在試算表（不同網址）：略過 {_seen_udn.sum()} 筆')
df_raw = df_raw[~_seen_udn]
df_filtered = df_raw[~df_raw['新聞連結'].isin(known_urls)].copy()
print(f'📥 列表共 {_before} 筆（去重後），其中 {_before - len(df_filtered)} 筆試算表已有內文、略過；需新抓內文 {len(df_filtered)} 筆')
if len(df_filtered):
    print(df_filtered['來源網站'].value_counts().to_string())


if not df_filtered.empty:
    # ==========================================
    # 6. 抓內文
    # ==========================================
    pub_dates, news_contents = [], []
    for idx, row in df_filtered.iterrows():
        pub_date = time.strftime('%Y-%m-%d %H:%M')
        content = ""
        for attempt in range(2):
            try:
                status, text = fetch(row['新聞連結'], timeout=10)
                if status == 200:
                    art_soup = BeautifulSoup(text, 'html.parser')
                    pub_date = extract_real_date(art_soup)
                    content = extract_article_content(art_soup, row['新聞連結'])
                    content = clean_body(content)
                    if len(content) >= 20: break
            except Exception:
                pass
            time.sleep(1.5)
        pub_dates.append(pub_date)
        news_contents.append(content)
        time.sleep(0.3)

    df_filtered['發布日期'] = pub_dates
    df_filtered['新聞內文'] = news_contents

    # ==========================================
    # 7. 依「標題＋內文」篩選
    # ==========================================
    include_title_pattern = '|'.join(map(re.escape, INCLUDE_KEYWORDS))

    def count_hits(text: str) -> int:
        return sum(1 for kw in INCLUDE_KEYWORDS if kw in text)

    title_hit   = df_filtered['新聞標題'].str.contains(include_title_pattern, regex=True, na=False)
    content_hit = df_filtered['新聞內文'].apply(lambda t: count_hits(str(t)) >= MIN_CONTENT_HITS)
    no_content  = df_filtered['新聞內文'].str.len().fillna(0) < 20
    title_bad   = df_filtered['新聞標題'].str.contains(EXCLUDE_TITLE, regex=True, na=False)

    # 情報篩選層：每則新聞先用 news_filter 評分；原本關鍵字沒命中、但評分達「必收/次要」的也保留（避免漏挑）
    cls_results = [classify(str(t), str(b)) for t, b in zip(df_filtered['新聞標題'], df_filtered['新聞內文'])]
    tier_ok = pd.Series([r['tier'] != '排除' for r in cls_results], index=df_filtered.index)

    src_bad = pd.Series([is_haofang(t, b) for t, b in zip(df_filtered['新聞標題'], df_filtered['新聞內文'])], index=df_filtered.index)
    print(f'🚫 好房網稿件排除 {src_bad.sum()} 筆')
    keep_mask = (title_hit | content_hit | no_content | tier_ok) & ~title_bad & ~src_bad

    print(f'🎯 內文篩選：{len(df_filtered)} 筆 → 保留 {keep_mask.sum()} 筆')
    print(f'   標題命中 {title_hit.sum()}｜內文命中 {content_hit.sum()}｜'
          f'內文空白保留 {(no_content & ~title_hit & ~content_hit).sum()}｜排除 {title_bad.sum()}')

    # ---- 全部寫進原始分頁（含未入選），附未入選原因 ----
    if DRY_RUN:
        print(f'🧪 測試模式：原始分頁不寫入（本次 {len(df_filtered)} 筆，未入選 {len(df_filtered) - int(keep_mask.sum())} 筆）')
        _miss = df_filtered[~keep_mask]
        print(_miss['來源網站'].value_counts().to_string())
        for _t in _miss['新聞標題'].head(40):
            print('   未入選：', _t)
    elif raw_ws is not None:
        try:
            _now = time.strftime('%Y-%m-%d %H:%M', time.gmtime(time.time() + 8 * 3600))
            _rows = []
            for _i, _r in df_filtered.iterrows():
                if keep_mask[_i]:
                    _res, _why = '入選', ''
                elif title_bad[_i]:
                    _res, _why = '未入選', '標題排除字'
                elif src_bad[_i]:
                    _res, _why = '未入選', '好房網稿件'
                else:
                    _res, _why = '未入選', '關鍵字與評分都沒過'
                _rows.append([_now, str(_r['發布日期']), str(_r['來源網站']), str(_r['新聞標題']),
                              str(_r['新聞連結']), _res, _why, str(_r['新聞內文'] or '')[:300]])
            if _rows:
                raw_ws.append_rows(_rows, value_input_option='RAW')
            print(f'📒 原始分頁新增 {len(_rows)} 筆（入選 {int(keep_mask.sum())}、未入選 {len(_rows) - int(keep_mask.sum())}）')
        except Exception as e:
            print(f'⚠️ 原始分頁寫入失敗（不影響主表）：{e}')

    df_filtered = df_filtered[keep_mask].copy()
    print('   保留後各來源筆數：')
    print(df_filtered['來源網站'].value_counts().to_string())

    df_filtered = df_filtered[['發布日期', '來源網站', '新聞標題', '新聞內文', '新聞連結']]

else:
    df_filtered = pd.DataFrame(columns=['發布日期', '來源網站', '新聞標題', '新聞內文', '新聞連結'])

# ==========================================
# 8. 讀取試算表舊資料、合併去重、寫回
# ==========================================

if existing_data:
    df_old = pd.DataFrame(existing_data[1:], columns=existing_data[0])
    if '新聞連結' in df_old.columns:
        df_old['新聞連結'] = df_old['新聞連結'].apply(lambda x: str(x).split('?')[0])
else:
    df_old = pd.DataFrame()

df_combined = pd.concat([df_filtered, df_old], ignore_index=True)
_cols = ['發布日期', '來源網站', '新聞標題', '新聞內文', '新聞連結', '大類', '子主題', '次要子主題', '等級']
for _c in _cols:
    if _c not in df_combined.columns:
        df_combined[_c] = ''
df_combined = df_combined[_cols + [c for c in df_combined.columns if c not in _cols]]
df_combined.drop_duplicates(subset=['新聞連結'], keep='first', inplace=True)

if '發布日期' in df_combined.columns:
    df_combined.sort_values(by='發布日期', ascending=False, inplace=True)
    if KEEP_DAYS > 0:
        cutoff = (pd.Timestamp.now() - pd.Timedelta(days=KEEP_DAYS)).strftime('%Y-%m-%d')
        before = len(df_combined)
        df_combined = df_combined[df_combined['發布日期'].astype(str) >= cutoff]
        print(f'🧹 只保留 {KEEP_DAYS} 天內資料：{before} → {len(df_combined)} 筆')

# ---- 情報篩選層：標上 大類／子主題／次要子主題／等級（建議收、備選）----
# 對「還沒標過」的舊資料，以及最近 3 天的資料（讓當天分批抓到的新聞一起重排），重新標記
def label_rows(df):
    for c in ['大類', '子主題', '次要子主題', '等級']:
        if c not in df.columns:
            df[c] = ''
    df['_day'] = df['發布日期'].astype(str).str[:10]
    recent = (pd.Timestamp.now() - pd.Timedelta(days=2)).strftime('%Y-%m-%d')
    todo = (df['大類'].astype(str) == '') | (df['_day'] >= recent)
    sub = df[todo]
    for day, grp in sub.groupby('_day'):
        items = [(str(r['新聞標題']), str(r['新聞內文']), idx) for idx, r in grp.iterrows()]
        picked, backup = pick_daily(items)
        for idx in grp.index:
            df.at[idx, '等級'] = ''
        for label, lst in (('建議收', picked), ('備選', backup)):
            for it, _r in lst:
                df.at[it[2], '等級'] = label
    for idx, r in sub.iterrows():
        c = classify(str(r['新聞標題']), str(r['新聞內文']))
        df.at[idx, '大類'] = c['bucket']
        df.at[idx, '子主題'] = c['topic']
        df.at[idx, '次要子主題'] = c['topic2'] or ''
    # 等級規則：AI（pick_daily）的判斷存到「等級_AI原判」，規則結果寫回「等級」；
    # 依據加上「爬蟲｜」，Apps Script 等級複核.gs 會再用 AI 原判補判擴廠雷達
    for c in ['等級_AI原判', '等級_依據']:
        if c not in df.columns:
            df[c] = ''
    n_rule = n_chg = 0
    for idx in sub.index:
        if str(df.at[idx, '發布日期'])[:10] < GRADE_START_DATE:
            continue
        ai = str(df.at[idx, '等級'])
        lv, tags = grade_title(str(df.at[idx, '新聞標題']), ai)
        df.at[idx, '等級_AI原判'] = ai
        df.at[idx, '等級'] = lv
        df.at[idx, '等級_依據'] = CRAWLER_TAG + ('、'.join(tags) if tags else '維持原判')
        n_rule += 1
        n_chg += (lv != ai)
    print(f"🧭 情報篩選層：重新標記 {len(sub)} 筆（規則複核 {n_rule} 筆、等級變動 {n_chg} 筆）｜"
          f"建議收 {(df['等級']=='建議收').sum()}｜備選 {(df['等級']=='備選').sum()}")
    relabeled = set(df.loc[sub.index, '新聞連結'].astype(str))
    return df.drop(columns=['_day']), relabeled

df_combined = df_combined.reset_index(drop=True)
if '新聞內文' in df_combined.columns:
    df_combined['新聞內文'] = df_combined['新聞內文'].apply(clean_body)   # 舊資料一併清掉雜訊
df_combined, relabeled_urls = label_rows(df_combined)

# ---- Gemini 基礎標註（只加欄位、不刪任何一則；失敗不影響試算表）----
try:
    df_combined, _g_n = tag_dataframe(df_combined, max_rows=int(os.environ.get('GEMINI_MAX_ROWS', '400') or 400), dry_run=DRY_RUN)
except Exception as e:
    print(f'⚠️ Gemini 標註失敗（略過）：{e}')

if DRY_RUN:
    print('🧪 測試模式結束：不寫日報、不覆蓋試算表。')
    raise SystemExit(0)

# ---- 自動追加到 @日報 的當月文件（失敗只略過，不影響試算表）----
if '已入日報' not in df_combined.columns:
    df_combined['已入日報'] = ''
df_combined['已入日報'] = df_combined['已入日報'].fillna('')
_tw_hour = time.gmtime(time.time() + 8 * 3600).tm_hour
if _tw_hour in DOC_WRITE_HOURS:
    _written = write_to_daily_doc(df_combined, creds_dict)
    for _i in _written:
        df_combined.at[_i, '已入日報'] = time.strftime('%Y-%m-%d')
else:
    print(f'📝 日報：台灣時間 {_tw_hour} 點，本次只更新試算表（早上 6–11 點、晚上 20 點後的執行才寫日報）')

# ---- 寫回前再讀一次試算表：執行期間 Apps Script 寫進來的欄位（標籤、等級複核、雷達）以最新的為準 ----
# 爬蟲自己負責的欄位用這次的結果；等級三欄只有「這次重新標記」的列用這次的結果
OWNED_COLS = {'發布日期', '來源網站', '新聞標題', '新聞內文', '新聞連結', '大類', '子主題', '次要子主題', '已入日報'} | set(TAG_COLS)
GRADE_COLS = {'等級', '等級_AI原判', '等級_依據'}
def merge_latest(df, relabeled):
    try:
        latest = worksheet.get_all_values()
    except Exception as e:
        print(f'⚠️ 重新讀取試算表失敗，直接寫入：{e}')
        return df
    if not latest or '新聞連結' not in latest[0]:
        return df
    hdr = latest[0]
    ui = hdr.index('新聞連結')
    lat = {}
    for r in latest[1:]:
        if len(r) > ui:
            lat[str(r[ui]).split('?')[0]] = r
    urls = df['新聞連結'].astype(str)
    n_upd = 0
    for ci, c in enumerate(hdr):
        if not c or c in OWNED_COLS:
            continue
        if c not in df.columns:
            df[c] = ''
        new_vals = []
        for u, cur in zip(urls, df[c].tolist()):
            r = lat.get(u)
            if r is None or ci >= len(r) or (c in GRADE_COLS and u in relabeled):
                new_vals.append(cur)
            else:
                if str(r[ci]) != str(cur if cur is not None else ''):
                    n_upd += 1
                new_vals.append(r[ci])
        df[c] = new_vals
    print(f'🔄 合併執行期間其他程式寫入的欄位：更新 {n_upd} 格')
    return df

df_combined = merge_latest(df_combined.fillna(''), relabeled_urls)
print(f'☁️ 準備將 {len(df_combined)} 筆資料同步覆蓋至 Google 試算表...')
try:
    _need = len(df_combined.columns) - worksheet.col_count
    if _need > 0:
        worksheet.add_cols(_need)
        print(f'➕ 試算表增加 {_need} 欄')
except Exception as e:
    print(f'⚠️ 檢查欄數失敗：{e}')
worksheet.clear()
df_combined = df_combined.fillna('')
data_to_write = [df_combined.columns.values.tolist()] + df_combined.values.tolist()
worksheet.update(data_to_write)
print('🎉 成功！試算表已完成自動更新。')
