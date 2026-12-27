"""Adding references to a project's bibliography: used by the Zotero panel (views.py) and by AI edits (ai/agent.py, #131)."""
import re

from projects.models import ProjectFile
from projects.paths import safe_path

from . import bibtex, zotero

BIBLATEX_RE = re.compile(r'\\usepackage\s*(\[[^\]]*\])?\s*\{[^}]*\bbiblatex\b[^}]*\}')
LOADED_RE = re.compile(r'^(?:[^%\n]|\\%)*?\\(?:bibliography|addbibresource\s*(?:\[[^\]]*\])?)\s*\{([^}]*)\}', re.M)


def bib_file(project, requested):
    if requested:
        path = safe_path(str(requested))
        if not path.lower().endswith('.bib'):
            raise zotero.ZoteroError('The bibliography file must end in .bib.')
        return path
    bibs = [p for p in project.files.filter(kind=ProjectFile.TEXT).values_list('path', flat=True) if p.lower().endswith('.bib')]
    return bibs[0] if len(bibs) == 1 else 'references.bib'


def style(project):
    """The dialect to ask Zotero for: `biblatex` if any .tex file loads that package."""
    sources = project.files.filter(kind=ProjectFile.TEXT, path__endswith='.tex').values_list('content', flat=True)
    return 'biblatex' if any(BIBLATEX_RE.search(c) for c in sources) else 'bibtex'


def loaded(sources):
    """The .bib files that these LaTeX sources load, in order."""
    names = [n.strip() for text in sources for group in LOADED_RE.findall(text) for n in group.split(',')]
    return list(dict.fromkeys(n if n.lower().endswith('.bib') else f'{n}.bib' for n in names if n))


def prepare(text, data, taken):
    """One entry from outside, validated: (entry, cite key). Its own key is replaced if it is unusable or taken."""
    entry, _, cite = bibtex.parse_single_entry(text)
    if not bibtex.KEY_RE.match(cite) or cite in taken:
        cite = bibtex.unique_key(bibtex.generate_key(data), taken)
        entry = bibtex.with_key(entry, cite)
    bibtex.parse_single_entry(entry)
    return entry, cite


def append(current, chunks):
    """`current` (a .bib) with these entries after what it has."""
    sep = '' if not current or current.endswith('\n\n') else ('\n' if current.endswith('\n') else '\n\n')
    return current + sep + '\n'.join(chunks)


def with_entries(current, library, keys, got):
    """`current` (a .bib) with the entries of `keys` that it does not have yet appended: (text, added, skipped, refused)."""
    marked, taken = bibtex.existing(current)
    added, skipped, refused, chunks = [], [], [], []
    for k in keys:
        tag = bibtex.marker(library, k)[len('% zotero: '):]
        if tag in marked:
            skipped.append({'zoteroKey': k, 'citeKey': marked[tag]})
            continue
        text, data = got.get(k) or (None, {})
        try:
            entry, cite = prepare(text, data, taken)
        except bibtex.BibError as exc:
            refused.append({'zoteroKey': k, 'reason': str(exc)})
            continue
        taken.add(cite)
        chunks.append(f'{bibtex.marker(library, k)}\n{entry}\n')
        added.append({'zoteroKey': k, 'citeKey': cite})
    return append(current, chunks), added, skipped, refused
