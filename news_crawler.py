import feedparser
import requests
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup
import calendar
import re
from time import monotonic
from concurrent.futures import ThreadPoolExecutor, wait
from threading import Lock

NEWS_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="rss-feed")

# 增強 Headers 以減少被阻擋的機率
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.8,en-US;q=0.5,en;q=0.3",
    "Connection": "keep-alive",
}

# 更新為更穩定的 RSS 來源
RSS_SOURCES = {
    "google_tw": {"name": "Google 新聞彙整（台股）", "url": "https://news.google.com/rss/search?q=%E5%8F%B0%E8%82%A1&hl=zh-TW&gl=TW&ceid=TW:zh-Hant", "emoji": "📰"},
    "yahoo_finance": {"name": "Yahoo 財經", "url": "https://tw.news.yahoo.com/rss/finance", "emoji": "📰"},
    "ltn_business": {"name": "自由時報財經", "url": "https://news.ltn.com.tw/rss/business.xml", "emoji": "💹"},
    # 鉅亨網台股新聞 (如果原本的 API 失敗，可以考慮使用這個 RSS，但有時會被擋)
    # "cnyes_tw": {"name": "鉅亨網", "url": "https://news.cnyes.com/api/v3/news/category/tw_stock", "emoji": "🔔"}, 
}


# Legacy clients may still request the retired feed. Always credit the real publisher.
SOURCE_ALIASES = {"investing": "ltn_business"}


# Reuse parsed public feeds across both the dashboard and news readers.
# Each caller still slices, copies and checks the age of its own rows.
_FEED_TTL_SECONDS = 300
_feed_cache = {}
_SHARED_RSS_LIMIT = 100
_feed_lock = Lock()
_feed_flights = {}


def _submit_feed(key, timeout):
    identity = (key, RSS_SOURCES[key].get("url"), timeout)

    def release(completed):
        with _feed_lock:
            if _feed_flights.get(identity) is completed:
                del _feed_flights[identity]
                if not completed.cancelled() and completed.exception() is None and completed.result():
                    _feed_cache[identity] = (monotonic() + _FEED_TTL_SECONDS, completed)

    with _feed_lock:
        cached = _feed_cache.get(identity)
        if cached:
            expires, future = cached
            if monotonic() < expires:
                return future
            del _feed_cache[identity]
        future = _feed_flights.get(identity)
        if future is not None:
            return future
        future = NEWS_EXECUTOR.submit(NewsCrawler.fetch_rss, key, _SHARED_RSS_LIMIT, timeout)
        _feed_flights[identity] = future
    # add_done_callback may run synchronously when work finished immediately.
    future.add_done_callback(release)
    return future


