#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from openpyxl import load_workbook


ROOT = Path(__file__).resolve().parents[1]


def clean(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def iso_date(value: object) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    text = clean(value)
    for pattern in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, pattern).date().isoformat()
        except ValueError:
            pass
    raise ValueError(f"Nieprawidłowa data: {text}")


def split_branch(value: object) -> tuple[str, str]:
    parts = [clean(part) for part in clean(value).split("|")]
    return parts[0], parts[1] if len(parts) > 1 else ""


# Nauczanie indywidualne dotyczy jednego ucznia z imienia i nazwiska, więc nie
# trafia na żadną ze stron. Eksport oznacza je przedrostkiem IN/IND.
INDIVIDUAL_PATTERN = re.compile(r"^\s*IND?\b", re.IGNORECASE)


def is_individual(*values: object) -> bool:
    return any(INDIVIDUAL_PATTERN.match(clean(value)) for value in values)


def period_number(value: object) -> int:
    match = re.match(r"\s*(\d+)", clean(value))
    if not match:
        raise ValueError(f"Nieprawidłowy numer lekcji: {value}")
    return int(match.group(1))


def descriptor(value: object) -> dict[str, object]:
    text = clean(value)
    match = re.match(
        r"(\d{2}\.\d{2}\.\d{4}),\s*(\d+),\s*[^,]+,\s*sala:\s*(.+)$",
        text,
        flags=re.I,
    )
    if not match:
        raise ValueError(f"Nieprawidłowy opis przeniesienia: {text}")
    return {
        "date": iso_date(match.group(1)),
        "period": int(match.group(2)),
        "room": clean(match.group(3)),
    }


def sheet_rows(path: Path, sheet_name: str) -> list[dict[str, object]]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    if sheet_name not in workbook.sheetnames:
        # Pusty eksport z dziennika: zamiast arkusza zmian tylko „Opis parametrów”
        # z tekstem „Brak informacji o przeniesieniach” (albo „…o zastępstwach”).
        description = " ".join(
            str(v) for row in workbook["Opis parametrów"].iter_rows(values_only=True) for v in row if v
        ) if "Opis parametrów" in workbook.sheetnames else ""
        if "Brak informacji o" in description:
            return []
        raise ValueError(f"Brak arkusza '{sheet_name}' w {path.name}")
    values = workbook[sheet_name].iter_rows(values_only=True)
    headers = [clean(value) for value in next(values)]
    return [dict(zip(headers, row)) for row in values if any(value not in (None, "") for value in row)]


