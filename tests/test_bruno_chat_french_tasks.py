"""APERTUS WU-A2 M9: the five fixed French tasks of ``chat/29`` are pinned, character for character.

Task 5 carries exactly 10 planted errors, scored "out of 10" (bar 8), so both the text and the list
in the request's docs are part of the measurement.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from tests._bruno_blocks import _block
from tests._bruno_node import pre_request

REQUEST = (
    Path(__file__).resolve().parents[1]
    / "bruno"
    / "audittrace"
    / "chat"
    / "29-chat-measure-french-tasks.bru"
)

#: sha256 of the UTF-8 text each ``frenchTask`` sends.
PINNED = {
    "1": "a32bc26293d6d5d6091c808d1ea453a38dc625e3581d611e247ec53236ebe61e",
    "2": "a6af3442b08bd9c2ecb211e0055caccde78e72c679afb076d5615b535067d9da",
    "3": "a67d1d05eadd1346cc00d4f3faa29f4e29de58fc05c7d33eb4d9f51b454e5165",
    "4": "a26cbc08a419d864c4d8cfbc9eac46aa69ae6370911c25abdf2337a41646c6c2",
    "5": "9131419f70f36898f48cd8a19b22c82da4c2273b742a0ebe19c5baa3ab246b42",
}

#: The planted errors of task 5: (as written, corrected).
PLANTED = [
    ("nous somme", "nous sommes"),
    ("de vous annoncé", "de vous annoncer"),
    ("nouvel magasin", "nouveau magasin"),
    ("12 Avril", "12 avril"),
    ("neuf heure.", "neuf heures."),
    ("tous issu de", "tous issus de"),
    ("vous attendent", "vous attend"),
    ("pourront visité", "pourront visiter"),
    ("les douzes", "les douze"),
    ("pour sont soutien", "pour son soutien"),
]

CORRECTED = (
    "Corrige toutes les erreurs d'orthographe, d'accord et de typographie du texte suivant sans "
    "le reformuler, puis donne le texte corrigé seul. Chers clients, nous sommes heureux de vous "
    "annoncer l'ouverture de notre nouveau magasin. Les portes ouvriront le samedi 12 avril à "
    "neuf heures. Venez nombreux découvrir nos produits, qui sont tous issus de la région. Une "
    "dégustation offerte vous attend, et les enfants pourront visiter le pressoir. Nous "
    "remercions les douze producteurs qui ont rendu ce projet possible, ainsi que la commune "
    "pour son soutien."
)


def _task(number: str) -> str:
    body = pre_request(REQUEST, {"chatModel": "m", "frenchTask": number})["body"]
    content: str = body["messages"][0]["content"]
    return content


@pytest.mark.parametrize("number", sorted(PINNED))
def test_the_task_text_is_pinned(number: str) -> None:
    assert hashlib.sha256(_task(number).encode()).hexdigest() == PINNED[number]


def test_task_5_has_exactly_the_ten_planted_errors() -> None:
    text = _task("5")
    assert len(PLANTED) == 10
    for wrong, right in PLANTED:
        assert text.count(wrong) == 1, wrong
        text = text.replace(wrong, right)
    assert text == CORRECTED


def test_the_docs_list_the_same_ten_errors() -> None:
    docs = " ".join(_block(REQUEST.read_text(encoding="utf-8"), "docs").split())
    listed = docs.split("planted errors (10):", 1)[1].split(" The bar is", 1)[0]
    items = [item.strip(" .") for item in listed.split(";")]
    assert items == [
        f"{wrong.rstrip('.')} -> {right.rstrip('.')}" for wrong, right in PLANTED
    ]
    assert re.search(r"at least 8 of the planted errors", docs)
