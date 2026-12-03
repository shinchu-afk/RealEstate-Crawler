"""來源連線測試：只讀列表頁、印出狀態與抓到的文章數，不寫試算表、不寫日報。"""
import re
import time
import requests
try:
    from curl_cffi import requests as cffi
except ImportError:
    cffi = None

H = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Accept-Language': 'zh-TW,zh;q=0.8',
}

# (名稱, 網址, 文章連結規則)
CANDIDATES = [
    # 自由時報（目前只爬地產天下）
    ('自由地產天下 p1', 'https://estate.ltn.com.tw/news', r'/article/\d+'),
    ('自由地產天下 p2 ?page', 'https://estate.ltn.com.tw/news?page=2', r'/article/\d+'),
    ('自由地產天下 p2 /2', 'https://estate.ltn.com.tw/news/2', r'/article/\d+'),
    ('自由財經 即時 business', 'https://news.ltn.com.tw/list/breakingnews/business', r'/news/\w+/breakingnews/\d+'),
    ('自由財經 紙本 business', 'https://news.ltn.com.tw/list/newspaper/business', r'/news/\w+/paper/\d+'),
    ('自由 地方 即時', 'https://news.ltn.com.tw/list/breakingnews/local', r'/news/\w+/breakingnews/\d+'),
    ('自由財經網 首頁', 'https://ec.ltn.com.tw/', r'/article/(?:breakingnews|paper)/\d+'),
    ('自由財經網 策略', 'https://ec.ltn.com.tw/list/strategy', r'/article/(?:breakingnews|paper)/\d+'),
    ('自由財經網 國際', 'https://ec.ltn.com.tw/list/international', r'/article/(?:breakingnews|paper)/\d+'),
    ('自由財經網 證券', 'https://ec.ltn.com.tw/list/securities', r'/article/(?:breakingnews|paper)/\d+'),
    ('自由財經網 紙本', 'https://ec.ltn.com.tw/list_paper/business', r'/article/(?:breakingnews|paper)/\d+'),
    # 中時新聞網
    ('中時 財經 即時', 'https://www.chinatimes.com/realtimenews/260410?chdtv', r'/realtimenews/\d{14}-\d{6}'),
    ('中時 財經 總覽', 'https://www.chinatimes.com/money/total?chdtv', r'/(?:realtimenews|newspapers)/\d{14}-\d{6}'),
    ('中時 財經 p2', 'https://www.chinatimes.com/money/total?page=2&chdtv', r'/(?:realtimenews|newspapers)/\d{14}-\d{6}'),
    ('中時 紙本 財經', 'https://www.chinatimes.com/newspapers/260202?chdtv', r'/newspapers/\d{14}-\d{6}'),
    ('中時 房地產', 'https://www.chinatimes.com/realtimenews/260410?chdtv', r'/realtimenews/\d{14}-\d{6}'),
    # 工商時報：分頁與其他版面
    ('工商 即時產業 p1', 'https://www.ctee.com.tw/livenews/industry', r'/news/\d{8}\d+-\d{6}'),
    ('工商 即時產業 ?page=2', 'https://www.ctee.com.tw/livenews/industry?page=2', r'/news/\d{8}\d+-\d{6}'),
    ('工商 即時產業 /2', 'https://www.ctee.com.tw/livenews/industry/2', r'/news/\d{8}\d+-\d{6}'),
    ('工商 RSS 即時產業', 'https://www.ctee.com.tw/rss_web/livenews/industry', r'/news/\d{8}\d+-\d{6}'),
    ('工商 RSS 即時要聞', 'https://www.ctee.com.tw/rss_web/livenews/policy', r'/news/\d{8}\d+-\d{6}'),
    ('工商 即時國際', 'https://www.ctee.com.tw/livenews/global', r'/news/\d{8}\d+-\d{6}'),
    ('工商 即時科技', 'https://www.ctee.com.tw/livenews/tech', r'/news/\d{8}\d+-\d{6}'),
    ('工商 即時生活', 'https://www.ctee.com.tw/livenews/life', r'/news/\d{8}\d+-\d{6}'),
    ('工商 RSS 國際', 'https://www.ctee.com.tw/rss_web/livenews/global', r'/news/\d{8}\d+-\d{6}'),
    ('工商 RSS 全部', 'https://www.ctee.com.tw/rss_web/livenews', r'/news/\d{8}\d+-\d{6}'),
    ('工商 RSS 房市', 'https://www.ctee.com.tw/rss_web/livenews/house', r'/news/\d{8}\d+-\d{6}'),
    ('工商 紙本 產業', 'https://www.ctee.com.tw/industry', r'/news/\d{8}\d+-\d{6}'),
    ('工商 紙本 科技', 'https://www.ctee.com.tw/tech', r'/news/\d{8}\d+-\d{6}'),
    ('工商 紙本 國際', 'https://www.ctee.com.tw/global', r'/news/\d{8}\d+-\d{6}'),
    ('工商 紙本 房市', 'https://www.ctee.com.tw/house', r'/news/\d{8}\d+-\d{6}'),
    ('工商 首頁', 'https://www.ctee.com.tw/', r'/news/\d{8}\d+-\d{6}'),
    # 經濟日報：其他分類與分頁
    ('經濟日報 房產焦點', 'https://money.udn.com/money/cate/5593', r'/story/\d+/\d+'),
    ('經濟日報 房產 ?page=2', 'https://money.udn.com/money/cate/5593?page=2', r'/story/\d+/\d+'),
    ('經濟日報 要聞 10846', 'https://money.udn.com/money/cate/10846', r'/story/\d+/\d+'),
    ('經濟日報 國際 5588', 'https://money.udn.com/money/cate/5588', r'/story/\d+/\d+'),
    ('經濟日報 證券 5590', 'https://money.udn.com/money/cate/5590', r'/story/\d+/\d+'),
    ('經濟日報 金融 12017', 'https://money.udn.com/money/cate/12017', r'/story/\d+/\d+'),
    ('經濟日報 兩岸 5589', 'https://money.udn.com/money/cate/5589', r'/story/\d+/\d+'),
    ('經濟日報 產業 5591', 'https://money.udn.com/money/cate/5591', r'/story/\d+/\d+'),
    ('經濟日報 最新', 'https://money.udn.com/rank/newest/1001/0/1', r'/story/\d+/\d+'),
    ('經濟日報 最新 p2', 'https://money.udn.com/rank/newest/1001/0/2', r'/story/\d+/\d+'),
    # 中央社其他
    ('中央社 產經', 'https://www.cna.com.tw/list/aie.aspx', r'/news/\w+/\d{12}\.aspx'),
    ('中央社 地方', 'https://www.cna.com.tw/list/aloc.aspx', r'/news/\w+/\d{12}\.aspx'),
    ('中央社 政治', 'https://www.cna.com.tw/list/aipl.aspx', r'/news/\w+/\d{12}\.aspx'),
    # 其他媒體
    ('NOWnews 房產', 'https://www.nownews.com/cat/house/', r'/news/\d+'),
    ('風傳媒 財經', 'https://www.storm.mg/category/23083', r'/article/\d+'),
]


def get(url):
    try:
        r = requests.get(url, headers=H, timeout=15)
        r.encoding = 'utf-8'
        st, tx, how = r.status_code, r.text, 'requests'
    except Exception as e:
        st, tx, how = -1, str(e), 'requests'
    if st != 200 and cffi:
        try:
            r2 = cffi.get(url, impersonate='chrome', timeout=15)
            r2.encoding = 'utf-8'
            st, tx, how = r2.status_code, r2.text, 'cffi'
        except Exception as e:
            pass
    return st, tx, how


for name, url, pat in CANDIDATES:
    st, tx, how = get(url)
    links = sorted(set(re.findall(pat, tx))) if st == 200 else []
    cf = 'Cloudflare' if 'Just a moment' in tx[:800] else ''
    titles = re.findall(r'<title>(.*?)</title>', tx[:3000], re.S)
    print(f'PROBE | {name} | HTTP {st} ({how}) {cf} | 連結 {len(links)} | {len(tx)} bytes | {titles[0].strip()[:40] if titles else ""}')
    for l in links[:2]:
        print(f'        例：{l}')
    time.sleep(1.5)
