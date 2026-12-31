import datetime
import hashlib
import json
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

import requests
from bs4 import BeautifulSoup

DATA_FILE = "data.json"
MAX_DAYS = 90
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}

# 白名单：命中任一关键词即保留（不偏重大城市，平等覆盖县城/乡镇/地级市）
INCLUDE_KEYWORDS = [
    "停车", "泊位", "路侧", "路内", "停车场", "道闸",
    "停放服务", "错时共享", "共享停车", "停充", "欠费追缴",
    "欠费清收", "高位视频", "地磁", "无感停车", "智慧停车"
]

# 黑名单：纯无关噪音直接丢弃
EXCLUDE_KEYWORDS = [
    "招聘", "招考", "股市", "涨停", "概念股", "研报", "股价",
    "停车场发生", "刮蹭", "纠纷", "命案", "被抓"
]

# 招投标关键词：不丢弃，但分流到可折叠的“招投标/中标”标签
TENDER_KEYWORDS = [
    "招标", "中标", "采购", "竞价", "比选", "成交公告", "废标", "磋商"
]

# Bing 新闻 RSS 搜索词（全国平等覆盖，特意包含县城/区县/特许经营视角）
RSS_QUERIES = [
    "停车收费 政策 OR 办法 OR 条例",
    "路侧停车 OR 路内泊位 收费 OR 月卡 OR 欠费",
    "智慧停车 县城 OR 县 OR 区 平台 OR 运营",
    "错时共享 停车 OR 停充一体",
    "停车场 特许经营 OR 招标 OR 中标",
]


def normalize_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url.strip())
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    filtered = [
        (k, v) for k, v in query
        if not k.lower().startswith(("utm_", "spm", "from", "scene"))
    ]
    return urllib.parse.urlunparse((
        parsed.scheme, parsed.netloc, parsed.path,
        parsed.params, urllib.parse.urlencode(filtered), ""
    ))


def title_fingerprint(title: str) -> str:
    cleaned = re.sub(r"[\s\W_]+", "", title.lower())
    return hashlib.md5(cleaned.encode("utf-8")).hexdigest()[:16]


def classify_item(title: str, snippet: str = "") -> str | None:
    text = f"{title} {snippet}"
    if not any(k in text for k in INCLUDE_KEYWORDS):
        return None
    if any(k in text for k in EXCLUDE_KEYWORDS):
        return None
    if any(k in text for k in TENDER_KEYWORDS):
        return "tender"
    return "policy"


def make_id(url: str, title: str) -> str:
    raw = f"{normalize_url(url)}|{title_fingerprint(title)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def parse_bing_rss(query: str) -> list[dict]:
    encoded = urllib.parse.quote(query)
    url = f"https://www.bing.com/news/search?q={encoded}&format=rss&mkt=zh-CN"
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    results = []
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc_raw = (item.findtext("description") or "").strip()
        snippet = BeautifulSoup(desc_raw, "html.parser").get_text(" ", strip=True)
        pub_date_raw = item.findtext("pubDate") or ""
        source = item.findtext("{http://www.bing.com/news}Source") or "新闻聚合"

        pub_date = datetime.date.today().isoformat()
        if pub_date_raw:
            try:
                pub_date = parsedate_to_datetime(pub_date_raw).date().isoformat()
            except Exception:
                pass

        # Bing RSS 链接有时包了一层跳转，尽量提取真实 url
        parsed = urllib.parse.urlparse(link)
        qs = urllib.parse.parse_qs(parsed.query)
        if "url" in qs and qs["url"]:
            link = qs["url"][0]

        if not title or not link:
            continue
        category = classify_item(title, snippet)
        if not category:
            continue

        results.append({
            "id": make_id(link, title),
            "title": title,
            "url": normalize_url(link),
            "source": source,
            "pub_date": pub_date,
            "fetched_date": datetime.date.today().isoformat(),
            "snippet": snippet[:140],
            "category": category,
            "summary": None,  # 预留：未来接入 AI 摘要
            "tags": []
        })
    return results


