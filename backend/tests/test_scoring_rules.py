"""Scoring Calculation: the uploaded scoring Excel is read whatever its
layout - a plain Answer | Score table, a questionnaire with a SCORE column
written as text ("Yes (1)"), Arabic headers below a title, an XLSForm
choices sheet, or scores written next to the answers with no score column.

Run from backend/:  python -m unittest tests.test_scoring_rules -v
"""

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from app import kobo_scoring


def _xlsx(*sheets):
    """Each sheet is a list of rows; returns the workbook's bytes."""
    wb = Workbook()
    wb.remove(wb.active)
    for index, rows in enumerate(sheets):
        ws = wb.create_sheet(f"Sheet{index + 1}")
        for row in rows:
            ws.append(row)
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _scores(file_bytes):
    rules, _lookup, _warnings = kobo_scoring.parse_scoring_rules(file_bytes)
    return [(rule.get("question"), rule["answer"], rule["score"]) for rule in rules]


class ScoringFileLayoutsTest(unittest.TestCase):
    def test_plain_answer_score_table(self):
        self.assertEqual(_scores(_xlsx([["Answer", "Score"], ["Yes", 1], ["No", 0]])), [
            (None, "Yes", 1.0), (None, "No", 0.0),
        ])

    def test_questionnaire_with_text_scores_and_a_maximum_column(self):
        file_bytes = _xlsx([
            ["QUESTION", "CHOICES", "SCORE", "MAXIMUM \nSCORE"],
            ["Basic Personal Information", None, None, None],
            ["Full Name", None, None, None],
            ["1-Do you have difficulty seeing?\n", "No difficulty\nSome difficulty", "No difficulty (0)\nSome difficulty (1) ", 1],
            ["Average monthly income (USD)", "<150 USD\n>= 300 USD", "<150 = 2 \n>= 300 = 0 ", 2],
        ])
        rules, _lookup, warnings = kobo_scoring.parse_scoring_rules(file_bytes)
        self.assertEqual(warnings, [])  # unscored questions (Full Name) aren't errors
        self.assertEqual([(r["answer"], r["score"]) for r in rules], [
            ("No difficulty", 0.0), ("Some difficulty", 1.0),
            ("<150", 2.0), ("<150 USD", 2.0), (">= 300", 0.0), (">= 300 USD", 0.0),
        ])
        self.assertEqual(rules[0]["question"], "1-Do you have difficulty seeing?")

    def test_arabic_headers_below_a_title_with_one_score_per_row(self):
        file_bytes = _xlsx([
            ["مفتاح التصحيح"],
            [],
            ["السؤال", "الإجابة", "الدرجة"],
            ["هل تعمل حاليا؟", "نعم", 2],
            [None, "لا", 0],  # same question, carried down
        ])
        self.assertEqual(_scores(file_bytes), [
            ("هل تعمل حاليا؟", "نعم", 2.0), ("هل تعمل حاليا؟", "لا", 0.0),
        ])

    def test_xlsform_choices_sheet_takes_every_language(self):
        survey = [["type", "name", "label::English (en)"], ["select_one yn", "q1", "Do you work?"]]
        choices = [
            ["list_name", "name", "label::English (en)", "label::Arabic (ar)", "score"],
            ["yn", "yes", "Yes", "نعم", 1],
            ["yn", "no", "No", "لا", 0],
        ]
        self.assertEqual(_scores(_xlsx(survey, choices)), [
            (None, "Yes", 1.0), (None, "نعم", 1.0), (None, "No", 0.0), (None, "لا", 0.0),
        ])

    def test_scores_written_after_the_answers_without_a_score_column(self):
        file_bytes = _xlsx([
            ["Pre-test answer key"],
            ["Did you attend every session?", "Yes (2) / No (0)"],
            ["How useful was it?", "Very useful = 3, Somewhat = 1, Not useful = 0"],
        ])
        self.assertEqual(_scores(file_bytes), [
            ("Did you attend every session?", "Yes", 2.0),
            ("Did you attend every session?", "No", 0.0),
            ("How useful was it?", "Very useful", 3.0),
            ("How useful was it?", "Somewhat", 1.0),
            ("How useful was it?", "Not useful", 0.0),
        ])

    def test_a_file_without_any_scores_is_refused(self):
        with self.assertRaises(kobo_scoring.ScoringError):
            kobo_scoring.parse_scoring_rules(_xlsx([["Question", "Answer"], ["Do you work?", "Yes"]]))


