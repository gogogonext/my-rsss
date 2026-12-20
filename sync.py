#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sync —— 定时拉取若干列表并输出 XML
纯标准库，手机 proot 环境可直接跑。

用法:
  python3 hot2rss.py build                 # 抓一轮，生成 out/feeds/*.xml
  python3 hot2rss.py serve --port 8899     # 生成后起 HTTP 服务给阅读器订阅
  python3 hot2rss.py run --interval 600    # 常驻，每 10 分钟刷新一次
  python3 hot2rss.py build --deep          # 额外抓正文（慢）
"""
import argparse, gzip, hashlib, html, io, json, os, re, socket, sys, time, urllib.error
import urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
from xml.sax.saxutils import escape

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "out")
STATE = os.path.join(ROOT, "state")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
MAX_KEEP = 120          # 每个榜单 RSS 里保留的条目数
SHOP_WORDS = ("淘宝", "天猫", "京东", "拼多多", "唯品会", "苏宁", "热销", "好价",
              "优惠", "秒杀", "白菜", "值得买", "返利", "领券")


# ---------------------------------------------------------------- 网络
def fetch(url, timeout=15, ua=UA, headers=None, retry=1):
    hd = {"User-Agent": ua, "Accept-Language": "zh-CN,zh;q=0.9",
          "Accept": "text/html,application/json,*/*"}
    if headers:
        hd.update(headers)
    last = None
    for _ in range(retry + 1):
        try:
            req = urllib.request.Request(url, headers=hd)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw.decode(r.headers.get_content_charset() or "utf-8", "replace")
        except Exception as e:                       # noqa: BLE001
            last = e
            time.sleep(0.6)
    raise last


def jsonget(url, **kw):
    return json.loads(fetch(url, **kw))


def strip_tags(s):
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s or "")
    s = re.sub(r"(?s)<br\s*/?>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", "", s)
    return html.unescape(s).strip()


# ---------------------------------------------------------------- 解析 tophub 首页
class TopHubParser(HTMLParser):
    """从 tophub.today 首页抽出所有榜单卡片及条目。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.nodes = []            # [{name, slug, sub, items:[...]}]
        self.cur = None
        self.depth = 0
        self.stack = []            # 每层 div 的 class
        self.capture = None        # ('name'|'sub'|'title'|'hot'|'sum')
        self.buf = []
        self.pending_link = None
        self.item = None

    # 当前是否在卡片内
    def in_cd(self):
        return any("cc-cd" == c.split()[0] for c in self.stack if c)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class", "") or ""
        if tag == "div":
            self.stack.append(cls)
            if "cc-cd" in cls.split() or cls.startswith("cc-cd "):
                self.cur = {"name": "", "slug": "", "sub": "", "items": []}
                self.nodes.append(self.cur)
        if tag == "a":
            href = a.get("href") or ""
            if href.startswith("/n/") and self.cur is not None and not self.cur["slug"]:
                self.cur["slug"] = href[3:]
            if self.cur is not None and "/link/" not in href and href.startswith("http"):
                self.pending_link = href
            elif self.cur is not None:
                self.pending_link = href
        if tag == "span":
            c = cls.strip()
            if c == "t":
                self.capture, self.buf = "title", []
            elif c == "s":
                self.capture, self.buf = "hot", []
            elif c == "e":
                self.capture, self.buf = "sum", []
            elif "cc-cd-sb-st" in cls:
                self.capture, self.buf = "sub", []

    def handle_endtag(self, tag):
        if tag == "div" and self.stack:
            self.stack.pop()
        if tag == "span" and self.capture in ("title", "sum", "hot", "sub"):
            txt = " ".join("".join(self.buf).split())
            if self.capture == "sub" and self.cur:
                self.cur["sub"] = txt
            elif self.capture == "title" and self.cur is not None:
                self.item = {"title": txt, "link": self.pending_link or "",
                             "hot": "", "desc": ""}
                self.cur["items"].append(self.item)
            elif self.capture == "hot" and self.item is not None:
                self.item["hot"] = txt
            elif self.capture == "sum" and self.item is not None:
                self.item["desc"] = txt
            self.capture = None

    def handle_data(self, data):
        if self.capture:
            self.buf.append(data)
        elif self.cur is not None and not self.cur["name"] and data.strip():
            # 卡片标题在 cc-cd-lb > span 里，已由 span 捕获；这里兜底
            pass
        if self.capture is None and self.cur is not None:
            s = data.strip()
            if s and not self.cur["name"] and len(s) < 30:
                self.cur["name"] = s


