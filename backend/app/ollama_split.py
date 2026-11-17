"""Immediate Generation: asks the AI model (Gemma 4 on OpenRouter by default) to
split uploaded documents into separate forms - e.g. a file holding a women's
and a girls' pre/post test, each in English AND Arabic, becomes four
bilingual forms (Women - Pre-test, Women - Post-test, Girls - Pre-test,
Girls - Post-test) that can be downloaded as separate XLSForms or submitted
as separate KoboToolbox projects.

The model never rewrites questions. It reads each section title the parsers
(pre_post_export) found - and each file's name - and only says WHO the
section is for (women, girls, النساء, الفتيات...) and WHEN it is used
(pre-test, post-test, القبلي, البعدي...), plus both in English. Asked for
exactly that, gemma3 got 15/15 test titles right in both languages. The code
does the rest:

1. Keeps a label only if it really appears in the title (so the model can't
   invent one) - Arabic article prefixes don't matter (النساء = للنساء). A
   file's name counts for its sections when none of them names who/when.
2. Pairs each Arabic section with its English twin: the first unpaired
   English section asking the same questions (same types and number of
   choices) whose who/when doesn't contradict it. The pair becomes one
   bilingual part - `translations` maps each English question id to its
   Arabic twin. This works whether the document alternates English and
   Arabic, has an English part then an Arabic part, or comes as separate files.
3. Fills gaps from the parts around it in the same file and language: an
   Arabic part that never says "women" takes it from its English twin; a
   "Post-Test Only" part after "Pre and post-test for women" is the women's.
4. Separates pre from post: a group with a "pre and post-test" part and a
   "post-test only" part asks the first one before - it's the pre-test.
5. Makes one form per file + who + when + language. English and Arabic
   versions that couldn't be paired stay separate forms, and `notes` says why.

A document with no groups or moments in its titles stays one form (or one
bilingual form when it's an English and an Arabic version of the same thing).
The page shows the result for review; questions can be moved, forms renamed
or merged before anything is generated.

The model is Gemma 4 on OpenRouter (free), or a local Ollama model with
AI_PROVIDER=ollama - see ai_client.py and backend/.env.example.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from . import ai_client
from .indicator_models import IndicatorQuestion

_ARABIC_RE = re.compile(r"[؀-ۿݐ-ݿ]")
_LANGUAGE_NAMES = {"en": "English", "ar": "Arabic", "both": "English + Arabic"}

_SYSTEM_PROMPT = """You read section titles from a survey document (English or Arabic) and pull out
WHO the questionnaire is for and WHEN it is used.

For each title answer:
- "who": the population words exactly as written in the title (women, men, girls, boys,
  youth, adolescents, farmers, caregivers, النساء, الرجال, الفتيات, الفتيان, الشباب...),
  or "" if the title names no population.
- "who_en": that population in English, plural, lowercase ("women", "girls"...), or "".
- "when": the moment words exactly as written (pre-test, post-test, baseline, endline,
  before, after, الاختبار القبلي, الاختبار البعدي, القبلي, البعدي...), or "".