def _article(entry, source_key, source_info):
    # 處理時間格式
    pub_time_str = ""
    pub_ts = 0
    parsed = getattr(entry, "published_parsed", None)
    # feedparser can silently interpret an unzoned timestamp as UTC.
    if source_key == "ltn_business" and (not parsed or not re.search(
        r"(?:[+-]\d{2}:?\d{2}|GMT|UTC|Z)\s*\Z", entry.get("published", ""), re.I
    )):
        raise ValueError("missing feed timestamp or timezone")
    if parsed:
        # feedparser exposes published_parsed as a UTC time tuple.
        # timegm keeps the epoch stable regardless of the host timezone.
        pub_ts = calendar.timegm(parsed)
        pub_time_str = datetime.fromtimestamp(pub_ts, timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M 台北')

    # 簡單清理 summary (移除 HTML 標籤)
    raw_summary = entry.get('summary', '')
    clean_summary = BeautifulSoup(raw_summary, "html.parser").get_text(separator=' ', strip=True) if raw_summary else ""

    source = source_info["name"]
    if source_key == "google_tw" and entry.get("source", {}).get("title"):
        source = f'{entry["source"]["title"]}（Google 新聞彙整）'
    return {
        "source": source,
        "emoji": source_info["emoji"],
        "title": entry.get("title", "").strip(),
        "link": entry.get("link", ""),
        "summary": clean_summary[:200] + "..." if len(clean_summary) > 200 else clean_summary,
        "published": pub_time_str,
        "published_ts": pub_ts
    }


class NewsCrawler:
    
    @staticmethod
    def fetch_rss(source_key: str, limit: int = 5, timeout: int = 10) -> list:
        source_key = SOURCE_ALIASES.get(source_key, source_key)
        if source_key not in RSS_SOURCES:
            return []
            
        source_info = RSS_SOURCES[source_key]
        url = source_info["url"]
        
        try:
            # Always fetch with an explicit timeout before parsing.  Passing a
            # URL directly to feedparser would perform an unbounded network call.
            response = requests.get(url, headers=HEADERS, timeout=(3, timeout))
            response.raise_for_status()
            feed = feedparser.parse(response.content)
            
            # 檢查是否解析成功
            if feed.bozo and hasattr(feed.bozo_exception, 'getMessage'):
                 print(f"Warning parsing {source_key}: {feed.bozo_exception.getMessage()}")
                 
            if not feed.entries:
                return []

            result = []
            for entry in feed.entries[:limit]:
                # A malformed later entry in a shared feed must not discard
                # valid articles already parsed for shorter requests.
                try:
                    result.append(_article(entry, source_key, source_info))
                except Exception:
                    continue
            return result
        except Exception as e:
            print(f"Error fetching RSS {source_key}: {e}")
            return []

    @staticmethod
    def fetch_feeds(sources, limit, *, deadline, timeout=4):
        """Collect independent rows by source, keeping partial results on timeout."""
        # Known sources and a fixed upstream timeout bound the shared registry.
        # Custom slices (including negative limits) keep the original fetch semantics.
        share = 0 < limit <= _SHARED_RSS_LIMIT and timeout == 4
        keys = dict.fromkeys(SOURCE_ALIASES.get(key, key) for key in sources)
        futures = {
            key: (_submit_feed(key, timeout) if share else
                  NEWS_EXECUTOR.submit(NewsCrawler.fetch_rss, key, limit, timeout))
            for key in keys if key in RSS_SOURCES
        }
        wait(futures.values(), timeout=deadline)
        feeds = {}
        for key, future in futures.items():
            feeds[key] = []
            if not future.done():
                if not share:
                    future.cancel()
                continue
            try:
                rows = future.result()
                feeds[key] = [dict(row) for row in (rows[:limit] if share else rows)]
            except Exception:
                # One unavailable feed must not discard the other sources.
                continue
        return feeds

    @staticmethod
    def fetch_all(sources: list = None, limit_per_source: int = 5) -> list:
        # Include a working aggregate feed even when legacy UI selects old feeds.
        target_sources = dict.fromkeys([*(sources or RSS_SOURCES), "google_tw"])
        feeds = NewsCrawler.fetch_feeds(target_sources, limit_per_source, deadline=12)
        all_news = [item for rows in feeds.values() for item in rows]

        # 依時間排序 (最新的在前面)
        all_news.sort(key=lambda x: x.get('published_ts', 0), reverse=True)
        now_ts = datetime.now(timezone.utc).timestamp()
        result, seen = [], set()
        for article in all_news:
            ts = article.get('published_ts', 0)
            title = article.get('title', '').strip()
            link = article.get('link', '').strip()
            if not ts or not 0 <= now_ts - ts <= 72 * 3600 or not title or title in seen or (link and link in seen):
                continue
            seen.add(title)
            if link:
                seen.add(link)
            result.append(article)
        return result

    @staticmethod
    def fetch_article_content(url: str, max_length: int = 3000):
        # 保持原有的擷取內文邏輯，用於深度分析 (雖然目前似乎較少用到)
        try:
            r = requests.get(url, headers=HEADERS, timeout=10)
            r.encoding = r.apparent_encoding
            soup = BeautifulSoup(r.text, 'html.parser')
            for tag in soup(['script', 'style', 'nav', 'header', 'footer', 'aside']):
                tag.decompose()
            main = (soup.find('article') or soup.find('main') or soup.find(class_=['article-body', 'post-content', 'entry-content', 'content']))
            text = main.get_text(separator='\\n', strip=True) if main else soup.get_text(separator='\\n', strip=True)
            return text[:max_length]
        except Exception as e:
            print(f"Error fetching article content: {e}")
            return ""

# 本地測試用
if __name__ == "__main__":
    news = NewsCrawler.fetch_all(limit_per_source=2)
    for n in news:
        print(f"[{n['source']}] {n['title']}")
