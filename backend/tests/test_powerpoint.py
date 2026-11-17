"""PowerPoint (.pptx) uploads on Immediate Generation: slide titles,
typed "1." / "a." lines, indented bullets as choices, form tables.

Run from backend/:  python -m unittest tests.test_powerpoint -v
"""

import io
import unittest

from pptx import Presentation
from pptx.util import Inches

from app import pre_post_export


def _presentation():
    deck = Presentation()
    layout = deck.slide_layouts[1]  # "Title and Content"

    # Slide 1: typed numbers and letters in one text box.
    slide = deck.slides.add_slide(layout)
    slide.shapes.title.text = "Women - Pre-test"
    body = slide.placeholders[1].text_frame
    body.text = "1. Do you keep a household budget?"
    for text in ("a. Yes", "b. No", "2. How many meals did you eat yesterday?"):
        body.add_paragraph().text = text

    # Slide 2: questions as bullets, choices as indented sub-bullets.
    slide = deck.slides.add_slide(layout)
    slide.shapes.title.text = "Women - Post-test"
    body = slide.placeholders[1].text_frame
    body.text = "1. Did the training help you?"
    for text, level in (("Yes", 1), ("No", 1), ("2. Which session did you like most?", 0)):
        paragraph = body.add_paragraph()
        paragraph.text, paragraph.level = text, level

    # Slide 3: a rating grid table.
    slide = deck.slides.add_slide(deck.slide_layouts[5])  # "Title Only"
    slide.shapes.title.text = "Trainer evaluation"
    table = slide.shapes.add_table(3, 4, Inches(0.5), Inches(1.5), Inches(9), Inches(2)).table
    for column, text in enumerate(["", "Poor", "Ok", "Great"]):
        table.cell(0, column).text = text
    table.cell(1, 0).text = "How clear were the explanations?"
    table.cell(2, 0).text = "How useful was the material?"

    buffer = io.BytesIO()
    deck.save(buffer)
    return buffer.getvalue()


class PowerPointTest(unittest.TestCase):
    def test_slides_become_sections_questions_and_choices(self):
        _language, questions = pre_post_export.preview_uploaded_file(_presentation(), "training.pptx")
        self.assertEqual([(q["section"], q["text"], q["choices"]) for q in questions], [
            ("Women - Pre-test", "Do you keep a household budget?", ["Yes", "No"]),
            ("Women - Pre-test", "How many meals did you eat yesterday?", []),
            ("Women - Post-test", "Did the training help you?", ["Yes", "No"]),
            ("Women - Post-test", "Which session did you like most?", []),
            ("Trainer evaluation", "How clear were the explanations?", ["Poor", "Ok", "Great"]),
            ("Trainer evaluation", "How useful was the material?", ["Poor", "Ok", "Great"]),
        ])

    def test_builds_an_xlsform(self):
        xlsx = pre_post_export.build_xlsform_bytes(_presentation(), "training.pptx")
        self.assertTrue(xlsx.startswith(b"PK"))  # a real .xlsx (zip) file

    def test_file_title_drops_the_extension(self):
        self.assertEqual(pre_post_export.file_stem("Training slides.pptx"), "Training slides")


if __name__ == "__main__":
    unittest.main()
