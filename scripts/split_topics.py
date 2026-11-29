#!/usr/bin/env python3
"""Режет data/candidates.json на файлы по темам: <out>/<тема>.json.

Зачем: облачная задача отдаёт каждую тему отдельному субагенту, и раньше каждый
читал ВЕСЬ candidates.json (~100 тыс. токенов). Теперь он читает только свой файл:
строки темы + строки других тем, входящие в те же группы события (нужны для подсчёта
независимых изданий). Содержание строк не сокращается (title, summary, link, id,
has_text, group остаются как есть); убрано только поле image, которое задача не использует.
Рядом пишется краткий вид <out>/<тема>.txt (его и читает субагент): строка на заголовок без ключей JSON
и без ссылки, начало текста 140 знаков у строк с полным текстом, в шапке заголовки этой темы во вчерашнем
дайджесте и состав групп. Ссылки и тексты выбранных строк печатает scripts/read_rows.py. JSON остаётся
для check_part.py, read_rows.py и запасного пути.

Запуск: python3 scripts/split_topics.py [папка_вывода]   (по умолчанию /tmp/topics)
Только стандартная библиотека. Данные в data/ не меняются.
"""
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "data" / "candidates.json"
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/topics")
PREV = Path(os.environ.get("PREV_DIGEST") or ROOT / "data" / "digest.json")  # прошлый дайджест (см. prev_links)
DROP = {"image"}


def slim(row, own_topic=None):
    r = {k: v for k, v in row.items() if k not in DROP}
    if own_topic:
        r["topic_of_row"] = own_topic  # строка из другой темы, взята из-за общей группы
    return r


def prev_links():
    """Ссылки прошлого дайджеста. Задача запускается до записи нового, поэтому data/digest.json в клоне —
    это последний опубликованный (обычно вчерашний) дайджест; git-история не нужна (клон бывает --depth 1).
    Если файл уже сегодняшний (повторный запуск в тот же день) или демо, пометок нет: иначе задача
    отбросила бы собственные новости."""
    try:
        d = json.loads(PREV.read_text(encoding="utf-8"))
    except Exception:
        return None, set(), {}
    try:
        from zoneinfo import ZoneInfo
        today = datetime.now(ZoneInfo("Europe/Warsaw")).strftime("%Y-%m-%d")
    except Exception:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if d.get("demo") or not d.get("date") or d["date"] >= today:
        return None, set(), {}
    titles = {}  # тема -> заголовки прошлого дайджеста (повтор события под новой ссылкой пометка prev не ловит)
    for t in d.get("topics", []):
        titles[t.get("id")] = [i.get("title", "") for i in t.get("items", []) if i.get("title")]
    return d["date"], {s.get("url") for t in d.get("topics", []) for i in t.get("items", [])
                       for s in i.get("sources") or [] if isinstance(s, dict)}, titles


SUMMARY_SHORT = 140  # в кратком виде: начало текста строки, у которой есть полный текст (его читают через read_rows.py)


def short(text, limit):
    text = text or ""
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def view_line(r):
    """Строка краткого вида /tmp/topics/<id>.txt: без ключей JSON и без ссылки (ссылку печатает read_rows.py)."""
    flags = ["текст" if r.get("has_text") else "без текста"]
    for key, word in (("group", None), ("prev", "prev"), ("roundup", "roundup")):
        if r.get(key):
            flags.append(r[key] if word is None else word)
    if r.get("topic_of_row"):
        flags.append("из " + r["topic_of_row"])
    summ = r.get("summary") or ""
    if r.get("has_text"):
        summ = short(summ, SUMMARY_SHORT)
    return f"{r.get('id')} | {r.get('outlet')} | {(r.get('published') or '')[5:]} | {' '.join(flags)} | {r.get('title')} | {summ}"


