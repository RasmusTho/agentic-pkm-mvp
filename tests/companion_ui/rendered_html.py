"""Inspect emitted DOM elements without counting selectors in script text."""
import re
from html.parser import HTMLParser


def elements_with_test_id(html: str, test_id: str) -> list[dict[str, str | None]]:
    class Elements(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.elements: list[dict[str, str | None]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            attributes = dict(attrs)
            if attributes.get("data-testid") == test_id:
                self.elements.append(attributes)

    parser = Elements()
    parser.feed(html)
    return parser.elements


def script_texts(html: str) -> list[str]:
    """The text of each script element, as a browser's parser splits them."""
    class Scripts(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.texts: list[str] = []
            self.inside = False

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            self.inside = tag == "script"
            if self.inside:
                self.texts.append("")

        def handle_endtag(self, tag: str) -> None:
            self.inside = False

        def handle_data(self, data: str) -> None:
            if self.inside:
                self.texts[-1] += data

    parser = Scripts()
    parser.feed(html)
    return parser.texts


def without_quick_note_controller(html: str) -> str:
    """Remove the quick-note dialog's script, which saves only when the user asks (#7206).

    The start page ships it in every view with a vault. Checks that nothing else
    on the page can change data use this, so they still cover the rest.
    """
    rest, removed = re.subn(
        r"/\* capture-modal-controller \*/.*?/\* /capture-modal-controller \*/", "", html, flags=re.S
    )
    assert removed == 1
    return rest