def build_changes(substitutions_path: Path, transfers_path: Path, plan_xml: Path | None = None) -> dict[str, object]:
    # Tytuły nie są częścią nazwiska: plan pisze "ks. Paweł Stypa", eksport "Stypa Paweł".
    person_titles = {"ks", "ksiadz", "dr", "mgr", "inz", "prof", "hab"}
    def person_key(value):
        text = unicodedata.normalize("NFKD", clean(value)).casefold().replace("ł", "l")
        text = "".join(c for c in text if not unicodedata.combining(c))
        return " ".join(sorted(t for t in re.findall(r"[a-z0-9]+", text) if t not in person_titles))

    plan = ET.parse(plan_xml or ROOT.parent / "zastepstwa-main" / "dyzury-2026-09-07-korekta.xml")
    teacher_codes = {person_key(t.get("name")): t.get("short") for t in plan.findall("./teachers/teacher")}

    # Dopasowanie przybliżone, gdy dokładny klucz nie istnieje — ta sama reguła co
    # guessPerson w zastepstwa/schedule-changes.js: podwójne nazwisko (wystarczy
    # jeden człon) albo literówka; plan podaje „Imię Nazwisko”, samo imię nie wystarcza.
    def person_tokens(value):
        text = unicodedata.normalize("NFKD", re.sub(r"\[[^\]]*\]", "", clean(value))).casefold().replace("ł", "l")
        text = "".join(c for c in text if not unicodedata.combining(c))
        return [t for t in re.findall(r"[a-z0-9]+", text) if t not in person_titles]

    def edit_distance(a, b):
        row = list(range(len(b) + 1))
        for i in range(1, len(a) + 1):
            previous, row[0] = row[0], i
            for j in range(1, len(b) + 1):
                current = row[j]
                row[j] = min(row[j] + 1, row[j - 1] + 1, previous + (a[i - 1] != b[j - 1]))
                previous = current
        return row[len(b)]

    def close(a, b):
        shorter, distance = min(len(a), len(b)), edit_distance(a, b)
        return a == b or (shorter >= 4 and distance <= 1) or (shorter >= 7 and distance <= 2)

    plan_people = [(person_tokens(t.get("name")), t.get("short")) for t in plan.findall("./teachers/teacher")]
    def guess_code(raw):
        if not clean(raw) or re.match(r"(uczniowie|zastępstwo|okienko|bez |zajęcia|-)", clean(raw), re.I):
            return None
        query, best, best_score = person_tokens(raw), None, 0.0
        for tokens, short in plan_people:
            if not tokens:
                continue
            first, rest = tokens[0], tokens[1:]
            last = rest or [first]
            score = 0.0
            for token in query:
                if token in last:
                    score += 1
                elif any(close(token, part) for part in last):
                    score += 0.7
                elif rest and close(token, first):
                    score += 0.5
                else:
                    score -= 0.5
            if score >= 1 and score > best_score:
                best, best_score = short, score
        return best

    def teacher_code(raw):
        return teacher_codes.get(person_key(raw)) or guess_code(raw)

    # Arkusz podaje oddział raz nazwą, raz skrótem (3K wobec 3KS w planie).
    classes = {n.get("id"): {n.get("name"), n.get("short")} for n in plan.findall("./classes/class")}
    groups = {n.get("id"): n.get("name") for n in plan.findall("./groups/group")}
    teachers = {n.get("id"): n.get("short") for n in plan.findall("./teachers/teacher")}
    lessons = {n.get("id"): n for n in plan.findall("./lessons/lesson")}
    def slot_lessons(date, period, class_name):
        """Lekcje oddziału w planie bazowym w danym dniu i na danej lekcji."""
        day = datetime.strptime(date, "%Y-%m-%d").weekday()
        found = []
        for card in plan.findall("./cards/card"):
            lesson = lessons[card.get("lessonid")]
            if int(card.get("period")) != period or card.get("days", "00000")[day:day+1] != "1":
                continue
            if not any(class_name in classes.get(i, ()) for i in lesson.get("classids", "").split(",")):
                continue
            found.append((
                [teachers.get(i) for i in lesson.get("teacherids", "").split(",") if teachers.get(i)],
                [groups[i] for i in lesson.get("groupids", "").split(",") if i in groups],
            ))
        return found

    def locate(row, date, period, class_name, group_name, by_group=False):
        """(skrót nauczyciela, grupy z planu, wolna godzina) dla wpisu z arkusza.

        Zwykle lekcję wskazuje nauczyciel z arkusza. Przy przeniesieniu (by_group)
        prowadzi ją czasem ktoś spoza planu — zastępca przenosi lekcję, którą
        przejął; jeśli oddział ma o tej porze dokładnie jedną lekcję tej grupy,
        bierzemy ją z planu. Gdy oddział
        nie ma wtedy żadnej lekcji, kratka jest pusta i tam trafia wpis.
        """
        code = teacher_code(row.get("Nauczyciel/wakat"))
        at_slot = slot_lessons(date, period, class_name)
        mine = sorted({g for shorts, names in at_slot if code and code in shorts for g in names})
        if mine:
            return code or "", mine, False
        if not at_slot:
            return code or "", [], True
        wanted = group_name.casefold()
        fitting = [
            (shorts, names) for shorts, names in at_slot
            if not wanted or any(n.casefold() in (wanted, "cała klasa") for n in names)
        ]
        # Grupa z arkusza nazwana inaczej niż w planie (t.usfryz wobec tech.fryz.),
        # a oddział ma o tej porze tylko jedną lekcję — to ona jest przenoszona.
        if by_group and not fitting and len(at_slot) == 1:
            fitting = at_slot
        if by_group and len(fitting) == 1 and fitting[0][0]:
            shorts, names = fitting[0]
            print(f"Lekcja wskazana przez grupę, nie nauczyciela: {class_name}|{group_name} ({date}, lekcja {period}) -> {shorts[0]}")
            return shorts[0], sorted(names), False
        if not code:
            print(f"Brak prowadzącego w planie, wpis wymaga weryfikacji: {row.get('Nauczyciel/wakat')}")
        return code or "", [], False

    def align_group(group_name, groups_at_slot, row, date, period, class_name):
        """Nazwa grupy z arkusza bywa inna niż w planie (t.usfryz wobec tech.fryz.).

        Oddział, dzień, lekcja i nauczyciel wskazały już konkretną lekcję planu.
        Jeśli prowadzi ona dokładnie jedną grupę, bierzemy jej nazwę z planu —
        bez tego student-changes.js nie znajdzie komórki i wpis wyląduje przy
        nagłówku tabeli zamiast w kratce.
        """
        if not group_name or not groups_at_slot:
            return group_name
        if any(g.casefold() in (group_name.casefold(), "cała klasa") for g in groups_at_slot):
            return group_name
        if len(groups_at_slot) == 1:
            print(f"Grupa nazwana inaczej niż w planie: {class_name}|{group_name} -> {groups_at_slot[0]} ({date}, lekcja {period})")
            return groups_at_slot[0]
        print(f"Grupa spoza planu, wpis wymaga weryfikacji: {class_name}|{group_name} ({date}, lekcja {period}), plan podaje {groups_at_slot}")
        return group_name

    def with_merge_note(message, row):
        """Uwagi nie trafiają do planu uczniowskiego — bywają tam nazwiska.
        Jedyny wyjątek to stała fraza "złączenie grup": mówi uczniom, że idą
        do innej grupy, i nie niesie żadnych danych osobowych."""
        if "złączenie grup" in clean(row.get("Uwagi")).casefold() and "złączenie grup" not in message.casefold():
            return f"{message} · złączenie grup"
        return message

    substitutions = []
    for row in sheet_rows(substitutions_path, "Oddziały"):
        class_name, group_name = split_branch(row.get("Oddział"))
        if is_individual(class_name, group_name):
            continue
        raw_substitute = clean(row.get("Zastępca"))
        # Zastępca jeszcze nieprzypisany („Zastępstwo” bez nazwiska albo pusto) —
        # nie publikujemy, dopóki dziennik nie poda, kto przejmie lekcję.
        if not raw_substitute or raw_substitute.casefold() == "zastępstwo":
            continue
        is_message = raw_substitute.casefold().startswith("uczniowie ") or "złączenie grup" in raw_substitute.casefold()
        date, period = iso_date(row.get("Dzień")), period_number(row.get("Lekcja"))
        teacher, slot_groups, free = locate(row, date, period, class_name, group_name)
        substitutions.append({
            "date": date,
            "period": period,
            "className": class_name,
            "groupName": align_group(group_name, slot_groups, row, date, period, class_name),
            "sourceTeacher": teacher,
            "sourceGroups": slot_groups,
            **({"freeSlot": True} if free else {}),
            "type": "message" if is_message else "substitution",
            "subject": clean(row.get("Przedmiot")) if not is_message else "",
            "message": with_merge_note(raw_substitute, row),
            "room": "" if is_message else clean(row.get("Sala")),
        })

    transfers = []
    for row in sheet_rows(transfers_path, "Oddziały"):
        source = descriptor(row.get("Przeniesiono z"))
        target = descriptor(row.get("Przeniesiono na"))
        class_name, group_name = split_branch(row.get("Oddział"))
        if is_individual(class_name, group_name):
            continue
        teacher, slot_groups, free = locate(row, source["date"], source["period"], class_name, group_name, by_group=True)
        transfers.append({
            "date": source["date"],
            "period": source["period"],
            "className": class_name,
            "groupName": align_group(group_name, slot_groups, row, source["date"], source["period"], class_name),
            "sourceTeacher": teacher,
            "sourceGroups": slot_groups,
            **({"freeSlot": True} if free else {}),
            "type": "room" if source["date"] == target["date"] and source["period"] == target["period"] else "transfer",
            "toDate": target["date"],
            "toPeriod": target["period"],
            "subject": clean(row.get("Przedmiot")),
            "teacher": clean(row.get("Nauczyciel/wakat")),
            "fromRoom": source["room"],
            "toRoom": target["room"],
        })

    # Zastępstwo na lekcji, na którą dziennik przeniósł lekcję tej samej grupy,
    # to ta sama przeniesiona lekcja — pokazuje ją już wpis przeniesienia.
    targets = {(t["toDate"], t["toPeriod"], t["className"]) for t in transfers if t["type"] == "transfer"}
    substitutions = [
        s for s in substitutions
        if not (s["type"] == "substitution" and not s["sourceGroups"]
                and (s["date"], s["period"], s["className"]) in targets)
    ]
    payload = {"substitutions": substitutions, "transfers": transfers}
    forbidden = {"payment", "reason", "note", "absent", "uwagi", "płat", "plat"}
    serialized_keys = " ".join(
        key.casefold()
        for collection in payload.values()
        for item in collection
        for key in item
    )
    if any(term in serialized_keys for term in forbidden):
        raise ValueError("W danych uczniowskich wykryto niedozwolone pole.")
    description = load_workbook(substitutions_path, read_only=True, data_only=True)
    dates = re.findall(r"\d{2}\.\d{2}\.\d{4}", " ".join(str(v or "") for row in description["Opis parametrów"].values for v in row))
    if len(dates) != 2:
        raise ValueError("Nie można odczytać zakresu dat paczki")
    payload["validFrom"], payload["validTo"] = map(iso_date, dates)
    return payload