class PerQuestionScoringTest(unittest.TestCase):
    def test_same_answer_scores_per_question_and_any_language_matches(self):
        _rules, lookup, warnings = kobo_scoring.parse_scoring_rules(_xlsx([
            ["Question", "Choices", "Score"],
            ["1) Have you received support?", "Yes / No", "Yes (0)\nNo (1)"],
            ["2) Were you displaced?", "Yes / No", "Yes (1)\nNo (0)"],
            ["هل لديك عمل؟", "نعم / لا", "نعم (0)\nلا (2)"],
        ]))
        self.assertTrue(any("scores differently" in warning for warning in warnings))

        yes_no = {"y": "Yes", "n": "No"}
        questions = [
            {"name": "support", "label": "Have you received support?", "type": "select_one", "choices": yes_no},
            {"name": "displaced", "label": "Were you displaced?", "type": "select_one", "choices": yes_no},
            # A bilingual form whose first language is English, scored by the Arabic rows.
            {"name": "work", "label": "Do you have a job?", "labels": ["Do you have a job?", "هل لديك عمل؟"],
             "type": "select_one", "choices": yes_no, "choice_labels": {"y": ["Yes", "نعم"], "n": ["No", "لا"]}},
        ]
        result = kobo_scoring.calculate_scores(questions, [{"support": "y", "displaced": "y", "work": "n"}], lookup)
        row = result["rows"][0]
        self.assertEqual((row["Have you received support?"], row["Were you displaced?"], row["Do you have a job?"]), (0.0, 1.0, 2.0))
        self.assertEqual(row["Total Score"], 3.0)
        self.assertEqual(result["unmatched"], [])


class SevereDifficultyTest(unittest.TestCase):
    """A lot of difficulty / Cannot do: 5 points once per respondent."""

    LOOKUP = {kobo_scoring.normalize_answer(a): s for a, s in {
        "No, no difficulty": 0.0, "Yes, some difficulty": 1.0, "Yes, a lot of difficulty": 2.0, "Cannot do at all": 3.0,
        "نعم،صعوبة كبيرة": 2.0, "لا أستطيع القيام بذلك إطلاقًا": 3.0, "لا أستطيع السمع إطلاقًا": 3.0,
    }.items()}

    def _row(self, *answers):
        questions = [{"name": f"q{i}", "label": f"Q{i}", "type": None, "choices": {}} for i in range(len(answers))]
        return kobo_scoring.calculate_scores(questions, [{f"q{i}": a for i, a in enumerate(answers)}], self.LOOKUP)["rows"][0]

    def test_counts_once_however_many_and_of_either_kind(self):
        lot, cannot = "Yes, a lot of difficulty", "Cannot do at all"
        for answers in ([lot], [lot] * 5, [cannot], [cannot] * 5, [lot, cannot],
                        ["نعم,صعوبة كبيرة", "لا أستطيع السمع إطلاقًا", "لا أستطيع القيام بذلك إطلاقًا"],
                        ["Difficulty hearing. Cannot do at all"]):
            self.assertEqual(self._row(*answers)["Total Score"], 5.0, answers)

    def test_mild_answers_add_nothing_next_to_severe_ones(self):
        row = self._row("Yes, a lot of difficulty", "Yes, some difficulty", "Cannot do at all", "Yes, some difficulty")
        self.assertEqual([row[f"Q{i}"] for i in range(4)], [5.0, 0.0, 5.0, 0.0])
        self.assertEqual(row["Total Score"], 5.0)

    def test_no_and_some_difficulty_are_worth_nothing(self):
        answers = ["No, no difficulty", "Yes, some difficulty", "some difficulty", "لا، لا توجد صعوبة",
                   "نعم،بعض الصعوبة", "بعض الصعوبة", "Difficulty seeing. Yes, some difficulty"]
        lookup = {kobo_scoring.normalize_answer(a): 1.0 for a in answers}  # whatever the file says
        for answer in answers:
            questions = [{"name": "q", "label": "Seeing?", "type": None, "choices": {}}]
            result = kobo_scoring.calculate_scores(questions, [{"q": answer}], lookup)
            self.assertEqual((result["rows"][0]["Seeing?"], result["unmatched"]), (0.0, []), answer)

    def test_the_communicating_question_scores_2_and_3_on_top(self):
        english = ("Using your usual (customary) language, do you have difficulty communicating, "
                   "for example understanding or being understood by others?")
        arabic = "عند استخدام لغتك المعتادة، هل تواجه صعوبة في التواصل، مثل فهم الآخرين أو أن يفهمك الآخرون؟"
        lot_ar, cannot_ar = "نعم،صعوبة كبيرة", "لا أستطيع القيام بذلك إطلاقًا"
        for label in (english, arabic, f"7- {english} {arabic}"):
            questions = [{"name": n, "label": l, "type": None, "choices": {}} for n, l in (("c", label), ("s", "Seeing?"), ("h", "Hearing?"))]
            for answer, points in (("No, no difficulty", 0.0), ("Yes, some difficulty", 1.0), ("Yes, a lot of difficulty", 2.0),
                                   ("Cannot do at all", 3.0), (lot_ar, 2.0), (cannot_ar, 3.0)):
                # A file that gives these answers 5 doesn't change it.
                lookup = {k: 5.0 if v >= 2 else v for k, v in self.LOOKUP.items()}
                row = kobo_scoring.calculate_scores(
                    questions, [{"c": answer, "s": "Cannot do at all", "h": "Yes, a lot of difficulty"}], lookup)["rows"][0]
                self.assertEqual((row[label], row["Total Score"]), (points, 5.0 + points), answer)

    def test_none_of_them_adds_nothing(self):
        self.assertEqual(self._row("No, no difficulty", "Yes, some difficulty", None)["Total Score"], 0.0)


