"""Extract explicit facts for ordinary weekly schedules from contract clauses."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .models import ContractChunk

HOUR_WORDS = {
    "один": 1,
    "два": 2,
    "три": 3,
    "четыре": 4,
    "пять": 5,
    "шесть": 6,
    "семь": 7,
    "восемь": 8,
    "девять": 9,
    "десять": 10,
    "одиннадцать": 11,
    "двенадцать": 12,
    "полтора": 1.5,
    "полчаса": 0.5,
}
MINUTE_WORDS = {
    "пятнадцать": 15,
    "двадцать": 20,
    "тридцать": 30,
    "сорок": 40,
    "пятьдесят": 50,
}
WORD_NUMBER = "|".join(HOUR_WORDS | MINUTE_WORDS)
DURATION = re.compile(
    rf"(?<![\d,.])(?P<number>\d{{1,3}}|{WORD_NUMBER})\s+(?P<unit>час\w*|минут\w*)",
    re.IGNORECASE,
)
CLOCK = r"(?:[01]?\d|2[0-3]):[0-5]\d"
CLOCK_RANGE = re.compile(rf"\bс\s+({CLOCK})\s*(?:до|[–—-])\s*({CLOCK})(?!\d)", re.I)
CLAUSE_NUMBER = re.compile(r"^\s*\d+(?:\.\d+)+[.)]?\s*")
SENTENCE = re.compile(r"(?<=[.!?;])\s+|\n+")
DAY_STEMS = ("понедельник", "вторник", "сред", "четверг", "пятниц", "суббот", "воскресень")
DAY = r"(?:" + "|".join(DAY_STEMS) + r")\w*"
DAY_RANGE = re.compile(rf"\bс\s+(?P<start>{DAY})\s+по\s+(?P<end>{DAY})", re.I)
SINGLE_DAY = re.compile(rf"\b(?:в|каждую|каждый|каждое)\s+(?P<day>{DAY})", re.I)
WEEKDAYS = re.compile(r"пятидневн|\bпо\s+будням\b|\bв\s+будни\b|\bпять\s+рабочих\s+дней\b", re.I)
SIX_DAYS = re.compile(r"шестидневн|\bшесть\s+рабочих\s+дней\b", re.I)
WORK = re.compile(r"(?:работ(?:а|ает|ник|оч)|будн|занят|смен|график|режим|трудит)", re.I)
REST = re.compile(r"\b(?:выходн\w*|отдыхает|не\s+работает)\b", re.I)
BREAK = re.compile(r"\bперерыв\w*|\bна\s+обед\b|\bполчаса\s+отдыха\b", re.I)
NO_BREAK = re.compile(r"\bне\s+предоставля\w*|\bбез\s+перерыв\w*", re.I)
NON_WEEKLY_SCHEDULE = re.compile(
    r"суммированн\w*\s+уч[её]т|скользящ\w*\s+график|вахтов\w*\s+метод|"
    r"\b(?:2|два)\s+через\s+(?:2|два)\b",
    re.I,
)
MEAL_BREAK_EXCEPTIONS = re.compile(
    r"перерыв\w*[^.;]{0,35}невозмож|"
    r"отдых\w*\s+и\s+при[её]м\w*\s+пищ\w*\s+в\s+рабочее\s+время",
    re.I,
)
UNCERTAIN = re.compile(r"\b(?:если|либо|или|иногда|возможн\w*|при\s+необходимости)\b", re.I)
NEGATED_HOURS = re.compile(r"\bне\s+(?:превыш|составля|долж)|\b(?:до|не\s+более)\s+\d+\s+час", re.I)
BREAK_IN_WORK = re.compile(r"(?<!не )\bвключа\w*\s+в\s+рабочее\s+время", re.I)
NET_WORK = re.compile(r"\b(?:чистого\s+рабочего\s+времени|отрабатыва\w*|занят|трудится)\b", re.I)
BARE_DURATION = re.compile(rf"\b(?:{WORD_NUMBER}|\d{{1,2}})\s*час\w*\b", re.I)
COMPOUND_SHIFT = re.compile(
    r"\b(двух|тр[её]х|четыр[её]х|пяти|шести|семи|восьми|девяти|десяти)часов\w+", re.I
)
COMPOUND_HOURS = dict(
    zip(
        ("двух", "трех", "четырех", "пяти", "шести", "семи", "восьми", "девяти", "десяти"),
        range(2, 11),
        strict=True,
    )
)


@dataclass(frozen=True)
class ScheduleValue:
    chunk: ContractChunk
    quote: str
    minutes: int
    interval: tuple[int, int] | None = None


@dataclass(frozen=True)
class ScheduleFacts:
    weekly_work: ScheduleValue | None = None
    shortest_shift: int | None = None
    meal_break: ScheduleValue | None = None
    work_chunks: frozenset[str] = frozenset()
    break_chunks: frozenset[str] = frozenset()


def _time(value: str) -> int:
    hour, minute = map(int, value.split(":"))
    return 60 * hour + minute


def _duration(text: str) -> int | None:
    matches = list(DURATION.finditer(text))
    if not matches:
        return 30 if re.search(r"\bполчаса\b", text, re.I) else None
    if len(matches) > 2 or (
        len(matches) == 2
        and not (
            matches[0]["unit"].lower().startswith("час")
            and matches[1]["unit"].lower().startswith("минут")
            and not text[matches[0].end() : matches[1].start()].strip()
        )
    ):
        return None
    if re.search(r"\bминут\w*\b", text, re.I) and not any(
        match["unit"].lower().startswith("минут") for match in matches
    ):
        return None
    minutes = 0
    for match in matches:
        raw = match["number"].lower()
        is_hour = match["unit"].lower().startswith("час")
        words = HOUR_WORDS if is_hour else HOUR_WORDS | MINUTE_WORDS
        number = int(raw) if raw.isdecimal() else words.get(raw)
        if number is None:
            return None
        minutes += int(number * (60 if is_hour else 1))
    return minutes


def _sentences(chunk: ContractChunk) -> list[str]:
    return SENTENCE.split(CLAUSE_NUMBER.sub("", chunk.text).strip())


def _breaks(chunks: list[ContractChunk]) -> list[ScheduleValue]:
    values = []
    for chunk in chunks:
        for sentence in _sentences(chunk):
            marker = BREAK.search(sentence)
            if marker is None or UNCERTAIN.search(sentence) or BREAK_IN_WORK.search(sentence):
                continue
            if re.search(r"между\s+смен|междусмен|технологическ|обогрев", sentence, re.I):
                continue
            relevant = sentence[marker.start() :]
            clock = CLOCK_RANGE.search(relevant)
            interval = None
            if NO_BREAK.search(relevant):
                minutes = 0
            elif clock:
                interval = (_time(clock[1]), _time(clock[2]))
                minutes = interval[1] - interval[0]
                if minutes <= 0:
                    continue
            elif re.search(r"\bне\s+(?:более|менее)|\bдо\s+\d+\s+минут", relevant, re.I):
                continue
            else:
                minutes = _duration(relevant)
            if minutes is not None:
                values.append(ScheduleValue(chunk, sentence, minutes, interval))
    return values


def _day_index(raw: str) -> int:
    return next(index for index, stem in enumerate(DAY_STEMS) if raw.lower().startswith(stem))


def _days(text: str) -> set[int]:
    if match := DAY_RANGE.search(text):
        first, last = _day_index(match["start"]), _day_index(match["end"])
        if first <= last:
            return set(range(first, last + 1))
        return set()
    if WEEKDAYS.search(text):
        return set(range(5))
    if SIX_DAYS.search(text):
        return set(range(6))
    return set()


def _separate_day_durations(text: str, days: set[int]) -> dict[int, int]:
    """Read grouped explicit work durations such as weekday hours plus a Saturday shift."""
    first = DAY_RANGE.search(text)
    if first is None:
        return {}
    rest = text[first.end() :]
    labels = list(SINGLE_DAY.finditer(rest))
    base = rest[: labels[0].start()] if labels else rest
    before_break = BREAK.split(base, maxsplit=1)[0]
    if not NET_WORK.search(before_break) or NEGATED_HOURS.search(before_break):
        return {}
    if not BARE_DURATION.search(before_break) or CLOCK_RANGE.search(before_break):
        return {}
    base_minutes = _duration(before_break)
    if not base_minutes:
        return {}
    values = dict.fromkeys(days, base_minutes)
    for index, label in enumerate(labels):
        day = _day_index(label["day"])
        tail = rest[label.end() : labels[index + 1].start() if index + 1 < len(labels) else None]
        tail = BREAK.split(tail, maxsplit=1)[0].split(".", 1)[0]
        if NEGATED_HOURS.search(tail) or UNCERTAIN.search(tail):
            return {}
        minutes = _duration(tail)
        if minutes is None and (size := COMPOUND_SHIFT.search(tail)):
            minutes = COMPOUND_HOURS[size[1].lower().replace("ё", "е")] * 60
        if minutes:
            if day in values and values[day] != minutes:
                return {}
            values[day] = minutes
    return values if set(values) - days else {}


def extract_schedule_facts(chunks: list[ContractChunk]) -> ScheduleFacts:
    text = "\n".join(chunk.text for chunk in chunks)
    if NON_WEEKLY_SCHEDULE.search(text):
        return ScheduleFacts()

    breaks = [] if MEAL_BREAK_EXCEPTIONS.search(text) else _breaks(chunks)
    # Two distinct durations can refer to two pauses or alternative schedules.
    # Treat both cases as unresolved instead of silently treating them as one pause.
    durations = {item.minutes for item in breaks}
    intervals = {item.interval for item in breaks if item.interval}
    meal_break = breaks[-1] if len(durations) == 1 and len(intervals) <= 1 else None
    break_interval = next(iter(intervals), None)
    weekly = []
    shift_lengths = []
    work_chunks: set[str] = set()

    for chunk in chunks:
        parts = _sentences(chunk)
        work_text = " ".join(
            sentence[: marker.start()] if (marker := BREAK.search(sentence)) else sentence
            for sentence in parts
        )
        if not WORK.search(work_text) or UNCERTAIN.search(work_text):
            continue
        days = _days(work_text)
        if days and (values := _separate_day_durations(work_text, days)):
            if len(values) == 7 or any(value > 24 * 60 for value in values.values()):
                continue
            quote = CLAUSE_NUMBER.sub("", chunk.text).strip()
            weekly.append(ScheduleValue(chunk, quote, sum(values.values())))
            work_chunks.add(chunk.chunk_id)
            shift_lengths.append(min(values.values()))
            continue

        clocks = list(CLOCK_RANGE.finditer(work_text))
        if len(clocks) != 1 or not days:
            continue
        start, end = map(_time, clocks[0].groups())
        if end <= start:
            continue
        work_chunks.add(chunk.chunk_id)
        if meal_break is None:
            continue
        if break_interval and not (start <= break_interval[0] < break_interval[1] <= end):
            continue
        net = end - start - meal_break.minutes
        if net <= 0:
            continue
        shift_lengths.append(net)
        quote = CLAUSE_NUMBER.sub("", chunk.text).strip()
        weekly.append(ScheduleValue(chunk, quote, len(days) * net))

    return ScheduleFacts(
        weekly_work=weekly[0] if len(weekly) == 1 else None,
        shortest_shift=min(shift_lengths) if shift_lengths else None,
        meal_break=meal_break,
        work_chunks=frozenset(work_chunks),
        break_chunks=frozenset(item.chunk.chunk_id for item in breaks)
        if meal_break
        else frozenset(),
    )
