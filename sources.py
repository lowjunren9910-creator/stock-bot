"""直接读马来西亚新闻网站（Lumi 背后的那些报馆）的最新财经新闻。

两种读法：
  1. 有 RSS 的网站：直接读它的 RSS（Malay Mail、FMT、Business Today、Bernama、The Malaysian Reserve…）
  2. 没有公开 RSS 的网站：用 Google 新闻搜「site:网站」拿它最新的新闻（The Star、The Edge、NST、星洲、南洋、东方、中国报）

每次运行只抓一次（所有公司共用），再按公司名字 / 代码配对。
哪个来源能用、抓到几条，会写进 reports/news/sources.json，网站和手机 app 的新闻页会显示。
想加减来源：改下面的 SOURCES 就好。
"""
from __future__ import annotations

import html
import json
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote

import requests

ROOT = Path(__file__).parent
HEALTH = ROOT / "reports" / "news" / "sources.json"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0 Safari/537.36 stock-news-bot"}

# name: 显示的名字；rss: RSS 网址（可以给几个，第一个能用的就用）；site: 用 Google 新闻 site: 搜
# lang: en / zh / ms；kind: biz = 财经（公司新闻 + 宏观都用），all = 综合（只给宏观用）
SOURCES = [
    {"name": "Malay Mail", "rss": ["https://www.malaymail.com/feed/rss/money"], "lang": "en", "kind": "biz"},
    {"name": "FMT", "rss": ["https://www.freemalaysiatoday.com/category/business/feed/",
                            "https://cms.freemalaysiatoday.com/category/business/feed/"], "lang": "en", "kind": "biz"},
    {"name": "Business Today", "rss": ["https://www.businesstoday.com.my/feed/"], "lang": "en", "kind": "biz"},
    {"name": "The Malaysian Reserve", "site": "themalaysianreserve.com", "lang": "en", "kind": "biz"},   # RSS 挡 GitHub（403）
    {"name": "Bernama", "rss": ["https://www.bernama.com/en/rssfeed.php"], "lang": "en", "kind": "all"},
    {"name": "The Star", "site": "thestar.com.my/business", "lang": "en", "kind": "biz"},
    {"name": "The Edge", "site": "theedgemalaysia.com", "lang": "en", "kind": "biz"},
    {"name": "NST", "site": "nst.com.my/business", "lang": "en", "kind": "biz"},
    {"name": "星洲日报", "site": "sinchew.com.my", "lang": "zh", "kind": "biz"},
    {"name": "南洋商报", "site": "enanyang.my", "lang": "zh", "kind": "biz"},
    {"name": "东方日报", "site": "orientaldaily.com.my", "lang": "zh", "kind": "biz"},
    {"name": "中国报", "site": "chinapress.com.my", "lang": "zh", "kind": "biz"},
]
GOOGLE_LANG = {"en": [("en-MY", "MY", "MY:en")],
               "zh": [("zh-CN", "MY", "MY:zh-Hans"), ("zh-TW", "TW", "TW:zh-Hant"), ("en-MY", "MY", "MY:en")],
               "ms": [("ms-MY", "MY", "MY:ms"), ("en-MY", "MY", "MY:en")]}

_POOL: tuple[float, list[dict], dict] | None = None     # (时间, 新闻, 每个来源的状况)
POOL_TTL = 30 * 60


def _clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html.unescape(text or ""))
    return re.sub(r"\s+", " ", text).strip()


def _when(text: str | None) -> datetime:
    if text:
        try:
            return parsedate_to_datetime(text).astimezone(timezone.utc)
        except Exception:
            try:
                return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
            except Exception:
                pass
    return datetime.now(timezone.utc)


def _image(it) -> str | None:
    for el in it.iter():
        tag = el.tag.split("}")[-1]
        if tag in ("thumbnail", "content") and el.get("url") and re.search(r"\.(jpe?g|png|webp)", el.get("url"), re.I):
            return el.get("url")
        if tag == "enclosure" and (el.get("type") or "").startswith("image") and el.get("url"):
            return el.get("url")
    m = re.search(r'<img[^>]+src="([^"]+)"', it.findtext("description") or "")
    return m.group(1) if m else None


def parse(content: bytes, name: str, lang: str) -> list[dict]:
    """RSS 2.0 或 Atom → 新闻列表。"""
    root = ET.fromstring(content)
    out = []
    items = list(root.iter("item")) or [e for e in root.iter() if e.tag.split("}")[-1] == "entry"]
    for it in items:
        get = lambda tag: next((c.text for c in it if c.tag.split("}")[-1] == tag and c.text), None)
        title = _clean(get("title") or "")
        if not title:
            continue
        link = get("link") or next((c.get("href") for c in it if c.tag.split("}")[-1] == "link" and c.get("href")), None)
        src_el = it.find("source")
        source = src_el.text if src_el is not None and src_el.text else ""
        if source and title.endswith(f" - {source}"):        # Google 新闻的标题后面会加「 - 报馆名」
            title = title[: -len(source) - 3]
        out.append({"title": title, "source": name,
                    "link": link, "published": _when(get("pubDate") or get("published") or get("updated")
                                                     ).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "summary": _clean(get("description") or get("summary") or "")[:300],
                    "image": _image(it), "via": "direct", "lang": lang})
    return out