- "when_en": that moment in English, lowercase ("pre-test", "post-test", "baseline"...), or "".
Topics such as Knowledge, Practices, Demographics, Health, المعرفة, الممارسات are neither
who nor when. Most topic-only titles give "" for everything.
Answer with JSON only."""

_SCHEMA = {
    "type": "object",
    "properties": {
        "titles": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "number": {"type": "integer"},
                    "who": {"type": "string"},
                    "who_en": {"type": "string"},
                    "when": {"type": "string"},
                    "when_en": {"type": "string"},
                },
                "required": ["number", "who", "who_en", "when", "when_en"],
            },
        }
    },
    "required": ["titles"],
}

# Different spellings of the same group/moment -> one key, so "Woman" and
# "women", "pretest" and "pre-test" match.
_SAME_AS = {
    "woman": "women", "female": "women", "females": "women",
    "man": "men", "male": "men", "males": "men",
    "girl": "girls", "boy": "boys",
    "pre": "pre-test", "pretest": "pre-test", "pre test": "pre-test", "before": "pre-test",
    "post": "post-test", "posttest": "post-test", "post test": "post-test", "after": "post-test",
    "post-test only": "post-test", "after the program": "post-test", "end of the program": "post-test",
}
# Common Arabic groups/moments -> the same keys as their English versions, so
# an Arabic section pairs with its English twin even when the model leaves
# its "English" in Arabic (gemma3 sometimes does). Matched on word stems
# (article prefixes removed); anything not listed uses the model's English.
_ARABIC_KEYS = [
    ("قبلي", "pre-test"), ("بعدي", "post-test"), ("بعد انتهاء", "post-test"), ("قبل بدء", "pre-test"),
    ("قبل البدء", "pre-test"), ("خط اساس", "baseline"), ("خط أساس", "baseline"),
    ("مراهقات", "adolescent girls"), ("نساء", "women"), ("سيدات", "women"), ("رجال", "men"),
    ("فتيات", "girls"), ("بنات", "girls"), ("فتيان", "boys"), ("صبيان", "boys"), ("أولاد", "boys"),
    ("شباب", "youth"), ("مزارعين", "farmers"), ("مزارعون", "farmers"),
]


# Asked both before and after ("Pre and post-test", "القبلي والبعدي").
_PRE_POST = "pre/post-test"
_KNOWN_KEYS = set(_SAME_AS.values()) | {key for _arabic, key in _ARABIC_KEYS} | {_PRE_POST}
# Form titles for well-known keys, (English, Arabic).
_DISPLAY = {
    "women": ("Women", "النساء"), "men": ("Men", "الرجال"), "girls": ("Girls", "الفتيات"),
    "boys": ("Boys", "الفتيان"), "adolescent girls": ("Adolescent girls", "الفتيات المراهقات"),
    "youth": ("Youth", "الشباب"), "farmers": ("Farmers", "المزارعون"),
    "pre-test": ("Pre-test", "الاختبار القبلي"), "post-test": ("Post-test", "الاختبار البعدي"),
    "baseline": ("Baseline", "خط الأساس"), _PRE_POST: ("Pre and post-test", "الاختبار القبلي والبعدي"),
}


# The model isn't reachable, is missing, or its answer was unusable (the name
# is from when this only ran on Ollama).
OllamaError = ai_client.AIError


# ---- text helpers -----------------------------------------------------------------


def _normal(text: Optional[str]) -> str:
    """Case, spacing and Arabic diacritics/tatweel don't matter."""
    text = re.sub("[ً-ْـ]", "", text or "")
    return re.sub(r"\s+", " ", text).strip().casefold()


def _stems(text: str) -> str:
    """Arabic words without their article/preposition prefix (النساء, للنساء,
    والنساء -> نساء), so a label matches however the title attaches it."""
    return " ".join(re.sub(r"^(?:وال|بال|كال|فال|لل|ال)(?=\w{2})", "", word) for word in _normal(text).split())


def _appears_in(label: str, title: str) -> bool:
    return bool(label) and _stems(label) in _stems(title)


def _known_key(label: str) -> str:
    """The key of a common Arabic group/moment ("للنساء" -> "women"), or ""."""
    stems = _stems(label)
    return next((key for arabic, key in _ARABIC_KEYS if _stems(arabic) in stems), "")


def _key(english: str, label: str) -> str:
    """The language-independent key of a who/when label: "النساء" and "Women"
    -> "women", "الاختبار القبلي" and "Pre-test" -> "pre-test"."""
    text = re.sub(r"\s+", " ", (english or "").strip().lower())
    stems = _stems(label)
    if ("قبلي" in stems and "بعدي" in stems) or any(
        re.search(r"\bpre\b", t) and re.search(r"\bpost\b", t) for t in (text, _normal(label))
    ):
        return _PRE_POST
    known = _known_key(label)
    if known:
        return known
    if not text or _ARABIC_RE.search(text):  # no usable English - key on the label itself
        text = _stems(label)
    return _SAME_AS.get(text, text)


# ---- sections -----------------------------------------------------------------------


def _sections(questions: List[IndicatorQuestion]) -> List[List[IndicatorQuestion]]:
    """The questions in runs of one section, in document order - a section
    title that comes back later in the file starts a new run."""
    runs: List[List[IndicatorQuestion]] = []
    for q in questions:
        if runs and runs[-1][0].indicator_group_id == q.indicator_group_id:
            runs[-1].append(q)
        else:
            runs.append([q])
    return runs


