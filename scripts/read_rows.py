#!/usr/bin/env python3
"""Ссылки, описания и тексты статей по id строк для субагента темы (облачная задача, prompts/topic_agent.md).

Запуск: python3 scripts/read_rows.py <тема> <id> [<id> ...] [--minor <id> ...]
  id до --minor: основные новости, текст статьи целиком;
  id после --minor: мелкие, только начало текста (MINOR_CHARS знаков).
Для каждой строки печатает издание, ССЫЛКУ (её и ставить в sources), дату, заголовок, полное описание
и текст из data/articles/<id>.txt (или «текста нет»).

Зачем: краткий вид темы /tmp/topics/<тема>.txt без ссылок и ключей JSON вдвое меньше по токенам;
ссылки нужны только для выбранных строк, и они приходят вместе с текстами, без лишнего вызова.
Вывод ограничен OUTPUT_BUDGET знаков (вывод команды длиннее ~30 тыс. знаков обрезается): если всё не
поместилось, в конце напечатана готовая команда для оставшихся id.

Строки берутся из /tmp/topics/<тема>.json, при его отсутствии из data/candidates.json.
Только стандартная библиотека; ничего не пишет.
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOPICS = Path(os.environ.get("TOPICS_DIR") or "/tmp/topics")  # TOPICS_DIR: для проверки на ПК
MINOR_CHARS = 3500
OUTPUT_BUDGET = 26000


def load_rows(tid):
    rows = {}
    try:
        t = json.loads((TOPICS / f"{tid}.json").read_text(encoding="utf-8"))
        for r in t.get("rows") or []:
            rows.setdefault(r.get("id"), r)
    except Exception:
        pass
    if not rows:  # запасной путь: весь candidates.json
        try:
            c = json.loads((ROOT / "data" / "candidates.json").read_text(encoding="utf-8"))
            for v in (c.get("topics") or {}).values():
                for r in v:
                    rows.setdefault(r.get("id"), r)
        except Exception:
            pass
    return rows


def block(r, rid, minor):
    head = [f"=== {rid} | {r.get('outlet')} | {r.get('published')} UTC" + (" | roundup" if r.get("roundup") else "")
            + (" | prev" if r.get("prev") else ""),
            f"link: {r.get('link')}",
            f"title: {r.get('title')}"]
    if r.get("summary"):
        head.append(f"summary: {r['summary']}")
    p = ROOT / "data" / "articles" / f"{rid}.txt"
    try:
        text = p.read_text(encoding="utf-8")
    except Exception:
        text = ""
    if not text:
        head.append("(текста статьи нет: опирайся только на заголовок и описание)")
        return "\n".join(head)
    if minor and len(text) > MINOR_CHARS:
        text = text[:MINOR_CHARS].rsplit(" ", 1)[0] + " […]"
    return "\n".join(head + ["text:", text])


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    tid, args = sys.argv[1], sys.argv[2:]
    rows = load_rows(tid)
    todo, minor = [], False
    for a in args:
        if a == "--minor":
            minor = True
            continue
        for rid in a.replace(",", " ").split():
            todo.append((rid.strip(), minor))
    out, used, rest = [], 0, []
    for n, (rid, m) in enumerate(todo):
        r = rows.get(rid)
        if r is None:
            piece = f"=== {rid}: такой строки нет в /tmp/topics/{tid}.json (проверь id по краткому виду)"
        else:
            piece = block(r, rid, m)
        if out and used + len(piece) > OUTPUT_BUDGET:
            rest = todo[n:]
            break
        out.append(piece)
        used += len(piece)
    print("\n\n".join(out))
    if rest:
        mains = [i for i, m in rest if not m]
        minors = [i for i, m in rest if m]
        cmd = f"python3 scripts/read_rows.py {tid} " + " ".join(mains) + (" --minor " + " ".join(minors) if minors else "")
        print(f"\n### НЕ ПОМЕСТИЛОСЬ ({len(rest)} строк). Продолжи одной командой: {cmd.strip()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
