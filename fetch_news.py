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
GEMINI_MODEL = "gemini-4-hydrogen"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}

INCLUDE_KEYWORDS = [
    "停车", "泊位", "路侧", "路内", "停车场", "道闸",
    "停放服务", "错时共享", "共享停车", "停充", "欠费追缴",
    "欠费清收", "高位视频", "地磁", "无感停车", "智慧停车"
]

EXCLUDE_KEYWORDS = [
    "招聘", "招考", "股市", "涨停", "概念股", "研报", "股价",
    "停车场发生", "刮蹭", "纠纷", "命案", "被抓"
]

TENDER_KEYWORDS = [
    "招标", "中标", "采购", "竞价", "比选", "成交公告", "废标", "磋商"
]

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
            "snippet": snippet[:160],
            "category": category,
            "summary": None,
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


def summarize_with_gemini(target_items: list[dict], today_str: str) -> tuple[str | None, dict]:
    """调用 Gemini 生成当日总览与单条摘要/标签。失败时安静降级，不中断入库。"""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or not target_items:
        return None, {}

    try:
        from google import genai
        client = genai.Client(api_key=api_key)

        payload_items = [
            {
                "id": item["id"],
                "title": item["title"],
                "source": item.get("source", ""),
                "pub_date": item.get("pub_date", ""),
                "snippet": item.get("snippet", "")
            }
            for item in target_items[:25]  # 每次最多汇总 25 条，控制体积
        ]

        prompt = f"""你是资深城市停车行业研究员，尤其关注三四线城市、县城与一线城市的实操差异。
请基于以下 {today_str} 抓取到的停车政策与动态，严格按 JSON 格式返回结果（不要输出 Markdown 代码块标记，只输出纯 JSON）：

{{
  "daily_overview": "用 2-3 句简明中文总结这批资讯最值得关注的核心动向、共性趋势或县域/地方亮点，客观务实，不空话。",
  "items": [
    {{
      "id": "原样返回对应 id",
      "summary": "1-2 句提炼核心要点（不超过 70 字），基于标题和摘要，不要编造原文未提到的数字。",
      "tags": ["1-2个简短标签，如：收费调整、法规条例、县域动态、错时共享、欠费追缴、国标平台、停充一体"]
    }}
  ]
}}

待整理列表：
{json.dumps(payload_items, ensure_ascii=False, indent=2)}
"""
        resp = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt
        )
        raw_text = (resp.text or "").strip()
        raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
        raw_text = re.sub(r"\s*```$", "", raw_text)
        parsed = json.loads(raw_text)

        overview = parsed.get("daily_overview")
        item_map = {}
        for row in parsed.get("items", []):
            rid = row.get("id")
            if rid:
                item_map[rid] = {
                    "summary": (row.get("summary") or "").strip() or None,
                    "tags": [t.strip() for t in row.get("tags", []) if isinstance(t, str) and t.strip()][:3]
                }
        return overview, item_map
    except Exception as e:
        print(f"[Warn] Gemini summarization skipped: {e}")
        return None, {}


def load_existing() -> dict:
    if not os.path.exists(DATA_FILE):
        return {"updated_at": "", "daily_briefs": {}, "source_status": {}, "items": []}
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
            data.setdefault("daily_briefs", {})
            return data
        except json.JSONDecodeError:
            return {"updated_at": "", "daily_briefs": {}, "source_status": {}, "items": []}


def main():
    existing = load_existing()
    old_items = existing.get("items", [])
    daily_briefs = existing.get("daily_briefs", {})

    known_urls = {normalize_url(i["url"]) for i in old_items if i.get("url")}
    known_titles = {title_fingerprint(i["title"]) for i in old_items if i.get("title")}

    new_items = []
    source_status = {}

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

    cutoff = (datetime.date.today() - datetime.timedelta(days=MAX_DAYS)).isoformat()
    merged = new_items + old_items
    merged = [i for i in merged if i.get("pub_date", "9999-99-99") >= cutoff]

    # 对本次尚未生成摘要的政策/运营条目调用 Gemini 梳理
    today_bj = (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d")
    pending_ai = [i for i in merged if i.get("category") != "tender" and not i.get("summary")]
    overview, ai_map = summarize_with_gemini(pending_ai, today_bj)

    if ai_map:
        for item in merged:
            if item["id"] in ai_map:
                item["summary"] = ai_map[item["id"]]["summary"]
                if ai_map[item["id"]]["tags"]:
                    item["tags"] = ai_map[item["id"]]["tags"]
        source_status["Gemini梳理"] = f"ok ({len(ai_map)} 条)"
    elif os.environ.get("GEMINI_API_KEY"):
        source_status["Gemini梳理"] = "skipped/fallback"
    else:
        source_status["Gemini梳理"] = "no key"

    if overview:
        daily_briefs[today_bj] = overview

    # 清理过期的 daily_briefs
    daily_briefs = {k: v for k, v in daily_briefs.items() if k >= cutoff}

    merged.sort(key=lambda x: (x.get("pub_date", ""), x.get("fetched_date", "")), reverse=True)
    now_bj = (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")

    output = {
        "updated_at": f"{now_bj} (北京时间)",
        "new_count_last_run": len(new_items),
        "daily_briefs": daily_briefs,
        "source_status": source_status,
        "items": merged
    }

    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"Done. Added {len(new_items)} new items, summarized {len(ai_map)}, total {len(merged)}.")


if __name__ == "__main__":
    main()