def parse_tophub_home(htmltext):
    p = TopHubParser()
    p.feed(htmltext)
    out = []
    for n in p.nodes:
        items = [i for i in n["items"] if i["title"]]
        if not items:
            continue
        name = (n["name"] or n["slug"]).strip()
        if name.startswith("淘宝") or any(w in name for w in SHOP_WORDS):
            continue
        shop = sum(1 for i in items if "remai.today" in i["link"])
        if shop >= max(1, len(items) * 0.6):
            continue
        out.append({"name": name, "slug": n["slug"], "sub": n["sub"], "items": items})
    return out


def parse_tophub_node(htmltext):
    """节点页 /n/xxx：table 行解析（微博热搜这类页只有表格）。"""
    m = re.search(r"<title>(.*?)</title>", htmltext, re.S)
    name = html.unescape(m.group(1)).replace(" - 今日热榜", "").strip() if m else ""
    items = []
    for tr in re.findall(r"(?s)<tr>(.*?)</tr>", htmltext):
        a = re.search(r'<a href="(https?://[^"]+)"[^>]*>(.*?)</a>', tr, re.S)
        if not a:
            continue
        title = strip_tags(a.group(2))
        if not title or len(title) < 2:
            continue
        hot = re.search(r'<td class="ws">(.*?)</td>', tr, re.S)
        items.append({"title": title, "link": html.unescape(a.group(1)),
                      "hot": strip_tags(hot.group(1)) if hot else "", "desc": ""})
    return {"name": name, "items": items}


# ---------------------------------------------------------------- 各家官方接口
def src_zhihu():
    d = jsonget("https://api.zhihu.com/topstory/hot-lists/total?limit=50",
                ua="Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148")
    items = []
    for it in d.get("data", []):
        t = it.get("target", {})
        title = t.get("title") or ""
        desc = (t.get("excerpt") or "").strip()
        link = t.get("url") or ""
        if "api.zhihu.com" in link:
            link = "https://www.zhihu.com/question/" + str(t.get("id", ""))
        answer = (t.get("detail_text") or "").strip()
        body = desc or answer
        items.append({"title": title, "link": link, "hot": answer,
                      "desc": body})
    return items


def src_baidu():
    d = jsonget("https://top.baidu.com/api/board?platform=wise&tab=realtime")
    cards = d["data"]["cards"][0]["content"]
    rows = cards[0]["content"] if cards and isinstance(cards[0], dict) and "content" in cards[0] else cards
    return [{"title": r.get("word", ""), "link": r.get("url", ""), "hot": "", "desc": ""}
            for r in rows if r.get("word")]


def src_douyin():
    d = jsonget("https://www.douyin.com/aweme/v1/web/hot/search/list/?device_platform=webapp&aid=6383",
                headers={"Referer": "https://www.douyin.com/"})
    items = []
    for w in d.get("data", {}).get("word_list", []):
        items.append({"title": w.get("word", ""), "hot": str(w.get("hot_value", "")),
                      "link": "https://www.douyin.com/search/" + urllib.parse.quote(w.get("word", "")),
                      "desc": ""})
    return items


def src_toutiao():
    d = jsonget("https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc")
    return [{"title": x.get("Title", ""), "link": x.get("Url", ""),
             "hot": str(x.get("HotValue", "")), "desc": x.get("Label", "")}
            for x in d.get("data", [])]


def src_weibo():
    """微博热搜：先走官方 ajax，再退回 tophub 节点页。"""
    try:
        d = jsonget("https://weibo.com/ajax/side/hotSearch",
                    headers={"Referer": "https://weibo.com/"})
        items = []
        for r in d.get("data", {}).get("realtime", []):
            w = r.get("word", "")
            items.append({"title": w, "hot": str(r.get("num", "")),
                          "link": "https://s.weibo.com/weibo?q=" + urllib.parse.quote("#" + w + "#"),
                          "desc": r.get("note", "") or ""})
        if items:
            return items
    except Exception:
        pass
    node = parse_tophub_node(fetch("https://tophub.today/n/KqndgxeLl9"))
    return node["items"]