def _language(run: List[IndicatorQuestion]) -> str:
    """"en", "ar" or "both" (a file that already has both texts per question)."""
    counts = {"en": 0, "ar": 0, "both": 0}
    for q in run:
        has_en = bool(q.text) and not _ARABIC_RE.search(q.text)
        has_ar = bool(q.text_ar) or (bool(q.text) and bool(_ARABIC_RE.search(q.text)))
        counts["both" if has_en and has_ar else "ar" if has_ar else "en"] += 1
    return max(counts, key=lambda language: counts[language])


# ---- the model --------------------------------------------------------------------


def _ask_model(titles: List[str]) -> Dict[str, dict]:
    """{title: {"who", "who_en", "when", "when_en"}} for each distinct title."""
    outline = "Titles:\n" + "\n".join(f'{number}. "{title}"' for number, title in enumerate(titles, start=1))
    answer = ai_client.chat_json(_SYSTEM_PROMPT, outline, _SCHEMA)
    try:
        by_title = {}
        for item in answer["titles"]:
            number = int(item["number"])
            if 1 <= number <= len(titles):
                by_title.setdefault(titles[number - 1], item)
        return by_title
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise OllamaError(f"{ai_client.model_name()} didn't answer with usable JSON - try again.") from error


def _tag(answer: Optional[dict], title: str) -> Dict[str, Tuple[str, str]]:
    """{"who": (key, label), "when": (key, label)} - a part the title doesn't
    really contain comes back as ("", ""), and so does one the model gave no
    English for (that's how it hedges on topics: who "Demographics", who_en
    "") unless it's a common Arabic group/moment."""
    tags = {}
    for part in ("who", "when"):
        label = re.sub(r"\s+", " ", str((answer or {}).get(part) or "")).strip()
        english = str((answer or {}).get(f"{part}_en") or "").strip()
        if label and _appears_in(label, title) and (english or _known_key(label)):
            tags[part] = (_key(english, label), label)
        else:
            tags[part] = ("", "")
    return tags


# ---- sections -> forms --------------------------------------------------------------
#
# A section is one run of questions under one title, in one language. Each
# Arabic section is paired with its English twin (same questions), the pair
# or the lone section is a "unit", and units with the same who + when (in the
# same file) make one form.


def _shape(run: List[IndicatorQuestion]) -> Tuple[Tuple[str, int], ...]:
    """What a section asks, language aside: each question's type and number of choices."""
    return tuple((q.answer_type, len(q.suggested_answers or q.suggested_answers_ar)) for q in run)


def _agree(a: str, b: str) -> bool:
    """Two who/when keys that don't contradict each other. Only two different
    well-known keys contradict ("women" vs "girls"); a pre-and-post section
    goes with either; an empty or unusual key (the model's own wording)
    never blocks a pairing."""
    if not a or not b or a == b or a not in _KNOWN_KEYS or b not in _KNOWN_KEYS:
        return True
    return _PRE_POST in (a, b) and {a, b} <= {_PRE_POST, "pre-test", "post-test"}


def _apply_file_tags(sections: List[dict], file_tags: List[Optional[dict]]) -> None:
    """A file's own name ("girls post arabic.docx") says who/when for its
    sections - but only for a part none of its sections names itself."""
    for index, file_tag in enumerate(file_tags):
        if not file_tag:
            continue
        own = [s for s in sections if s["file"] == index]
        for part in ("who", "when"):
            if file_tag[part][0] and not any(s["tag"][part][0] for s in own):
                for s in own:
                    s["tag"][part] = file_tag[part]


