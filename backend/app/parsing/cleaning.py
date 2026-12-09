"""Normalise extracted text before chunking, so identical content always
 produces identical chunks."""

import re
import unicodedata
from dataclasses import replace

from app.parsing.models import Block

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SPACES = re.compile(r"[ \t ]+")
_BLANK_LINES = re.compile(r"\n{3,}")


def clean_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)  # fixes ligatures such as "ﬁ" -> "fi"
    text = _CONTROL.sub("", text)
    text = _SPACES.sub(" ", text)
    text = "\n".join(line.strip() for line in text.splitlines())
    text = _BLANK_LINES.sub("\n\n", text)
    return text.strip()


def clean_blocks(blocks: list[Block]) -> list[Block]:
    cleaned: list[Block] = []
    for block in blocks:
        text = clean_text(block.text)
        if text:
            cleaned.append(replace(block, text=text))
    return cleaned
