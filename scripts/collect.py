#!/usr/bin/env python3
"""Собирает свежие заголовки из RSS-лент проверенных изданий (data/feeds.json)
и пишет data/candidates.json. Работает на GitHub Actions: там есть нормальный
доступ в интернет, а токены Claude не тратятся. Облачная задача Claude потом
выбирает из готового списка самое важное и пишет краткие пересказы."""
import hashlib
import html
import json
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse

import requests
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parent.parent
WINDOW_HOURS = 40
# лимиты на тему: по кругу берём из разных изданий, чтобы одно не заняло весь список.
# Раньше было 30 и 14: из ~650 свежих заголовков до задачи доходило 144. Теперь отсекается только самый хвост.
PER_TOPIC = {"politics": 150}
DEFAULT_PER_TOPIC = 60
UA = {"User-Agent": "Mozilla/5.0 (compatible; DailyDigestBot/1.0; +https://github.com)"}

BROWSER_UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
              "Accept-Language": "en,ru;q=0.8"}
# платные издания: полный текст не сохраняем (страницы дайджеста публичные), только заголовок и описание из RSS
PAYWALLED = {"nytimes.com", "wsj.com", "ft.com", "economist.com", "bloomberg.com", "washingtonpost.com"}
ARTICLE_CHARS = 20000
ARTICLES_DIR = ROOT / "data" / "articles"

feeds = json.loads((ROOT / "data/feeds.json").read_text(encoding="utf-8"))
src = json.loads((ROOT / "data/sources.json").read_text(encoding="utf-8"))
trusted = {d for group in src["trusted"].values() for d in group} | set(src["primary"])


def is_trusted(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in trusted)


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def clean(text: str, limit: int) -> str:
    text = re.sub(r"<[^>]+>", " ", html.unescape(text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def parse_date(text: str):
    text = (text or "").strip()
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


MEDIA_NS = "{http://search.yahoo.com/mrss/}"
IMG_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)", re.I)


def abs_img(u):
    u = html.unescape((u or "").strip())
    return u if u.startswith("http://") or u.startswith("https://") else ""


def parse_feed(xml_bytes: bytes):
    root = ET.fromstring(xml_bytes)
    for node in root.iter():
        if local(node.tag) not in ("item", "entry"):
            continue
        row = {"title": "", "link": "", "date": None, "summary": "", "image": "", "feed_html": ""}
        media, thumb, enclosure, inline = "", "", "", ""
        media_w = 0
        for ch in node:
            name = local(ch.tag)
            if name == "title":
                row["title"] = clean(ch.text or "", 200)
            elif name == "link":
                row["link"] = (ch.get("href") or ch.text or "").strip() if not row["link"] or ch.get("rel") == "alternate" else row["link"]
            elif name in ("pubDate", "published", "updated", "date") and not row["date"]:
                row["date"] = parse_date(ch.text)
            elif name in ("description", "summary", "encoded", "content") and not ch.tag.startswith(MEDIA_NS):
                if not row["summary"]:
                    row["summary"] = clean(ch.text or "", 240)
                if name in ("encoded", "content") and len(ch.text or "") > len(row["feed_html"]):
                    row["feed_html"] = ch.text or ""  # полный текст из ленты: запасной путь, если страница закрыта (403)
                if not inline:
                    m = IMG_RE.search(html.unescape(ch.text or ""))
                    inline = abs_img(m.group(1)) if m else ""
            elif ch.tag.startswith(MEDIA_NS) and name == "content":
                # из нескольких media:content берём самую широкую: The Guardian даёт 140, 460 и 700 px,
                # и первая (140) меньше порога render.py (240), поэтому у новостей Guardian не было обложки
                if (ch.get("medium") == "image") or (ch.get("type") or "").startswith("image") or re.search(r"\.(jpe?g|png|webp)(\?|$)", ch.get("url") or "", re.I):
                    try:
                        w = int(ch.get("width") or 0)
                    except ValueError:
                        w = 0
                    u = abs_img(ch.get("url"))
                    if u and (not media or w > media_w):
                        media, media_w = u, w
            elif ch.tag.startswith(MEDIA_NS) and name == "thumbnail" and not thumb:
                thumb = abs_img(ch.get("url"))
            elif name == "enclosure" and not enclosure and (ch.get("type") or "").startswith("image"):
                enclosure = abs_img(ch.get("url"))
        row["image"] = media or enclosure or inline or thumb
        if row["title"] and row["link"]:
            yield row


STOP = set("""this that with from have been were will would their there about after before over into more than they them
what when which while also said says says news how why who new year years today week their could should being only
для или как что это его все при она они еще уже после перед через между вчера сегодня году года время также которые
которая который этого этом чтобы если были было быть будет своих""".split())


def tokens(row):
    text = (row["title"] + " " + row["summary"][:140]).lower()
    return {w[:6] for w in re.findall(r"[a-zа-яё0-9]{4,}", text) if w not in STOP}


CYR = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
              ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "i", "k", "l", "m", "n", "o", "p", "r", "s", "t",
               "u", "f", "h", "ts", "ch", "sh", "sh", "", "i", "", "e", "iu", "ia"]))


