"""The fictional world behind the SBX-03 demo pack (stdlib only, fully deterministic).

Every name, place and fact is invented. All randomness comes from a SHA-256 counter stream, so
the world is identical on every Python version and never touches the clock, the network or a
dataset. Nothing here reads `evals/` and nothing refers to a real person or organisation.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

CORPUS_DOCS = 420
QUESTIONS = 24
WORDS_MIN, WORDS_MAX = 60, 110
FORBIDDEN_TEXT = re.compile(r"://|password|holdout|bearer|sk-|[\\\"]", re.IGNORECASE)


class Rng:
    """A reproducible stream: the same (seed, label) always yields the same numbers."""

    def __init__(self, seed: int, label: str) -> None:
        self._key = f"helix-sbx03/{seed}/{label}".encode()
        self._n = 0

    def _next(self) -> int:
        digest = hashlib.sha256(self._key + b"/" + str(self._n).encode()).digest()
        self._n += 1
        return int.from_bytes(digest[:8], "big")

    def below(self, n: int) -> int:
        if n <= 0:
            raise ValueError("below() needs a positive bound")
        limit = (1 << 64) - ((1 << 64) % n)
        while True:
            value = self._next()
            if value < limit:
                return value % n

    def pick[T](self, items: list[T] | tuple[T, ...]) -> T:
        return items[self.below(len(items))]

    def shuffled[T](self, items: list[T]) -> list[T]:
        out = list(items)
        for i in range(len(out) - 1, 0, -1):
            j = self.below(i + 1)
            out[i], out[j] = out[j], out[i]
        return out


_ONSETS: tuple[str, ...] = (
    *("b", "br", "c", "d", "dr", "f", "fl", "g", "gl", "gr", "h", "k", "l", "m", "n", "p"),
    *("pr", "qu", "r", "s", "st", "t", "th", "tr", "v", "w", "z"),
)
_NUCLEI = ("a", "e", "i", "o", "u", "ai", "ea", "ou", "ie")
_CODAS = ("", "", "l", "n", "r", "s", "th", "m", "nd", "rk", "ld", "x")
_PLACE_TAIL = ("vale", "mere", "haven", "ford", "moor", "wick", "stead", "port", "holt", "combe")
_ORG_TAIL = ("Institute", "Observatory", "Laboratory", "Research Hall", "Survey")
_MAKER_TAIL = ("Instruments", "Works", "Manufactory", "Atelier", "Foundry")
_INSTRUMENT = ("harp", "lute", "sextant", "clock", "telescope", "loom", "barometer", "organ")
_FIELDS = (
    "optics",
    "acoustics",
    "soil chemistry",
    "tidal energy",
    "glaciology",
    "textile physics",
    "orbital mechanics",
    "fungal genetics",
    "paper conservation",
    "radio astronomy",
)
_NOVEL_ADJ = ("Quiet", "Amber", "Hollow", "Silver", "Distant", "Winter", "Patient", "Lost")
_NOVEL_NOUN = ("Lantern", "Orchard", "Tide", "Harbor", "Lighthouse", "Garden", "Archive", "Compass")
_ADJ = ("quiet", "busy", "windswept", "hilly", "sunlit", "foggy", "ancient", "tidy", "rainy")
_SEASON = ("spring", "summer", "autumn", "winter")
_THING = ("kite", "cheese", "lantern", "pottery", "boat", "bread", "weaving", "chess")
_MINERAL = ("quartz", "basalt", "slate", "marl", "chalk", "granite", "jet", "pumice")
_ROLE: tuple[str, ...] = (
    *("keeps the records", "teaches evening classes", "maintains the archive"),
    *("organises the annual fair", "edits the local gazette", "repairs the old instruments"),
)

_FILLERS = (
    "{place} is known for its {adj} markets and a {thing} festival held every {season}.",
    "Visitors often describe {place} as {adj}, with {n} small workshops along the main road.",
    "The council of {place} meets on the first day of {season} to review the harbor accounts.",
    "A {mineral} quarry outside {place} supplied stone for about {n} houses in the old quarter.",
    "Scholars at {place} keep a catalogue of {n} maps, many drawn by hand in the {season} months.",
    "Each {season} the people of {place} gather to judge the finest {thing} of the region.",
    "The oldest hall in {place} is {adj}, rebuilt after a flood, now used for {thing} sales.",
    "Travellers note that {place} has {n} lanterns on its bridge, lit by hand at dusk.",
    "Records show that {n} families in {place} have made {thing} for more than four generations.",
    "The weather in {place} is usually {adj}, which suits the {thing} trade and the {season} fair.",
)


@dataclass(frozen=True)
class Doc:
    id: str
    text: str
    source: str = "synthetic"


@dataclass(frozen=True)
class Question:
    id: str
    kind: str
    text: str
    answer: str
    gold_doc_ids: tuple[str, str]
    subqueries: tuple[str, ...]
    bridge: str
    answer_sentence: str
    weak: bool


@dataclass
class World:
    seed: int
    docs: list[Doc]
    questions: list[Question]
    by_id: dict[str, Doc] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.by_id = {d.id: d for d in self.docs}


class _Namer:
    def __init__(self, rng: Rng) -> None:
        self.rng, self.used = rng, set[str]()

    def word(self) -> str:
        while True:
            syllables = 2 + self.rng.below(2)
            parts = [
                self.rng.pick(_ONSETS) + self.rng.pick(_NUCLEI) + self.rng.pick(_CODAS)
                for _ in range(syllables)
            ]
            name = "".join(parts).capitalize()
            if len(name) >= 5 and name not in self.used and not name.lower().endswith("sk"):
                self.used.add(name)
                return name

    def place(self) -> str:
        return self.word() + self.rng.pick(_PLACE_TAIL)

    def person(self) -> str:
        return f"{self.word()} {self.word()}"

    def year(self) -> str:
        return str(1700 + self.rng.below(250))


def _words(text: str) -> int:
    return len(text.split())


def _compose(rng: Rng, core: list[str], names: dict[str, str]) -> str:
    """Core fact sentences first, then filler sentences until the target length."""
    target = WORDS_MIN + 8 + rng.below(WORDS_MAX - WORDS_MIN - 24)
    sentences = list(core)
    while _words(" ".join(sentences)) < target:
        filler = rng.pick(_FILLERS).format(
            place=names["place"],
            adj=rng.pick(_ADJ),
            thing=rng.pick(_THING),
            season=rng.pick(_SEASON),
            mineral=rng.pick(_MINERAL),
            n=10 + rng.below(240),
        )
        if _words(" ".join([*sentences, filler])) > WORDS_MAX - 2:
            break
        sentences.append(filler)
    text = " ".join(sentences)
    if not WORDS_MIN <= _words(text) <= WORDS_MAX:
        extra = f"The people of {names['place']} remember this well."
        text = " ".join(
            [*sentences, extra, extra.replace("remember this well", "tell the story often")]
        )
    return text


@dataclass
class _Chain:
    kind: str
    hop1: str
    hop2: str
    question: str
    answer: str
    subqueries: tuple[str, ...]
    bridge: str
    answer_sentence: str
    weak_subqueries: tuple[str, ...]


def _chain(kind: str, rng: Rng, namer: _Namer) -> _Chain:
    place = namer.place()
    if kind == "person":
        person, stem, city = namer.person(), namer.word(), namer.place()
        lab = f"{stem} {rng.pick(_ORG_TAIL)}"
        field_name = rng.pick(_FIELDS)
        hop1 = _compose(
            rng,
            [
                f"{person} is a senior researcher at the {lab}, where the {field_name} group "
                f"is led by {person.split()[0]}.",
            ],
            {"place": place},
        )
        hop2 = _compose(
            rng,
            [f"The {lab} is headquartered in {city}, a {rng.pick(_ADJ)} town on the coast."],
            {"place": city},
        )
        return _Chain(
            kind,
            hop1,
            hop2,
            f"In which city is the lab where {person} works headquartered?",
            city,
            (
                f"Which lab employs {person}?",
                f"Where is the {lab} headquartered?",
            ),
            f"{person} works at the {lab}.",
            f"The {lab} is headquartered in {city}.",
            (f"Which lab employs {person}?", "Where is that lab headquartered?"),
        )
    if kind == "instrument":
        stem = namer.word()
        thing = f"{stem} {rng.pick(_INSTRUMENT)}"
        maker = f"{namer.word()} {rng.pick(_MAKER_TAIL)}"
        founder, year = namer.person(), namer.year()
        hop1 = _compose(
            rng,
            [f"The {thing} is a precision instrument manufactured by {maker}."],
            {"place": place},
        )
        hop2 = _compose(
            rng, [f"{maker} was founded by {founder} in {year}."], {"place": namer.place()}
        )
        return _Chain(
            kind,
            hop1,
            hop2,
            f"Who founded the company that manufactures the {thing}?",
            founder,
            (f"Which company manufactures the {thing}?", f"Who founded {maker}?"),
            f"The {thing} is made by {maker}.",
            founder,
            (f"Which company manufactures the {thing}?", "Who founded that company?"),
        )
    if kind == "river":
        river, town, year = f"{namer.word()} River", namer.place(), namer.year()
        hop1 = _compose(
            rng,
            [f"The {river} flows slowly past the town of {town} before reaching the sea."],
            {"place": town},
        )
        hop2 = _compose(
            rng,
            [f"The town of {town} was founded in {year} by a group of boat builders."],
            {"place": town},
        )
        return _Chain(
            kind,
            hop1,
            hop2,
            f"In what year was the town beside the {river} founded?",
            year,
            (f"Which town lies beside the {river}?", f"When was {town} founded?"),
            f"The {river} flows past the town of {town}.",
            year,
            (f"Which town lies beside the {river}?", "When was that town founded?"),
        )
    novel = f"The {rng.pick(_NOVEL_ADJ)} {rng.pick(_NOVEL_NOUN)} of {namer.word()}"
    author, birthplace = namer.person(), namer.place()
    hop1 = _compose(rng, [f"{novel} is a novel written by {author}."], {"place": place})
    hop2 = _compose(
        rng,
        [f"{author} was born in {birthplace} and wrote most books near the harbor."],
        {"place": birthplace},
    )
    return _Chain(
        kind,
        hop1,
        hop2,
        f"Where was the author of {novel} born?",
        birthplace,
        (f"Who wrote {novel}?", f"Where was {author} born?"),
        f"{novel} was written by {author}.",
        f"{author} was born in {birthplace}.",
        (f"Who wrote {novel}?", "Where was that author born?"),
    )


KINDS = ("person", "instrument", "river", "novel")


def build_world(seed: int) -> World:
    """420 fictional documents and 24 two-hop questions, identical on every call."""
    rng, namer = Rng(seed, "world"), _Namer(Rng(seed, "names"))
    raw: list[tuple[str, str]] = []  # (role, text); role is "gold1:<n>", "gold2:<n>" or "other"
    chains: list[_Chain] = []
    per_kind = QUESTIONS // len(KINDS)
    for kind in KINDS:
        for n in range(per_kind * 4):
            chain = _chain(kind, rng, namer)
            if n < per_kind:
                chains.append(chain)
                raw.append((f"gold1:{len(chains) - 1}", chain.hop1))
                raw.append((f"gold2:{len(chains) - 1}", chain.hop2))
            else:
                raw.append(("other", chain.hop1))
                raw.append(("other", chain.hop2))
    for chain in list(chains):
        for _ in range(2):  # near-misses: same topic words, different entities
            clone = _chain(chain.kind, rng, namer)
            raw.append(("other", clone.hop1))
    while len(raw) < CORPUS_DOCS:
        place = namer.place()
        core = [
            f"The {rng.pick(_MINERAL)} market of {place} is run by {namer.person()}, who "
            f"{rng.pick(_ROLE)}."
        ]
        raw.append(("other", _compose(rng, core, {"place": place})))
    if len(raw) != CORPUS_DOCS:
        raise AssertionError(f"world has {len(raw)} documents, expected {CORPUS_DOCS}")
    order = rng.shuffled(list(range(len(raw))))
    ids = {index: f"doc-{pos + 1:04d}" for pos, index in enumerate(order)}
    docs = [Doc(ids[i], raw[i][1]) for i in range(len(raw))]
    docs.sort(key=lambda d: d.id)
    gold: dict[str, str] = {role: ids[i] for i, (role, _) in enumerate(raw) if role != "other"}
    questions: list[Question] = []
    for n in rng.shuffled(list(range(len(chains)))):
        chain = chains[n]
        number = len(questions) + 1
        weak = number % 5 == 3
        questions.append(
            Question(
                id=f"sbx03-q-{number:03d}",
                kind=chain.kind,
                text=chain.question,
                answer=chain.answer,
                gold_doc_ids=(gold[f"gold1:{n}"], gold[f"gold2:{n}"]),
                subqueries=chain.weak_subqueries if weak else chain.subqueries,
                bridge=chain.bridge,
                answer_sentence=chain.answer_sentence,
                weak=weak,
            )
        )
    world = World(seed, docs, questions)
    problems = check_world(world)
    if problems:
        raise AssertionError("; ".join(problems))
    return world


def check_world(world: World) -> list[str]:
    errors: list[str] = []
    if len(world.docs) != CORPUS_DOCS:
        errors.append(f"expected {CORPUS_DOCS} documents, found {len(world.docs)}")
    if len({d.id for d in world.docs}) != len(world.docs):
        errors.append("duplicate document ids")
    if len({d.text for d in world.docs}) != len(world.docs):
        errors.append("duplicate document texts")
    if len(world.questions) != QUESTIONS:
        errors.append(f"expected {QUESTIONS} questions, found {len(world.questions)}")
    for doc in world.docs:
        n = _words(doc.text)
        if not WORDS_MIN <= n <= WORDS_MAX:
            errors.append(f"{doc.id}: {n} words outside {WORDS_MIN}-{WORDS_MAX}")
        if FORBIDDEN_TEXT.search(doc.text):
            errors.append(f"{doc.id}: contains a forbidden term or character")
    for q in world.questions:
        missing = [gid for gid in q.gold_doc_ids if gid not in world.by_id]
        errors += [f"{q.id}: gold document {gid} does not exist" for gid in missing]
        if not missing and q.answer.lower() not in world.by_id[q.gold_doc_ids[1]].text.lower():
            errors.append(f"{q.id}: the answer is not stated in its second gold document")
        for text in (q.text, q.answer, q.bridge, q.answer_sentence, *q.subqueries):
            if FORBIDDEN_TEXT.search(text):
                errors.append(f"{q.id}: forbidden term in {text!r}")
    return errors