def parse_chinaparking(url: str, label: str) -> list[dict]:
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.encoding = resp.apparent_encoding or "utf-8"
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    results = []
    seen_local = set()

    for a in soup.find_all("a", href=True):
        title = a.get_text(" ", strip=True)
        href = a["href"].strip()
        if len(title) < 8 or len(title) > 90:
            continue
        if not any(k in title for k in INCLUDE_KEYWORDS):
            continue
        full_url = urllib.parse.urljoin(url, href)
        if full_url in seen_local:
            continue
        seen_local.add(full_url)

        category = classify_item(title)
        if not category:
            continue

        # 尝试从父级文本提取日期
        parent_text = a.parent.get_text(" ", strip=True) if a.parent else ""
        date_match = re.search(r"(202\d[-/.年]\d{1,2}[-/.月]\d{1,2})", parent_text)
        if date_match:
            d = re.sub(r"[./年月]", "-", date_match.group(1)).rstrip("-")
            parts = d.split("-")
            if len(parts) == 3:
                pub_date = f"{parts[0]}-{int(parts[1]):02d}-{int(parts[2]):02d}"
            else:
                pub_date = datetime.date.today().isoformat()
        else:
            pub_date = datetime.date.today().isoformat()

        results.append({
            "id": make_id(full_url, title),
            "title": title,
            "url": normalize_url(full_url),
            "source": label,
            "pub_date": pub_date,
            "fetched_date": datetime.date.today().isoformat(),
            "snippet": "",
            "category": category,
            "summary": None,
            "tags": []
        })
    return results


def load_existing() -> dict:
    if not os.path.exists(DATA_FILE):
        return {"updated_at": "", "source_status": {}, "items": []}
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return {"updated_at": "", "source_status": {}, "items": []}


def main():
    existing = load_existing()
    old_items = existing.get("items", [])

    known_urls = {normalize_url(i["url"]) for i in old_items if i.get("url")}
    known_titles = {title_fingerprint(i["title"]) for i in old_items if i.get("title")}

    new_items = []
    source_status = {}

    # 1. 抓取 Bing 新闻 RSS（全国平等覆盖）
    for q in RSS_QUERIES:
        key = f"RSS:{q[:12]}"
        try:
            batch = parse_bing_rss(q)
            source_status[key] = f"ok ({len(batch)})"
            for item in batch:
                u = normalize_url(item["url"])
                t = title_fingerprint(item["title"])
                if u in known_urls or t in known_titles:
                    continue
                known_urls.add(u)
                known_titles.add(t)
                new_items.append(item)
        except Exception as e:
            source_status[key] = f"error: {type(e).__name__}"

    # 2. 抓取中国停车网政策频道
    try:
        cp_batch = parse_chinaparking("http://www.chinaparking.org/policy.html", "中国停车网")
        source_status["中国停车网-政策"] = f"ok ({len(cp_batch)})"
        for item in cp_batch:
            u = normalize_url(item["url"])
            t = title_fingerprint(item["title"])
            if u in known_urls or t in known_titles:
                continue
            known_urls.add(u)
            known_titles.add(t)
            new_items.append(item)
    except Exception as e:
        source_status["中国停车网-政策"] = f"error: {type(e).__name__}"

    # 合并并按 pub_date 倒序排列，仅保留最近 MAX_DAYS 天
    cutoff = (datetime.date.today() - datetime.timedelta(days=MAX_DAYS)).isoformat()
    merged = new_items + old_items
    merged = [i for i in merged if i.get("pub_date", "9999-99-99") >= cutoff]
    merged.sort(key=lambda x: (x.get("pub_date", ""), x.get("fetched_date", "")), reverse=True)

    now_bj = (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")
    output = {
        "updated_at": f"{now_bj} (北京时间)",
        "new_count_last_run": len(new_items),
        "source_status": source_status,
        "items": merged
    }

    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"Done. Added {len(new_items)} new items, total {len(merged)}.")


if __name__ == "__main__":
    main()