def skeleton(w):
    """Фонетический скелет слова: русское и английское написание одного имени дают один ключ
    (Binance/Бинанс, Trump/Трамп, Bulgaria/Болгарии). Грубо, но для подсказки о группе хватает."""
    w = w.lower()
    if re.search("[а-яё]", w):
        w = "".join(CYR.get(ch, ch) for ch in w)
    w = re.sub(r"c(?=[eiy])", "s", w)
    for a, b in (("ph", "f"), ("th", "t"), ("ck", "k"), ("kh", "h"), ("sch", "sh"), ("tch", "ch"), ("x", "ks"), ("w", "v")):
        w = w.replace(a, b)
    w = re.sub(r"[cq]", "k", w)
    w = re.sub(r"[jy]", "i", w)
    w = w.translate(str.maketrans("zgdb", "sktp"))
    w = re.sub(r"(.)\1+", r"\1", w)
    out = w[:1] + re.sub(r"[aeiou]", "", w[1:])
    return re.sub(r"(.)\1+", r"\1", out)[:5]


def is_ru(row):
    return bool(re.search("[а-яё]", row["title"].lower()))


def tokens_x(row):
    """Ключи для сравнения заголовков на разных языках: скелеты слов и числа."""
    text = (row["title"] + " " + row["summary"][:140]).lower()
    keys = {skeleton(w) for w in re.findall(r"[a-zа-яё]{4,}", text) if w not in STOP}
    keys = {k for k in keys if len(k) >= 3}
    return keys | {"#" + n.replace(",", ".") for n in re.findall(r"\d+(?:[.,]\d+)?", text) if len(n) >= 2}


# подборки, скидки, обзоры, гайды: похожи друг на друга словами, но не об одном событии
NOGROUP_RE = re.compile(r"(?<![a-z])(best|deals?|reviews?|reviewed|guides?|walkthroughs?|how to|gifts?|black friday|tested|\d+% off|\$\d+ off)(?![a-z])|from \$\d+", re.I)
# статьи о нескольких событиях сразу: рассылки, подборки новостей, бюллетени, live-ленты.
# Такая строка получает "roundup": true, в группы не идёт (иначе склеивает разные события и завышает охват),
# render.py не считает её подтверждением. Проверено на сырье 2-7 ноября: 61 строка из 2612, ложных нет.
ROUNDUP_TITLE_RE = re.compile(
    r"^must read:|\b(?:mon|tues|wednes|thurs|fri|satur|sun)day briefing\b|\b(?:morning|evening) (?:briefing|report)\b"
    r"|news bulletin|^europe today:|\bround-?up\b|^in other news:|pharmalittle|^what in the world$|^up first\b"
    r"|(?<!now )\blive(?: updates| blog| results)?:|(?<!watch it )\blive(?: updates| blog)?\s*$|\blive (?:blog|updates)\b"
    r"|as it happened|^главное (?:за|к)\b|^коротко:|^итоги (?:дня|недели)", re.I)
ROUNDUP_LINK_RE = re.compile(r"newsletter|/live/|/live-\d|/liveblog/|live-updates|/\d{8}-live-|-live-blog", re.I)


