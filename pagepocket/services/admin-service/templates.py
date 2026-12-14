"""Mail template placeholder engine (template-send-from-user).

A deliberately tiny, dependency-free substitution engine for the
``mail_db.email_templates`` feature: templates are flat ``{{variable}}``
placeholders with NO control flow, filters or includes — and that is a
security decision, not just a scope decision. An engine with expressions
(letting a stored template call functions or walk objects) would hand
every dashboard author a reach into server state; here the ONLY thing a
placeholder can do is name a context variable, and everything else in
the text is emitted verbatim.

Rules (the contract the dashboard's template editor relies on):

- Placeholder syntax ``{{var_name}}`` — regex
  ``\\{\\{\\s*([a-z_][a-z0-9_]*)\\s*\\}\\}``, case-INSENSITIVE, optional
  whitespace inside the braces (``{{ name }}`` is the same variable).
  Names are matched and reported lowercase, so ``{{Name}}`` and
  ``{{name}}`` are one variable (MySQL-side identifier rules would allow
  case noise only; the lowercase rule keeps preview + extraction
  deterministic).
- ``render`` replaces every placeholder whose name exists in the context
  dict; placeholders MISSING from the context stay AS-IS in the output
  (fail-VISIBLE: a typo'd or unfilled variable ships as ``{{name}}``
  where the admin can see it, instead of vanishing into an empty string).
  Applies to subject AND body alike.
- ``extract_variables`` returns the sorted unique lowercase names found
  in one text — the "variables" field of the template API shapes.
"""

import re

# Case-insensitive on purpose: `{{ Name }}` and `{{name}}` are one
# variable (see module docstring); the captured name is lowercased
# before any comparison or lookup.
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z_][a-z0-9_]*)\s*\}\}", re.IGNORECASE)


def extract_variables(text: str) -> list[str]:
    """Every placeholder name in ``text`` — sorted, unique, lowercase.

    Unknown/None input is treated as empty (templates are validated
    non-empty upstream, but the helper stays total for defensive reuse).
    """
    if not text:
        return []
    return sorted({name.lower() for name in _PLACEHOLDER_RE.findall(text)})


def render(subject: str, body: str, context: dict) -> tuple[str, str]:
    """Substitute the context into both texts; return ``(subject, body)``.

    A placeholder is replaced only when its (lowercased) name is a key
    of ``context``; anything else passes through untouched — including
    the braces and surrounding whitespace, so the output still reads as
    the original placeholder. Values are ``str()``-ed (a context may
    carry non-string JSON values like counts). ``None`` renders as the
    empty string.
    """
    merged: dict[str, str] = {
        str(key).lower(): "" if value is None else str(value)
        for key, value in (context or {}).items()
    }

    def _replace(match: re.Match) -> str:
        name = match.group(1).lower()
        return merged[name] if name in merged else match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, subject), _PLACEHOLDER_RE.sub(_replace, body)