def write_view(path, tid, meta, rows, prev_titles):
    """Краткий вид темы для чтения субагентом: вдвое меньше токенов, чем JSON (на сырье 22-29 ноября 31-45 тыс.
    против 62-89 тыс. в день, politics 12 тыс. против 25 тыс.). JSON рядом остаётся для check_part.py и запасного пути."""
    head = [
        f"# Тема {tid}: строк темы {meta['rows_own']}, из других тем {meta['rows_from_other_topics']}, сырьё {meta['generated_at']}.",
        "# Формат: id | издание | дата UTC | пометки (текст/без текста, группа gN, prev, roundup, из <тема>) | заголовок | начало текста.",
        f"# Ссылки, полные описания и тексты статей: python3 scripts/read_rows.py {tid} <id> ... --minor <id> ...",
    ]
    if prev_titles:
        head.append(f"# Вчера ({meta['prev_digest_date']}) в этой теме уже были (то же событие под новой ссылкой бери, "
                    "только если есть новый факт): " + "; ".join(prev_titles))
    for g in meta.get("groups") or []:
        head.append(f"# {g.get('id')}: {', '.join(g.get('outlets') or [])}")
    path.write_text("\n".join(head + [view_line(r) for r in rows]) + "\n", encoding="utf-8")


def main():
    data = json.loads(SRC.read_text(encoding="utf-8"))
    topics = data.get("topics", {})
    OUT.mkdir(parents=True, exist_ok=True)
    for old in list(OUT.glob("*.json")) + list(OUT.glob("*.txt")):
        old.unlink()
    prev_date, prev, prev_titles = prev_links()
    marked = 0
    for rows in topics.values():
        for r in rows:
            if r.get("link") in prev:  # ссылка уже была источником в прошлом дайджесте
                r["prev"] = True
                marked += 1

    by_group = {}
    for tid, rows in topics.items():
        for r in rows:
            g = r.get("group")
            if g:
                by_group.setdefault(g, []).append((tid, r))

    total_rows = sum(len(v) for v in topics.values())
    with_text = sum(1 for v in topics.values() for r in v if r.get("has_text"))
    for tid, rows in topics.items():
        own_ids = {r.get("id") for r in rows}
        groups = {r["group"] for r in rows if r.get("group")}
        extra = []
        for g in sorted(groups):
            for t2, r2 in by_group.get(g, []):
                if t2 != tid and r2.get("id") not in own_ids:
                    extra.append(slim(r2, t2))
        meta = {
            "topic": tid,
            "generated_at": data.get("generated_at"),
            "rows_own": len(rows),
            "rows_from_other_topics": len(extra),
            "prev_digest_date": prev_date,
            "groups": [g for g in data.get("groups", []) if g.get("id") in groups],
            "prev_titles": prev_titles.get(tid, []),
        }
        lines = ['{"meta": ' + json.dumps(meta, ensure_ascii=False) + ',']
        lines.append(' "rows": [')
        all_rows = [slim(r) for r in rows] + extra
        for i, r in enumerate(all_rows):
            lines.append("  " + json.dumps(r, ensure_ascii=False) + ("," if i < len(all_rows) - 1 else ""))
        lines.append(" ]}")
        (OUT / f"{tid}.json").write_text("\n".join(lines) + "\n", encoding="utf-8")
        write_view(OUT / f"{tid}.txt", tid, meta, all_rows, prev_titles.get(tid, []))

    print(f"split_topics: generated_at={data.get('generated_at')} feeds_ok={data.get('feeds_ok')} "
          f"feeds_failed={len(data.get('feeds_failed') or [])} rows={total_rows} has_text={with_text}")
    print(f"  прошлый дайджест {prev_date or 'не найден или сегодняшний'}: строк с prev=true {marked}")
    for tid, rows in topics.items():
        size = (OUT / f"{tid}.json").stat().st_size // 1024
        vsize = (OUT / f"{tid}.txt").stat().st_size // 1024
        print(f"  {tid}: {len(rows)} строк, файл {size} КБ, краткий вид {vsize} КБ")
    if total_rows and not with_text:
        print("ПРЕДУПРЕЖДЕНИЕ: у всех строк has_text=false, сырьё, вероятно, устарело")


if __name__ == "__main__":
    main()