def src_bili():
    """B 站热门：官方 popular 接口，不需要 wbi 签名。"""
    try:
        d = jsonget("https://api.bilibili.com/x/web-interface/popular?ps=50&pn=1")
        out = []
        for v in (d.get("data") or {}).get("list", []):
            bvid = v.get("bvid") or ""
            if not bvid:
                continue
            stat = v.get("stat") or {}
            view = stat.get("view") or 0
            out.append({
                "title": strip_tags(v.get("title") or ""),
                "link": f"https://www.bilibili.com/video/{bvid}",
                "desc": (v.get("desc") or "")[:200],
                "hot": f"{view / 10000:.1f}万" if view else "",
            })
        return out
    except Exception:
        return []


FULL_SOURCES = [
    ("kr36", "36氪", "https://www.36kr.com/feed"),
    ("ithome", "IT之家", "https://www.ithome.com/rss/"),
    ("ifanr", "爱范儿", "https://www.ifanr.com/feed"),
    ("sspai", "少数派", "https://sspai.com/feed"),
]


def make_abs(u, base):
    if not u:
        return u
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("/"):
        return urllib.parse.urljoin(base, u)
    if u.startswith("http"):
        return u
    return urllib.parse.urljoin(base, u)


def parse_feed(xmltext, base=""):
    """解析任意 RSS2.0/Atom，取全文。"""
    items = []
    for blk in re.findall(r"(?is)<item[^>]*>(.*?)</item>", xmltext):
        def g(tag):
            m = re.search(rf"(?is)<{tag}[^>]*>(.*?)</{tag}>", blk)
            return m.group(1).strip() if m else ""
        title = strip_tags(g("title"))
        link = strip_tags(g("link")) or re.search(r'(?is)<link[^>]*href="([^"]+)"', blk) and             re.search(r'(?is)<link[^>]*href="([^"]+)"', blk).group(1) or ""
        body = g("content:encoded") or g("description")
        # 补全相对链接
        body = re.sub(r'(?i)(src|href)="([^"]+)"',
                      lambda m: f'{m.group(1)}="{make_abs(html.unescape(m.group(2)), link or base)}"', body)
        body = re.sub(r"(?is)<(script|style)[^>]*>.*?</>", "", body)
        pub = g("pubDate")
        ts = int(time.time())
        if pub:
            try:
                from email.utils import parsedate_to_datetime
                ts = int(parsedate_to_datetime(pub).timestamp())
            except Exception:
                pass
        items.append({"title": title, "link": make_abs(html.unescape(link), base),
                      "desc": body, "hot": "", "pub": ts})
    return items


API_SOURCES = [
    ("zhihu-hot", "知乎热榜", src_zhihu),
    ("weibo-hot", "微博热搜", src_weibo),
    ("baidu-hot", "百度热搜", src_baidu),
    ("douyin-hot", "抖音热榜", src_douyin),
    ("toutiao-hot", "头条热榜", src_toutiao),
    ("bili-hot", "B站热门", src_bili),
]


# ---------------------------------------------------------------- 正文抓取（可选）
def extract_article(url, limit=6000):
    """粗粒度正文抽取：挑 <p> 最多的容器，返回纯文本。"""
    try:
        h = fetch(url, timeout=12)
    except Exception:
        return ""
    h = re.sub(r"(?is)<(script|style|nav|footer|header)[^>]*>.*?</\1>", " ", h)
    blocks = re.findall(r"(?is)<(article|div|section)[^>]*>(.*?)</\1>", h)
    best = ""
    for _tag, inner in blocks:
        ps = re.findall(r"(?is)<p[^>]*>(.*?)</p>", inner)
        txt = "\n".join(strip_tags(p) for p in ps if len(strip_tags(p)) > 20)
        if len(txt) > len(best):
            best = txt
    if not best:
        ps = re.findall(r"(?is)<p[^>]*>(.*?)</p>", h)
        best = "\n".join(strip_tags(p) for p in ps if len(strip_tags(p)) > 20)
    return best[:limit]


# 客户端抓不到正文的平台：link 改指向百度资讯搜索，点开即可读
FALLBACK_HOST = ("s.weibo.com", "weibo.com", "douyin.com", "iesdouyin.com",
                 "toutiao.com", "kuaishou.com", "bilibili.com", "zhihu.com/search")

SKIP_HOST = ("s.weibo.com", "weibo.com", "baidu.com", "douyin.com", "toutiao.com",
             "remai.today", "so.com", "google.com", "zhihu.com/search")
CACHE_F = os.path.join(ROOT, "state", "article_cache.json")