# мусор до LLM: подборки скидок, промокоды, гайды по прохождению, обзоры товаров, списки «лучших», «как смотреть».
# Промпт и так велит их пропускать, но они занимали места под потолком темы (tech 24% строк, games 11%, fashion 8%)
# и токены субагентов. Только в темах JUNK_TOPICS: в health, politics, security «Black Friday» и «review» бывают
# новостями (скидки на опасные операции, «head of review»). Проверено на сырье 28 октября - 29 ноября:
# 743 из 16221 строк, в опубликованные дайджесты из этих тем не попадала ни одна.
JUNK_TOPICS = {"tech", "games", "fashion", "space"}
JUNK_TITLE_RE = re.compile(
    r"^(the )?(\d+ )?best\b|\b\d+ best\b"
    r"|\bdeals?\b.{0,40}\b(to shop|you can (still )?(shop|get|buy)|right now|this week(end)?|of the (day|week))\b"
    r"|\b(early|best|top|biggest|black friday|cyber monday|prime day|boxing day|holiday|christmas)\b.{0,30}\b(deals?|sales?)\b"
    r"(?!.{0,25}\b(scam|fraud|ban|probe|investigat|criticis|warn))"
    r"|\b(save|get) (up to )?\$\d|\$\d+(\.\d\d)? off\b|\blowest price\b|\bprice (drop|cut)s? on\b|\bpromo codes?\b|\bcoupon\b"
    r"|\b\d+ ?(%|percent) off\b|\bdiscount codes?\b|\bfor (just|only) \$\d|\bgrab (this|these|a|an|the)\b.{0,60}\$\d"
    r"|\bthe cheapest\b.{0,40}\b(black friday|deal|price|around)\b"
    r"|\bsale is (here|live|on)\b"
    r"|(?<!week in )(?<!year in )(?<!under )(?<!independent )(?<!code )\breview\s*(:|$)|^review:|\breview roundup\b"
    r"|\bhands-on( preview)?:"
    r"|^how to (get|find|unlock|beat|solve|complete|catch|farm|craft|build|make|watch|stream|buy|choose|style|wear|clean|play)\b"
    r"|\b(walkthrough|tier list|loadouts?|best builds?|where to (find|buy|get)|all .{0,30} locations|beginner'?s guide"
    r"|gift guide|stocking stuffers?|gifts? (for|under|ideas)\b)"
    r"|\bguide\s*$|\b(wordle|connections|strands|crossword|mini crossword)\b.{0,40}\b(hints?|answers?|clues?)\b|\bredeem codes\b"
    r"|\bcodes \((january|february|march|april|may|june|july|august|september|october|november|december)"
    r"|\bhoroscope|\(20\d\d\)\s*$", re.I)


def is_junk(topic, title) -> bool:
    return topic in JUNK_TOPICS and bool(JUNK_TITLE_RE.search(title or ""))


def is_roundup(row) -> bool:
    return bool(ROUNDUP_TITLE_RE.search(row.get("title", "")) or ROUNDUP_LINK_RE.search(row.get("link", "")))


def split_chain(members, edges, min_density=0.5, big=5):
    """Цепочка «A~B, B~C, C~D» склеивает разные события в одну группу. Настоящая группа об одном событии плотная
    (почти все заголовки похожи друг на друга), поэтому у большой разреженной группы убираем самые слабо
    связанные строки, пока плотность не станет достаточной; убранные группируются заново между собой."""
    if len(members) < big:
        return [members]
    cur = set(members)
    removed = []

    def degree(i, within):
        return sum(1 for j in within if (min(i, j), max(i, j)) in edges)

    while len(cur) >= big:
        e = sum(degree(i, cur) for i in cur) / 2
        if e / (len(cur) * (len(cur) - 1) / 2) >= min_density:
            break
        worst = min(cur, key=lambda i: (degree(i, cur), -i))
        cur.discard(worst)
        removed.append(worst)
    out = [sorted(cur)]
    if removed:
        # убранные строки: связные куски среди них (по тем же рёбрам), каждый кусок снова проверяем
        rest, seen = set(removed), set()
        for start in sorted(rest):
            if start in seen:
                continue
            comp, stack = set(), [start]
            while stack:
                x = stack.pop()
                if x in comp:
                    continue
                comp.add(x)
                stack.extend(j for j in rest if j not in comp and (min(x, j), max(x, j)) in edges)
            seen |= comp
            out.extend(split_chain(sorted(comp), edges, min_density, big))
    return out


