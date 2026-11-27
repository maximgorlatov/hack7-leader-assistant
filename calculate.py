"""Rebuild the submission workbook without reading settings or calling model providers."""
from __future__ import annotations

import argparse
from copy import copy
from dataclasses import asdict, replace
from datetime import date
import json
from math import ceil
from pathlib import Path
import re
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.hyperlink import Hyperlink
from openpyxl.workbook.properties import CalcProperties
from openpyxl.utils import get_column_letter

DATE = "27.11.2026"
RATE_DATE = "26.11.2026"
TEMPLATE_TITLE = "ИИкузница 2026 — калькулятор экономики решения"
DIGITS = "#,##0.00"
COST = "#,##0.0000"
SONNET = "Claude Sonnet 5"
GIGA = "GigaChat Lite"
SOURCES = {
    "cbr": "https://www.cbr.ru/currency_base/daily/?UniDbQuery.Posted=True&UniDbQuery.To=26.11.2026",
    "claude": "https://platform.claude.com/docs/en/about-claude/pricing#model-pricing",
    "giga": "https://developers.sber.ru/docs/ru/gigachat/tariffs/legal-tariffs",
    "deepgram": "https://deepgram.com/pricing#speech-to-text",
    "speech": "https://aistudio.yandex.ru/ru/docs/speechkit/pricing",
    "vat": "https://www.nalog.gov.ru/new2026/",
    "cloud": "https://cloud.ru/",
}
TIMECODE = re.compile(r"(?m)^(\d\d):(\d\d):(\d\d)[ \t]*\n")
REPLIES = 30
TARGET_SECONDS = 3600
DATE_SAMPLE = date(2026, 11, 27)
ACTIVITY = (
    ("Письмо", "Разбор одного письма с моделью", "email"),
    ("Протокол", "Один протокол встречи (60 мин)", "protocol"),
    ("План", "Один утренний план", "plan"),
    ("Реплика", "Одна реплика аватара (средний контекст)", "reply"),
    ("Аватар", "Одна встреча с аватаром (60 мин, с протоколом)", "meeting"),
)


class Capture:
    name = "capture"

    def __init__(self):
        self.requests = []

    def classify(self, request):
        from assistant.models import Action, Proposal
        self.requests.append(request)
        return Proposal(Action.ASK, "Офлайн-проверка маршрута к модели.")

def stat(values):
    values = sorted(values)
    return {
        "n": len(values),
        "min": values[0],
        "median": median(values),
        "p90": values[ceil(len(values) * .9) - 1],
        "max": values[-1],
    }


def transcript(path):
    text = path.read_text(encoding="utf-8")
    stamps = list(TIMECODE.finditer(text))
    turns = []
    for i, mark in enumerate(stamps):
        start = sum(int(part) * unit for part, unit in zip(mark.groups(), (3600, 60, 1)))
        end = stamps[i + 1].start() if i + 1 < len(stamps) else len(text)
        utterance = " ".join(text[mark.end():end].split())
        if utterance:
            turns.append((start, utterance))
    return turns