def _pair_translations(sections: List[dict]) -> List[dict]:
    """Units in document order. Each Arabic section pairs with the first
    still-unpaired English section that asks the same questions and doesn't
    contradict its who/when - so English/Arabic alternating, an English part
    then an Arabic part, or separate files all line up the same way."""
    english = [s for s in sections if s["language"] == "en"]
    twin_of: Dict[int, dict] = {}
    for arabic in (s for s in sections if s["language"] == "ar"):
        match = next(
            (
                e for e in english
                if e["position"] not in twin_of and e["shape"] == arabic["shape"]
                and all(_agree(e["tag"][part][0], arabic["tag"][part][0]) for part in ("who", "when"))
            ),
            None,
        )
        if match is not None:
            twin_of[match["position"]] = arabic
            arabic["paired"] = True

    units = []
    for s in sections:
        if s.get("paired"):
            continue
        twin = twin_of.get(s["position"])
        tag = dict(s["tag"])
        if twin is not None:  # the English side wins where both name a part
            tag = {part: s["tag"][part] if s["tag"][part][0] else twin["tag"][part] for part in ("who", "when")}
        units.append({
            "english": s if s["language"] != "ar" else None,
            "arabic": twin if twin is not None else (s if s["language"] == "ar" else None),
            "language": "both" if twin is not None else s["language"],
            "file": s["file"],
            "tag": tag,
        })
    return units


def _fill_gaps(units: List[dict]) -> None:
    """In place: a unit missing its who/when takes it from the units around
    it in the same file and language. `when` doesn't cross a change of `who`
    (the women's post-test isn't the girls' one)."""
    streams: Dict[Tuple[int, str], List[dict]] = {}
    for unit in units:
        streams.setdefault((unit["file"], unit["language"]), []).append(unit["tag"])
    for tags in streams.values():
        _fill(tags, "who")
        blocks: List[List[dict]] = []
        for tag in tags:
            if blocks and blocks[-1][-1]["who"][0] == tag["who"][0]:
                blocks[-1].append(tag)
            else:
                blocks.append([tag])
        for block in blocks:
            _fill(block, "when")


def _fill(items: List[dict], part: str) -> None:
    """Forward-fill `part`; items before the first known value take that value."""
    known = next((item[part] for item in items if item[part][0]), None)
    if known is None:
        return
    current = known
    for item in items:
        if item[part][0]:
            current = item[part]
        else:
            item[part] = current


def _split_pre_from_post(units: List[dict]) -> None:
    """In place: when a group has a "pre and post-test" part and a "post-test
    (only)" part, the first is what's asked before - the pre-test."""
    whens: Dict[str, set] = {}
    for unit in units:
        whens.setdefault(unit["tag"]["who"][0], set()).add(unit["tag"]["when"][0])
    for unit in units:
        found = whens[unit["tag"]["who"][0]]
        if unit["tag"]["when"][0] == _PRE_POST and "post-test" in found:
            unit["tag"]["when"] = ("pre-test", "")


def _display(key: str, label: str, language: str) -> str:
    """How a who/when key reads in a form title, in English or Arabic."""
    if key in _DISPLAY:
        return _DISPLAY[key][0 if language == "en" else 1]
    if label and bool(_ARABIC_RE.search(label)) == (language == "ar"):
        return label[:1].upper() + label[1:]
    return key[:1].upper() + key[1:] if language == "en" and not _ARABIC_RE.search(key) else ""


def _label(section: Optional[dict], part: str, key: str) -> str:
    if section is None or section["tag"][part][0] != key:
        return ""
    return section["tag"][part][1]


def _titles(units: List[dict]) -> Tuple[str, str]:
    """(English title, Arabic title) of a form: who - when."""
    first = units[0]
    keys = [first["tag"]["who"][0], first["tag"]["when"][0]]
    english = " - ".join(t for t in (_display(k, _label(first["english"], p, k), "en") for k, p in zip(keys, ("who", "when"))) if t)
    arabic = " - ".join(t for t in (_display(k, _label(first["arabic"], p, k), "ar") for k, p in zip(keys, ("who", "when"))) if t)
    return english, arabic


def split_questions(questions: List[IndicatorQuestion], group_names: Dict[str, str]) -> Tuple[List[dict], List[str]]:
    """One document - see split_documents."""
    return split_documents([(questions, group_names, "")])