def group_rows(rows, min_score=0.25):
    """Группирует заголовки об одном событии (разные издания, один язык) по редким общим словам.
    Возвращает список групп: [{"id", "outlets", "ids"}] только из 2+ изданий."""
    from math import log
    skip = [bool(NOGROUP_RE.search(r["title"]) or r.get("roundup") or is_roundup(r)) for r in rows]
    toks = [set() if s else tokens(r) for s, r in zip(skip, rows)]  # подборки, обзоры, рассылки в группы не берём
    toks_x = [set() if s else tokens_x(r) for s, r in zip(skip, rows)]
    df, df_x = {}, {}
    for t in toks:
        for w in t:
            df[w] = df.get(w, 0) + 1
    for t in toks_x:
        for w in t:
            df_x[w] = df_x.get(w, 0) + 1
    n = len(rows)
    idf = {w: log(n / c) for w, c in df.items()}
    idf_x = {w: log(n / c) for w, c in df_x.items()}
    parent = list(range(n))
    edges = set()

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(n):
        for j in range(i + 1, n):
            if rows[i]["outlet"] == rows[j]["outlet"]:
                continue
            cross = is_ru(rows[i]) != is_ru(rows[j])  # русский и английский заголовок: сравниваем скелеты
            ti, tj, d = (toks_x[i], toks_x[j], idf_x) if cross else (toks[i], toks[j], idf)
            common = ti & tj
            if len(common) < (3 if cross else 2):
                continue
            w_common = sum(d[w] for w in common)
            w_min = min(sum(d[w] for w in ti), sum(d[w] for w in tj)) or 1
            # у пар на разных языках общих слов мало, поэтому доля ниже, а общих ключей нужно больше
            if w_common / w_min >= (0.15 if cross else min_score) and w_common >= (6 if cross else 3.5):
                parent[find(i)] = find(j)
                edges.add((i, j))
    comps = {}
    for i in range(n):
        comps.setdefault(find(i), []).append(i)
    buckets = {}
    for k, members in enumerate(c for comp in comps.values() for c in split_chain(comp, edges)):
        buckets[k] = members
    groups = []
    for members in buckets.values():
        outlets = sorted({rows[i]["outlet"] for i in members})
        if len(outlets) >= 2:
            groups.append({"outlets": outlets, "ids": [rows[i]["id"] for i in members]})
    for k, g in enumerate(sorted(groups, key=lambda g: -len(g["outlets"])), 1):
        g["id"] = f"g{k}"
    return groups


def finalize_rows(topics):
    """Пометки roundup, группы событий и поле group на строках (строки с id уже есть). Возвращает groups.
    Одна ссылка может стоять в двух темах (ленты Wired/The Verge есть и в ai, и в tech): группа ставится
    на все копии, а не только на последнюю (раньше копия в ai оставалась без группы)."""
    rows_all = [r for v in topics.values() for r in v]
    for r in rows_all:
        if is_roundup(r):
            r["roundup"] = True
    groups = group_rows(rows_all)
    by_id = {}
    for r in rows_all:
        by_id.setdefault(r["id"], []).append(r)
    for g in sorted(groups, key=lambda g: g["id"]):
        for i in g["ids"]:
            for r in by_id[i]:
                r["group"] = g["id"]
    return groups


# служебные строки страниц, которые trafilatura иногда оставляет в тексте
JUNK_RE = re.compile(
    r"^(-\s*)?published(\s*[-:].*)?$|^updated\s*[-:].*$|^you must confirm your public display name|^please logout and then login|"
    r"^sign up (for|to) our|^subscribe (to|for|now)|^for stories about life in our changing world|^read more:?|"
    r"^related( articles| stories| topics)?:?$|^advertisement$|^share this (article|story)|^follow us on|^click here to|"
    r"^читайте также|^подписывайтесь|^follow .{0,40} on (x|facebook|instagram|twitter)|"
    r"^accuracy and availability of transcripts|^follow the twists and turns",
    re.I)