def limit_to_plan(payload: dict, plan_from: str) -> dict:
    """Zostawia zmiany od początku obowiązywania aktualnego planu.

    Eksport bywa szerszy (np. od 01.09), a plan uczniowski pokazuje tylko
    aktualny plan bazowy — wcześniejszych dni nie da się na nim poprawnie
    oznaczyć (inne oddziały, inny układ lekcji)."""
    payload["substitutions"] = [x for x in payload["substitutions"] if x["date"] >= plan_from]
    payload["transfers"] = [
        x for x in payload["transfers"] if max(x["date"], x.get("toDate") or x["date"]) >= plan_from
    ]
    payload["validFrom"] = max(payload["validFrom"], plan_from)
    if payload["validFrom"] > payload["validTo"]:
        raise ValueError(f"Paczka kończy się ({payload['validTo']}) przed początkiem planu ({plan_from})")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Buduje bezpieczną nakładkę zmian dla planu uczniowskiego.")
    parser.add_argument("substitutions", type=Path)
    parser.add_argument("transfers", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / "student-changes.json")
    parser.add_argument("--plan-xml", type=Path, help="XML aktualnego planu do identyfikacji nauczycieli i grup")
    parser.add_argument("--plan-from", help="RRRR-MM-DD: pomiń zmiany sprzed początku obowiązywania aktualnego planu")
    args = parser.parse_args()

    payload = build_changes(args.substitutions.resolve(), args.transfers.resolve(), args.plan_xml)
    if args.plan_from:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.plan_from):
            parser.error("--plan-from musi mieć postać RRRR-MM-DD")
        payload = limit_to_plan(payload, args.plan_from)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Zapisano {args.output}: {len(payload['substitutions'])} zastępstw, {len(payload['transfers'])} zmian sali")


if __name__ == "__main__":
    main()