def split_documents(documents: List[Tuple[List[IndicatorQuestion], Dict[str, str], str]]) -> Tuple[List[dict], List[str]]:
    """(forms, notes) for one or more documents - (questions, group_names,
    file title) each, in upload order. forms: [{"title", "title_ar",
    "language", "question_ids", "translations", "file"}] in document order -
    a single entry with an empty title when it's all one questionnaire.
    notes: anything the person should know, e.g. an English and Arabic
    version that couldn't be paired. One model call covers every document."""
    sections: List[dict] = []
    for file_index, (questions, group_names, _file_title) in enumerate(documents):
        for run in _sections(questions):
            sections.append({
                "file": file_index,
                "position": len(sections),
                "questions": run,
                "title": group_names.get(run[0].indicator_group_id, run[0].indicator_group_id),
                "language": _language(run),
                "shape": _shape(run),
            })
    if not sections:
        return [], []
    file_titles = [file_title for _q, _g, file_title in documents]
    if len(sections) == 1:  # one section can only be one form - no need to ask
        units = _pair_translations([{**sections[0], "tag": {"who": ("", ""), "when": ("", "")}}])
        return _forms(units, file_titles, notes=[]), []

    answers = _ask_model(list(dict.fromkeys([s["title"] for s in sections] + [t for t in file_titles if t])))
    for s in sections:
        s["tag"] = _tag(answers.get(s["title"]), s["title"])
    _apply_file_tags(sections, [_tag(answers.get(t), t) if t else None for t in file_titles])
    units = _pair_translations(sections)
    _fill_gaps(units)
    _split_pre_from_post(units)
    notes: List[str] = []
    return _forms(units, file_titles, notes), notes


def _forms(units: List[dict], file_titles: List[str], notes: List[str]) -> List[dict]:
    # One form per file + who + when + language, in order of first appearance.
    groups: Dict[Tuple[int, str, str, str], List[dict]] = {}
    for unit in units:
        groups.setdefault((unit["file"], unit["tag"]["who"][0], unit["tag"]["when"][0], unit["language"]), []).append(unit)

    # An English and an Arabic form for the same who + when that didn't pair
    # up: say so, and list the Arabic one right after its English twin.
    order = [key for key in groups if not (key[3] == "ar" and (key[0], key[1], key[2], "en") in groups)]
    for key in list(order):
        twin = (key[0], key[1], key[2], "ar")
        if key[3] == "en" and twin in groups:
            order.insert(order.index(key) + 1, twin)
    groups = {key: groups[key] for key in order}
    for (file, who, when, language), group in groups.items():
        twin = groups.get((file, who, when, "en")) if language == "ar" else None
        if twin:
            english_count = sum(len(u["english"]["questions"]) for u in twin)
            arabic_count = sum(len(u["arabic"]["questions"]) for u in group)
            name = _titles(group)[0] or "the form"
            notes.append(
                f'The English and Arabic versions of "{name}" don\'t ask the same questions '
                f"({english_count} and {arabic_count}), so they stay separate forms."
            )

    languages = {unit["language"] for unit in units}
    several_files = len(file_titles) > 1
    forms = []
    for (file, _who, _when, language), group in groups.items():
        question_ids, translations = [], {}
        for unit in group:
            if unit["language"] == "both":
                english, arabic = unit["english"]["questions"], unit["arabic"]["questions"]
                question_ids += [q.id for q in english]
                translations.update({e.id: a.id for e, a in zip(english, arabic)})
            else:
                question_ids += [q.id for q in (unit["english"] or unit["arabic"])["questions"]]
        title, title_ar = _titles(group)
        if language == "ar":
            title = title_ar or title
        forms.append({
            "title": title, "title_ar": title_ar if language == "both" else "", "language": language,
            "question_ids": question_ids, "translations": translations, "file": file,
        })

    if len(forms) == 1 and not several_files:  # one questionnaire (maybe English + Arabic) - not a split
        forms[0]["title"] = forms[0]["title_ar"] = ""
        return forms
    for number, form in enumerate(forms, start=1):
        if several_files and not form["title"]:
            form["title"] = file_titles[form["file"]]
        if len(languages - {"both"}) > 1 or ("both" in languages and len(languages) > 1):
            # A document in more than one language: say which one a lone form is in.
            if form["language"] in ("en", "ar"):
                name = _LANGUAGE_NAMES[form["language"]]
                form["title"] = f"{form['title']} ({name})" if form["title"] else f"{name} version"
        if not form["title"]:
            form["title"] = f"Form {number}"
    unique_titles(forms)
    return forms


def unique_titles(forms: List[dict]) -> None:
    """In place: a title used twice gets the form's number after it."""
    seen = set()
    for number, form in enumerate(forms, start=1):
        while form["title"] and form["title"] in seen:
            form["title"] = f"{form['title']} ({number})"
        seen.add(form["title"])
