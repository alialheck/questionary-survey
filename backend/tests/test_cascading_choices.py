"""Cascading choice lists vs. KoboToolbox's form builder ("Error loading
survey: cascading choices can only reference one choice list"), on a 3-level
office -> organization -> center_name cascade.

Run from backend/:  python -m unittest tests.test_cascading_choices -v
"""

import copy
import io
import os
import tempfile
import unittest

from openpyxl import load_workbook

from app import kobo_form_export
from app.xlsform_export import (
    XLSFormChoice,
    XLSFormField,
    XLSFormValidationError,
    build_xlsform_workbook,
    choice_filter_columns,
    choice_list_errors,
    prune_cascade_columns,
)

try:  # optional: also check the result converts the way KoboToolbox converts it
    from pyxform.xls2xform import convert
except ImportError:
    convert = None

SURVEY = [
    {"type": "select_one office", "name": "office", "label": "Office"},
    {"type": "select_one organization", "name": "organization", "label": "Organization",
     "choice_filter": "office=${office}"},
    {"type": "select_one center_name", "name": "center_name", "label": "Center",
     "choice_filter": "organization=${organization}"},
]
CHOICES = [
    {"list_name": "office", "name": "beirut", "label": "Beirut"},
    {"list_name": "office", "name": "tripoli", "label": "Tripoli"},
    {"list_name": "organization", "name": "amel", "label": "Amel", "office": "beirut"},
    {"list_name": "organization", "name": "partner_ngo", "label": "Partner NGO", "office": "tripoli"},
    # The bug: center_name carries both parents, but its filter only reads `organization`.
    {"list_name": "center_name", "name": "haret_hreik", "label": "Haret Hreik",
     "office": "beirut", "organization": "amel"},
    {"list_name": "center_name", "name": "mina", "label": "Mina",
     "office": "tripoli", "organization": "partner_ngo"},
]


def _kobo_asset(center_filter="organization=${organization}"):
    """The same cascade in the shape KoboToolbox's API returns (and
    enketo_form builds): translated labels as lists, list name separate."""
    def select(name, label_en, label_ar, choice_filter=None):
        row = {"type": "select_one", "select_from_list_name": name, "name": name, "label": [label_en, label_ar]}
        if choice_filter:
            row["choice_filter"] = choice_filter
        return row

    choices = []
    for row in CHOICES:
        choice = {k: v for k, v in row.items() if k != "label"}
        choice["label"] = [row["label"], row["label"] + " (ar)"]
        choices.append(choice)
    return {"name": "Cascade test", "content": {
        "translations": ["English (en)", "Arabic (ar)"],
        "translated": ["label"],
        "settings": {},
        "survey": [
            select("office", "Office", "المكتب"),
            select("organization", "Organization", "المنظمة", "office=${office}"),
            select("center_name", "Center", "المركز", center_filter),
        ],
        "choices": choices,
    }}


def _sheet_rows(xlsx_bytes, sheet):
    ws = load_workbook(io.BytesIO(xlsx_bytes))[sheet]
    header = [cell.value for cell in ws[1]]
    return [dict(zip(header, values)) for values in ws.iter_rows(min_row=2, values_only=True)]


class ChoiceFilterColumnsTest(unittest.TestCase):
    def test_reads_bare_columns_only(self):
        columns = {"list_name", "name", "label", "office", "organization"}
        self.assertEqual(choice_filter_columns("organization=${organization}", columns), {"organization"})
        # ${organization} is a question reference and 'organization' a string - neither is a column read.
        self.assertEqual(choice_filter_columns("office = ${office} and ${organization} != 'organization'", columns), {"office"})
        self.assertEqual(choice_filter_columns("", columns), set())


class PruneCascadeColumnsTest(unittest.TestCase):
    def test_original_cascade_is_rejected(self):
        errors = choice_list_errors(CHOICES)
        self.assertEqual(len(errors), 1)
        self.assertIn("'center_name' has 2 parent columns (office, organization)", errors[0])

    def test_keeps_only_the_column_the_filter_uses(self):
        survey, choices = copy.deepcopy(SURVEY), copy.deepcopy(CHOICES)
        pruned = prune_cascade_columns(survey, choices)

        centers = [row for row in pruned if row["list_name"] == "center_name"]
        self.assertEqual([set(row) for row in centers], [{"list_name", "name", "label", "organization"}] * 2)
        self.assertEqual([row["organization"] for row in centers], ["amel", "partner_ngo"])
        # The middle level keeps its own parent; the top level is untouched.
        self.assertEqual([row.get("office") for row in pruned if row["list_name"] == "organization"], ["beirut", "tripoli"])
        self.assertEqual(pruned[:2], CHOICES[:2])
        self.assertEqual(choice_list_errors(pruned), [])

    def test_names_filters_and_inputs_are_unchanged(self):
        survey, choices = copy.deepcopy(SURVEY), copy.deepcopy(CHOICES)
        pruned = prune_cascade_columns(survey, choices)
        self.assertEqual([row["name"] for row in pruned], [row["name"] for row in CHOICES])
        self.assertEqual(survey, SURVEY)
        self.assertEqual(choices, CHOICES)

    def test_filter_using_both_parents_is_still_rejected(self):
        survey = copy.deepcopy(SURVEY)
        survey[2]["choice_filter"] = "office=${office} and organization=${organization}"
        errors = choice_list_errors(prune_cascade_columns(survey, CHOICES))
        self.assertEqual(len(errors), 1)
        self.assertIn("center_name", errors[0])


class ChoiceNameValidationTest(unittest.TestCase):
    def test_spaces_in_choice_name_are_rejected_with_suggestion(self):
        errors = choice_list_errors([{"list_name": "office", "name": "north office"}])
        self.assertEqual(len(errors), 1)
        self.assertIn("'north_office'", errors[0])

    def test_builder_rejects_spaces_before_writing(self):
        field = XLSFormField(type="select_one", name="office", label="Office", list_name="office",
                             choices=[XLSFormChoice(name="north office", label="North office")])
        with self.assertRaises(XLSFormValidationError) as caught:
            build_xlsform_workbook([field], form_title="Test", form_id="test")
        self.assertIn("north_office", str(caught.exception))


class KoboExportTest(unittest.TestCase):
    def test_exported_form_has_one_parent_column_per_list(self):
        xlsx = kobo_form_export.build_xlsform(_kobo_asset())
        choices = _sheet_rows(xlsx, "choices")
        centers = [row for row in choices if row["list_name"] == "center_name"]
        self.assertEqual([row["office"] for row in centers], [None, None])
        self.assertEqual([row["organization"] for row in centers], ["amel", "partner_ngo"])
        self.assertEqual([row["name"] for row in choices], [row["name"] for row in CHOICES])

        filters = {row["name"]: row["choice_filter"] for row in _sheet_rows(xlsx, "survey")}
        self.assertEqual(filters["organization"], "office=${office}")
        self.assertEqual(filters["center_name"], "organization=${organization}")

        if convert is not None:
            path = os.path.join(tempfile.mkdtemp(), "cascade.xlsx")
            with open(path, "wb") as handle:
                handle.write(xlsx)
            convert(xlsform=path, validate=False)  # raises if pyxform rejects it

    def test_export_refuses_a_list_with_two_parents(self):
        asset = _kobo_asset("office=${office} and organization=${organization}")
        with self.assertRaises(XLSFormValidationError) as caught:
            kobo_form_export.build_xlsform(asset)
        self.assertIn("center_name", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