def strip_junk(text: str) -> str:
    lines = [l for l in text.splitlines() if l.strip() and not JUNK_RE.match(l.strip())]
    return chr(10).join(lines)


def article_id(link: str) -> str:
    return hashlib.sha1(link.encode("utf-8")).hexdigest()[:10]


OG_RE = re.compile(r"<meta[^>]+(?:property|name)=[\"'](?:og:image|twitter:image)[\"'][^>]*content=[\"']([^\"']+)|"
                   r"<meta[^>]+content=[\"']([^\"']+)[\"'][^>]*(?:property|name)=[\"'](?:og:image|twitter:image)[\"']", re.I)
FAIL_REASONS = {}  # издание -> {причина: сколько}, печатается в конце для диагностики


def note_fail(outlet, why):
    d = FAIL_REASONS.setdefault(outlet, {})
    d[why] = d.get(why, 0) + 1


def get_page(url):
    """Страница статьи: сначала под браузером, при отказе под ботом. Возвращает (текст или None, причина)."""
    why = "?"
    for hdrs in (BROWSER_UA, UA):
        try:
            r = requests.get(url, headers=hdrs, timeout=25)
        except Exception as e:
            why = type(e).__name__
            continue
        if r.status_code == 200:
            return r.text, ""
        why = f"HTTP {r.status_code}"
    return None, why


def save_feed_text(row):
    """Текст статьи из самой RSS-ленты (content:encoded), когда сайт отдаёт 403. True, если сохранён."""
    raw = row.get("feed_html") or ""
    if len(raw) < 600:
        return False
    try:
        import trafilatura
        text = trafilatura.extract("<html><body>" + raw + "</body></html>", include_comments=False,
                                   include_tables=False, favor_precision=True) or ""
    except Exception:
        text = ""
    if not text:
        text = html.unescape(re.sub(r"<[^>]+>", chr(10), raw))
    text = strip_junk(text)
    if len(text) < 400:
        return False
    if len(text) > ARTICLE_CHARS:
        text = text[:ARTICLE_CHARS].rsplit(chr(10), 1)[0]
    (ARTICLES_DIR / f"{row['id']}.txt").write_text(text, encoding="utf-8")
    return True


def fetch_text(row):
    """Скачивает статью, вытаскивает основной текст и (если в RSS не было) картинку.
    Возвращает True, если текст сохранён."""
    host = (urlparse(row["link"]).hostname or "").lower()
    paywalled = any(host == d or host.endswith("." + d) for d in PAYWALLED)
    page, why = get_page(row["link"])
    if page is None:
        if not paywalled and save_feed_text(row):
            note_fail(row["outlet"], why + ", взят текст из ленты")
            return True
        note_fail(row["outlet"], why)
        return False
    if not row.get("image"):
        m = OG_RE.search(page)
        img = abs_img((m.group(1) or m.group(2)) if m else "")
        if img:
            row["image"] = img
    if paywalled:  # платные издания: текст не сохраняем (страницы дайджеста публичные)
        return False
    try:
        import trafilatura
        text = trafilatura.extract(page, include_comments=False, include_tables=False, favor_precision=True) or ""
    except Exception:
        note_fail(row["outlet"], "ошибка разбора")
        return False
    text = strip_junk(text)
    if len(text) < 400:  # слишком коротко: скорее всего заглушка или пейволл
        if save_feed_text(row):  # в RSS мог быть полный текст (content:encoded)
            note_fail(row["outlet"], "текст страницы короче 400 знаков, взят текст из ленты")
            return True
        note_fail(row["outlet"], "текст короче 400 знаков")
        return False
    if len(text) > ARTICLE_CHARS:
        text = text[:ARTICLE_CHARS].rsplit(chr(10), 1)[0]
    (ARTICLES_DIR / f"{row['id']}.txt").write_text(text, encoding="utf-8")
    return True