def measure(project, materials, count):
    sys.path.insert(0, str(project))
    from assistant import meeting_protocol
    from assistant.meeting_dialog import MAX_REPLY_WORDS, Dialog, _SCHEMA as DIALOG_SCHEMA
    from assistant.meeting_services import Segment
    from assistant.models import Organization, read_inbox
    from assistant.profile import load_profile
    from assistant.providers import TRIAGE_SCHEMA, TriageRequest, build_prompt
    from assistant.triage import Triage

    dataset = materials / "dataset"
    profile = replace(load_profile(project / "profiles" / "ivan_petrov.yaml"),
                      require_expense_confirmation=True)
    org = Organization.load(dataset / "org_structure.csv")
    emails = read_inbox(dataset / "inbox.csv")
    route_probe = Capture()
    triage = Triage(profile, org, route_probe)
    decisions = [triage.classify(email) for email in emails]
    mail_samples = []
    requests = [
        TriageRequest(email, profile, org.sender_role(email, profile.id), triage.routes, ())
        for email in emails
    ]
    schema_tokens = count(json.dumps(TRIAGE_SCHEMA, ensure_ascii=False))
    for request in requests:
        mail_samples.append((count(build_prompt(request, with_draft=True)) + schema_tokens,
                             count(build_prompt(request))))
    # Output examples encode the result shape from code. The texts set a budget, not a model result.
    reason = "Письмо требует решения руководителя по условиям запроса."
    draft = ("Добрый день! Получили ваш запрос и передали его на рассмотрение. "
             "Чтобы подготовить ответ, уточните, пожалуйста, объём работ и желаемый срок.")
    mail_output = dict(action="спросить_руководителя", reason=reason, route=None)
    mail_outputs = (count(json.dumps({**mail_output, "draft": draft}, ensure_ascii=False)),
                    count(json.dumps(mail_output, ensure_ascii=False)))

    meetings, dialogue, greetings = [], [], []
    paths = sorted((materials / "protocols").rglob("*-transcript.txt"))
    for path in paths:
        title = path.name.removesuffix("-transcript.txt")
        turns = transcript(path)
        duration = turns[-1][0]
        # Scale observed density to one hour. Preserve text and timestamps where available.
        scaled = [(offset + start, text) for offset in range(0, TARGET_SECONDS, duration)
                  for start, text in turns if offset + start < TARGET_SECONDS]
        segments = [Segment(None, start, scaled[i + 1][0] if i + 1 < len(scaled) else TARGET_SECONDS, text)
                    for i, (start, text) in enumerate(scaled)]
        payload = {
            "meeting": asdict(meeting_protocol.Meeting("p01", title, DATE_SAMPLE.isoformat())),
            "error": None,
            "ended_at": DATE_SAMPLE.isoformat() + "T11:00:00+03:00",
            "segments": meeting_protocol._numbered(segments),
        }
        with patch.object(meeting_protocol, "meeting_json") as protocol_call:
            meeting_protocol.draft_protocol(payload, settings={})
        system, prompt, schema = protocol_call.call_args.args
        protocol_in = sum(count(part) for part in (system, prompt, json.dumps(schema, ensure_ascii=False)))
        summary = path.with_name(title + "-Summary.txt").read_text(encoding="utf-8")
        meetings.append({
            "title": title, "duration_minutes": duration / 60,
            "raw_chars": sum(len(text) for _, text in turns),
            "raw_tokens": count("\n".join(text for _, text in turns)),
            "segments_60": len(segments), "protocol_in": protocol_in,
            "summary_chars": len(summary), "protocol_out": count(summary),
        })
        # Spread responses across the meeting. A subsequent real transcript fragment proxies the response.
        agendas = ["Что изменилось по поручению с прошлой встречи?",
                   "Кто отвечает за следующий шаг и какой срок согласован?"]
        dialog = Dialog(title, profile.name, DATE_SAMPLE, agendas)
        dialog_schema_tokens = count(json.dumps(DIALOG_SCHEMA, ensure_ascii=False))
        cursor = 0
        for j in range(1, REPLIES + 1):
            target = j * TARGET_SECONDS / (REPLIES + 1)
            while cursor + 2 < len(scaled) and scaled[cursor + 1][0] < target:
                dialog.heard("Участник", scaled[cursor][1])
                cursor += 1
            cursor = min(cursor, len(scaled) - 2)
            utterance = scaled[cursor][1]
            dialog.heard("Участник", utterance)
            answer = " ".join(scaled[cursor + 1][1].split()[:MAX_REPLY_WORDS])
            answer = re.split(r"(?<=[.!?])\s+", answer, maxsplit=2)[0]
            inp = count(dialog.system()) + count(dialog.prompt(utterance)) + dialog_schema_tokens
            out = count(json.dumps({"reply": answer, "asked_next": False}, ensure_ascii=False))
            spoken_seconds = max(1, scaled[cursor + 1][0] - scaled[cursor][0])
            dialogue.append((inp, out, len(answer), spoken_seconds, 1 + len(answer) // 250))
            dialog.said(answer)
            cursor += 1
        greetings.append(sum(1 + len(line) // 250 for line in (
            "Здравствуйте, я ИИ-агент Ивана Петрова, веду протокол. "
            "Если нужно моё мнение, обращайтесь ко мне: «Агент».",
            *agendas[:1], "Секунду, подумаю.",
        )))
    return {
        "mail_chars": stat(len(f"{email.subject}\n{email.body}") for email in emails),
        "mail_text": stat(count(f"{email.subject}\n{email.body}") for email in emails),
        "mail_claude": stat(a for a, _ in mail_samples),
        "mail_giga": stat(b for _, b in mail_samples),
        "mail_outputs": mail_outputs,
        "mail_share": len(route_probe.requests) / len(emails),
        "rules_no_leader": sum(decision.action.value != "спросить_руководителя" for decision in decisions),
        "meetings": meetings,
        "protocol_in": stat(row["protocol_in"] for row in meetings),
        "protocol_out": stat(row["protocol_out"] for row in meetings),
        "reply_in": stat(row[0] for row in dialogue),
        "reply_out": stat(row[1] for row in dialogue),
        "reply_chars": stat(row[2] for row in dialogue),
        "reply_seconds": stat(row[3] for row in dialogue),
        "session_in_per_call": ceil(sum(row[0] for row in dialogue) / len(dialogue)),
        "session_out_per_call": ceil(sum(row[1] for row in dialogue) / len(dialogue)),
        "reply_units": ceil(median(row[4] for row in dialogue)),
        "session_units": ceil(sum(row[4] for row in dialogue) / len(paths)) + ceil(median(greetings)),
        "profile": asdict(profile.time_assumptions),
    }


def rates_sheet(w):
    rows = [
        ("Тарифы на " + DATE, "Значение", "Единица", "Источник / допущение"),
        ("Банк России на " + RATE_DATE, 82.313, "₽ за USD", "cbr"),
        ("НДС РФ", .22, "доля", "vat"),
        (SONNET + " · вход", 2, "$ / млн токенов", "claude"),
        (SONNET + " · выход", 10, "$ / млн токенов", "claude"),
        (SONNET + " · вход в ₽", "=B4*B2", "₽ / млн токенов", "claude"),
        (SONNET + " · выход в ₽", "=B5*B2", "₽ / млн токенов", "claude"),
        (GIGA + " · синхронный", .065, "₽ с НДС / 1000 токенов", "giga"),
        (GIGA + " · вход и выход", "=B8*1000/(1+B3)", "₽ без НДС / млн", "giga"),
        ("Nova-3 Monolingual · файл", .0043, "$ / мин", "deepgram"),
        ("Nova-3 Monolingual · поток", .0048, "$ / мин", "deepgram"),
        ("Nova-3 · диаризация потока", .002, "$ / мин", "deepgram"),
        ("SpeechKit general v3", .1626, "₽ с НДС / единицу", "speech"),
        ("SpeechKit general v3", "=B13/(1+B3)", "₽ без НДС / единицу", "speech"),
        ("SpeechKit v1 · резерв", 1342, "₽ с НДС / млн символов", "speech"),
        ("Keyterm Prompting · опция", .0013, "$ / мин", "deepgram"),
        ("Nova-3 Monolingual · поток без акции", .0077, "$ / мин", "deepgram"),
        ("GigaChat · минимум при использовании", 600, "₽ с НДС / месяц", "giga"),
    ]
    for row in rows:
        w.append(row)
    w.append([])
    w.append(("Область расчёта", "Переменные расходы. Цены в результатах без НДС."))
    w.append(("Deepgram", "Для файла диаризация включена. Базовый сценарий без ключевых терминов."))
    w.append(("SpeechKit", "Встреча использует успешный API v3 с холодным кешем. API v1 — резерв."))
    w.append(("GigaChat", "Pay-as-you-go для действующих юрлиц до 30.11.2026. Минимум в суммы операций не входит."))
    w.append(("GigaChat", "Для новых корпоративных подключений Сбер указывает Cloud.ru. Тариф и совместимость отдельно.", "", "cloud"))
    for row in w.iter_rows(min_row=2, min_col=4, max_col=4):
        cell = row[0]
        if cell.value in SOURCES:
            cell.hyperlink = SOURCES[cell.value]
            cell.value = {"cbr": "Банк России", "claude": "Anthropic", "giga": "Сбер",
                          "deepgram": "Deepgram", "speech": "Yandex AI Studio",
                          "vat": "ФНС", "cloud": "Cloud.ru"}[cell.value]
            cell.style = "Hyperlink"
    table(w, (42, 70, 28, 27), numeric_from=5)
    w["B2"].number_format = "0.0000"
    w["B3"].number_format = "0%"
    for row in (4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18):
        w[f"B{row}"].number_format = "0.0000"


def token_sheet(w, m):
    w.append(("Оценка объёмов · cl100k_base", "N", "Мин.", "Медиана", "P90", "Макс.", "Источник"))
    keys = [
        ("Письмо · символы темы и тела", "mail_chars", "inbox.csv, все письма"),
        ("Письмо · токены темы и тела", "mail_text", "inbox.csv, все письма"),
        ("Письмо · вход Claude", "mail_claude", "build_prompt + TRIAGE_SCHEMA, все 80 писем условно подаются модели"),
        ("Письмо · вход GigaChat", "mail_giga", "build_prompt, все 80 писем условно подаются модели"),
        ("Протокол · вход на 60 минут", "protocol_in", "Транскрипт с метаданными + инструкция + схема"),
        ("Протокол · выход", "protocol_out", "Парные Summary.txt"),
        ("Аватар · вход за реплику", "reply_in", "Dialog.system и Dialog.prompt с историей + схема"),
        ("Аватар · выход за реплику", "reply_out", "Суррогат ответа из следующего фрагмента + JSON"),
        ("Аватар · символов за реплику", "reply_chars", "Реплики из материалов с ограничением длины"),
        ("Аватар · секунд STT за реплику", "reply_seconds", "Разница соседних таймкодов"),
    ]
    for title, key, source in keys:
        data = m[key]
        w.append((title, *(data[label] for label in ("n", "min", "median", "p90", "max")), source))
    w.append([])
    w.append(("Параметры для формул", "Значение"))
    values = [
        ("Письмо · Claude, выход (бюджет)", m["mail_outputs"][0]),
        ("Письмо · GigaChat, выход (бюджет)", m["mail_outputs"][1]),
        ("Доля писем с моделью", m["mail_share"]),
        ("Число ответов аватара в час", REPLIES),
        ("Аватар · средний вход на вызов", m["session_in_per_call"]),
        ("Аватар · средний выход на вызов", m["session_out_per_call"]),
        ("SpeechKit · единиц за одну реплику", m["reply_units"]),
        ("SpeechKit · единиц за 60 мин", m["session_units"]),
        ("Одна встреча · минут", TARGET_SECONDS / 60),
        ("Писем без решения в офлайн-проверке", m["rules_no_leader"]),
    ]
    for row in values:
        w.append(row)
    w.append([])
    w.append(("Набор встреч", "Мин.*", "Симв. речи", "Ток. речи", "Сегм. на 60 мин",
              "Вход на 60 мин", "Симв. summary", "Ток. summary"))
    for record in m["meetings"]:
        w.append(tuple(ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value
                       for value in record.values()))
    w.append(("* Длительность оценена по последней метке времени.",))
    table(w, (57, 15, 15, 15, 18, 18, 59, 18), extra_headers=(13, 25))
    w["B16"].number_format = "0.0%"
    for row in range(26, 31):
        w[f"B{row}"].number_format = "0.00"


def table(w, widths, *, extra_headers=(), numeric_from=2):
    w.freeze_panes = "B2"
    w.sheet_view.showGridLines = False
    for i, width in enumerate(widths, 1):
        w.column_dimensions[get_column_letter(i)].width = width
    for row in w.iter_rows():
        n = row[0].row
        header = n in (1, *extra_headers)
        w.row_dimensions[n].height = 29 if header else 29 if w.title == "Токены" else 26
        for cell in row:
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            if header:
                cell.fill = PatternFill("solid", fgColor="183A54")
                cell.font = Font(bold=True, color="FFFFFF")
            elif n % 2 == 0:
                cell.fill = PatternFill("solid", fgColor="EFF6FA")
            if cell.column >= numeric_from and cell.data_type in ("f", "n"):
                cell.number_format = DIGITS if cell.data_type == "f" else "0.##"
    page_layout(w)


def page_layout(w):
    w.sheet_properties.pageSetUpPr.fitToPage = True
    w.page_setup.orientation = "landscape"
    w.page_setup.paperSize = w.PAPERSIZE_A4
    w.page_setup.fitToWidth = 1
    w.page_setup.fitToHeight = 1


def source_link(w, row, label, source):
    cell = w.cell(row, 1, label)
    cell.hyperlink = SOURCES[source]
    cell.font = Font(color="0563C1", underline="single")


def clone_template(book, base, title):
    w = book.copy_worksheet(base)
    w.title = title
    w.data_validations = copy(base.data_validations)
    return w


def populate_template(w, key, giga=False):
    m = "'Токены'!"
    t = "'Тарифы'!"
    if w.title == "Расчёт":
        w["I3"] = f"={t}B2"
        entry = ("Классификация письма", SONNET, 1, f"=ROUNDUP({m}D4,0)", f"={m}B14", f"={t}B4", f"={t}B5", "$")
        for col, value in enumerate(entry, 1):
            w.cell(9, col, value)
        w["A17"] = "Цена при одном вызове. Правила и подтверждения могут обработать письмо без модели."
        w["A18"] = "Claude оценён по тарифу прямого API, с объёмами из локальной токенизации."
        w["A19"] = "Источники цен и описание допущений на листах «Тарифы» и «Сводка»."
        return
    w["A1"] = TEMPLATE_TITLE + " · " + w.title
    w["A3"] = f"Курс доллара — курс ЦБ РФ на {RATE_DATE}, ₽ за 1 $ (нужен, если цена модели в $) →"
    w["I3"] = f"={t}B2"
    w["I3"].number_format = "0.0000"
    w.sheet_view.showGridLines = False
    w["A6"] = "Один запрос = один указанный сценарий. Жёлтые ячейки заполняются из листов «Токены» и «Тарифы»."
    for cells in ("A1:J1", "A2:J2", "A3:H3", "A5:J5", "A6:J6", "A16:J16"):
        w.merge_cells(cells)
    w.row_dimensions[1].height = 24
    for row in (2, 3, 5, 6, 16):
        w.row_dimensions[row].height = 21
    notes = {
        "email": "Цена при одном вызове. Правила и подтверждения могут обработать письмо без модели.",
        "protocol": "STT по записи с диаризацией. Выход оценён по парным резюме из материалов заказчика.",
        "plan": "Сборка из календаря, реестра, решений по письмам и прошлых протоколов без вызова модели.",
        "reply": "Один LLM-вызов с контекстом, STT из типовой реплики участника и один ответ TTS.",
        "meeting": "60 минут непрерывного STT. Диалог, служебные реплики и финальный протокол.",
    }
    w["A17"] = notes[key]
    w["A18"] = ("Альтернатива GigaChat Lite, синхронный тариф для действующих юрлиц."
                if giga else "Claude оценён по тарифу прямого API, с объёмами из локальной токенизации.")
    w["A19"] = "Источники цен и описание допущений на листах «Тарифы» и «Сводка»."
    if key == "plan":
        w["A18"] = "При получении новых писем возможны затраты на разбор. Они учтены в строке почты."
        w["A19"] = "Стоимость одинакова при Claude и при GigaChat."
    for row in (17, 18, 19):
        w.row_dimensions[row].height = 17
    currency = "₽" if giga else "$"
    rates = (f"={t}B9", f"={t}B9") if giga else (f"={t}B4", f"={t}B5")
    model = GIGA if giga else SONNET
    if key == "email":
        entries = [("Классификация письма", model, 1, f"=ROUNDUP({m}D{5 if giga else 4},0)",
                    f"={m}B{15 if giga else 14}", *rates, currency)]
    elif key == "protocol":
        entries = [("Черновик протокола", model, 1, f"=ROUNDUP({m}D6,0)",
                    f"=ROUNDUP({m}D7,0)", *rates, currency)]
    elif key == "reply":
        entries = [("Ответ по ходу встречи", model, 1, f"=ROUNDUP({m}D8,0)",
                    f"=ROUNDUP({m}D9,0)", *rates, currency)]
    elif key == "meeting":
        entries = [
            ("Ответы по ходу встречи", model, f"={m}B17", f"={m}B18", f"={m}B19", *rates, currency),
            ("Финальный протокол", model, 1, f"=ROUNDUP({m}D6,0)",
             f"=ROUNDUP({m}D7,0)", *rates, currency),
        ]
    else:
        entries = [("Сборка утреннего плана", "Правила Python", 0, 0, 0, 0, 0, "₽")]
    for row, entry in enumerate(entries, 9):
        for col, value in enumerate(entry, 1):
            w.cell(row, col, value)
        w.row_dimensions[row].height = 28
        for col in (1, 2):
            w.cell(row, col).alignment = Alignment(vertical="center", wrap_text=True)

    w["A21"] = "Операция целиком · переменные расходы"
    w.row_dimensions[22].height = 30
    for col, label in enumerate(("Компонент", "Объём", "Единица", "Цена за единицу", "Валюта"), 1):
        w.cell(22, col, label)
        w.cell(22, col)._style = copy(w.cell(7, col)._style)
    w["I22"] = "Сумма, ₽"
    w["I22"]._style = copy(w["I7"]._style)
    w["A23"], w["I23"] = "Модели по шаблону", "=I13"
    stt_minutes = f"={m}D11/60" if key == "reply" else f"={m}B22"
    service_rows = {
        "protocol": [("Deepgram · файл", stt_minutes, "мин", f"={t}B10", "$")],
        "reply": [("Deepgram · поток", stt_minutes, "мин", f"=SUM({t}B11:B12)", "$"),
                  ("SpeechKit v3", f"={m}B20", "ед.", f"={t}B14", "₽")],
        "meeting": [("Deepgram · поток", stt_minutes, "мин", f"=SUM({t}B11:B12)", "$"),
                    ("SpeechKit v3", f"={m}B21", "ед.", f"={t}B14", "₽")],
    }
    for row, entry in enumerate(service_rows.get(key, ()), 24):
        for col, value in enumerate(entry, 1):
            w.cell(row, col, value)
        w[f"B{row}"].number_format = "0.0000"
        w[f"D{row}"].number_format = "0.0000"
        w[f"I{row}"] = f'=B{row}*D{row}*IF(E{row}="$",$I$3,1)'
    w.merge_cells("A27:H27")
    w["A27"], w["I27"] = "Итого за операцию", "=SUM(I23:I25)"
    w["A21"]._style = copy(w["A5"]._style)
    w["A27"]._style = copy(w["A13"]._style)
    w["I27"]._style = copy(w["I13"]._style)
    for row in (23, 24, 25, 27):
        w[f"I{row}"].number_format = COST
    w.print_options.horizontalCentered = True
    w.print_area = "A1:J27"
    page_layout(w)


def cost_sheet(w, pairs):
    w.append(("Стоимость одного запроса · ₽ без НДС", "Почта Claude", "Почта GigaChat", "Ручная норма, мин", "Ручная работа, ₽"))
    for idx, (_, label, key) in enumerate(ACTIVITY, 2):
        a, b = pairs[key]
        minutes = {"email": "='Неделя'!B7", "protocol": "='Неделя'!B8", "plan": "='Неделя'!B9",
                   "reply": None, "meeting": "='Неделя'!B8+'Неделя'!B10"}[key]
        labor = f"=D{idx}*'Неделя'!B2/60" if minutes else None
        claude_total = "I13" if key == "email" else "I27"
        w.append((label, f"='{a}'!{claude_total}", f"='{b}'!I27", minutes, labor))
    w.append(("Письмо · среднее по маршрутизации датасета", "=B2*'Токены'!B16", "=C2*'Токены'!B16"))
    w.append(("Один час работы, ₽", "='Неделя'!B2"))
    w.append([])
    w.append(("Границы расчёта",))
    for line in (
        "Диалог аватара, устный итог и черновик протокола используют Claude CLI с Claude Sonnet 5. Расходы в обоих сценариях встречи рассчитаны по тарифу прямого API Anthropic.",
        "GigaChat — Lite по тарифу действующих юрлиц. Платный API Сбера в этом режиме заявлен до 30.11.2026. Результат без месячного минимума.",
        "Встреча с аватаром включает финальный протокол и заменяет обычную встречу в расчёте недели. Аудиопоток учтён один раз. Отдельный устный итог и повторные вызовы не включены.",
        "Ручная норма для встречи с аватаром = протокол + делегированное время из профиля. Для одной реплики отдельного норматива нет.",
        "Переменные расходы без хостинга, хранения аудио, поддержки, налогов и комиссий за валютный платёж. Для SpeechKit и GigaChat НДС исключён из опубликованной рублёвой цены.",
        "Метод оценки токенов и параметры входа на листе «Токены». Цены и ссылки на листе «Тарифы». Сценарий эксплуатации на листе «Неделя».",
    ):
        row = w.max_row + 1
        w.merge_cells(start_row=row, start_column=1, end_row=row, end_column=5)
        w.cell(row, 1, line)
    table(w, (68, 19, 19, 22, 22), extra_headers=(10,))
    for row in range(2, 8):
        for col in "BC":
            w[f"{col}{row}"].number_format = COST
    for row in range(11, 17):
        w.row_dimensions[row].height = 34
    for row, (_, _, key) in enumerate(ACTIVITY, 2):
        cell = w.cell(row, 1)
        cell.hyperlink = Hyperlink(ref=cell.coordinate, location="'" + pairs[key][0] + "'!A1")
        w.cell(row, 1).font = Font(color="0563C1", underline="single")
    w.print_area = "A1:E16"


def hours_formula(mail, protocols, plans, delegated):
    return f"({mail}*$B$7+{protocols}*$B$8+{plans}*$B$9+{delegated}*$B$10)/60"


def weekly_sheet(w, customer):
    profile = customer["assumptions"]
    mail, autonomous = customer["mail_total"], customer["mail_autonomous"]
    rows = [
        ("Модель недели одного руководителя", "Значение", "", ""),
        ("Рабочий час руководителя, ₽ (допущение YAML)", profile["employee_hour_rub"]),
        ("Рабочих дней в неделю (допущение)", 5),
        ("Доля писем, передаваемых модели (датасет)", "='Токены'!B16"),
        (f"Доля писем без участия руководителя (база) — по неделе заказчика на стенде: {autonomous} из {mail}", "=C37/B37"),
        ("Ставка и нормативы взяты из profiles/ivan_petrov.yaml",),
        ("Минут на разбор письма", profile["minutes_per_email"]),
        ("Минут на протокол", profile["minutes_per_protocol"]),
        ("Минут на план", profile["minutes_per_plan"]),
        ("Минут экономии на делегированной встрече", profile["minutes_per_meeting"]),
        ("Минут на напоминание", profile["minutes_per_reminder"]),
        ("Делегированных встреч, профиль по умолчанию", profile["delegated_meetings_per_week"]),
        ("Встреч с аватаром, допущение альтернативы", 5),
        ("Напоминаний, оценка нагрузки", 0, None, "За пределами оценки освобождённого времени"),
        ("Показатели недели", "50 писем/день", "100 писем/день", "Как читать"),
        ("Писем в день", 50, 100, "Диапазон из ТЗ"),
        ("Встреч в неделю", 25, 40, "Диапазон из ТЗ, каждая по часу"),
        ("Писем в неделю", None, None, "Входящий поток и 5 рабочих дней"),
        ("Планов в неделю", None, None, "По одному на рабочий день"),
        ("Часы ручной работы в бюджете", None, None, "Все письма, протоколы, планы и делегированные встречи"),
        ("Стоимость ручной работы, ₽", None, None, "По ставке профиля"),
        ("Claude, базовая неделя, ₽", None, None, "Протоколы по файлу, стоимость почты с учётом маршрутизации"),
        ("Почта GigaChat, базовая неделя, ₽", None, None, "Встречи на Claude. Без месячного минимума"),
        ("Claude, если модель разбирает все письма, ₽", None, None, "Чувствительность к доле вызовов"),
        ("GigaChat для всех писем, ₽", None, None, "Чувствительность к доле вызовов"),
        ("Освобождается, базовая неделя, ч", None, None, "Нормативы профиля, до затрат времени на контроль"),
        ("Стоимость освобождённого времени, ₽", None, None, "Часы × ставка"),
        ("Остаток ручной работы + Claude, ₽", None, None, "Ручной бюджет минус высвобождаемое время плюс API"),
        ("Остаток ручной работы + почта GigaChat, ₽", None, None, "Та же методика, без месячного минимума"),
        ("Встреч с аватаром в альтернативе", None, None, "Замещают столько же пакетных протоколов"),
        ("Claude, неделя с аватаром, ₽", None, None, "С учётом реплик, STT, TTS, финального протокола"),
        ("Почта GigaChat, неделя с аватаром, ₽", None, None, "Встречи на Claude. Без месячного минимума"),
        ("Освобождается, неделя с аватаром, ч", None, None, "Допускаем делегирование выбранных встреч"),
        ("Стоимость освобождённого времени, ₽", None, None, "Часы × ставка"),
        (),
        ("Факт на стенде", "Писем", "Без руководителя", "Период", "Протоколов", "Планов", "Часы"),
        ("Неделя заказчика на стенде", mail, autonomous,
         f'{customer["week_start"]:%d}–{customer["through"]:%d.%m.%Y}', customer["protocols"],
         customer["plans"], "=" + hours_formula("C37", "E37", "F37", "$B$12")),
    ]
    for row in rows:
        w.append(row)
    for c in "BC":
        formulas = {
            18: f"{c}16*$B$3",
            19: "$B$3",
            20: hours_formula(f"{c}18", f"{c}17", f"{c}19", "$B$12"),
            21: f"{c}20*$B$2",
            22: f"{c}18*$B$4*'Сводка'!$B$2+{c}17*'Сводка'!$B$3+{c}19*'Сводка'!$B$4",
            23: f"{c}18*$B$4*'Сводка'!$C$2+{c}17*'Сводка'!$C$3+{c}19*'Сводка'!$C$4",
            24: f"{c}22+{c}18*(1-$B$4)*'Сводка'!$B$2",
            25: f"{c}23+{c}18*(1-$B$4)*'Сводка'!$C$2",
            26: hours_formula(f"{c}18*$B$5", f"{c}17", f"{c}19", "$B$12"),
            27: f"{c}26*$B$2",
            28: f"{c}21-{c}27+{c}22",
            29: f"{c}21-{c}27+{c}23",
            30: f"MIN({c}17,$B$13)",
            31: f"{c}22+{c}30*('Сводка'!$B$6-'Сводка'!$B$3)",
            32: f"{c}23+{c}30*('Сводка'!$C$6-'Сводка'!$C$3)",
            33: hours_formula(f"{c}18*$B$5", f"{c}17", f"{c}19", f"{c}30"),
            34: f"{c}33*$B$2",
        }
        for row, formula in formulas.items():
            w[f"{c}{row}"] = "=" + formula
    table(w, (62, 20, 20, 63, 16, 14, 12), extra_headers=(15, 36))
    w.row_dimensions[5].height = 36
    for row in (4, 5):
        w[f"B{row}"].number_format = "0.0%"
    w.print_area = "A1:G37"


def reuse_token_sheet(source, target):
    for row in source.iter_rows():
        for cell in row:
            dest = target.cell(cell.row, cell.column, cell.value)
            dest.font = copy(cell.font)
            dest.fill = copy(cell.fill)
            dest.alignment = copy(cell.alignment)
            dest.number_format = cell.number_format
    for key, dimension in source.column_dimensions.items():
        target.column_dimensions[key].width = dimension.width
    for key, dimension in source.row_dimensions.items():
        target.row_dimensions[key].height = dimension.height
    target.freeze_panes = source.freeze_panes
    target.sheet_view.showGridLines = source.sheet_view.showGridLines
    page_layout(target)
    target["G6"] = "Исходный бюджет входа за час, сохранён для оценки"
    target["G8"] = "Исходный бюджет контекста реплики, сохранён для оценки"
    target["G9"] = "Исходный бюджет выхода, сохранён для оценки"


def build(template, organizer, output, measures, customer):
    book = load_workbook(organizer)
    base = book["Расчёт"]
    if "A27:H27" in base.merged_cells:
        raise ValueError("Укажите исходный шаблон организатора через --organizer-template.")
    for sheet in list(book):
        if sheet is not base:
            book.remove(sheet)
    pairs = {}
    layouts = []
    for title, _, key in ACTIVITY:
        if key == "email":
            a, b = base, clone_template(book, base, "Giga · " + title)
        else:
            a = b = clone_template(book, base, "Claude · " + title if key != "plan" else title)
        pairs[key] = (a.title, b.title)
        layouts.append((a, b, key))
    for a, b, key in layouts:
        populate_template(a, key)
        if b is not a:
            populate_template(b, key, giga=True)
    cost_sheet(book.create_sheet("Сводка", 1), pairs)
    weekly_sheet(book.create_sheet("Неделя", 2), customer)
    rates_sheet(book.create_sheet("Тарифы", 3))
    tokens = book.create_sheet("Токены", 4)
    if measures is None:
        source = load_workbook(template)
        reuse_token_sheet(source["Токены"], tokens)
        source.close()
    else:
        token_sheet(tokens, measures)
    tokens["A23"] = f'Писем без решения в офлайн-проверке (из всех {tokens["B2"].value})'
    tokens["G23"] = "Справочно · отдельно от выборки недели заказчика"
    book.active = 0
    book.calculation = CalcProperties(calcMode="auto", fullCalcOnLoad=True)
    book.save(output)


def cache_values(output, converter):
    """Keep the template's formatting and formulas. Transfer only cached results."""
    output = output.resolve()
    with TemporaryDirectory(prefix=".xlsx-recalc-", dir=output.parent) as folder:
        work = Path(folder)
        subprocess.run([
            converter, f"-env:UserInstallation={(work / 'office').as_uri()}",
            "--headless", "--convert-to", "xlsx", "--outdir", str(work), str(output),
        ], check=True)
        values = load_workbook(work / output.name, data_only=True)
        namespace = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        ElementTree.register_namespace("", namespace)
        sheets = {f"xl/worksheets/sheet{i}.xml": sheet for i, sheet in enumerate(values, 1)}
        with ZipFile(output) as source, ZipFile(work / "cached.xlsx", "w") as target:
            for entry in source.infolist():
                data = source.read(entry)
                if sheet := sheets.get(entry.filename):
                    xml = ElementTree.fromstring(data)
                    for cell in xml.iter(f"{{{namespace}}}c"):
                        if cell.find(f"{{{namespace}}}f") is None:
                            continue
                        result = sheet[cell.attrib["r"]]
                        if result.data_type == "e":
                            raise ValueError(f"{sheet.title}!{result.coordinate}: {result.value}")
                        value = cell.find(f"{{{namespace}}}v")
                        if value is None:
                            value = ElementTree.SubElement(cell, f"{{{namespace}}}v")
                        if result.value is None or isinstance(result.value, str):
                            cell.set("t", "str")
                            value.text = result.value
                        else:
                            value.text = repr(result.value)
                    data = ElementTree.tostring(xml, encoding="utf-8")
                target.writestr(entry, data)
        (work / "cached.xlsx").replace(output)


def customer_week(project, materials, template, output):
    # The system Python builds the XLSX. Use the app interpreter for the offline replay.
    candidates = (project / ".venv/bin/python", template.parent / ".venv/bin/python")
    interpreter = next((str(path) for path in candidates if path.is_file()), sys.executable)
    worker = """
from contextlib import redirect_stdout
from dataclasses import asdict
from io import StringIO
import json
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from assistant.demo import CUSTOMER_DEMO_DAY, run_day
from assistant.models import DATASET
from assistant.settings import Settings

settings = Settings(profiles=Path(sys.argv[2]), state=Path('state'), demo=True,
                    dataset=Path(sys.argv[3]) if sys.argv[3] else DATASET,
                    confirm_expenses=True, managed_mail=True, mail_matrix=True)
with redirect_stdout(StringIO()):
    metrics = run_day(settings, pause=0, replay_day=CUSTOMER_DEMO_DAY)
result = {key: metrics[key] for key in ('week_start', 'through', 'mail_total', 'mail_autonomous', 'protocols')}
result.update(plans=metrics['minutes_counts']['plan'], assumptions=asdict(metrics['assumptions']))
print(json.dumps(result, default=str))
"""
    with TemporaryDirectory(prefix=".customer-week-", dir=output.parent) as folder:
        result = subprocess.run([
            interpreter, "-B", "-c", worker, str(Path(__file__).resolve().parent),
            str(project / "profiles"), str(materials / "dataset") if materials else "",
        ], cwd=folder, env={}, check=True, capture_output=True, text=True)
    customer = json.loads(result.stdout)
    if not customer["mail_total"]:
        raise ValueError("В срезе недели заказчика нет писем. Проверьте путь к датасету.")
    for key in ("week_start", "through"):
        customer[key] = date.fromisoformat(customer[key])
    return customer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path)
    parser.add_argument("--materials", type=Path)
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--organizer-template", type=Path, help="Original, unfilled organizer workbook")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--measurements", type=Path)
    parser.add_argument("--reuse-volumes", action="store_true",
                        help="Reuse token volumes from the previous filled workbook passed as --template")
    parser.add_argument("--libreoffice", help="Cache formula results using this LibreOffice executable")
    args = parser.parse_args()
    measures = None
    if not args.reuse_volumes:
        if args.project is None or args.materials is None:
            parser.error("--project and --materials are required for a fresh token estimate")
        import tiktoken

        encoding = tiktoken.get_encoding("cl100k_base")
        measures = measure(args.project.resolve(), args.materials, lambda text: len(encoding.encode_ordinary(text)))
        if args.measurements:
            args.measurements.write_text(json.dumps(measures, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    template, output = args.template.resolve(), args.output.resolve()
    organizer = args.organizer_template or template.parent.parent / "video/form/template_organizer.xlsx"
    if args.organizer_template is None and not organizer.is_file():
        organizer = template
    project = (args.project or Path(__file__).resolve().parent).resolve()
    materials = args.materials.resolve() if args.materials else None
    customer = customer_week(project, materials, template, output)
    build(template, organizer, output, measures, customer)
    if args.libreoffice:
        cache_values(args.output, args.libreoffice)


if __name__ == "__main__":
    main()
