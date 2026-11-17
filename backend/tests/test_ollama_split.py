"""Splitting one upload into several forms (app/ollama_split.py): women's and
girls' pre/post tests, English and Arabic versions paired into bilingual
forms. The local model is stubbed with fixed answers - these check the code
around it: checking its labels, filling gaps, pairing languages.

Run from backend/:  python -m unittest tests.test_ollama_split -v
"""

import unittest
from unittest import mock

from app import ollama_split, pre_post_export
from app.indicator_models import IndicatorQuestion

# What the model answers per title: (who, who_en, when, when_en).
MODEL = {
    "Women - Pre-test": ("Women", "women", "Pre-test", "pre-test"),
    "Women - Post-test": ("Women", "women", "Post-test", "post-test"),
    "Girls - Pre-test": ("Girls", "girls", "Pre-test", "pre-test"),
    "Girls - Post-test": ("Girls", "girls", "Post-test", "post-test"),
    # gemma3 sometimes leaves the "English" in Arabic - the built-in keys still pair them.
    "النساء - الاختبار القبلي": ("النساء", "women", "الاختبار القبلي", "الاختبار القبلي"),
    "النساء - الاختبار البعدي": ("النساء", "women", "الاختبار البعدي", "post-test"),
    "الفتيات - الاختبار القبلي": ("الفتيات", "girls", "الاختبار القبلي", "pre-test"),
    "الفتيات - الاختبار البعدي": ("الفتيات", "الفتيات", "الاختبار البعدي", "post-test"),
    "Women Pre-test": ("Women", "women", "Pre-test", "pre-test"),
    "Girls Pre-test": ("Girls", "girls", "Pre-test", "pre-test"),
    "Post-test": ("", "", "Post-test", "post-test"),
    "Knowledge": ("Women", "women", "", ""),  # wrong - "Women" isn't in the title, so it's ignored
    "Practices": ("", "", "", ""),
    "Demographics": ("Demographics", "", "", ""),  # hedging: a "who" with no English - ignored
    "المعرفة": ("", "", "", ""),
}


def _fake_model(titles):
    return {
        title: dict(zip(("who", "who_en", "when", "when_en"), MODEL.get(title, ("", "", "", ""))))
        for title in titles
    }


def _questions(sections):
    """[(section title, number of questions, "en" | "ar")] -> (questions, group_names).
    Arabic questions look like they do after pre_post_export's reassignment:
    the text in text_ar. A title used twice is one section, like the parsers make it."""
    questions, group_names, ids = [], {}, {}
    for number, (title, count, language) in enumerate(sections, start=1):
        group_id = ids.setdefault(title, f"section-{len(ids) + 1}")
        group_names[group_id] = title
        for i in range(count):
            text = f"Q{i + 1} {title}"
            questions.append(IndicatorQuestion(
                id=f"s{number}q{i + 1}", sector_id=group_id, indicator_group_id=group_id,
                indicator=title if language == "en" else "", indicator_ar=title if language == "ar" else None,
                text=text if language == "en" else "", text_ar=text if language == "ar" else None,
                answer_type="text",
            ))
    return questions, group_names


def _split(sections):
    with mock.patch.object(ollama_split, "_ask_model", side_effect=_fake_model):
        return ollama_split.split_questions(*_questions(sections))


BILINGUAL_DOCUMENT = [
    ("Women - Pre-test", 2, "en"), ("Women - Post-test", 2, "en"),
    ("Girls - Pre-test", 2, "en"), ("Girls - Post-test", 2, "en"),
    ("النساء - الاختبار القبلي", 2, "ar"), ("النساء - الاختبار البعدي", 2, "ar"),
    ("الفتيات - الاختبار القبلي", 2, "ar"), ("الفتيات - الاختبار البعدي", 2, "ar"),
]