def fetch_source(s: dict, hours: int = 48) -> list[dict]:
    if s.get("rss"):
        err = None
        for url in s["rss"]:
            try:
                r = requests.get(url, headers=UA, timeout=20)
                r.raise_for_status()
                return parse(r.content, s["name"], s["lang"])
            except Exception as e:
                err = e
        raise RuntimeError(str(err)[:120])
    days = max(1, round(hours / 24))
    q = f"site:{s['site']}" + (f" ({s['q']})" if s.get("q") else "")
    items = []
    for hl, gl, ceid in GOOGLE_LANG[s["lang"]]:        # 有的网站在某个语言版本搜不到：换下一个试
        url = f"https://news.google.com/rss/search?q={quote(q)}+when:{days}d&hl={hl}&gl={gl}&ceid={quote(ceid)}"
        r = requests.get(url, headers=UA, timeout=20)
        r.raise_for_status()
        items = parse(r.content, s["name"], s["lang"])
        if items:
            break
    for it in items:
        it["source"] = s["name"]
    return items


def pool(hours: int = 48, force: bool = False) -> tuple[list[dict], dict]:
    """所有来源最近 N 小时的新闻（一次运行只抓一次，30 分钟内重复用）。"""
    global _POOL
    if _POOL and not force and time.time() - _POOL[0] < POOL_TTL:
        return _POOL[1], _POOL[2]
    cut = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    items, health = [], {}
    for s in SOURCES:
        try:
            got = [x for x in fetch_source(s, hours) if x["published"] >= cut]
            for x in got:
                x["kind"] = s["kind"]
            items += got
            health[s["name"]] = {"ok": True, "n": len(got), "how": "RSS" if s.get("rss") else "Google 新闻"}
        except Exception as e:
            health[s["name"]] = {"ok": False, "n": 0, "error": str(e)[:120], "how": "RSS" if s.get("rss") else "Google 新闻"}
            print(f"  新闻来源 {s['name']} 失败：{e}")
    _POOL = (time.time(), items, health)
    return items, health


def save_health(health: dict) -> None:
    try:
        HEALTH.parent.mkdir(parents=True, exist_ok=True)
        HEALTH.write_text(json.dumps({"updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                                      "sources": health}, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def summary(health: dict) -> str:
    ok = [f"{k}（{v['n']}）" for k, v in health.items() if v.get("ok")]
    bad = [k for k, v in health.items() if not v.get("ok")]
    return ("新闻来源：" + "、".join(ok) if ok else "新闻来源：暂时都抓不到") + (f"　·　暂时抓不到：{'、'.join(bad)}" if bad else "")


# ---------------------------------------------------------------------------
# 中文报章常用的公司中文名（星洲、南洋…用中文名，例如 GAMUDA = 金务大）
# 第一次遇到的公司问一次 AI，存进 reports/news/zh_names.json，以后不用再问；
# 也可以在 watchlist.yml 的 keywords 自己写中文名（会优先用你写的）。
# ---------------------------------------------------------------------------
ZH_FILE = ROOT / "reports" / "news" / "zh_names.json"
ZH_SYSTEM = """你熟悉马来西亚中文报章（星洲日报、南洋商报、东方日报、中国报）。
给你一些上市公司（代码、英文名），回答这些报章报道时常用的中文简称。只回传 JSON：{"代码":"中文名", ...}
规则：只写你很确定的；不确定、或报章通常直接用英文名的，就不要放进 JSON。不要编造。"""


def zh_names(comps: list[dict]) -> dict:
    try:
        known = json.loads(ZH_FILE.read_text(encoding="utf-8"))
    except Exception:
        known = {}
    need = [c for c in comps if c["ticker"] not in known and c.get("market") == "bursa"]
    if need:
        try:
            import asyncio
            import managers as M
            if not M.check_setup():
                text = asyncio.run(M.chat(ZH_SYSTEM, json.dumps({c["ticker"]: c.get("long_name") or c["name"] for c in need},
                                                                ensure_ascii=False), max_tokens=600))
                m = re.search(r"\{.*\}", text, re.S)
                got = json.loads(m.group(0)) if m else {}
                for c in need:
                    v = str(got.get(c["ticker"]) or "").strip()
                    known[c["ticker"]] = v if 2 <= len(v) <= 8 and re.search(r"[一-鿿]", v) else ""
                ZH_FILE.parent.mkdir(parents=True, exist_ok=True)
                ZH_FILE.write_text(json.dumps(known, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:
            print("  查中文名失败（下次再试）：", e)
    return known
