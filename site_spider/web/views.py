"""Shared HTML templates for the workbench, simulator and API reference."""

from functools import lru_cache
from pathlib import Path
from string import Template

TEMPLATES = Path(__file__).with_name("templates")


@lru_cache(maxsize=16)
def _load_template(filename: str) -> Template:
    return Template((TEMPLATES / filename).read_text(encoding="utf-8"))


def render_template(filename: str, **fields: str) -> str:
    return _load_template(filename).substitute(fields)


def render_page(filename: str, **fields: str) -> str:
    current = ' aria-current="page"'
    navigation = render_template(
        "navigation.html",
        home="#workspace" if filename == "index.html" else "/",
        crawl=current if filename == "index.html" else "",
        simulator=current if filename == "crawler.html" else "",
        docs=current if filename == "api-doc.html" else "",
    )
    return render_template(filename, navigation=navigation, **fields)
