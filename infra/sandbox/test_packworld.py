"""The fictional world: sizes, vocabulary, determinism (stdlib only)."""

import dataclasses
import re

import packworld
import pytest

WORLD = packworld.build_world(3)


def test_world_counts_vocab():
    assert len(WORLD.docs) == 420 and len(WORLD.questions) == 24
    assert len({d.id for d in WORLD.docs}) == 420
    assert [d.id for d in WORLD.docs] == [f"doc-{n:04d}" for n in range(1, 421)]
    for doc in WORLD.docs:
        assert 60 <= len(doc.text.split()) <= 110, doc.id
        assert doc.source == "synthetic"
    blob = " ".join(d.text for d in WORLD.docs) + " ".join(q.text for q in WORLD.questions)
    for banned in ("://", "password", "holdout", "bearer", "sk-", "\\", '"'):
        assert banned not in blob.lower(), banned


def test_gold_docs_exist_and_state_the_answer():
    for q in WORLD.questions:
        first, second = q.gold_doc_ids
        assert first != second and first in WORLD.by_id and second in WORLD.by_id
        assert q.answer.lower() in WORLD.by_id[second].text.lower()
        assert q.answer.lower() not in WORLD.by_id[first].text.lower()


def test_questions_are_two_hop_with_two_subqueries_and_four_kinds():
    assert {q.kind for q in WORLD.questions} == {"person", "instrument", "river", "novel"}
    assert all(len(q.subqueries) == 2 for q in WORLD.questions)
    assert sum(q.weak for q in WORLD.questions) == 5
    assert len({q.text for q in WORLD.questions}) == 24


def test_the_world_is_identical_on_every_build_and_differs_by_seed():
    again = packworld.build_world(3)
    assert again.docs == WORLD.docs and again.questions == WORLD.questions
    other = packworld.build_world(4)
    assert [d.text for d in other.docs] != [d.text for d in WORLD.docs]


def test_the_stream_is_a_pure_function_of_seed_and_label():
    a, b = packworld.Rng(1, "x"), packworld.Rng(1, "x")
    assert [a.below(1000) for _ in range(20)] == [b.below(1000) for _ in range(20)]
    assert [packworld.Rng(1, "y").below(1000) for _ in range(5)] != [
        packworld.Rng(1, "x").below(1000) for _ in range(5)
    ]
    assert packworld.Rng(1, "x").shuffled(list(range(10))) == packworld.Rng(1, "x").shuffled(
        list(range(10))
    )
    with pytest.raises(ValueError):
        packworld.Rng(1, "x").below(0)


def test_below_is_unbiased_enough_to_hit_every_value():
    rng = packworld.Rng(7, "coverage")
    assert {rng.below(6) for _ in range(300)} == set(range(6))


def test_check_world_catches_each_kind_of_defect():
    docs = list(WORLD.docs)
    assert packworld.check_world(WORLD) == []
    short = dataclasses.replace(WORLD, docs=docs[:-1])
    assert any("420" in e for e in packworld.check_world(short))
    bad_text = dataclasses.replace(docs[0], text="too short")
    assert any(
        "words" in e
        for e in packworld.check_world(packworld.World(3, [bad_text, *docs[1:]], WORLD.questions))
    )
    secret = dataclasses.replace(docs[0], text=docs[0].text + " see https://x.test password")
    assert any(
        "forbidden" in e
        for e in packworld.check_world(packworld.World(3, [secret, *docs[1:]], WORLD.questions))
    )
    q = dataclasses.replace(WORLD.questions[0], gold_doc_ids=("doc-9999", "doc-9998"))
    assert any(
        "does not exist" in e
        for e in packworld.check_world(packworld.World(3, docs, [q, *WORLD.questions[1:]]))
    )


def test_names_are_fictional_words_without_digits_or_punctuation():
    for q in WORLD.questions:
        assert re.fullmatch(r"[A-Za-z0-9 ?']+", q.text), q.text