class AlreadyScoredTest(unittest.TestCase):
    """Columns whose answers are already scores (numbers) join the total."""

    BANK = [{"question_en": "How many people live in your household? (Household size)",
             "question_ar": "كم عدد الأفراد الذين يعيشون في أسرتك؟", "options_en": "Numeric", "options_ar": "رقم",
             "qtype": "Number / رقم"},
            {"question_en": "Average monthly personal income (USD)", "question_ar": "متوسط الدخل الشخصي الشهري",
             "options_en": "<150\n150-300", "options_ar": "<150\n150-300", "qtype": "Select one / اختيار واحد"}]

    def _score(self, header, *rows, rules=(("Yes", 1), ("No", 0))):
        questions, submissions = kobo_scoring.read_responses(_xlsx([header, *rows]))
        lookup = {kobo_scoring.normalize_answer(a): float(s) for a, s in rules}
        with patch.object(kobo_scoring, "_bank_rows", return_value=self.BANK):
            return kobo_scoring.calculate_scores(questions, submissions, lookup)

    def test_numbers_are_added_to_the_questions_the_file_scores(self):
        result = self._score(["Name", "Job?", "Shelter", "Debt"], ["Rana", "Yes", 3, "2"], ["Eva", "No", 0, 1], ["Ali", "Yes", None, 2.0])
        self.assertEqual([row["Total Score"] for row in result["rows"]], [6.0, 1.0, 3.0])
        self.assertEqual([row["Shelter"] for row in result["rows"]], [3.0, 0.0, None])
        self.assertEqual(result["summary"]["already_scored"], ["Shelter", "Debt"])
        self.assertEqual(result["unmatched"], [])

    def test_severe_difficulty_still_counts_once_next_to_them(self):
        result = self._score(["Seeing?", "Hearing?", "Debt"], ["Cannot do at all", "Cannot do at all", 2], rules=[("Cannot do at all", 3)])
        self.assertEqual(result["rows"][0]["Total Score"], 7.0)

    def test_scores_have_no_range(self):
        result = self._score(["Job?", "Main source of income", "Shelter"], ["Yes", 5, 12], ["No", 2.5, 100], ["Yes", -1, 0])
        self.assertEqual([row["Total Score"] for row in result["rows"]], [18.0, 102.5, 0.0])
        self.assertEqual(result["summary"]["already_scored"], ["Main source of income", "Shelter"])

    def test_a_bank_question_with_choices_can_only_hold_scores(self):
        for header in ("Average monthly personal income (USD)", "4- متوسط الدخل الشخصي الشهري؟"):
            result = self._score(["Job?", header], ["Yes", 2])
            self.assertEqual(result["rows"][0]["Total Score"], 3.0, header)

    def test_other_numbers_are_left_out(self):
        for header, *values in (
            ("Score", 1, "a lot"), ("Score", 1, "nan"), ("Score", 1, "inf"), ("Contact", 70123456, 3123456),
            ("Phone number", 1, 2), ("رقم الهاتف", 1, 2), ("ID number", 1, 2), ("Average monthly income (USD)", 150, 300),
            ("متوسط الدخل الشهري", 150, 300), ("Year of arrival", 2014, 2016), ("How far is the market?", 3, 5),
            ("What is your age?", 1, 2), ("العمر", 1, 2), ("Family size", 2, 3), ("عدد أفراد الأسرة", 2, 3),
            ("5- How many people live in your household? (Household size) كم عدد الأفراد الذين يعيشون في أسرتك؟", 2, 3),
            ("كم عدد الأفراد الذين يعيشون في أسرتك؟", 2, 3), ("No.", 1, 2), ("ID", 1, 2), ("Total", 1, 2),
        ):
            result = self._score(["Job?", header], *[["Yes", value] for value in values])
            self.assertEqual(result["summary"]["already_scored"], [], (header, values))
            self.assertEqual([row["Total Score"] for row in result["rows"]], [1.0, 1.0], (header, values))

    def test_a_number_the_file_scores_keeps_the_files_score(self):
        result = self._score(["Name", "Children"], ["Rana", 1], ["Eva", 2], rules=[("1", 10), ("2", 20)])
        self.assertEqual([row["Total Score"] for row in result["rows"]], [10.0, 20.0])
        self.assertEqual(result["summary"]["already_scored"], [])


