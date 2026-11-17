"""Reads a form from a public Enketo link (e.g. https://enketo.unhcr.org/x/tNa93EjK)
without any KoboToolbox account.

Enketo serves every deployed web form publicly at /transform/xform/<id> as
rendered HTML plus the XForm model (with the choice lists as secondary
instances). This module turns that back into the same {"name", "content"}
shape the KoboToolbox API returns for an asset, so kobo_form_export can write
it out as an XLSForm workbook exactly like a form read from the API.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import urlparse

import requests

from .kobo import KoboError

_ENKETO_LINK = re.compile(r"^https?://(enketo[^/]*)/(?:x/|preview/|single/)?#?([A-Za-z0-9]{4,})/?(?:[?#].*)?$")

_XML_TYPES = {
    "string": "text", "int": "integer", "decimal": "decimal", "date": "date",
    "time": "time", "dateTime": "datetime", "geopoint": "geopoint",
    "geotrace": "geotrace", "geoshape": "geoshape", "barcode": "barcode",
}
_PRELOAD_TYPES = {"start", "end", "today", "deviceid", "username", "phonenumber", "simserial", "subscriberid"}
# System fields KoboToolbox adds by itself on import - not part of the XLSForm.
_SYSTEM_FIELDS = {"__version__", "formhub", "uuid", "instanceID", "meta"}
_VOID = {"input", "br", "img", "hr", "meta", "link", "source", "col", "area", "base", "embed", "wbr", "track"}


def parse_link(link: str):
    """(enketo host, enketo id) for an Enketo link, or None for anything else."""
    match = _ENKETO_LINK.match((link or "").strip())
    return (match.group(1), match.group(2)) if match else None


# ---- tiny HTML tree -------------------------------------------------------

class _Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.children, self.parent = tag, dict(attrs), [], parent

    @property
    def classes(self):
        return (self.attrs.get("class") or "").split()

    def elements(self):
        return [c for c in self.children if isinstance(c, _Node)]

    def walk(self):
        for child in self.elements():
            yield child
            yield from child.walk()

    def text(self):
        return "".join(c if isinstance(c, str) else c.text() for c in self.children)


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root", {}, None)
        self.current = self.root

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs, self.current)
        self.current.children.append(node)
        if tag not in _VOID:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        self.current.children.append(_Node(tag, attrs, self.current))

    def handle_endtag(self, tag):
        node = self.current
        while node is not self.root and node.tag != tag:
            node = node.parent
        if node is not self.root:
            self.current = node.parent

    def handle_data(self, data):
        self.current.children.append(data)


# ---- conversion -----------------------------------------------------------

class _Converter:
    def __init__(self, form_html: str, model_xml: str, language_map: dict):
        builder = _TreeBuilder()
        builder.feed(form_html)
        self.form = next((n for n in builder.root.walk() if n.tag == "form"), builder.root)
        self.form_id = self.form.attrs.get("data-form-id") or ""
        # [(lang code, translation column name)], or [("", None)] when untranslated.
        # Enketo lowercases the names ("arabic") - Kobo shows them as given, so capitalise.
        self.languages = [(code, f"{name[:1].upper()}{name[1:]} ({code})") for name, code in (language_map or {}).items()] or [("", None)]
        # Namespaces don't matter here - drop them (and prefixed tags/attributes) so plain names work.
        model_xml = re.sub(r"\s[\w-]+:[\w-]+=\"[^\"]*\"|\sxmlns=\"[^\"]*\"", "", model_xml)
        self.model = ET.fromstring(re.sub(r"<(/?)[\w-]+:", r"<\1", model_xml))
        self.survey, self.choices, self.lists_done = [], [], set()

    # -- helpers --
    def _name(self, path: str) -> str:
        return (path or "").rstrip("/").rsplit("/", 1)[-1]

    def _xpath(self, expr: str):
        """Absolute /form_id/.../name references -> XLSForm ${name}."""
        if not expr:
            return None
        expr = re.sub(rf"\s*/{re.escape(self.form_id)}(?:/[\w.\-]+)+\s*", lambda m: f" ${{{self._name(m.group(0).strip())}}} ", expr)
        return re.sub(r"\s+", " ", expr).strip()

    def _by_lang(self, spans) -> list:
        """One text per form language from <span lang=..> translations."""
        texts = {}
        for span in spans:
            texts.setdefault(span.attrs.get("lang") or "", span.text().strip())
        if len(self.languages) == 1 and self.languages[0][0] == "":
            return [next(iter(texts.values()), "")]
        return [texts.get(code, "") for code, _ in self.languages]

    def _spans(self, node, cls, stop_at_options=True):
        found = []
        for child in node.elements():
            if stop_at_options and ({"option-wrapper", "itemset-labels", "or-option-translations"} & set(child.classes)):
                continue
            if child.tag == "span" and cls in child.classes:
                found.append(child)
            elif child.tag in ("legend", "fieldset", "span", "div"):
                found.extend(self._spans(child, cls, stop_at_options))
        return found

    def _appearance(self, node):
        return " ".join(c[len("or-appearance-"):] for c in node.classes if c.startswith("or-appearance-")) or None

    def _labels(self, node, cls="question-label"):
        spans = self._spans(node, cls)
        return self._by_lang(spans) if spans else None

    # -- choices --
    def _add_itemset_choices(self, question, items_path: str):
        match = re.match(r"instance\('([^']+)'\)/root/item(?:\[(.*)\])?$", items_path.strip())
        if not match:
            return None, None
        list_name, condition = match.group(1), match.group(2)
        choice_filter = self._xpath(condition) if condition else None
        if list_name in self.lists_done:
            return list_name, choice_filter
        self.lists_done.add(list_name)

        label_spans = {}
        for labels in (n for n in question.walk() if "itemset-labels" in n.classes):
            for span in labels.elements():
                label_spans.setdefault(span.attrs.get("data-itext-id"), []).append(span)
        instance = next((i for i in self.model.iter("instance") if i.get("id") == list_name), None)
        for item in (instance.iter("item") if instance is not None else []):
            fields = {child.tag: (child.text or "").strip() for child in item}
            row = {"list_name": list_name, "name": fields.pop("name", ""), "label": self._by_lang(label_spans.get(fields.pop("itextId", None), []))}
            fields.pop("label", None)
            row.update({k: v for k, v in fields.items() if v})
            self.choices.append(row)
        return list_name, choice_filter

    def _add_static_choices(self, question, list_name, control):
        if list_name in self.lists_done:
            return
        self.lists_done.add(list_name)
        if control.tag == "select":
            translations = {}
            for span in (n for n in question.walk() if n.tag == "span" and n.parent and "or-option-translations" in n.parent.classes):
                translations.setdefault(span.attrs.get("data-option-value"), []).append(span)
            for option in (n for n in control.walk() if n.tag == "option" and n.attrs.get("value")):
                value = option.attrs["value"]
                label = self._by_lang(translations[value]) if value in translations else [option.text().strip()] * len(self.languages)
                self.choices.append({"list_name": list_name, "name": value, "label": label})
            return
        for option in (n for n in question.walk() if n.tag == "label" and "itemset-template" not in n.classes):
            box = next((i for i in option.elements() if i.tag == "input" and i.attrs.get("value")), None)
            if box is not None:
                self.choices.append({"list_name": list_name, "name": box.attrs["value"], "label": self._by_lang(self._spans(option, "option-label", False))})

    # -- survey rows --
    def _question(self, node):
        control = next((n for n in node.walk() if n.tag in ("input", "select", "textarea") and (n.attrs.get("name") or n.attrs.get("data-name"))), None)
        if control is None:
            return
        path = control.attrs.get("data-name") or control.attrs.get("name")
        name = self._name(path)
        row = {"type": None, "name": name, "label": self._labels(node)}
        input_type = control.attrs.get("type")
        xml_type = control.attrs.get("data-type-xml") or "string"

        if input_type in ("radio", "checkbox") or control.tag == "select":
            row["type"] = "select_multiple" if input_type == "checkbox" or "multiple" in control.attrs else "select_one"
            template = next((n for n in node.walk() if "itemset-template" in n.classes and n.attrs.get("data-items-path")), None)
            if template is not None:
                list_name, choice_filter = self._add_itemset_choices(node, template.attrs["data-items-path"])
                row["choice_filter"] = choice_filter
            else:
                list_name = name
                self._add_static_choices(node, list_name, control)
            row["select_from_list_name"] = list_name
        elif "readonly" in control.attrs and not control.attrs.get("data-calculate"):
            row["type"] = "note"
        elif "calculation" in node.classes or input_type == "hidden":
            row["type"] = "calculate"
        elif xml_type == "binary":
            accept = control.attrs.get("accept") or ""
            row["type"] = next((t for t in ("image", "audio", "video") if accept.startswith(t)), "file")
        else:
            row["type"] = _XML_TYPES.get(xml_type, "text")

        row.update({
            "hint": self._labels(node, "or-hint"),
            "required": control.attrs.get("data-required") == "true()" or None,
            "relevant": self._xpath(control.attrs.get("data-relevant") or node.attrs.get("data-relevant")),
            "constraint": self._xpath(control.attrs.get("data-constraint")),
            "constraint_message": self._labels(node, "or-constraint-msg"),
            "calculation": self._xpath(control.attrs.get("data-calculate")),
            "appearance": self._appearance(node),
            "read_only": "true" if "readonly" in control.attrs and row["type"] not in ("note", "calculate") else None,
        })
        self.survey.append(row)

    def _walk(self, node):
        for child in node.elements():
            classes = child.classes
            if child.attrs.get("id") == "or-preload-items":
                continue
            if child.attrs.get("id") == "or-calculated-items":
                for calc in (n for n in child.walk() if n.tag == "input" and n.attrs.get("data-calculate")):
                    if self._name(calc.attrs.get("name")) not in _SYSTEM_FIELDS and "/formhub/" not in calc.attrs.get("name", ""):
                        self.survey.append({"type": "calculate", "name": self._name(calc.attrs["name"]), "calculation": self._xpath(calc.attrs["data-calculate"])})
                continue
            if child.tag == "section" and ("or-group" in classes or "or-group-data" in classes):
                repeat = next((c for c in child.elements() if "or-repeat" in c.classes), None)
                kind = "repeat" if repeat is not None else "group"
                heading = next((c for c in child.elements() if c.tag == "h4"), None)
                self.survey.append({
                    "type": f"begin_{kind}", "name": self._name(child.attrs.get("name")),
                    "label": self._by_lang(self._spans(heading, "question-label")) if heading is not None else None,
                    "relevant": self._xpath(child.attrs.get("data-relevant")),
                    "appearance": self._appearance(child),
                })
                self._walk(repeat if repeat is not None else child)
                self.survey.append({"type": f"end_{kind}"})
                continue
            if "or-repeat-info" in classes:
                continue
            if "question" in classes or "calculation" in classes:
                self._question(child)
                continue
            self._walk(child)

    def convert(self) -> dict:
        for preload in (n for n in self.form.walk() if n.attrs.get("data-preload")):
            kind = preload.attrs.get("data-preload-params") or ""
            if kind in _PRELOAD_TYPES:
                self.survey.append({"type": kind, "name": self._name(preload.attrs.get("name"))})
        self._walk(self.form)

        title_node = next((n for n in self.form.walk() if n.attrs.get("id") == "form-title"), None)
        title = title_node.text().strip() if title_node is not None else self.form_id
        main = next((i for i in self.model.iter("instance") if i.get("id") is None), None)
        root = next(iter(main), None) if main is not None else None
        default_code = next((n.attrs.get("data-default-lang") for n in self.form.walk() if n.attrs.get("id") == "form-languages"), None)
        translations = [t for _, t in self.languages]

        settings = {
            "form_title": title,
            "form_id": root.get("id") if root is not None else self.form_id,
            "version": root.get("version") if root is not None else None,
            "default_language": next((t for code, t in self.languages if code == default_code), None),
        }
        return {
            "name": title,
            "content": {
                "survey": [{k: v for k, v in row.items() if v not in (None, "")} for row in self.survey],
                "choices": self.choices,
                "settings": settings,
                "translations": translations,
                "translated": ["label", "hint", "constraint_message"],
            },
        }


def fetch_asset(link: str) -> dict:
    """The form behind a public Enketo link, as a KoboToolbox-style asset dict."""
    parsed = parse_link(link)
    if not parsed:
        raise KoboError("That doesn't look like an Enketo form link (expected https://enketo.../x/<id>).")
    host, enketo_id = parsed
    scheme = urlparse(link.strip()).scheme or "https"
    try:
        response = requests.post(f"{scheme}://{host}/transform/xform/{enketo_id}", timeout=30)
    except requests.RequestException as error:
        raise KoboError(f"Could not reach {host}: {error}") from error
    if response.status_code == 404:
        raise KoboError("Form not found - the Enketo link may be wrong, or the form is no longer deployed.")
    if response.status_code != 200:
        raise KoboError(f"Enketo could not load the form (HTTP {response.status_code}): {response.text[:300]}")
    data = response.json()
    if not data.get("form") or not data.get("model"):
        raise KoboError("Enketo returned an empty form for that link.")
    return _Converter(data["form"], data["model"], data.get("languageMap") or {}).convert()
