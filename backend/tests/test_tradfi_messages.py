"""Тексты сообщений в Telegram совпадают с теми, что шлёт tradfi_smart (эталон tests/tradfi_golden/messages.json снят с dashboard/messages.py на тех же входах),
кроме трёх осознанных различий: «конфиг» вместо «набор», время указано в UTC, текст приветствия бота."""
import json
import re
from pathlib import Path

import pytest

from app.tradfi import messages

GOLDEN = json.loads((Path(__file__).parent / "tradfi_golden" / "messages.json").read_text(encoding="utf-8"))


def normalized(text):
    text = re.sub(r"(\d\d\.\d\d \d\d:\d\d)(?! UTC)", r"\1 UTC", text)
    return text.replace("набор «", "конфиг «").replace("По сигналам набора", "По сигналам конфига")


@pytest.mark.parametrize("case", [c for c in GOLDEN if c["fn"] != "hello"], ids=lambda c: f"{c['fn']}-{c['name']}")
def test_text_matches_tradfi_smart(case):
    got = getattr(messages, case["fn"])(*case["args"], **case["kwargs"])
    assert got == normalized(case["expected"])


def test_every_message_fits_the_caption_limit_where_a_picture_goes_with_it():
    for case in GOLDEN:
        if case["fn"] == "entry":
            text = re.sub(r"<[^>]+>", "", getattr(messages, "entry")(*case["args"], **case["kwargs"]))
            assert len(text) <= 1024, case["name"]


def test_the_connection_message_names_tradfi_not_the_dashboard():
    assert "Сигналы TradFi" in messages.hello() and "дашборд" not in messages.hello()


def test_html_in_names_is_escaped():
    case = next(c for c in GOLDEN if c["fn"] == "entry" and c["name"] == "multi")
    assert "&lt;золото &amp; серебро&gt;" in messages.entry(*case["args"], **case["kwargs"])
