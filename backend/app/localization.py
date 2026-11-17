"""Picks English, Arabic, or "both" text for a requested export language.
Used once, in main.py's `_load_selection`, to bake the builder's language
choice into the questions and sector/group names before they reach any of
the four export builders (.xlsx, .docx, .pdf, XLSForm) - so none of those
need to know languages exist at all."""

from typing import List, Optional

from .indicator_models import IndicatorQuestion, Language


def pick(en: Optional[str], ar: Optional[str], language: Language, sep: str = "\n") -> Optional[str]:
    if language == "ar":
        return ar or en
    if language == "both":
        if ar and ar != en:
            return f"{en}{sep}{ar}" if en else ar
        return en or ar
    # Bank data always has "en" filled in, but a Pre/Post upload that was
    # entirely in Arabic (and never translated) can leave it empty - fall
    # back to "ar" rather than showing nothing.
    return en or ar


def pick_list(en: List[str], ar: List[str], language: Language) -> List[str]:
    if language == "ar":
        return ar or en
    if language == "en":
        return en or ar
    # "both": pair up same-length lists option-by-option; otherwise just
    # show every English choice followed by every Arabic one.
    if en and len(ar) == len(en):
        return [f"{e} / {a}" if a and a != e else e for e, a in zip(en, ar)]
    return en + [a for a in ar if a not in en]


def localize_question(q: IndicatorQuestion, language: Language) -> IndicatorQuestion:
    return q.model_copy(
        update={
            "text": pick(q.text, q.text_ar, language) or q.text,
            "suggested_answers": pick_list(q.suggested_answers, q.suggested_answers_ar, language),
            "hint": pick(q.hint, q.hint_ar, language),
            "indicator": pick(q.indicator, q.indicator_ar, language) or q.indicator,
        }
    )