def _cache():
    try:
        return json.load(open(CACHE_F, encoding="utf-8"))
    except Exception:
        return {}


def video_embed(url):
    """识别 B站 / AcFun 视频页，返回可嵌入的播放器地址。"""
    u = url or ""
    m = re.search(r"bilibili\.com/video/(BV[0-9A-Za-z]+)", u)
    if m:
        return f"https://player.bilibili.com/player.html?bvid={m.group(1)}&page=1"
    m = re.search(r"bilibili\.com/video/av(\d+)", u)
    if m:
        return f"https://player.bilibili.com/player.html?aid={m.group(1)}&page=1"
    m = re.search(r"acfun\.cn/v/(ac\d+)", u)
    if m:
        return f"https://www.acfun.cn/player/{m.group(1)}"
    return ""


def rewrite_links(items):
    """反爬平台的搜索页换成百度资讯搜索，原始链接留在 desc 里。"""
    for it in items:
        u = it.get("link", "")
        if u and any(h in u for h in FALLBACK_HOST):
            if video_embed(u):            # 视频条目保留原链接
                continue
            q = urllib.parse.quote(it.get("title", ""))
            it["orig"] = u
            it["link"] = f"https://www.baidu.com/s?tn=news&wd={q}"


def deep_enrich(items, threads=6, cap=12):
    host_ok = lambda u: not any(h in u for h in SKIP_HOST)
    todo = [i for i in items
            if i.get("link", "").startswith("http") and host_ok(i["link"])
            and len(i.get("desc", "")) < 60][:cap]
    if not todo:
        return
    cache = _cache()
    def job(it):
        u = it["link"]
        if u in cache:
            it["desc"] = cache[u] or it.get("desc", "")
            return it
        txt = extract_article(u)
        if txt:
            cache[u] = txt
            it["desc"] = txt
        return it
    with ThreadPoolExecutor(threads) as ex:
        list(ex.map(job, todo))
    os.makedirs(os.path.dirname(CACHE_F), exist_ok=True)
    json.dump(cache, open(CACHE_F, "w", encoding="utf-8"), ensure_ascii=False)


# ---------------------------------------------------------------- 状态 & RSS
def guid_of(slug, title):
    return hashlib.md5((slug + "|" + title).encode("utf-8")).hexdigest()[:16]


def load_state(slug):
    p = os.path.join(STATE, slug + ".json")
    if os.path.exists(p):
        try:
            return json.load(open(p, encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_state(slug, db):
    os.makedirs(STATE, exist_ok=True)
    json.dump(db, open(os.path.join(STATE, slug + ".json"), "w", encoding="utf-8"),
              ensure_ascii=False)


def update_state(slug, items):
    now = int(time.time())
    db = load_state(slug)
    for it in items:
        g = guid_of(slug, it["title"])
        if g in db:
            db[g].update({"hot": it.get("hot", ""), "last": now})
            if it.get("desc"):
                db[g]["desc"] = it["desc"]
            if it.get("link"):
                db[g]["link"] = it["link"]
            if it.get("orig"):
                db[g]["orig"] = it["orig"]
        else:
            db[g] = {"title": it["title"], "link": it.get("link", ""),
                     "desc": it.get("desc", ""), "hot": it.get("hot", ""),
                     "orig": it.get("orig", ""),
                     "first": it.get("pub") or now, "last": now}
    # 只保留最近的
    ordered = sorted(db.items(), key=lambda kv: kv[1].get("first", 0), reverse=True)[:MAX_KEEP * 2]
    db = dict(ordered)
    save_state(slug, db)
    return db


def rfc822(ts):
    return time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(ts))


def build_rss(slug, name, db, base_url=""):
    entries = sorted(db.values(), key=lambda v: v.get("first", 0), reverse=True)[:MAX_KEEP]
    now = rfc822(int(time.time()))
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom" '
           'xmlns:content="http://purl.org/rss/1.0/modules/content/">',
           "<channel>",
           f"<title>{escape(name)}</title>",
           f"<link>{escape(base_url + '/feeds/' + slug + '.xml')}</link>",
           f"<description>{escape(name)}</description>",
           "<language>zh-cn</language>",
           f"<lastBuildDate>{now}</lastBuildDate>",
           "<ttl>10</ttl>",
           f'<atom:link href="{escape(base_url + "/feeds/" + slug + ".xml")}" '
           'rel="self" type="application/rss+xml"/>']
    for v in entries:
        ts = v.get("first") or int(time.time())
        hot = v.get("hot") or ""
        desc = v.get("desc") or ""
        link_url = v.get("link", "")
        orig_url = v.get("orig", "")
        emb = video_embed(orig_url or link_url)
        if emb and orig_url:
            link_url = orig_url
        body = []
        if emb:
            body.append(f'<iframe src="{escape(emb)}" width="100%" height="360" '
                        'frameborder="0" allowfullscreen="true" scrolling="no"></iframe>')
        if hot:
            body.append(f"<p><b>热度：</b>{escape(hot)}</p>")
        if desc:
            if "<p" in desc or "<div" in desc or "<img" in desc:
                body.append(desc)                      # 已是 HTML（全文源）
            else:
                body.append("<p>" + "<br/>".join(escape(x) for x in desc.split("\n") if x.strip()) + "</p>")
        if emb:
            body.append(f'<p><a href="{escape(link_url)}">打开视频页</a></p>')
        else:
            if v.get("link"):
                body.append(f'<p><a href="{escape(v["link"])}">搜索这条新闻</a></p>')
            if v.get("orig"):
                body.append(f'<p><a href="{escape(v["orig"])}">原平台页面</a></p>')
        _html = " ".join(body)
        out += ["<item>",
                f"<title>{escape(v['title'])}</title>",
                f"<link>{escape(link_url)}</link>",
                f'<guid isPermaLink="false">{guid_of(slug, v["title"])}</guid>',
                f"<pubDate>{rfc822(ts)}</pubDate>",
                f"<description>{escape(_html or v['title'])}</description>",
                f"<content:encoded>{escape(_html)}</content:encoded>",
                "</item>"]
    out += ["</channel>", "</rss>"]
    return "\n".join(out)