class _SavedScoresCase(unittest.TestCase):
    """A temporary folder for the saved scores, and no Question Bank unless
    a test gives its own."""

    BANK = []

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        patcher = patch.multiple(
            kobo_scoring,
            SCORING_REFERENCE_DIR=root,
            SCORING_REFERENCE_FILE=root / "reference.xlsx",
            SCORING_REFERENCE_META=root / "reference.meta.json",
            SCORING_ADDED_FILE=root / "added_scores.json",
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        bank = patch.object(kobo_scoring, "_bank_rows", lambda: self.BANK)
        bank.start()
        self.addCleanup(bank.stop)

    def _save(self, rows):
        kobo_scoring.save_added_scores(kobo_scoring.clean_added_scores(rows))


class AddedScoresTest(_SavedScoresCase):
    """The Add Score popup: typed answers are kept apart from the uploaded
    Excel, which stays exactly as it was, and typed scores win over it."""

    def test_saving_answers_leaves_the_excel_byte_for_byte(self):
        original = _xlsx([["Answer", "Score"], ["Yes", 1], ["No", 0]])
        kobo_scoring.save_reference(original, "Book1.xlsx")
        self._save([{"answer": "Maybe", "score": "2"}])
        file_bytes, meta = kobo_scoring.load_reference()
        self.assertEqual(file_bytes, original)
        self.assertEqual(meta["original_filename"], "Book1.xlsx")
        self.assertEqual(kobo_scoring.load_added_scores(), [{"answer": "Maybe", "score": 2.0}])

    def test_typed_scores_win_over_the_excel_on_every_question(self):
        kobo_scoring.save_reference(_xlsx([
            ["Question", "Answer", "Score"],
            ["Do you work?", "Yes", 1],
            ["Are you displaced?", "Yes", 0],
            ["Are you displaced?", "No", 4],
        ]), "Book1.xlsx")
        self._save([{"answer": " yes ", "score": 9}, {"answer": "لا", "score": 1.5}])
        lookup, _warnings = kobo_scoring.load_scoring_lookup()
        questions = [
            {"name": "work", "label": "Do you work?", "type": None, "choices": {}},
            {"name": "moved", "label": "Are you displaced?", "type": None, "choices": {}},
        ]
        result = kobo_scoring.calculate_scores(questions, [{"work": "Yes", "moved": "Yes"}, {"work": "لا", "moved": "No"}], lookup)
        self.assertEqual(
            [(row["Do you work?"], row["Are you displaced?"]) for row in result["rows"]],
            [(9.0, 9.0), (1.5, 4.0)],  # "No" wasn't typed, so the Excel still scores it
        )

    def test_each_one_works_alone_and_is_removed_alone(self):
        with self.assertRaises(kobo_scoring.ScoringError):
            kobo_scoring.load_scoring_lookup()

        self._save([{"answer": "Maybe", "score": 2}])
        self.assertEqual(kobo_scoring.load_scoring_lookup()[0], {"maybe": 2.0})

        kobo_scoring.save_reference(_xlsx([["Answer", "Score"], ["Yes", 1]]), "Book1.xlsx")
        kobo_scoring.delete_added_scores()
        self.assertTrue(kobo_scoring.reference_exists())
        self.assertEqual(kobo_scoring.load_scoring_lookup()[0], {"yes": 1.0})

        self._save([{"answer": "Maybe", "score": 2}])
        kobo_scoring.delete_reference()
        self.assertEqual(kobo_scoring.load_scoring_lookup()[0], {"maybe": 2.0})

    def test_an_answer_starting_with_equals_is_plain_text(self):
        self._save([{"answer": "=5", "score": 2}])
        self.assertEqual(kobo_scoring.load_added_scores()[0]["answer"], "=5")

    def test_rows_that_cant_be_used_are_refused_not_dropped(self):
        for rows in (
            [{"answer": "", "score": 1}],
            [{"answer": "Yes", "score": ""}],
            [{"answer": "Yes", "score": "abc"}],
            [{"answer": "Yes", "score": "nan"}],
            [{"answer": "Yes", "score": 1}, {"answer": " yes", "score": 0}],
        ):
            with self.assertRaises(kobo_scoring.ScoringError, msg=rows):
                kobo_scoring.clean_added_scores(rows)

    def test_the_same_row_twice_is_kept_once(self):
        self.assertEqual(
            kobo_scoring.clean_added_scores([{"answer": "Yes", "score": 1}, {"answer": "yes", "score": "1"}]),
            [{"answer": "Yes", "score": 1.0}],
        )


class BaseExcelInTheOtherLanguageTest(_SavedScoresCase):
    """An English base Excel scores Arabic responses, through the Question
    Bank's English / Arabic pairs."""

    BANK = [
        {
            "question_en": "Do you have difficulty hearing?",
            "question_ar": "هل تواجه صعوبة في السمع؟",
            "options_en": "No, no difficulty\nYes, some difficulty\nCannot do at all",
            "options_ar": "لا، لا توجد صعوبة\nنعم، بعض الصعوبة\nلا أستطيع القيام بذلك إطلاقًا",
        },
        {"question_en": "Head of household?", "question_ar": "هل أنت رب الأسرة؟", "options_en": "Yes\nNo", "options_ar": "نعم\nلا"},
        {"question_en": "Income sources?", "question_ar": "مصادر الدخل؟", "options_en": "Aid\nBorrowing\nNone", "options_ar": "مساعدات\nاقتراض\nلا يوجد"},
        {"question_en": "Uneven lists", "question_ar": "قوائم", "options_en": "One\nTwo", "options_ar": "واحد"},
    ]

    def _scores_for(self, *answers):
        lookup, _warnings = kobo_scoring.load_scoring_lookup()
        questions = [{"name": "q", "label": "Q", "type": None, "choices": {}}]
        result = kobo_scoring.calculate_scores(questions, [{"q": a} for a in answers], lookup)
        return [row["Q"] for row in result["rows"]]

    def test_english_base_scores_arabic_answers_however_they_are_written(self):
        kobo_scoring.save_reference(_xlsx([
            ["Ansewr", "score"],
            ["No, no difficulty ", 0],
            ["Yes, some difficulty ", 1],
            ["Cannot do at all", 3],
            ["yes", 1],
            ["No", 0],
            ["Borrowing/Begging/ None ", 1],
            ["<150 ", 2],
        ]), "Book1.xlsx")
        self.assertEqual(
            self._scores_for(
                "No, no difficulty", "لا، لا توجد صعوبة", "لا,لا توجد صعوبة", "لا توجد صعوبة",
                "بعض الصعوبة", "نعم, بعض الصعوبة", "لا أستطيع السمع إطلاقًا",
                "نعم", "لا", "اقتراض", "لا يوجد", "أقل من 150 دولارًا",
            )[:11],
            [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 5.0, 1.0, 0.0, 1.0, 1.0],
        )

    def test_an_answer_the_base_excel_doesnt_score_is_flagged_not_guessed(self):
        kobo_scoring.save_reference(_xlsx([["Answer", "Score"], ["Borrowing", 1]]), "Book1.xlsx")
        self.assertEqual(self._scores_for("اقتراض", "مساعدات"), [1.0, "Unmatched: مساعدات"])

    def test_the_file_and_typed_answers_beat_a_translation(self):
        kobo_scoring.save_reference(_xlsx([["Answer", "Score"], ["Yes", 1], ["No", 0], ["لا", 5]]), "Book1.xlsx")
        self.assertEqual(self._scores_for("نعم", "لا"), [1.0, 5.0])  # the file's own Arabic row
        self._save([{"answer": "نعم", "score": 9}])
        self.assertEqual(self._scores_for("نعم", "yes"), [9.0, 1.0])  # typed Arabic; English still from the file

    def test_per_question_scores_follow_the_question_into_arabic(self):
        kobo_scoring.save_reference(_xlsx([
            ["Question", "Answer", "Score"],
            ["Head of household?", "Yes", 4],
            ["Income sources?", "None", 2],
        ]), "Book1.xlsx")
        lookup, _warnings = kobo_scoring.load_scoring_lookup()
        questions = [{"name": "h", "label": "هل أنت رب الأسرة؟", "type": None, "choices": {}}]
        result = kobo_scoring.calculate_scores(questions, [{"h": "نعم"}], lookup)
        self.assertEqual(result["rows"][0]["Total Score"], 4.0)

    def test_uneven_option_lists_are_not_paired(self):
        kobo_scoring.save_reference(_xlsx([["Answer", "Score"], ["One", 1], ["Yes", 1]]), "Book1.xlsx")
        self.assertNotIn("واحد", kobo_scoring.load_scoring_lookup()[0])

    def test_an_unreadable_bank_still_scores_in_one_language(self):
        kobo_scoring.save_reference(_xlsx([["Answer", "Score"], ["Yes", 1]]), "Book1.xlsx")
        with patch.object(kobo_scoring, "_bank_rows", lambda: []):
            self.assertEqual(kobo_scoring.load_scoring_lookup()[0], {"yes": 1.0})


class ResponsesFileTest(unittest.TestCase):
    """The responses come from an uploaded Excel (e.g. a KoboToolbox export
    with labels), not from a Kobo project."""

    def test_kobo_export_is_scored(self):
        responses = _xlsx([
            ["start", "Name", "Do you have difficulty seeing?", "Household has", "Household has/Elderly people", "_id"],
            ["2026-10-28", "Rana", "No,no difficulty", "Elderly people Disabled people", 1, 11],
            ["2026-10-28", "Eva", "Yes, some difficulty", None, 0, 12],
        ])
        scoring = _xlsx([
            ["Question", "Answer", "Score"],
            ["Do you have difficulty seeing?", "No, no difficulty", 0],
            [None, "Yes, some difficulty", 1],
            ["Household has", "Elderly people", 1],
            [None, "Disabled people", 1],
        ])
        questions, submissions = kobo_scoring.read_responses(responses)
        self.assertEqual([q["label"] for q in questions], ["Name", "Do you have difficulty seeing?", "Household has"])

        _rules, lookup, _warnings = kobo_scoring.parse_scoring_rules(scoring)
        result = kobo_scoring.calculate_scores(questions, submissions, lookup)
        self.assertEqual([row["Total Score"] for row in result["rows"]], [2.0, 0.0])
        self.assertEqual(result["rows"][0]["Name"], "Rana")  # unscored columns are kept as they are
        self.assertEqual(result["unmatched"], [])

    def test_kobo_metadata_and_choice_columns_are_left_out(self):
        responses = _xlsx([
            ["Q/with slash?", "Q/with slash?/Choice a/b", "meta/rootUuid", "meta/instanceID"],
            ["Yes", 1, "uuid:1", "uuid:2"],
        ])
        questions, _submissions = kobo_scoring.read_responses(responses)
        self.assertEqual([q["label"] for q in questions], ["Q/with slash?"])

    def test_a_file_without_responses_is_refused(self):
        with self.assertRaises(kobo_scoring.ScoringError):
            kobo_scoring.read_responses(_xlsx([["Name", "Age"]]))


if __name__ == "__main__":
    unittest.main()
