"""測新來源的文章頁：發布時間與內文能不能正確抓到（只讀）"""
import re, requests
from bs4 import BeautifulSoup
H={'User-Agent':'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'}
for lst,pat,base in [('https://ec.ltn.com.tw/list/strategy',r'/article/breakingnews/\d+','https://ec.ltn.com.tw'),
                     ('https://www.chinatimes.com/money/total?page=3&chdtv',r'/(?:realtimenews|newspapers)/\d{14}-\d{6}','https://www.chinatimes.com')]:
    t=requests.get(lst,headers=H,timeout=15).text
    for l in sorted(set(re.findall(pat,t)))[:3]:
        r=requests.get(base+l,headers=H,timeout=15); r.encoding='utf-8'; s=BeautifulSoup(r.text,'html.parser')
        metas={m.get('property') or m.get('name'):m.get('content') for m in s.find_all('meta') if (m.get('property') or m.get('name') or '').lower() in ('article:published_time','pubdate','og:title')}
        c=s.find(class_=re.compile(r'article-body')) if 'chinatimes' in base else (s.find(attrs={'data-desc':'內文'}) or s.find(class_=re.compile(r'whitecon')))
        txt=' '.join(p.get_text(strip=True) for p in (c.find_all('p') if c else []))
        print('CLASSES |', [ (d.get('class'), len(d.find_all('p'))) for d in s.find_all('div') if len(d.find_all('p', recursive=False))>=3][:5]) if 'ltn' in base else None
        ps=[p.get_text(strip=True) for p in s.find_all('p') if len(p.get_text(strip=True))>25]
        print('FALLBACK |', base+l, len(ps), ' / '.join(x[:40] for x in ps[:6]))
        print('ARTICLE |',base+l,'|',r.status_code,'|',metas,'| 內文',len(txt),'|',txt[:60])