class SplitTest(unittest.TestCase):
    def test_women_girls_pre_post_in_english_and_arabic_become_four_bilingual_forms(self):
        forms, notes = _split(BILINGUAL_DOCUMENT)
        self.assertEqual(notes, [])
        self.assertEqual([(f["title"], f["title_ar"], f["language"]) for f in forms], [
            ("Women - Pre-test", "النساء - الاختبار القبلي", "both"),
            ("Women - Post-test", "النساء - الاختبار البعدي", "both"),
            ("Girls - Pre-test", "الفتيات - الاختبار القبلي", "both"),
            ("Girls - Post-test", "الفتيات - الاختبار البعدي", "both"),
        ])
        # English question ids, each paired with its Arabic twin in the same position.
        self.assertEqual(forms[0]["question_ids"], ["s1q1", "s1q2"])
        self.assertEqual(forms[0]["translations"], {"s1q1": "s5q1", "s1q2": "s5q2"})
        self.assertEqual(forms[3]["translations"], {"s4q1": "s8q1", "s4q2": "s8q2"})

    def test_versions_that_dont_line_up_stay_separate_with_a_note(self):
        sections = list(BILINGUAL_DOCUMENT)
        sections[4] = ("النساء - الاختبار القبلي", 3, "ar")  # one extra Arabic question
        forms, notes = _split(sections)
        self.assertEqual(len(forms), 5)
        self.assertEqual([f["title"] for f in forms[:2]],
                         ["Women - Pre-test (English)", "النساء - الاختبار القبلي (Arabic)"])
        self.assertEqual(len(notes), 1)
        self.assertIn("(2 and 3)", notes[0])

    def test_group_written_once_carries_on_to_the_next_heading(self):
        # "Women" heads the pre-test only; the post-test after it is still the women's.
        forms, _notes = _split([
            ("Women Pre-test", 1, "en"), ("Post-test", 1, "en"),
            ("Girls Pre-test", 1, "en"), ("Post-test", 1, "en"),
        ])
        self.assertEqual([(f["title"], f["question_ids"]) for f in forms], [
            ("Women - Pre-test", ["s1q1"]), ("Women - Post-test", ["s2q1"]),
            ("Girls - Pre-test", ["s3q1"]), ("Girls - Post-test", ["s4q1"]),
        ])

    def test_topic_sections_join_the_test_they_sit_in(self):
        forms, _notes = _split([
            ("Women - Pre-test", 1, "en"), ("Knowledge", 1, "en"), ("Practices", 1, "en"),
            ("Women - Post-test", 1, "en"),
        ])
        self.assertEqual([f["question_ids"] for f in forms], [["s1q1", "s2q1", "s3q1"], ["s4q1"]])

    def test_topics_only_stay_one_form(self):
        forms, notes = _split([("Demographics", 1, "en"), ("Knowledge", 2, "en"), ("Practices", 1, "en")])
        self.assertEqual([(f["title"], f["question_ids"]) for f in forms], [("", ["s1q1", "s2q1", "s2q2", "s3q1"])])
        self.assertEqual(notes, [])

    def test_english_and_arabic_versions_of_one_questionnaire_become_one_bilingual_form(self):
        forms, _notes = _split([("Knowledge", 2, "en"), ("المعرفة", 2, "ar")])
        self.assertEqual(len(forms), 1)
        self.assertEqual(forms[0]["translations"], {"s1q1": "s2q1", "s1q2": "s2q2"})

    def test_one_section_never_asks_the_model(self):
        with mock.patch.object(ollama_split, "_ask_model") as model:
            forms, _notes = ollama_split.split_questions(*_questions([("Survey", 3, "en")]))
        model.assert_not_called()
        self.assertEqual(len(forms), 1)


