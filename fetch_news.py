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
    "停车场发生", "刮蹭", "纠纷", "命案", "被抓", "零部件",
    "知名品牌", "申报通知", "展会", "论坛报名"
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


def today_bj() -> datetime.date:
    return (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).date()


def now_bj_str() -> str:
    return (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")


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


def extract_date(text: str, default_date: str) -> str:
    m = re.search(r"(202\d[-/.年]\d{1,2}[-/.月]\d{1,2})", text)
    if not m:
        return default_date
    d = re.sub(r"[./年月]", "-", m.group(1)).rstrip("-")
    parts = d.split("-")
    if len(parts) == 3:
        try:
            return f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
        except ValueError:
            return default_date
    return default_date


def parse_bing_rss(query: str) -> list[dict]:
    encoded = urllib.parse.quote(query)
    url = f"https://www.bing.com/news/search?q={encoded}&format=rss&mkt=zh-CN"
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    results = []
    default_d = today_bj().isoformat()

    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc_raw = (item.findtext("description") or "").strip()
        snippet = BeautifulSoup(desc_raw, "html.parser").get_text(" ", strip=True)
        pub_date_raw = item.findtext("pubDate") or ""
        source = item.findtext("{http://www.bing.com/news}Source") or "新闻聚合"

        pub_date = default_d
        if pub_date_raw:
            try:
                dt = parsedate_to_datetime(pub_date_raw)
                pub_date = (dt + datetime.timedelta(hours=8)).date().isoformat()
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
            "fetched_date": default_d,
            "snippet": snippet[:200],
            "category": category,
            "worth_reading": "medium",
            "city_tier": "",
            "summary": None,
            "key_points": [],
            "implication": None,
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
    default_d = today_bj().isoformat()

    for a in soup.find_all("a", href=True):
        title = a.get_text(" ", strip=True)
        href = a["href"].strip()

        # 只保留真正的新闻详情页，过滤掉栏目/分类/零部件导航页
        if not re.search(r"(newsid_\d+|/202\d|/article/|detail)", href, re.I):
            continue
        if len(title) < 10 or len(title) > 90:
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

        # 尽量从父级或祖父级文本中提取真实发布日期
        context_text = ""
        if a.parent:
            context_text += " " + a.parent.get_text(" ", strip=True)
            if a.parent.parent:
                context_text += " " + a.parent.parent.get_text(" ", strip=True)[:120]
        pub_date = extract_date(context_text, default_d)

        results.append({
            "id": make_id(full_url, title),
            "title": title,
            "url": normalize_url(full_url),
            "source": label,
            "pub_date": pub_date,
            "fetched_date": default_d,
            "snippet": "",
            "category": category,
            "worth_reading": "medium",
            "city_tier": "",
            "summary": None,
            "key_points": [],
            "implication": None,
            "tags": []
        })
    return results


def summarize_with_gemini(target_items: list[dict], today_str: str) -> tuple[dict | None, dict]:
    """调用 Gemini 做价值评级、深度要点拆解、运营启示与每日总览。"""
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
            for item in target_items[:35]
        ]

        prompt = f"""你是拥有 15 年一线经验的城市智慧停车行业分析师，熟悉 B2G/国企协作、路侧与封闭场站运营、收费定价审批和停充一体化。
你尤其重视三四线城市与县城的特色做法（因为大城市经验往往难以直接复制）。

请基于以下 {today_str} 抓取到的候选资讯，完成两件事：
1. **严格筛选与去噪**：对每条资讯给出阅读价值 `worth_reading`（high / medium / low）。
   - `high`：有具体法规条例、国标参数、调价细则、免费时长/封顶规则、欠费清收机制、错时共享落地、县域创新做法。
   - `medium`：有参考价值的建设动态、泊位增量、平台联网或行业观察。
   - `low`：栏目汇总页、标题残缺无法判断内容、纯广告/宣传口号、无关泛资讯。
2. **深度提炼（不编造数字）**：仅基于给定标题和摘要提炼，不捏造原文未出现的具体数字；信息不足就诚实说明侧重点。

请严格输出纯 JSON（不要包含 ```json 或任何多余文字），格式如下：
{{
  "daily_overview": {{
    "headline": "一句话点出今天最值得记住的行业信号（25-45字，直击本质，不空话）",
    "highlights": [
      "关键动向 1：具体写清城市/规则/变化点",
      "关键动向 2：重点关注非一线或共性运营趋势",
      "关键动向 3（如有）：政策落地、标准或商业模式变化"
    ],
    "watch_out": "一句给运营者的务实提醒或值得追踪的切入点（如调价口径、投诉率控制、县域试点复盘）"
  }},
  "items": [
    {{
      "id": "原样返回 id",
      "worth_reading": "high | medium | low",
      "city_tier": "全国/省级 | 一线/重点 | 地级市 | 县域/区县",
      "key_points": [
        "要点1（简短有力，不超过 35 字）",
        "要点2（不超过 35 字，如信息少可只写 1 条）"
      ],
      "implication": "一句话实操启示：这条动态对停车运营商、定价参考或地方落地有什么用？（不超过 55 字）",
      "tags": ["1-2个简短标签，如：法规条例、收费调整、免费时长、错时共享、欠费追缴、国标平台、停充一体"]
    }}
  ]
}}

待分析列表：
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
            if not rid:
                continue
            kp = [p.strip() for p in row.get("key_points", []) if isinstance(p, str) and p.strip()][:3]
            item_map[rid] = {
                "worth_reading": row.get("worth_reading", "medium"),
                "city_tier": (row.get("city_tier") or "").strip(),
                "key_points": kp,
                "summary": "；".join(kp) if kp else None,
                "implication": (row.get("implication") or "").strip() or None,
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
        cp_batch = parse_chinaparking("[http://www.chinaparking.org/policy.html](http://www.chinaparking.org/policy.html)", "中国停车网")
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

    cutoff = (today_bj() - datetime.timedelta(days=MAX_DAYS)).isoformat()
    merged = new_items + old_items
    merged = [i for i in merged if i.get("pub_date", "9999-99-99") >= cutoff]

    # 优先对尚未做过深度拆解（没有 key_points）的政策/运营条目跑 AI 梳理
    cur_date = today_bj().isoformat()
    pending_ai = [
        i for i in merged
        if i.get("category") != "tender" and not i.get("key_points")
    ]
    overview, ai_map = summarize_with_gemini(pending_ai, cur_date)

    if ai_map:
        for item in merged:
            if item["id"] in ai_map:
                res = ai_map[item["id"]]
                item["worth_reading"] = res["worth_reading"]
                item["city_tier"] = res["city_tier"]
                item["key_points"] = res["key_points"]
                item["summary"] = res["summary"]
                item["implication"] = res["implication"]
                if res["tags"]:
                    item["tags"] = res["tags"]
        source_status["Gemini梳理"] = f"ok ({len(ai_map)} 条)"
    elif os.environ.get("GEMINI_API_KEY"):
        source_status["Gemini梳理"] = "skipped/fallback"
    else:
        source_status["Gemini梳理"] = "no key"

    if overview:
        daily_briefs[cur_date] = overview

    daily_briefs = {k: v for k, v in daily_briefs.items() if k >= cutoff}

    worth_rank = {"high": 0, "medium": 1, "low": 2}
    merged.sort(
        key=lambda x: (
            x.get("pub_date", ""),
            -worth_rank.get(x.get("worth_reading", "medium"), 1),
            x.get("fetched_date", "")
        ),
        reverse=True
    )

    output = {
        "updated_at": f"{now_bj_str()} (北京时间)",
        "new_count_last_run": len(new_items),
        "daily_briefs": daily_briefs,
        "source_status": source_status,
        "items": merged
    }

    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"Done. Added {len(new_items)} new items, analyzed {len(ai_map)}, total {len(merged)}.")


if __name__ == "__main__":
    main()
