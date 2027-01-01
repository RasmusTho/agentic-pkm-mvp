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
