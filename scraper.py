#!/usr/bin/env python3
"""小宇宙播客聚合器 - 抓取脚本

用法:
  python scraper.py           # 正常运行
  python scraper.py --debug   # 调试模式，会把第一个播客的原始数据写到 debug_raw.json
"""

import json
import os
import sys
import time
from datetime import datetime, timedelta

import feedparser
import requests
from bs4 import BeautifulSoup

try:
    import anthropic
    ANTHROPIC_AVAILABLE = True
except ImportError:
    ANTHROPIC_AVAILABLE = False

try:
    import google.generativeai as genai
    GEMINI_AVAILABLE = True
except ImportError:
    GEMINI_AVAILABLE = False

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# ──────────────────────────────────────────────
# 工具函数
# ──────────────────────────────────────────────

def load_config(path="config.json"):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def fetch(url, retries=3):
    for i in range(retries):
        try:
            r = requests.get(url, headers=HEADERS, timeout=20)
            r.raise_for_status()
            r.encoding = "utf-8"
            return r.text
        except requests.RequestException as e:
            if i == retries - 1:
                raise
            print(f"  网络错误，重试 ({i+1}/{retries})…")
            time.sleep(2)


def parse_date(raw):
    """把各种格式的时间字符串转成 naive datetime（本地时间）"""
    if not raw:
        return None
    # feedparser 给的是 time.struct_time
    if hasattr(raw, "tm_year"):
        try:
            return datetime(*raw[:6])
        except Exception:
            return None
    s = str(raw).strip()
    for fmt in (
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%a, %d %b %Y %H:%M:%S %z",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo:
                dt = dt.astimezone().replace(tzinfo=None)
            return dt
        except ValueError:
            pass
    return None


def fmt_duration(seconds):
    if not seconds:
        return ""
    try:
        s = int(seconds)
        h, r = divmod(s, 3600)
        m, _ = divmod(r, 60)
        return f"{h}小时{m}分钟" if h else f"{m}分钟"
    except (ValueError, TypeError):
        return ""


def strip_html(text):
    if not text or "<" not in text:
        return text or ""
    return BeautifulSoup(text, "html.parser").get_text(" ", strip=True)


# ──────────────────────────────────────────────
# RSS 抓取（首选方案）
# ──────────────────────────────────────────────

RSS_PATTERNS = [
    "{podcast_url}/feed",
    "https://feeds.xyzcdn.net/podcast/{podcast_id}.rss",
]


def find_rss_url(podcast_url, html):
    """从页面 <link> 标签或常见路径找到 RSS 地址"""
    soup = BeautifulSoup(html, "html.parser")
    link = soup.find("link", {"type": "application/rss+xml"})
    if link and link.get("href"):
        return link["href"]

    podcast_id = podcast_url.rstrip("/").split("/")[-1]
    for pattern in RSS_PATTERNS:
        url = pattern.format(podcast_url=podcast_url, podcast_id=podcast_id)
        try:
            r = requests.head(url, headers=HEADERS, timeout=8)
            if r.status_code == 200:
                return url
        except Exception:
            pass
    return None


def episodes_from_rss(rss_url, cutoff):
    feed = feedparser.parse(rss_url, request_headers=HEADERS)
    if feed.bozo and not feed.entries:
        return None, None, None

    podcast_name = feed.feed.get("title")
    podcast_link = feed.feed.get("link") or ""
    podcast_image = (
        (feed.feed.get("image") or {}).get("href")
        or feed.feed.get("itunes_image", {}).get("href")
        or ""
    )

    episodes = []
    for entry in feed.entries:
        pub = parse_date(entry.get("published_parsed") or entry.get("updated_parsed"))
        if pub is None or pub < cutoff:
            continue

        ep_id = None
        link = entry.get("link", "")
        if "/episode/" in link:
            ep_id = link.rstrip("/").split("/")[-1]

        desc = strip_html(
            entry.get("content", [{}])[0].get("value")
            or entry.get("summary")
            or entry.get("description")
            or ""
        )

        duration_raw = (
            entry.get("itunes_duration")
            or entry.get("duration")
            or ""
        )
        duration_sec = _parse_itunes_duration(duration_raw)

        episodes.append({
            "title": entry.get("title", "未知标题"),
            "date": pub.strftime("%Y-%m-%d"),
            "description": desc,
            "duration": fmt_duration(duration_sec),
            "url": link or (f"https://www.xiaoyuzhoufm.com/episode/{ep_id}" if ep_id else ""),
            "episode_id": ep_id or "",
        })

    episodes.sort(key=lambda x: x["date"], reverse=True)
    return episodes, podcast_name, podcast_link, podcast_image


def _parse_itunes_duration(raw):
    """'1:23:45' or '5025' -> seconds"""
    if not raw:
        return None
    s = str(raw).strip()
    if ":" in s:
        parts = s.split(":")
        try:
            parts = [int(p) for p in parts]
            if len(parts) == 3:
                return parts[0] * 3600 + parts[1] * 60 + parts[2]
            if len(parts) == 2:
                return parts[0] * 60 + parts[1]
        except ValueError:
            pass
    try:
        return int(float(s))
    except ValueError:
        return None


# ──────────────────────────────────────────────
# 网页解析（备用方案：__NEXT_DATA__）
# ──────────────────────────────────────────────

def extract_next_data(html):
    soup = BeautifulSoup(html, "html.parser")
    tag = soup.find("script", id="__NEXT_DATA__")
    if tag and tag.string:
        try:
            return json.loads(tag.string)
        except json.JSONDecodeError:
            pass
    return None


def episodes_from_next_data(next_data, cutoff, debug=False):
    if not next_data:
        return None, None

    pp = next_data.get("props", {}).get("pageProps", {})

    if debug:
        with open("debug_raw.json", "w", encoding="utf-8") as f:
            json.dump(pp, f, ensure_ascii=False, indent=2)
        print("  [debug] pageProps 已写到 debug_raw.json，可查看字段结构")
        print(f"  [debug] 顶层 keys: {list(pp.keys())}")

    # 试探多个路径
    raw_list = (
        pp.get("episodes")
        or pp.get("podcast", {}).get("episodes")
        or pp.get("initialData", {}).get("episodes")
        or pp.get("data", {}).get("episodes")
    )

    podcast_name = (
        (pp.get("podcast") or pp.get("data", {}).get("podcast") or {}).get("title")
    )

    if not raw_list:
        return None, podcast_name

    episodes = []
    for ep in raw_list:
        pub_raw = (
            ep.get("pubDate") or ep.get("publishedAt")
            or ep.get("pub_date") or ep.get("createTime")
        )
        pub = parse_date(pub_raw)
        if pub is None or pub < cutoff:
            continue

        ep_id = ep.get("eid") or ep.get("id") or ep.get("episodeId")
        if not ep_id:
            continue

        desc = strip_html(
            ep.get("shownotes") or ep.get("description")
            or ep.get("desc") or ep.get("summary") or ""
        )

        dur_raw = ep.get("duration") or ep.get("durationInMs")
        if dur_raw and int(dur_raw) > 10000:   # 毫秒转秒
            dur_raw = int(dur_raw) // 1000

        episodes.append({
            "title": ep.get("title", "未知标题"),
            "date": pub.strftime("%Y-%m-%d"),
            "description": desc,
            "duration": fmt_duration(dur_raw),
            "url": f"https://www.xiaoyuzhoufm.com/episode/{ep_id}",
            "episode_id": str(ep_id),
        })

    episodes.sort(key=lambda x: x["date"], reverse=True)
    return episodes, podcast_name


# ──────────────────────────────────────────────
# 主抓取逻辑（直接 RSS → 页面找 RSS → __NEXT_DATA__ 降级）
# ──────────────────────────────────────────────

def get_podcast_episodes(podcast_url, days, rss_url=None, debug=False):
    """
    podcast_url : 播客主页 URL（用于爬取或前端链接）
    rss_url     : 若配置中已提供 RSS 地址，直接用，跳过爬页面
    """
    cutoff = datetime.now() - timedelta(days=days)

    # 1. 直接使用配置里的 rss_url
    if rss_url:
        print(f"  使用配置 RSS: {rss_url}")
        episodes, name, link, image = episodes_from_rss(rss_url, cutoff)
        if episodes is not None:
            return episodes, name, link or podcast_url, image
        print("  RSS 解析失败，降级到网页解析")

    # 2. 从播客主页找 RSS
    print("  拉取页面…")
    html = fetch(podcast_url)
    found_rss = find_rss_url(podcast_url, html)
    if found_rss:
        print(f"  页面发现 RSS: {found_rss}")
        episodes, name, link, image = episodes_from_rss(found_rss, cutoff)
        if episodes is not None:
            return episodes, name, link or podcast_url, image
        print("  RSS 解析失败，降级到网页解析")
    else:
        html = html if html else fetch(podcast_url)

    # 3. 降级：__NEXT_DATA__
    print("  尝试解析 __NEXT_DATA__…")
    next_data = extract_next_data(html)
    episodes, name = episodes_from_next_data(next_data, cutoff, debug=debug)

    if episodes is None:
        print("  ⚠️  未能找到节目列表。")
        if debug:
            print("     请查看 debug_raw.json，找到节目数组所在的字段路径，")
            print("     然后在 episodes_from_next_data() 里补充对应路径。")
        return [], name, podcast_url, ""

    return episodes, name, podcast_url, ""


# ──────────────────────────────────────────────
# AI 摘要（优先 Claude，其次 Gemini）
# ──────────────────────────────────────────────

def generate_summary(model, title, description):
    if not description:
        return ""
    prompt = (
        "请根据以下播客节目信息，用100字以内写一段中文摘要，说明本期主要内容和亮点。"
        "只输出摘要，不要任何前缀。\n\n"
        f"标题：{title}\n简介：{description[:800]}"
    )
    try:
        # Claude
        if isinstance(model, anthropic.Anthropic) if ANTHROPIC_AVAILABLE else False:
            msg = model.messages.create(
                model=model._podcast_model,
                max_tokens=256,
                messages=[{"role": "user", "content": prompt}],
            )
            return msg.content[0].text.strip()
        # Gemini
        return model.generate_content(prompt).text.strip()
    except Exception as e:
        print(f"    摘要失败: {e}")
        return description[:150]


# ──────────────────────────────────────────────
# 供 Flask 后端调用的接口
# ──────────────────────────────────────────────

def parse_opml_content(xml_str):
    """解析 OPML 字符串，返回 [{name, rss_url}, ...]"""
    try:
        soup = BeautifulSoup(xml_str, "xml")
    except Exception:
        soup = BeautifulSoup(xml_str, "html.parser")
    feeds = []
    for outline in soup.find_all("outline"):
        rss_url = outline.get("xmlUrl") or outline.get("xmlurl", "")
        if not rss_url:
            continue
        name = outline.get("title") or outline.get("text") or rss_url
        feeds.append({"name": name, "rss_url": rss_url})
    return feeds


def run_for_feeds(feeds, days=7, claude_api_key=None, claude_model="claude-haiku-4-5-20251001"):
    """对一组 {name, rss_url} 跑完整流程，返回 data dict"""
    model = None
    if ANTHROPIC_AVAILABLE and claude_api_key:
        client = anthropic.Anthropic(api_key=claude_api_key)
        client._podcast_model = claude_model
        model = client

    result = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "days": days,
        "podcasts": [],
    }

    for feed_cfg in feeds:
        name = feed_cfg.get("name", "")
        rss_url = feed_cfg.get("rss_url", "")
        if not rss_url:
            continue
        try:
            episodes, scraped_name, podcast_link, podcast_image = get_podcast_episodes(
                rss_url, days, rss_url=rss_url
            )
            for ep in episodes:
                if model:
                    ep["summary"] = generate_summary(model, ep["title"], ep["description"])
                    time.sleep(0.3)
                else:
                    ep["summary"] = ep["description"][:150] if ep["description"] else ""
            result["podcasts"].append({
                "name": scraped_name or name,
                "url": podcast_link or rss_url,
                "image": podcast_image or "",
                "episodes": episodes,
            })
        except Exception as e:
            result["podcasts"].append({
                "name": name,
                "url": rss_url,
                "episodes": [],
                "error": str(e),
            })
    return result


