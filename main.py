
import re
import time
import json
import hashlib
import email.utils
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse
from xml.etree.ElementTree import Element, SubElement, ElementTree
from playwright.sync_api import sync_playwright
from bs4 import BeautifulSoup
from dateutil import parser as date_parser

SOURCE = "https://www.nikkei.com/news/category/"
OUTPUT = "feed.xml"
MAX_ITEMS = 60

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
}

def clean(text):
    return re.sub(r"\s+", " ", text or "").strip()

def get_meta(soup, *names):
    for name in names:
        tag = soup.find("meta", attrs={"property": name})
        if not tag:
            tag = soup.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            return clean(tag["content"])
    return ""

def get_date(soup):
    value = get_meta(
        soup,
        "article:published_time",
        "datePublished",
        "pubdate"
    )
    if not value:
        tag = soup.find("time")
        if tag:
            value = tag.get("datetime") or tag.get_text(" ", strip=True)

    try:
        dt = date_parser.parse(value) if value else datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)

def get_summary(soup):
    # 优先使用网页自己的摘要
    summary = get_meta(
        soup,
        "og:description",
        "description",
        "twitter:description"
    )
    if summary and len(summary) > 25:
        return summary[:1200]

    # 没有现成摘要时，从正文概括主要内容
    selectors = [
        "#article_body",
        ".articleBody",
        ".article-body",
        ".article__body",
        "[class*='articleBody']",
        "[class*='article-body']",
        "article"
    ]

    body = None
    for selector in selectors:
        node = soup.select_one(selector)
        if node and len(node.get_text(strip=True)) > 100:
            body = node
            break

    if not body:
        body = soup.body or soup

    paragraphs = []
    for p in body.select("p"):
        text = clean(p.get_text(" ", strip=True))
        if len(text) >= 25:
            paragraphs.append(text)

    if not paragraphs:
        return "日经新闻报道，点击原文查看详细内容。"

    # 选取正文不同位置的信息，避免只截取一句
    selected = []
    candidates = [
        paragraphs[0],
        paragraphs[len(paragraphs) // 2],
        paragraphs[-1]
    ]

    for item in candidates:
        if item not in selected:
            selected.append(item)

    result = " ".join(selected)
    return result[:1200]

def extract_article(page, url):
    try:
        response = page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=45000
        )
        if not response or response.status >= 400:
            print("文章访问失败:", url)
            return None

        page.wait_for_timeout(1200)
        soup = BeautifulSoup(page.content(), "html.parser")

        title = get_meta(soup, "og:title")
        if not title:
            node = soup.select_one("h1")
            title = clean(node.get_text(" ", strip=True)) if node else ""

        if not title:
            return None

        canonical = soup.select_one("link[rel='canonical']")
        if canonical and canonical.get("href"):
            url = urljoin(url, canonical["href"])

        return {
            "title": title,
            "link": url,
            "description": get_summary(soup),
            "date": get_date(soup)
        }

    except Exception as e:
        print("文章处理失败:", str(e))
        return None

def get_article_links(page):
    print("正在读取日经新闻分类栏目...")

    page.goto(
        SOURCE,
        wait_until="domcontentloaded",
        timeout=60000
    )
    page.wait_for_timeout(4000)

    # 滚动加载更多新闻
    for _ in range(5):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(1200)

    links = page.eval_on_selector_all(
        "a[href]",
        """els => els.map(a => ({
            href: a.href,
            text: a.innerText
        }))"""
    )

    results = []
    seen = set()

    for item in links:
        url = item.get("href", "").split("#")[0]
        title = clean(item.get("text", ""))

        if not url or not title:
            continue

        parsed = urlparse(url)

        if parsed.netloc not in ("www.nikkei.com", "nikkei.com"):
            continue

        if not re.search(r"/article/", parsed.path):
            continue

        if url in seen:
            continue

        seen.add(url)
        results.append(url)

    print("栏目找到", len(results), "篇新闻")
    return results[:MAX_ITEMS]

def create_feed(items):
    rss = Element("rss", version="2.0")
    channel = SubElement(rss, "channel")

    SubElement(channel, "title").text = "日本经济新闻 Nikkei 新闻速报"
    SubElement(channel, "link").text = SOURCE
    SubElement(channel, "description").text = "日本经济新闻分类栏目最新报道"
    SubElement(channel, "language").text = "ja"

    SubElement(channel, "lastBuildDate").text = email.utils.format_datetime(
        datetime.now(timezone.utc)
    )

    for item in items:
        node = SubElement(channel, "item")
        SubElement(node, "title").text = item["title"]
        SubElement(node, "link").text = item["link"]
        SubElement(node, "description").text = item["description"]
        SubElement(node, "guid", isPermaLink="true").text = item["link"]
        SubElement(node, "pubDate").text = email.utils.format_datetime(
            item["date"]
        )

    ElementTree(rss).write(
        OUTPUT,
        encoding="utf-8",
        xml_declaration=True
    )

    print("RSS生成成功，共", len(items), "篇新闻")

def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(
            user_agent=HEADERS["User-Agent"],
            locale="ja-JP"
        )

        try:
            urls = get_article_links(page)

            if not urls:
                raise RuntimeError(
                    "没有识别到日经新闻文章，请检查栏目页面结构或访问限制"
                )

            items = []
            seen = set()

            for index, url in enumerate(urls, 1):
                print(f"[{index}/{len(urls)}] 正在处理文章")
                item = extract_article(page, url)

                if not item:
                    continue

                if item["link"] in seen:
                    continue

                seen.add(item["link"])
                items.append(item)

            if not items:
                raise RuntimeError("没有成功获取任何新闻")

            items.sort(
                key=lambda x: x["date"],
                reverse=True
            )

            create_feed(items)

        finally:
            browser.close()

if __name__ == "__main__":
    main()