class AlternatingDocumentTest(unittest.TestCase):
    """The real layout: English women's part, its Arabic version (which never
    says "women"), English girls' part, its Arabic version. Each part has a
    "pre and post-test" scale and "post-test only" reflection questions."""

    ANSWERS = {
        "Pre and post-test for women": ("women", "women", "pre and post-test", "pre and post-test"),
        "Reflection Questions (Post-Test Only)": ("", "", "Post-Test Only", "post-test"),
        "الاستبيان القبلي والبعدي": ("", "", "القبلي والبعدي", "القبلي والبعدي"),
        "أسئلة للتأمل (بعد انتهاء البرنامج فقط)": ("", "", "بعد انتهاء البرنامج", "after the program"),
        "Pre and post-test for adolescent girls": ("adolescent girls", "adolescent girls", "Pre and post-test", "pre and post-test"),
        "الاستبيان القبلي والبعدي للفتيات المراهقات": ("الفتيات المراهقات", "adolescent girls", "القبلي والبعدي", "pre and post-test"),
    }

    def _split(self, sections):
        def model(titles):
            return {t: dict(zip(("who", "who_en", "when", "when_en"), self.ANSWERS.get(t, ("", "", "", "")))) for t in titles}

        with mock.patch.object(ollama_split, "_ask_model", side_effect=model):
            return ollama_split.split_questions(*_questions(sections))

    def test_four_bilingual_forms_pre_separate_from_post(self):
        forms, notes = self._split([
            ("Pre and post-test for women", 3, "en"), ("Reflection Questions (Post-Test Only)", 2, "en"),
            ("الاستبيان القبلي والبعدي", 3, "ar"), ("أسئلة للتأمل (بعد انتهاء البرنامج فقط)", 2, "ar"),
            ("Pre and post-test for adolescent girls", 4, "en"), ("Reflection Questions (Post-Test Only)", 2, "en"),
            ("الاستبيان القبلي والبعدي للفتيات المراهقات", 4, "ar"), ("أسئلة للتأمل (بعد انتهاء البرنامج فقط)", 2, "ar"),
        ])
        self.assertEqual(notes, [])
        self.assertEqual([(f["title"], f["title_ar"], f["language"]) for f in forms], [
            ("Women - Pre-test", "النساء - الاختبار القبلي", "both"),
            ("Women - Post-test", "النساء - الاختبار البعدي", "both"),
            ("Adolescent girls - Pre-test", "الفتيات المراهقات - الاختبار القبلي", "both"),
            ("Adolescent girls - Post-test", "الفتيات المراهقات - الاختبار البعدي", "both"),
        ])
        # The women's Arabic reflection pairs with the women's English one, not the girls'.
        self.assertEqual(forms[1]["translations"], {"s2q1": "s4q1", "s2q2": "s4q2"})
        self.assertEqual(forms[3]["translations"], {"s6q1": "s8q1", "s6q2": "s8q2"})

    def test_english_and_arabic_in_separate_files_pair_up(self):
        english, english_names = _questions([("Pre and post-test for women", 2, "en")])
        arabic, arabic_names = _questions([("الاستبيان القبلي والبعدي", 2, "ar")])
        arabic = [q.model_copy(update={"id": "f2_" + q.id}) for q in arabic]

        def model(titles):
            return {t: dict(zip(("who", "who_en", "when", "when_en"), self.ANSWERS.get(t, ("", "", "", "")))) for t in titles}

        with mock.patch.object(ollama_split, "_ask_model", side_effect=model):
            forms, _notes = ollama_split.split_documents([
                (english, english_names, "woman pre english"), (arabic, arabic_names, "woman pre arabic"),
            ])
        self.assertEqual(len(forms), 1)
        self.assertEqual(forms[0]["language"], "both")
        self.assertEqual(forms[0]["translations"], {"s1q1": "f2_s1q1", "s1q2": "f2_s1q2"})


class KeyTest(unittest.TestCase):
    def test_arabic_prefixes_and_spellings_match(self):
        self.assertEqual(ollama_split._key("", "للنساء"), "women")
        self.assertEqual(ollama_split._key("pre test", "Pre test"), "pre-test")
        self.assertTrue(ollama_split._appears_in("النساء", "الاختبار القبلي للنساء"))
        self.assertFalse(ollama_split._appears_in("Women", "Knowledge"))


class MergeTranslationsTest(unittest.TestCase):
    def test_arabic_twin_text_and_choices_join_the_english_question(self):
        english = IndicatorQuestion(id="e1", sector_id="g1", indicator_group_id="g1", indicator="Women - Pre-test",
                                    text="Do you keep a budget?", answer_type="single_choice",
                                    suggested_answers=["Yes", "No"])
        arabic = IndicatorQuestion(id="a1", sector_id="g2", indicator_group_id="g2", indicator="",
                                   indicator_ar="النساء - الاختبار القبلي", text="", text_ar="هل تحتفظين بميزانية؟",
                                   answer_type="single_choice", suggested_answers_ar=["نعم", "لا"])
        merged = pre_post_export._merge_translations([english, arabic], {"e1": "a1"})
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].text_ar, "هل تحتفظين بميزانية؟")
        self.assertEqual(merged[0].suggested_answers_ar, ["نعم", "لا"])
        self.assertEqual(merged[0].indicator_ar, "النساء - الاختبار القبلي")


if __name__ == "__main__":
    unittest.main()