# ──────────────────────────────────────────────
# 入口
# ──────────────────────────────────────────────

def main():
    debug = "--debug" in sys.argv
    config = load_config()
    days = config.get("days", 7)

    model = None
    # 环境变量优先（GitHub Actions），其次读 config.json
    claude_key = os.environ.get("CLAUDE_API_KEY") or config.get("claude_api_key", "")
    gemini_key = os.environ.get("GEMINI_API_KEY") or config.get("gemini_api_key", "")

    if ANTHROPIC_AVAILABLE and claude_key and "填入" not in claude_key:
        client = anthropic.Anthropic(api_key=claude_key)
        client._podcast_model = config.get("claude_model", "claude-haiku-4-5-20251001")
        model = client
        print(f"Claude 已就绪：{client._podcast_model}\n")
    elif GEMINI_AVAILABLE and gemini_key and "填入" not in gemini_key:
        genai.configure(api_key=gemini_key)
        model = genai.GenerativeModel(config.get("gemini_model", "gemini-2.0-flash"))
        print(f"Gemini 已就绪：{config.get('gemini_model', 'gemini-2.0-flash')}\n")
    else:
        print("未配置 API Key，将使用节目简介作为摘要\n")

    result = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "days": days,
        "podcasts": [],
    }

    for idx, cfg in enumerate(config["podcasts"]):
        name = cfg["name"]
        rss_url = cfg.get("rss_url", "")
        podcast_url = cfg.get("url", rss_url)   # 没有 url 时用 rss_url 占位
        print(f"[{idx+1}/{len(config['podcasts'])}] {name}")

        try:
            episodes, scraped_name, podcast_link = get_podcast_episodes(
                podcast_url, days,
                rss_url=rss_url if rss_url else None,
                debug=(debug and idx == 0),
            )
            display_name = scraped_name or name
            display_url  = podcast_link or podcast_url
            print(f"  近 {days} 天：{len(episodes)} 集")

            for ep in episodes:
                if model:
                    print(f"  ✏  {ep['title'][:30]}…")
                    ep["summary"] = generate_summary(model, ep["title"], ep["description"])
                    time.sleep(0.4)
                else:
                    ep["summary"] = ep["description"][:150] if ep["description"] else ""

            result["podcasts"].append({
                "name": display_name,
                "url": display_url,
                "episodes": episodes,
            })

        except Exception as e:
            print(f"  ✗ 抓取失败: {e}")
            if debug:
                import traceback
                traceback.print_exc()
            result["podcasts"].append({
                "name": name,
                "url": podcast_url,
                "episodes": [],
                "error": str(e),
            })

        print()

    # 写出 data.js（直接嵌变量，无需 HTTP 服务器即可被 HTML 加载）
    with open("data.js", "w", encoding="utf-8") as f:
        f.write("window.PODCAST_DATA = ")
        json.dump(result, f, ensure_ascii=False, indent=2)
        f.write(";\n")

    total = sum(len(p["episodes"]) for p in result["podcasts"])
    print(f"完成！共 {total} 集 → data.js")
    print("双击 index.html 即可查看")


if __name__ == "__main__":
    main()