def build_opml(feeds, base_url):
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<opml version="2.0"><head><title>feeds</title></head><body>',
             '<outline text="热榜" title="热榜">']
    for slug, name in feeds:
        lines.append(f'<outline type="rss" text="{escape(name)}" title="{escape(name)}" '
                     f'xmlUrl="{escape(base_url + "/feeds/" + slug + ".xml")}"/>')
    lines += ["</outline></body></opml>"]
    return "\n".join(lines)


def build_index(feeds, base_url, html_index=True):
    os.makedirs(os.path.join(OUT, "feeds"), exist_ok=True)
    open(os.path.join(OUT, "opml.xml"), "w", encoding="utf-8").write(build_opml(feeds, base_url))
    if not html_index:
        return
    pre = base_url.rstrip("/") if base_url else ""
    rows = "\n".join(
        f'<tr><td>{escape(name)}</td><td><a href="{pre}/feeds/{slug}.xml">{slug}.xml</a></td></tr>'
        for slug, name in feeds)
    page = f"""<!doctype html><meta charset="utf-8"><meta name="robots" content="noindex,nofollow"><title>index</title>
<style>body{{font:15px/1.7 -apple-system,sans-serif;margin:16px;max-width:760px}}
td{{padding:6px 10px;border-bottom:1px solid #eee}}a{{color:#0b6bff;text-decoration:none}}</style>
<h3>{time.strftime('%Y-%m-%d %H:%M')}</h3>
<p><a href="{pre}/opml.xml">opml</a></p>
<table>{rows}</table>"""
    open(os.path.join(OUT, "index.html"), "w", encoding="utf-8").write(page)
    open(os.path.join(OUT, "robots.txt"), "w", encoding="utf-8").write("User-agent: *\nDisallow: /\n")