def main() -> int:
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=WINDOW_HOURS)
    topics, ok, failed = {}, 0, []
    junk = {}
    for tid, lst in feeds.items():
        if tid.startswith("_"):
            continue
        per_outlet = []
        for f in lst:
            try:
                try:
                    r = requests.get(f["url"], headers=UA, timeout=25)
                    r.raise_for_status()
                except Exception:  # часть лент (CBC, Business of Fashion) отвечает только браузеру
                    r = requests.get(f["url"], headers=BROWSER_UA, timeout=25)
                    r.raise_for_status()
                rows = []
                for it in parse_feed(r.content):
                    if not it["date"] or it["date"] < since or it["date"] > now + timedelta(hours=2):
                        continue
                    if not is_trusted(it["link"]):
                        continue
                    if is_junk(tid, it["title"]):  # скидки, гайды, обзоры товаров: не тратим на них место и токены
                        junk[tid] = junk.get(tid, 0) + 1
                        continue
                    rows.append({"outlet": f["outlet"], "title": it["title"], "link": it["link"],
                                 "published": it["date"].strftime("%Y-%m-%d %H:%M"), "summary": it["summary"],
                                 "image": it["image"], "feed_html": it["feed_html"]})
                rows.sort(key=lambda x: x["published"], reverse=True)
                per_outlet.append(rows)
                ok += 1
                print(f"ok   {tid:9} {f['outlet']}: {len(rows)}")
            except Exception as e:  # одна упавшая лента не должна ломать сборку
                failed.append(f"{tid}/{f['outlet']}: {type(e).__name__}")
                print(f"FAIL {tid:9} {f['outlet']}: {type(e).__name__}")
        # по кругу берём из разных изданий, чтобы одно не заняло весь список
        picked, seen, i = [], set(), 0
        cap = PER_TOPIC.get(tid, DEFAULT_PER_TOPIC)
        while len(picked) < cap and any(i < len(rows) for rows in per_outlet):
            for rows in per_outlet:
                if i < len(rows) and rows[i]["link"] not in seen and len(picked) < cap:
                    seen.add(rows[i]["link"])
                    picked.append(rows[i])
            i += 1
        topics[tid] = picked

    if junk:
        print("Отсеяно скидок, гайдов и обзоров товаров:", ", ".join(f"{t} {n}" for t, n in sorted(junk.items())))
    rows_all = [r for v in topics.values() for r in v]
    for r in rows_all:
        r["id"] = article_id(r["link"])
    ARTICLES_DIR.mkdir(exist_ok=True)
    for old in ARTICLES_DIR.glob("*.txt"):  # вчерашние тексты не копим
        old.unlink()
    def fetch_safe(row):
        # одна статья с неожиданной ошибкой не должна ронять весь сбор (шаг Collect headlines упал 5 раз
        # за 15-22 ноября через 35-75 с после старта; журнал без входа не читается, причина не доказана)
        try:
            return fetch_text(row)
        except Exception as e:
            note_fail(row["outlet"], "ошибка " + type(e).__name__)
            return False

    with ThreadPoolExecutor(8) as ex:
        got = list(ex.map(fetch_safe, rows_all))
    for r, ok_ in zip(rows_all, got):
        r["has_text"] = bool(ok_)
    print(f"Тексты статей: сохранено {sum(got)} из {len(rows_all)}; с картинкой {sum(bool(r.get('image')) for r in rows_all)}")
    for o, d in sorted(FAIL_REASONS.items()):
        print(f"  без текста {o}: {d}")
    for r in rows_all:
        r.pop("feed_html", None)
    groups = finalize_rows(topics)
    print(f"События с 2+ изданиями: {len(groups)}")

    total = sum(len(v) for v in topics.values())
    out = {"generated_at": now.strftime("%Y-%m-%d %H:%M UTC"), "window_hours": WINDOW_HOURS,
           "feeds_ok": ok, "feeds_failed": failed, "groups": groups, "topics": topics}
    (ROOT / "data/candidates.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Итого заголовков: {total}, лент ок: {ok}, с ошибкой: {len(failed)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
