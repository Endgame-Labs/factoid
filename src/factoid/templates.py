"""Prompts and decision questions are Jinja templates, set explicitly on a class.

A class sets wording as a string or with `template(path)`. The path is resolved relative to the file that defines the
class. A missing file fails when the class is defined, not at the first model call. Project templates can extend the
built-in ones, which are found under the `factoid/` prefix: `{% extends "factoid/extract.md.j2" %}`.
"""

from __future__ import annotations

import inspect
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import jinja2

__all__ = ["BUILTIN_DIR", "Template", "builtin", "render", "template"]

BUILTIN_DIR = Path(__file__).parent / "prompts"


def _env(folder: Path | None) -> jinja2.Environment:
    import jinja2

    def load(name: str) -> tuple[str, str, Any] | None:
        """Built-ins under `factoid/`, everything else relative to `folder`. None when there is no such file."""
        if name.startswith("factoid/"):
            path = BUILTIN_DIR / name.removeprefix("factoid/")
        elif folder is not None:
            path = folder / name
        else:
            return None
        if not path.is_file():
            return None
        source = path.read_text()
        mtime = path.stat().st_mtime
        return source, str(path), lambda: path.is_file() and path.stat().st_mtime == mtime

    return jinja2.Environment(
        loader=jinja2.FunctionLoader(load),
        undefined=jinja2.StrictUndefined,
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )


class Template:
    """A Jinja template from a file or a string, with where it came from."""

    def __init__(self, source: str, origin: str, folder: Path | None):
        self.source = source
        self.origin = origin
        self.folder = folder

    @cached_property
    def _compiled(self) -> jinja2.Template:
        return _env(self.folder).from_string(self.source)

    def render(self, **context: Any) -> str:
        return self._compiled.render(**context).strip() + "\n"

    def __repr__(self) -> str:
        return f"Template({self.origin})"


def template(path: str) -> Template:
    """A template file, resolved relative to the file that calls `template(...)`."""
    caller = inspect.stack()[1].filename
    if path.startswith("factoid/"):
        full = BUILTIN_DIR / path.removeprefix("factoid/")
    else:
        full = (Path(caller).parent / path).resolve()
    if not full.is_file():
        raise FileNotFoundError(f"template {path!r} not found at {full}")
    found = Template(full.read_text(), str(full), full.parent)
    found._compiled  # noqa: B018 - a syntax error in a project's template fails here, as its class is defined
    return found


def builtin(name: str) -> Template:
    """A built-in template, such as `builtin("extract.md.j2")`."""
    full = BUILTIN_DIR / name
    return Template(full.read_text(), f"factoid/{name}", BUILTIN_DIR)


def render(wording: str | Template, **context: Any) -> str:
    """Render a string or a `Template` with the step's context."""
    if isinstance(wording, Template):
        return wording.render(**context)
    return Template(wording, "<string>", None).render(**context)