# ---------------------------------------------------------------- 主流程
def collect(deep=False, threads=8, lite=False):
    """返回 [(slug, name, [items])]"""
    jobs = {}
    results = {}
    TP_CACHE = os.path.join(ROOT, "state", "tophub_home.html")

    def fetch_tophub():
        try:
            h = fetch("https://tophub.today/")
            os.makedirs(os.path.dirname(TP_CACHE), exist_ok=True)
            with open(TP_CACHE, "w", encoding="utf-8") as f:
                f.write(h)
            return h
        except Exception as e:                        # noqa: BLE001
            if os.path.exists(TP_CACHE):
                print(f"  ! tophub 直连失败({e})，回退到本地快照")
                return open(TP_CACHE, encoding="utf-8").read()
            raise

    with ThreadPoolExecutor(threads) as ex:
        jobs[ex.submit(fetch_tophub)] = "tophub"
        for slug, name, fn in API_SOURCES:
            jobs[ex.submit(fn)] = slug
        for fut in as_completed(jobs):
            key = jobs[fut]
            try:
                results[key] = fut.result()
            except Exception as e:                   # noqa: BLE001
                print(f"  ! {key} 抓取失败: {e}")
    feeds = []
    # 官方接口源
    name_map = {s: n for s, n, _ in API_SOURCES}
    for slug, _n, _f in API_SOURCES:
        items = results.get(slug) or []
        if items:
            feeds.append((slug, name_map[slug], items))
    # 原生 RSS 全文源
    for slug, name, url in ([] if lite else FULL_SOURCES):
        try:
            items = parse_feed(fetch(url), url)
            if items:
                feeds.append((slug, name, items))
        except Exception as e:                       # noqa: BLE001
            print(f"  ! {name} 抓取失败: {e}")
    # tophub 全站
    tp = results.get("tophub")
    if tp:
        try:
            nodes = parse_tophub_home(tp)
            seen_slug = {f[0] for f in feeds}
            for n in nodes:
                slug = "top-" + n["slug"].lower()
                if slug in seen_slug:
                    continue
                feeds.append((slug, n["name"] + (" · " + n["sub"] if n["sub"] else ""), n["items"]))
        except Exception as e:                       # noqa: BLE001
            print("  ! tophub 解析失败:", e)
    for _slug, _name, items in feeds:
        rewrite_links(items)
    if deep:
        for slug, name, items in feeds:
            deep_enrich(items)
    return feeds


def build(deep=False, base_url="", lite=False):
    os.makedirs(os.path.join(OUT, "feeds"), exist_ok=True)
    if lite:                                   # lite 模式清掉全文源残留
        for slug, _n, _u in FULL_SOURCES:
            fp = os.path.join(OUT, "feeds", slug + ".xml")
            if os.path.exists(fp):
                os.remove(fp)
    print("抓取中…")
    feeds = collect(deep=deep, lite=lite)
    written = []
    for slug, name, items in feeds:
        if not items:
            continue
        db = update_state(slug, items)
        if slug == "bili-hot":
            db = {k: x for k, x in db.items()
                  if "bilibili.com/video" in (x.get("link") or "")}
            save_state(slug, db)
        xml = build_rss(slug, name, db, base_url)
        open(os.path.join(OUT, "feeds", slug + ".xml"), "w", encoding="utf-8").write(xml)
        written.append((slug, name))
        print(f"  ✓ {name:<22} {len(items):>3} 条 → feeds/{slug}.xml")
    build_index(written, base_url)
    print(f"完成：{len(written)} 个源，输出在 {OUT}/")
    return written


def serve(port=8899, host="0.0.0.0"):
    from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
    import functools
    os.chdir(OUT)
    h = functools.partial(SimpleHTTPRequestHandler, directory=OUT)
    srv = ThreadingHTTPServer((host, port), h)
    ip = "127.0.0.1"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80)); ip = s.getsockname()[0]; s.close()
    except Exception:
        pass
    print(f"订阅地址： http://{ip}:{port}/feeds/<源>.xml")
    print(f"索引页：   http://{ip}:{port}/index.html")
    srv.serve_forever()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="build",
                    choices=["build", "serve", "run", "list"])
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--interval", type=int, default=600)
    ap.add_argument("--deep", action="store_true")
    ap.add_argument("--base-url", default="")
    ap.add_argument("--skip-build", action="store_true")
    ap.add_argument("--lite", action="store_true", help="只出热榜层，不带全文源")
    a = ap.parse_args()
    if a.cmd == "list":
        for slug, name, _ in API_SOURCES:
            print(slug, name)
        return
    if a.cmd == "build":
        build(deep=a.deep, base_url=a.base_url, lite=a.lite)
    elif a.cmd == "serve":
        if not (a.skip_build and os.path.exists(os.path.join(OUT, "feeds"))):
            build(deep=a.deep, base_url=a.base_url, lite=a.lite)
        serve(a.port)
    elif a.cmd == "run":
        while True:
            try:
                build(deep=a.deep, base_url=a.base_url)
            except Exception as e:                   # noqa: BLE001
                print("刷新失败:", e)
            time.sleep(a.interval)


if __name__ == "__main__":
    main()
