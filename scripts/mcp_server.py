#!/usr/bin/env python3
"""MCP server exposing this brain's semantic search to Claude Desktop (``stdio``).

The **secondary** AI interface, for chat clients that cannot shell out to local
Python — the motivating case is Claude Desktop. (The ``second-brain`` skill stays
the primary mechanism for every CLI/agent client: it adds no new tool schema and
loads only on demand. See ``docs/mcp-server.md`` in the devkit for the full scoping.)

It is a **thin wrapper** over the brain's own modules — ``embedder`` (embed the
query), ``db`` (WAL sqlite-vec connection), and ``search_vault.search()``
(cosine-KNN over ``data/brain.db``) — so there is exactly one retrieval
implementation.

**Mostly read** — search, fetch, browse, glossary — plus a small write surface:
``add_note`` creates, ``replace_note`` edits, ``add_asset`` adds a file beside a note, and all
of them **commit and push**. Keeping that surface small is deliberate, and it is what keeps
the write path from becoming a second system: a note is embedded by the *pre-commit
hook* and the cache is refreshed by the *post-commit hook*, so committing reuses the
one embedding path this brain already has instead of inventing a parallel one that
would have to be kept in step with it forever. Pushing is what makes the note real for
**every other client** of the brain (another machine, a shared/served brain) rather
than only for the laptop that happened to write it.

Claude Desktop launches it over stdio; run it directly the same way:

    python3 scripts/mcp_server.py

Requires the MCP SDK, an **optional** dependency kept out of the base
``requirements.txt`` so the core plumbing stays minimal:

    pip install -r requirements-mcp.txt
"""
from __future__ import annotations

import contextlib
import difflib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import add_pdf as _add_pdf  # noqa: E402  (task #7 — folder-first selection + PDF ingest engine)
import glossary_new  # noqa: E402  (term scaffold + slug — single source of the term shape)
import glossary_scan  # noqa: E402  (the shared link engine, reused by the write path)
import hydrate_cache  # noqa: E402
import note_edit  # noqa: E402  (what may be edited, and the edit token)
import note_view  # noqa: E402  (frontmatter_tags — the tag vocabulary for list_tags)
import pdf_search as _pdf_search  # noqa: E402  (task #7 — passage search + full-passage fetch)
import search_vault  # noqa: E402
import tag_hygiene  # noqa: E402  (near-miss rule — shared with tag_lint so the two can't drift)

# A cap for the list tools. They are consumed by a model, not a scrolling human, so the right
# primitives are FILTER and RANK, not pagination — and a cap that hides that it capped reads as
# "this is everything", so the model invents a value that isn't there. Every capped reply must say
# what it omitted and how to narrow. Env-overridable for a genuinely large vault.
_LIST_CAP = int(os.environ.get("SECOND_BRAIN_LIST_CAP", "50"))


def _cap(items: list, *, match: str, kind: str, hint: str) -> list:
    """Cap a list result, appending a self-describing overflow marker when it truncates.

    Never truncates silently: on overflow the last element is a dict describing how many were
    omitted and how to narrow (a `match=` filter). The marker is a plain dict the model reads as
    text — there is no separate 'metadata' channel on a structured_output=False tool.
    """
    if len(items) <= _LIST_CAP:
        return items
    shown, omitted = items[:_LIST_CAP], len(items) - _LIST_CAP
    scope = f" matching {match!r}" if match else ""
    return [*shown, {"_truncated": f"showing {_LIST_CAP} of {len(items)} {kind}{scope}; "
                     f"{omitted} more omitted — {hint}"}]

from mcp.server.fastmcp import Context, FastMCP  # noqa: E402

# .../<brain>/scripts/mcp_server.py -> parents[1] == <brain>. Resolved relative to
# this file so the server works wherever it is installed/symlinked (per-brain).
BRAIN = Path(__file__).resolve().parents[1]
VAULT = BRAIN / "vault"
GLOSSARY = VAULT / "glossary"
DB_PATH = BRAIN / "data" / "brain.db"
# The vault's note templates, by variant. `note` is the default; `not-a-note` carries the
# `embed: false` opt-out for Markdown that lives inside a PARA root WITHOUT being a note.
# Serving only the first would lock an MCP client out of the opt-out entirely — every note
# an assistant creates would embed, and it would fail *silently* (a plausible file appears).
TEMPLATES = {
    "note": VAULT / "templates" / "new-note.md",
    "not-a-note": VAULT / "templates" / "not-a-note.md",
}
PARA_ROOTS = ("projects", "areas", "resources", "archive")

mcp = FastMCP("second-brain")


# --- glossary index (the symbolic layer) -------------------------------------------------
# The glossary is a controlled vocabulary — exact terms, NOT semantic search. It is
# intentionally excluded from the vector index (a definition sits next to every note that
# mentions the term, so its embedding would become a retrieval/graph hub; see the devkit's
# docs/glossary.md). These tools are the ONLY way to reach it, and they read `glossary/*.md`
# directly — no embedding, no `data/brain.db`. Cheap enough to scan on demand; cached on the
# directory mtime so a newly-added term appears without a server restart.

_GLOSSARY_CACHE: dict = {"mtime": None, "by_key": {}, "terms": []}


def _normalize(term: str) -> str:
    """Fold a term to its lookup key: lowercase, drop punctuation, spaces/underscores -> '-'.

    So ``What is Ablation Study?`` -> ``ablation-study`` -> matches ``ablation-study.md``.
    Mirrors ``glossary_new.slugify`` so filenames and lookups agree.
    """
    s = re.sub(r"[^\w\s-]", "", term.strip().lower())
    s = re.sub(r"[\s_]+", "-", s)
    return re.sub(r"-+", "-", s).strip("-")


# Interrogative lead-ins/trailers stripped ONLY as a lookup miss-fallback (never on a direct
# hit), so `what is ablation?` resolves to `ablation` without making the match itself fuzzy.
_LEADIN = re.compile(r"^(what-is|what-are|whats|what-does|define|definition-of|meaning-of)-")
_TRAILER = re.compile(r"-(mean|means|defined)$")


def _strip_leadin(key: str) -> str:
    return _TRAILER.sub("", _LEADIN.sub("", key))


def _frontmatter(text: str) -> str:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[4:end]
    return ""


def _parse_aliases(text: str) -> list[str]:
    """Declared surface forms from frontmatter ``aliases:`` — inline `[a, b]` or a `- ` block.

    Aliases are explicit vault metadata, never code stemming (explicit beats clever).
    """
    fm = _frontmatter(text)
    inline = re.search(r"^aliases:\s*\[(.*?)\]\s*$", fm, re.MULTILINE)
    if inline:
        return [a.strip().strip("'\"") for a in inline.group(1).split(",") if a.strip()]
    block = re.search(r"^aliases:\s*\n((?:[ \t]*-[ \t]*.+\n?)+)", fm, re.MULTILINE)
    if block:
        return [re.sub(r"^[ \t]*-[ \t]*", "", ln).strip().strip("'\"")
                for ln in block.group(1).splitlines() if ln.strip()]
    return []


def _glossary_index() -> tuple[dict, list]:
    """(``by_key`` normalized-key -> entry, ``terms`` list) for the glossary, mtime-cached.

    ``by_key`` maps the normalized slug **and** each normalized alias to the same entry
    (first-writer-wins on collision — surfaced to stderr, as a real collision is a vault bug).
    ``terms`` is the display listing: ``{"term": <H1 or slug>, "aliases": [...]}`` per note.
    Missing/empty glossary -> ``({}, [])`` (build defensively).
    """
    if not GLOSSARY.exists():
        return {}, []
    try:
        mtime = GLOSSARY.stat().st_mtime
    except OSError:
        return {}, []
    if _GLOSSARY_CACHE["mtime"] == mtime:
        return _GLOSSARY_CACHE["by_key"], _GLOSSARY_CACHE["terms"]

    by_key: dict = {}
    terms: list = []
    for p in sorted(GLOSSARY.glob("*.md")):
        if p.name == "README.md" or p.name.startswith("_"):
            continue
        text = p.read_text(encoding="utf-8")
        slug = p.stem
        display = slug.replace("-", " ")
        for line in text.splitlines():
            if line.startswith("# "):
                display = line[2:].strip()
                break
        aliases = _parse_aliases(text)
        entry = {"path": p, "display": display}
        for key in [_normalize(slug), *(_normalize(a) for a in aliases)]:
            if not key:
                continue
            if key not in by_key:
                by_key[key] = entry
            elif by_key[key]["path"] != p:
                print(f"glossary: key collision on {key!r} — "
                      f"{by_key[key]['path'].name} wins over {p.name}", file=sys.stderr)
        terms.append({"term": display, "aliases": aliases})

    _GLOSSARY_CACHE.update(mtime=mtime, by_key=by_key, terms=terms)
    return by_key, terms

# structured_output=False on every tool — a deliberate compatibility choice. These
# functions have typed returns (``-> list[dict]`` / ``-> str``), so modern FastMCP
# would auto-advertise an ``outputSchema`` ("structured output", a newer MCP feature).
# Claude Desktop's embedded MCP client (as of 2026-07-04) predates that field and
# silently DROPS any tool carrying it — the connector then shows "no tools available"
# and the model can't call it. Disabling structured output makes each tool a classic
# text-output tool every client accepts (the return still reaches the model as a JSON
# text block). Revisit if/when Desktop's MCP client gains outputSchema support.


@mcp.tool(structured_output=False)
def search_second_brain(query: str, k: int = 5) -> list[dict]:
    """Search the personal second-brain for notes relevant to a natural-language query.

    Consult this BEFORE designing a system, choosing conventions/naming, or deciding
    "how do we do X / what did we decide about Y" — the brain holds prior decisions,
    conventions, and hard-won context. Returns up to ``k`` hits, most relevant first, each
    with the note's **absolute** path (the client is not in the brain's directory) and a
    hybrid relevance ``score`` (larger = more relevant). Read a hit with ``get_note``.
    """
    return [
        {"source_file": str(BRAIN / src), "score": round(float(score), 4)}
        for src, score in search_vault.search(query, k)
    ]


@mcp.tool(structured_output=False)
def get_note(source_file: str, with_hash: bool = False) -> str:
    """Return the Markdown of a note — pass `with_hash=True` if you intend to edit it.

    ``source_file`` may be the absolute path from a search hit or a vault-relative one; it must
    resolve **inside** the brain's ``vault/`` — arbitrary file reads are refused.

    With `with_hash=True` the reply is a JSON object instead of raw Markdown:
    `{"source_file", "hash", "content"}`. Hand that `hash` to `replace_note` as
    `expected_hash` and your edit is refused if the file changed in between — which is how you
    avoid overwriting something the owner did in Obsidian after you read it.

    **Read and hash in ONE call.** There is no separate hash tool on purpose: two calls race,
    and you would get a token for content you never saw.

    It also reads the two root status files, `vault/inbox.md` and `vault/dashboard-index.md`,
    which search never returns — see `second_brain_overview`.
    """
    p = Path(source_file)
    if not p.is_absolute():
        p = BRAIN / source_file
    p = p.resolve()
    vault = VAULT.resolve()
    if p != vault and vault not in p.parents:
        raise ValueError(f"refusing to read outside the vault: {source_file}")
    if not p.is_file():
        raise FileNotFoundError(source_file)
    text = p.read_text(encoding="utf-8")
    if not with_hash:
        # Byte-identical to what this tool has always returned, so no existing caller changes.
        return text
    return json.dumps({"source_file": p.relative_to(BRAIN).as_posix(),
                       "hash": note_edit.file_hash(p), "content": text}, indent=2)


@mcp.tool(structured_output=False)
def list_glossary_terms(match: str = "") -> list[dict]:
    """List defined glossary terms (name + declared aliases), no definitions.

    The glossary is a **controlled vocabulary** of exact terms, **intentionally absent from
    `search_second_brain`** (semantic search) — reach it only through this tool and
    `lookup_glossary_term`. Call this **first** whenever you are unsure a term exists or of
    its exact name, so you can then look it up by an exact key instead of guessing. `match`
    filters by a case-insensitive substring over the term and its aliases. Long results are
    **capped** with a note saying so; a controlled vocabulary big enough to need paging is a
    smell, not a requirement. Returns an empty list if this brain has no glossary yet.
    """
    _, terms = _glossary_index()
    if match:
        needle = match.lower()
        terms = [t for t in terms
                 if needle in t["term"].lower()
                 or any(needle in a.lower() for a in t.get("aliases", []))]
    return _cap(terms, match=match, kind="glossary terms",
                hint="pass match= to filter by term or alias")


@mcp.tool(structured_output=False)
def list_tags(match: str = "") -> list[dict]:
    """List the vault's tag vocabulary, most-used first — call before tagging a NEW note.

    Notes carry frontmatter `tags:`, and reusing an existing tag is what keeps them grouped; a
    near-miss (`ml` vs `machine-learning`) silently splits the group. This is the ONLY way to see
    what tags already exist — nothing else exposes them — so consult it before inventing a tag.
    Returns `{tag, count}` sorted by count (the common tags are the ones worth reusing, so a cap
    keeps the useful head). `match` filters by a case-insensitive substring. Empty if untagged.
    """
    counts: dict[str, int] = {}
    for root in PARA_ROOTS:
        base = VAULT / root
        if not base.is_dir():
            continue
        for p in base.rglob("*.md"):
            for tag in note_view.frontmatter_tags(p.read_text(encoding="utf-8")):
                counts[tag] = counts.get(tag, 0) + 1
    needle = match.lower()
    rows = [{"tag": t, "count": c} for t, c in counts.items() if needle in t.lower()]
    rows.sort(key=lambda r: (-r["count"], r["tag"]))  # count desc, then name for a stable order
    return _cap(rows, match=match, kind="tags", hint="pass match= to filter by substring")


def _tag_near_miss_warnings(tags: list[str] | None) -> list[str]:
    """Non-blocking hints when a proposed tag is a near-miss of one already in the vault.

    The highest-leverage moment to stop a tag split is *before* it enters the vault, so
    `add_note` runs its proposed tags through the same near-miss rule the lint pass uses
    (tag_hygiene) against the existing vocabulary. It only *informs* — the model still
    decides — because the caller may genuinely mean a new, distinct tag.
    """
    if not tags:
        return []
    carriers = tag_hygiene.scan_notes(VAULT)
    total = tag_hygiene.note_total(VAULT)
    # Same exclusion as the lint pass: don't warn that a compound is "close to" a broad
    # umbrella tag (`ai-agents` vs a near-universal `ai`) — that is not a split.
    vocabulary = {t for t, notes in carriers.items()
                  if not (total and len(notes) / total >= tag_hygiene.NEAR_UNIVERSAL)}
    warnings = []
    for tag in tags:
        hit = tag_hygiene.near_miss_of(tag, vocabulary)
        if hit:
            warnings.append(f"'{tag}' is close to existing '{hit}' — reuse '{hit}' to keep "
                            "the group together, unless you truly mean a distinct tag")
    return warnings


@mcp.tool(structured_output=False)
def lookup_glossary_term(term: str) -> str:
    """Return the full definition note for an EXACT glossary term — a dictionary lookup.

    For **explicit lookup intent only** — "what is X", "define X", "what does X mean" — where
    the key is known. Do **not** call this to add background colour to a conceptual question;
    point those at `search_second_brain`. The glossary is **intentionally absent from semantic
    search**, so this tool and `list_glossary_terms` are the only way to reach it — looking up
    every concept you meet would recreate the hub problem the exclusion exists to prevent.

    Matches the term's normalized slug and its frontmatter `aliases:` (case/punctuation/space
    insensitive, so `"Ablation Study?"` resolves to `ablation-study`). Returns the whole
    (short) note verbatim. On a miss, returns **near-miss suggestions**, not a bare
    not-found — call `list_glossary_terms` first if you're unsure of the exact name.
    """
    by_key, _ = _glossary_index()
    key = _normalize(term)
    entry = by_key.get(key) or by_key.get(_strip_leadin(key))
    if entry is not None:
        return entry["path"].read_text(encoding="utf-8")

    suggestions = _near_misses(_strip_leadin(key), by_key)
    if suggestions:
        return (f"No glossary term matches {term!r}. Did you mean: "
                f"{', '.join(suggestions)}? (Call list_glossary_terms for the full list.)")
    return (f"No glossary term matches {term!r}, and there is no close match. "
            "Call list_glossary_terms to see all defined terms (the glossary may be empty).")


def _near_misses(key: str, by_key: dict, n: int = 3) -> list[str]:
    """Display names of the closest terms: prefix/substring hits first, then difflib fuzzy."""
    keys = list(by_key)
    if not keys or not key:
        return []
    prefix = [k for k in keys if k.startswith(key) or key.startswith(k)]
    substring = [k for k in keys if key in k or k in key]
    fuzzy = difflib.get_close_matches(key, keys, n=5, cutoff=0.6)
    ordered: list[str] = []
    for k in [*prefix, *substring, *fuzzy]:
        display = by_key[k]["display"]
        if display not in ordered:
            ordered.append(display)
    return ordered[:n]


# --- the write path ----------------------------------------------------------------------
# add_note is the tool that CREATES; replace_note edits an existing note and shares this
# write path. Two rules shape both:
#
#   1. It commits, because the commit IS the embed. The pre-commit hook embeds staged notes
#      and the post-commit hook re-hydrates the cache, so a committed note is searchable with
#      no extra step. Writing the file and embedding it "by hand" here would fork a second
#      ingestion path that has to track the hooks forever — the bug you find six months later.
#   2. It pushes, because a note only on this disk is invisible to every other client of the
#      brain. A failed push is still not a lost note: the commit landed and search works
#      locally, so we report the failure rather than pretend or roll back.


def _git(*args: str, check: bool = True, timeout: int = 60) -> subprocess.CompletedProcess:
    """Run git in the brain, guaranteeing it can never *hang* this headless server.

    Three things make that guarantee, and all three matter because the server runs under Claude
    Desktop with no terminal to prompt at:
      - ``GIT_TERMINAL_PROMPT=0`` stops *git's* own credential prompt.
      - ``GIT_SSH_COMMAND=ssh -o BatchMode=yes`` stops *ssh's* passphrase/host-key prompt — which
        the git flag does NOT cover, and this brain's remote may well be SSH. Without it a push
        against a passphrase key waits forever on input that can never come.
      - ``stdin=DEVNULL`` because on stdio the server's stdin IS the JSON-RPC channel; a child that
        reads from it would consume protocol bytes and corrupt the session. Never let git touch it.
    A ``timeout`` bounds the worst case regardless; on expiry we return a non-zero result (not a
    traceback), so callers report a clean failure like any other."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "",
           "GIT_SSH_COMMAND": "ssh -o BatchMode=yes"}
    try:
        return subprocess.run(["git", *args], cwd=BRAIN, env=env, check=check,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        result = subprocess.CompletedProcess(
            exc.cmd, returncode=124, stdout=exc.stdout or "",
            stderr=f"git {args[0] if args else ''} timed out after {timeout}s")
        if check:
            raise subprocess.CalledProcessError(
                124, exc.cmd, output=result.stdout, stderr=result.stderr) from exc
        return result


def _slugify(title: str) -> str:
    """Note title -> filename stem: lowercase kebab-case, alphanumerics and hyphens only.

    This is also the security boundary for the write path. It is a strict *allow*-list, not a
    denylist of bad characters: everything outside [a-z0-9-] is dropped, so `../../etc/passwd`
    or a leading `/` cannot survive it — a traversal payload in the title collapses to a plain
    stem. Never build the path from the raw title.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", title.strip().lower()).strip("-")
    return slug


# A subfolder under a PARA root: one or more lowercase kebab-case segments, no leading dot.
# An allow-list, like _slugify: `..` cannot match (a segment must start [a-z0-9]), so no
# traversal payload survives it — and neither does an absolute path, a leading or trailing
# slash, or an empty segment, since every segment must begin with an alphanumeric. Kept
# deliberately strict: the folder name becomes the prefix of every file inside it, and the
# convention is lowercase kebab-case.
_SUBPATH_RE = re.compile(r"^[a-z0-9][a-z0-9-]*(/[a-z0-9][a-z0-9-]*)*$")

# Where nesting is allowed. `projects/` because a project is goal-bound and ends, so its note
# and its material want to archive or delete as ONE unit — that motive is the whole reason to
# nest. `archive/` because it is where a finished project folder lands, and a destination you
# cannot write to is not a destination. `resources/` is filed by topic and `areas/` does not
# end, so neither has the motive; nesting there buries notes for no gain.
SUBPATH_ROOTS = ("projects", "archive")


def compose_note_filename(title: str, subpath: str = "", *, entry: bool = False,
                          descriptor: str = "") -> str:
    """The one place a note's filename is decided. Returns the stem, without ``.md``.

    `title` used to do two jobs — the H1 *and* the filename, through a lossy slug. That is what
    made the `{folder}--{descriptor}` convention impossible to satisfy: `--` encodes **structure**
    ("this file is scoped to its folder"), and `_slugify` collapses every run of non-alphanumerics
    to a single hyphen, so no title can express it. Asking the caller to smuggle structure through
    a display string could not be fixed by tuning the slugifier — a double space would collapse
    the same way, and even if it did not it would be invisible in a diff, trimmed by editors, and
    impossible to dictate.

    So structure is passed as structure. `entry=True` names the file after its folder;
    `descriptor` scopes it under the folder. Both **compose forward** from the subpath, and the
    `--` join is inserted *after* slugification, so it survives. `title` is now only the H1.

    With neither, the filename is the slugified title exactly as before — which is what keeps
    every flat note in an existing vault, and every existing caller, working unchanged.
    """
    if entry and descriptor:
        raise ValueError("pass entry=True or descriptor=..., not both: entry names the file "
                         "after its folder, descriptor names a file inside that folder")
    if (entry or descriptor) and not subpath:
        raise ValueError("entry and descriptor both name a file relative to its folder, so they "
                         "require subpath. Either pass subpath, or drop them and the filename "
                         "comes from the title.")
    if entry:
        return subpath.rsplit("/", 1)[-1]
    if descriptor:
        slug = _slugify(descriptor)
        if not slug:
            raise ValueError(f"descriptor {descriptor!r} has no usable characters")
        # Joined AFTER slugifying, which is the whole point: slugify would collapse the `--`.
        return f"{subpath.rsplit('/', 1)[-1]}--{slug}"
    slug = _slugify(title)
    if not slug:
        raise ValueError(f"title {title!r} has no usable characters for a filename")
    return slug


def check_scoped_name(stem: str, para_root: str, subpath: str, title: str) -> None:
    """Refuse a name that does not belong in its folder — BEFORE anything is written.

    `add_note` commits and pushes, and there is no rename or delete tool, so a wrong filename
    cannot be taken back through this interface. Post-hoc detection is worthless here: by the
    time anyone notices, the folder has an entry note that does not match it and every
    `[[wikilink]]` written against the intended name resolves to nothing. Same fail-loud posture
    as the uniqueness hook — a bad write fails at the call.
    """
    if not subpath:
        return
    leaf = subpath.rsplit("/", 1)[-1]
    if stem == leaf or stem.startswith(f"{leaf}--"):
        return
    raise ValueError(
        f"{stem}.md does not belong in vault/{para_root}/{subpath}. A file in a folder is "
        f"named after it: either {leaf}.md (the folder's entry note) or {leaf}--<descriptor>.md. "
        f"Use entry=True for the entry note, or descriptor=\"...\" for anything else — "
        f"e.g. add_note(title={title!r}, para_root={para_root!r}, subpath={subpath!r}, "
        f"entry=True) creates {leaf}.md. Do not put the scoping in the title; it is slugified "
        f"and `--` cannot survive that.")


def _safe_subpath(para_root: str, subpath: str) -> Path:
    """``vault/<para_root>/<subpath>`` as a directory, refusing anything that could escape it.

    PARA roots are walked **recursively**, so a note in a subfolder is embedded, searched,
    tag-linted and encrypted exactly like one at the root. This is what makes colocation work:
    a project's note and its material live in `projects/<project>/` and archive as one unit.

    Refuses loudly rather than silently rewriting a bad path into a good one — an assistant
    that gets a clear error can correct itself, whereas a silently relocated file is found
    later, somewhere else, by a human.
    """
    if not subpath:
        return VAULT / para_root
    if para_root not in SUBPATH_ROOTS:
        raise ValueError(
            f"subpath is only allowed under {'/'.join(SUBPATH_ROOTS)}, not {para_root!r}. A "
            f"project folder exists so its note and material archive as one unit; a resource "
            f"is filed by topic and an area never ends, so neither has that motive. File this "
            f"at the root of vault/{para_root}/ instead.")
    if not _SUBPATH_RE.match(subpath):
        raise ValueError(f"subpath must be lowercase kebab-case path segments "
                         f"(e.g. 'algebra' or 'algebra/chapter-1'), got {subpath!r}")
    dest = VAULT / para_root / subpath
    # Defense in depth: _SUBPATH_RE already makes an escape impossible, so this can only fire
    # if someone loosens it. Cheap to keep on the one path that writes to disk.
    root = (VAULT / para_root).resolve()
    if root not in dest.resolve().parents and dest.resolve() != root:
        raise ValueError(f"refusing to write outside vault/{para_root}: {subpath!r}")
    return dest


def _encryption_on() -> bool:
    """Is this brain committing encrypted blobs instead of notes?

    Imported lazily and defensively: an older brain has no features module at all, and an
    unreadable config must not take the whole server down at import time.
    """
    try:
        from features import encryption
        return encryption()
    except Exception:
        return False


def _encrypt_for_commit(rel: str) -> tuple[str, bool]:
    """Write the blob for a note and return ``(brain-relative blob path, wrote)``.

    The passphrase comes from a file, never a prompt — this runs inside the MCP server,
    where anything that waits for input hangs the session with no way to answer.
    """
    from encrypt_vault import encrypt_file, keys_from_keyfile, load_keyfile
    from passphrase import resolve

    keys = keys_from_keyfile(load_keyfile(BRAIN / "enc" / "keyfile.json"), resolve(BRAIN))
    dest, wrote = encrypt_file(keys, rel, BRAIN)
    return dest.relative_to(BRAIN).as_posix(), wrote


def _why(proc: subprocess.CompletedProcess) -> str:
    """git's complaint as one readable line — its stderr is multi-line, and splicing that
    verbatim into a report renders as garbage in a chat client."""
    return " ".join((proc.stderr or proc.stdout or "").split())[:200]


def _push(branch: str) -> str:
    """Push the current branch; return a human-readable outcome line (never raises).

    Handles the case the multi-client story guarantees will happen: another client pushed
    first, so ours is rejected as non-fast-forward. Rebase onto the remote and retry once —
    but only with a clean tree, because rebasing over someone's uncommitted edits from a chat
    tool is a worse outcome than telling them to do it themselves.
    """
    if not _git("remote", check=False).stdout.strip():
        return "not pushed: this brain has no git remote (it is local-only)"

    first = _git("push", "origin", branch, check=False)
    if first.returncode == 0:
        return f"pushed to origin/{branch}"

    dirty = bool(_git("status", "--porcelain", check=False).stdout.strip())
    if dirty:
        return (f"NOT PUSHED — push rejected and your working tree has uncommitted changes, so "
                f"it cannot be safely rebased ({_why(first)}). The note IS committed and "
                f"searchable locally; pull/rebase and push when convenient.")

    rebased = _git("pull", "--rebase", "origin", branch, check=False)
    if rebased.returncode != 0:
        _git("rebase", "--abort", check=False)
        return (f"NOT PUSHED — the remote moved ahead and the rebase did not apply cleanly "
                f"({_why(rebased)}). The note IS committed and searchable locally; resolve by "
                f"hand and push.")

    retry = _git("push", "origin", branch, check=False)
    if retry.returncode == 0:
        return f"pushed to origin/{branch} (after rebasing onto the remote)"
    return (f"NOT PUSHED — {_why(retry)}. The note IS committed and searchable locally; push "
            f"by hand.")


@mcp.tool(structured_output=False)
def add_note(title: str, para_root: str, body: str, tags: list[str] | None = None,
             subpath: str = "", embed: bool = True, entry: bool = False,
             descriptor: str = "") -> str:
    """Create a NEW note — `subpath` nests, `entry`/`descriptor` name, `embed=False` marks a non-note. Changing one: `replace_note`.

    Call `get_note_template` FIRST — it carries this brain's bar for **what earns a note at all**
    (durable over transient; "would I search for this in six months?"; link don't copy). Apply
    that gate before writing: a brain is only as good as its signal-to-noise, and a tool that
    makes notes cheap to add is exactly how one fills with things nobody will ever search for.
    If the thing doesn't clear the bar, say so instead of saving it.

    Call `list_vault` too, to see where the note belongs — and whether something like it already
    exists, since extending an existing note usually beats scattering near-duplicates.

    `para_root` must be one of projects / areas / resources / archive (PARA, by actionability):
    projects = a goal-bound effort; areas = an ongoing responsibility; resources = durable
    reference; archive = inactive. `title` becomes both the H1 and the kebab-case filename.
    `body` is Markdown (no frontmatter, no H1 — both are generated). Link related notes with
    [[wikilinks]]. If the body contains a diagram or ASCII art, fence it between
    `<!-- second-brain:no-embed:begin -->` and `<!-- second-brain:no-embed:end -->`: the note is
    embedded as ONE vector, and box-drawing characters cost about a token each, so unfenced art
    both dilutes the vector and can overflow the embedder's context outright.

    If it contains **reference data** — IDs, phone numbers, account names, a contact list, a
    volatile checklist — fence that between `<!-- second-brain:lexical-only:begin -->` and
    `<!-- second-brain:lexical-only:end -->` instead. That region leaves the vector but stays in
    **keyword** search: an identifier is a token, not a meaning, so it dilutes an embedding and
    is exactly what BM25 is good at. It also leaves the content hash, so later edits inside the
    fence re-index without re-embedding. **Fences do not nest** — one layer, either kind.

    `subpath` (optional) nests the note **under** the PARA root, lowercase kebab-case, e.g.
    `algebra/chapter-1` -> `vault/projects/algebra/chapter-1/<slug>.md`. Allowed under
    **projects/ and archive/ only** — a project is goal-bound and ends, so its note and its
    material want to archive as one unit; a resource is filed by topic and an area never ends,
    so neither has that motive and both refuse. PARA roots are walked recursively, so a nested
    note is embedded, searched and tag-linted exactly like one at the root.

    **Every folder that holds material carries an entry note named after it**, at every level:
    `projects/algebra-1/algebra-1.md`, and
    `projects/algebra-1/algebra-1--chapter-1/algebra-1--chapter-1.md`. It looks redundant and
    it is the form that works — Obsidian resolves `[[wikilinks]]` by name, so the link survives
    the move to `archive/`.

    **Do not put the filename in the title — pass the structure instead.** `title` is the H1
    and nothing else. Two optional, mutually exclusive parameters name the file, and both
    require `subpath`:

    * `entry=True` — the file IS the folder's entry note. Filename := the last segment of
      `subpath`. So `subpath="algebra-1/algebra-1--chapter-1", entry=True` writes
      `algebra-1--chapter-1.md`, whatever the title says.
    * `descriptor="worked-solutions"` — a file scoped under that folder. Filename :=
      `{last segment}--{descriptor}` -> `algebra-1--chapter-1--worked-solutions.md`.

    With neither, the filename is the slugified title, exactly as before.

    **Why not just write it in the title:** `--` encodes structure, not prose, and `_slugify`
    collapses every run of non-alphanumerics to a single hyphen — so **no title can produce a
    double dash**, and none ever will. Passing structure as a parameter is also what frees the
    H1 to read "Chapter 1" while the file stays fully scoped.

    **The `--` prefix is what keeps the name unique.** The entry-note rule turns every folder
    name into a note name, and note names must be unique vault-wide, so a bare `chapter-1/`
    works only until a second subject has a chapter 1 — and then the hook refuses the write.

    **A name that does not fit its folder is refused before anything is written.** With
    `subpath` set, the filename must be the last segment or start with it plus `--`. This tool
    commits and pushes and there is no undo through this interface, so the check is at the call.

    **Name the folder as the title slugifies.** `title` becomes a kebab-case filename, so
    "Chapter 1" -> `chapter-1.md`, and the folder must therefore be `chapter-1`, NOT `chapter1`
    — otherwise the folder can never hold its own entry note. Choose the folder name by
    slugifying the title you intend to give its entry note.

    **Note filenames must be unique across the whole vault**, because Obsidian resolves
    `[[wikilinks]]` by basename: two `chapter-1.md` files make every link to that name
    ambiguous. The pre-commit hook **refuses** a duplicate, so a colliding title fails this
    write rather than corrupting links silently. `entry`/`descriptor` are how you satisfy it —
    they scope the name to the folder for you, so the title never has to carry it.

    **Files that are not notes go in with `add_asset`** — a diagram, an image, a data file.
    Reference one from this body with a **relative markdown link**,
    `![a tiling of the plane](tile-pattern.svg)`, never `![[tile-pattern.svg]]`: both display in
    Obsidian, but the relative form also renders on GitHub and resolves by path rather than by
    filename. Write real alt text — the filename is stripped from the embedding and the alt text
    is kept, so the alt text is what makes the picture findable at all. Create the note first,
    then call `add_asset`.

    `embed=False` writes `embed: false` into the frontmatter: the file lands in the vault but is
    never embedded, cached, or returned by search — for material that belongs *beside* a note
    rather than *as* one (project scratch, a colocated README, a draft). Call
    `get_note_template("not-a-note")` first. Embedding is the default deliberately: an unmarked
    file turns up in search where a wrong inclusion is obvious, whereas wrongly excluding one
    makes it **silently** unfindable. When unsure, leave it embedded.

    **This description and this schema are the authority — not any convention you remember.**
    This brain's tools change; a capability you do not recall (`subpath`, `embed`, `add_asset`)
    is more likely new than absent. If what you remember disagrees with what is written here,
    what is written here is right. `second_brain_overview` lists what changed and when.

    Refuses to overwrite an existing note. Committing is what embeds it (the pre-commit hook),
    so it is searchable immediately; the push is what makes it visible to the brain's other
    clients. Returns a report of what landed, including whether the push succeeded.
    """
    if para_root not in PARA_ROOTS:
        raise ValueError(f"para_root must be one of {PARA_ROOTS}, got {para_root!r}")
    slug = compose_note_filename(title, subpath, entry=entry, descriptor=descriptor)
    check_scoped_name(slug, para_root, subpath, title)

    dest_dir = _safe_subpath(para_root, subpath)
    path = dest_dir / f"{slug}.md"
    # Defense in depth: _slugify already makes an escape impossible, so this can only fire if
    # someone loosens it. Cheap to keep, and this is the one tool that writes to disk.
    if path.resolve().parent != dest_dir.resolve():
        raise ValueError(f"refusing to write outside vault/{para_root}: {title!r}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise ValueError(f"note already exists: {path.relative_to(BRAIN)} — add_note creates "
                         "new notes only; edit an existing one in your editor")

    # Check proposed tags against the EXISTING vocabulary before this note joins it, so a
    # near-miss is compared to what the vault already has (not to the note's own new tags).
    tag_warnings = _tag_near_miss_warnings(tags)

    # An excluded file gets no `tags: []`: tags are a note's controlled vocabulary, and a file
    # that is not a note has no business joining it. Explicit tags are still honored if passed.
    keys = []
    if tags or embed:
        keys.append(f"tags: [{', '.join(tags)}]" if tags else "tags: []")
    if not embed:
        keys.append("embed: false")
    front = ["---", *keys, "---", ""]
    path.write_text("\n".join([*front, f"# {title}", "", body.strip(), ""]), encoding="utf-8")

    rel = str(path.relative_to(BRAIN))
    # What git is allowed to see. With encryption on the note itself is git-ignored, so
    # `git add -- <note>.md` does not quietly do nothing — it FAILS on an ignored
    # pathspec, and this whole write path dies mid-commit. The blob is the committable
    # artifact in that mode, so it is what gets staged, and the commit message carries the
    # opaque name rather than the title (a log that prints the title would undo the point
    # of encrypting the filename).
    commit_paths, subject = [rel], f"note: add {title}"
    if _encryption_on():
        try:
            blob, _ = _encrypt_for_commit(rel)
        except Exception as exc:
            path.unlink(missing_ok=True)  # leave no half-written note behind
            raise ValueError(f"could not encrypt the new note, so it was not created: {exc}") from exc
        commit_paths, subject = [blob], f"note: add {Path(blob).name}"
    try:
        # Stage ONLY this file, and commit ONLY this pathspec. A bare `git commit -a` (or
        # staging the whole tree) would sweep the user's in-progress edits into a commit an
        # agent authored — their work, our commit message, no consent. The pathspec keeps
        # anything else they have staged exactly where it was: still staged, uncommitted.
        _git("add", "--", *commit_paths)
        _git("commit", "-m", subject, "--", *commit_paths)
        # Re-sync the REAL index to what we just committed. A pathspec commit is a *partial*
        # commit, and git hands hooks a **temporary** index for those — so anything a hook
        # re-stages (with glossary_autolink on, the pre-commit hook links terms in the note and
        # re-adds it) lands in that temp index and never reaches the real one, which keeps the
        # PRE-hook blob. That stale entry is a staged *revert* of the hook's edit, lying in wait:
        # the next commit by anyone — human or agent — silently applies it and un-links the term.
        # The pathspec stays (it is what stops us sweeping up the user's staged work); this is the
        # step it was missing. A no-op when no hook touched the file.
        _git("add", "--", *commit_paths, check=False)
    except subprocess.CalledProcessError as exc:
        path.unlink(missing_ok=True)  # leave no half-written note behind
        raise ValueError(f"git commit failed, note not created: {_why(exc)}") from exc

    branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    pushed = _push(branch)

    # The hooks are what embed + hydrate. If they are not installed (a fresh clone forgets
    # `git config core.hooksPath .githooks`), the commit lands but the note is NOT searchable —
    # a silent, confusing failure. Detect it by the missing sidecar and say so out loud.
    sidecar = path.parent / f".{path.stem}.embed.json"
    if not embed:
        # An excluded file has no sidecar BY DESIGN, so the missing-hooks check below would
        # read the intended outcome as a failure and shout about it. Say what actually
        # happened instead — and say it plainly, because "not searchable" is the one thing
        # the user must not be surprised by later.
        embedded = ("excluded from the brain by embed: false — NOT embedded and NOT searchable, "
                    "which is what was asked for; delete that frontmatter line and re-commit to "
                    "put it in the brain")
    else:
        embedded = ("embedded + searchable now (pre/post-commit hooks)" if sidecar.exists() else
                    "WARNING: committed but NOT embedded — the git hooks are not active in this "
                    "brain (run: git config core.hooksPath .githooks), so this note will not be "
                    "found by search until you run scripts/embed_vault.py + scripts/hydrate_cache.py")

    # Lead with the bad news. A partial failure here still returns SUCCESS (the note really was
    # created, committed and embedded — it would be wrong to raise), so nothing forces the model
    # to mention a failed push. Buried on line 3 it reads as detail and gets summarized away as
    # "saved!", leaving the user believing a note synced when it did not. First line, in caps,
    # with the word ACTION, is what survives summarization.
    problems = [line for line in (pushed, embedded)
                if line.startswith(("NOT PUSHED", "WARNING", "not pushed"))]
    head = (f"PARTIAL SUCCESS — ACTION NEEDED (tell the user this, do not just say 'saved'): "
            f"{' | '.join(problems)}\n" if problems else "")
    # Advisory, not a failure: the note is really saved. A near-miss tag is worth flagging so
    # the vocabulary does not silently split, but it never blocks the write.
    tag_hint = ("\nTAG HINT: " + "; ".join(tag_warnings)) if tag_warnings else ""
    # Every folder that holds material carries an entry note named after it, at every level.
    # Advisory rather than enforced (a one-note folder is a legitimate exception, and a rule
    # that refuses would train people to fight the tool) — but silent would be worse, because
    # the convention exists so `[[folder-name]]` keeps resolving after a move to archive/, and
    # nothing else would ever mention it. Note the slug rule bites here: the folder must be
    # named as the entry note's title slugifies, so `chapter-1/`, not `chapter1/`.
    folder_hint = ""
    if subpath:
        leaf = subpath.rsplit("/", 1)[-1]
        if not (dest_dir / f"{leaf}.md").exists():
            # COMPOSE FORWARD. The previous version inverted the slug — it guessed a title by
            # mapping hyphens back to spaces — and so advised a call that could not produce the
            # file it promised: for a folder named with `--` it suggested a double-SPACE title,
            # which slugifies to a single hyphen. Running the real composition function and
            # printing the arguments that produced the answer makes the hint correct by
            # construction, the same way second_brain_overview is generated from the live
            # registry rather than described by hand.
            produced = compose_note_filename(title, subpath, entry=True)
            folder_hint = (f"\nFOLDER HINT: vault/{para_root}/{subpath} has no entry note. Every "
                           f"folder carries a note named after it — add_note(title=\"<the "
                           f"heading you want>\", para_root=\"{para_root}\", "
                           f"subpath=\"{subpath}\", entry=True) creates {produced}.md, so "
                           f"[[{produced}]] keeps resolving after the folder moves to archive/. "
                           f"`entry=True` takes the name from the folder, so the title is free "
                           f"to be a readable heading.")
    return (f"{head}created {rel}\ncommitted to {branch}\n{pushed}\n{embedded}"
            f"{tag_hint}{folder_hint}")


# Filenames an asset may use. Verbatim — unlike a note, nothing is slugified, because the name
# is what the note's `![alt](name.svg)` reference has to match. So it is validated instead: one
# path segment, no separators, no leading dot, and an extension. `..` cannot match (the name
# must start alphanumeric), and neither can a nested path.
_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.[A-Za-z0-9]+$")


@mcp.tool(structured_output=False)
def add_asset(para_root: str, subpath: str, filename: str, content: str,
              encoding: str = "text") -> str:
    """Add a NON-note file (diagram, image, data) beside its note — never embedded. Commits + pushes.

    An asset is **material belonging to a note**, not a note of its own: a `.svg` the note
    displays, a `.csv` it discusses. It is stored, committed and pushed, and is **never
    embedded or searchable** — that is not configurable. Only Markdown is ever embedded, so a
    file's meaning reaches search through the note that references it, not on its own. (SVG is
    XML: markup, not meaning. Embedding it would pollute the note's vector with tag soup.)

    `filename` is used **verbatim** — no slugifying, no rewriting — because the note's
    reference has to match it exactly. It must be a bare filename with an extension and no
    path separators; put the location in `subpath`.

    `encoding` is `text` (the default; `content` is written as UTF-8) or `base64` (for binary
    — PNG, JPEG — `content` is decoded first).

    **A note must already exist in the target folder.** An asset with no note is unreachable:
    nothing embeds it, nothing links it, and search cannot return it, so it is invisible the
    moment you forget it is there. Call `add_note` first, then this.

    To display it, use a **relative markdown image link** in the note:

        ![a tiling of the plane](tile-pattern.svg)

    Not `![[tile-pattern.svg]]`. Both render in Obsidian, but the relative form also renders on
    GitHub and resolves by *path* rather than by filename — so it does not depend on the
    filename being unique across the whole vault.

    **This description and this schema are the authority — not any convention you remember.**
    If what you recall about this brain disagrees with what is written here, this is right.

    Refuses to overwrite. Returns a report of what landed, including whether the push succeeded.
    """
    if para_root not in PARA_ROOTS:
        raise ValueError(f"para_root must be one of {PARA_ROOTS}, got {para_root!r}")
    if not _ASSET_NAME_RE.match(filename):
        raise ValueError(
            f"filename must be a bare name with an extension and no path separators "
            f"(e.g. 'tile-pattern.svg'), got {filename!r}. Put the location in subpath.")
    if filename.endswith(".md"):
        raise ValueError("a .md file is a note, not an asset — use add_note, so it gets "
                         "frontmatter, an H1, and a place in the search index")
    if encoding not in ("text", "base64"):
        raise ValueError(f"encoding must be 'text' or 'base64', got {encoding!r}")

    # An encrypted brain git-ignores the whole vault and encrypts only `*.md`, so an asset
    # would be committed in NO form at all — neither in the clear nor as a blob. Refuse rather
    # than write it: reporting "committed and pushed" while pushing nothing is exactly the
    # silent failure this brain has had to fix three times already. Tracked as task #49.
    if _encryption_on():
        raise ValueError(
            "this brain is encrypted, and encryption currently covers Markdown notes only — "
            "an asset would be git-ignored and never committed in any form, so add_asset "
            "refuses rather than pretend it saved. Known gap; not a problem with your file.")

    dest_dir = _safe_subpath(para_root, subpath)
    if not dest_dir.is_dir() or not any(dest_dir.glob("*.md")):
        raise ValueError(
            f"no note in vault/{para_root}/{subpath} — an asset belongs to a note, and one "
            f"with nothing referencing it is unreachable: nothing embeds it, nothing links it, "
            f"and search cannot return it. Create the note first with add_note.")

    path = dest_dir / filename
    # Defense in depth: _ASSET_NAME_RE already makes an escape impossible, so this can only
    # fire if someone loosens it. Cheap to keep on a path that writes to disk.
    if path.resolve().parent != dest_dir.resolve():
        raise ValueError(f"refusing to write outside vault/{para_root}: {filename!r}")
    if path.exists():
        raise ValueError(f"asset already exists: {path.relative_to(BRAIN)} — add_asset creates "
                         "new files only; edit or delete the existing one yourself")

    if encoding == "base64":
        import base64 as _b64
        try:
            path.write_bytes(_b64.b64decode(content, validate=True))
        except Exception as exc:
            raise ValueError(f"content is not valid base64: {exc}") from exc
    else:
        path.write_text(content, encoding="utf-8")

    rel = str(path.relative_to(BRAIN))
    try:
        # Stage and commit ONLY this file, for the same reason add_note does: the user's
        # in-progress work must never be swept into a commit an agent authored.
        _git("add", "--", rel)
        _git("commit", "-m", f"asset: add {filename}", "--", rel)
        _git("add", "--", rel, check=False)
    except subprocess.CalledProcessError as exc:
        path.unlink(missing_ok=True)  # leave no half-written asset behind
        raise ValueError(f"git commit failed, asset not created: {_why(exc)}") from exc

    branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    pushed = _push(branch)
    head = (f"PARTIAL SUCCESS — ACTION NEEDED (tell the user this, do not just say 'saved'): "
            f"{pushed}\n" if pushed.startswith(("NOT PUSHED", "not pushed")) else "")
    return (f"{head}created {rel}\ncommitted to {branch}\n{pushed}\n"
            f"not embedded (assets never are) — reference it from the note with "
            f"![description]({filename})")


@mcp.tool(structured_output=False)
def replace_note(source_file: str, body: str, expected_hash: str) -> str:
    """Replace an EXISTING note's full text, then commit and push. The editing tool.

    Call `get_note(source_file, with_hash=True)` first and pass its `hash` back as
    `expected_hash`. If the file changed in between — the owner edited it in Obsidian, another
    client wrote to it — the edit is **refused** rather than applied. Without that check you
    would silently revert whatever happened after your read, and report success.

    `body` is the note's **entire** new text, frontmatter included. This is a replace, not a
    patch: whatever you leave out is gone. So edit the string `get_note` gave you rather than
    composing a fresh one, or you will drop tags, `related_auto:` links and fenced regions that
    were already there.

    Edits a note that already exists and **never creates one** — use `add_note` for that.
    Targets are Markdown notes under projects / areas / resources / archive. Committing is what
    re-embeds the note, so the change is searchable at once; the push is what makes it visible
    to the brain's other clients.

    **This description and this schema are the authority — not any convention you remember.**

    Returns a report of what landed, including whether the push succeeded.
    """
    try:
        path = note_edit.resolve_editable(source_file, BRAIN)
    except note_edit.NotEditable as exc:
        raise ValueError(str(exc)) from exc
    if not path.is_file():
        raise ValueError(f"no such note: {source_file} — replace_note only edits a note that "
                         f"already exists; use add_note to create one")

    # Optimistic concurrency. A whole-file digest, NOT note_view.content_hash: that one is taken
    # over the canonical view and is blind to anything inside a no-embed or lexical-only fence,
    # so a ticked checkbox would compare equal and this edit would quietly undo it.
    actual = note_edit.file_hash(path)
    if expected_hash != actual:
        raise ValueError(
            f"{path.relative_to(BRAIN).as_posix()} changed since you read it "
            f"(expected {expected_hash}, found {actual}). Call get_note(..., with_hash=True) "
            f"again, re-apply your change to the current text, and retry — do NOT resend this "
            f"body, which would discard whatever the other edit did.")

    # Before anything is written. A fence that never closes excludes NOTHING, so the region the
    # author meant to keep out of the index is embedded instead — silently, because the note
    # still commits and still renders. Checking the string means a bad body never reaches disk.
    problems = note_view.fence_errors(body)
    if problems:
        raise ValueError("the new text has a malformed exclusion fence, so nothing was written: "
                         + "; ".join(problems))

    rel = path.relative_to(BRAIN).as_posix()
    previous = path.read_bytes()      # for rollback: an edit has something to put back
    path.write_text(body, encoding="utf-8")

    commit_paths, subject = [rel], f"note: edit {path.stem}"
    if _encryption_on():
        try:
            blob, _ = _encrypt_for_commit(rel)
        except Exception as exc:
            path.write_bytes(previous)
            raise ValueError(f"could not encrypt the edit, so it was not applied: {exc}") from exc
        commit_paths, subject = [blob], f"note: edit {Path(blob).name}"
    try:
        # Only this file, by pathspec — the user's in-progress work must never be swept into a
        # commit an agent authored. The re-add afterwards picks up whatever a hook restaged.
        _git("add", "--", *commit_paths)
        _git("commit", "-m", subject, "--", *commit_paths)
        _git("add", "--", *commit_paths, check=False)
    except subprocess.CalledProcessError as exc:
        # Restore rather than delete. add_note unlinks a half-written new note; an edit has a
        # previous version, and leaving the brain holding an uncommitted rewrite would be worse
        # than the failed commit.
        path.write_bytes(previous)
        raise ValueError(f"git commit failed, the note was restored unchanged: {_why(exc)}") from exc

    branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    pushed = _push(branch)
    head = (f"PARTIAL SUCCESS — ACTION NEEDED (tell the user this, do not just say 'saved'): "
            f"{pushed}\n" if pushed.startswith(("NOT PUSHED", "not pushed")) else "")
    return (f"{head}replaced {rel}\ncommitted to {branch}\n{pushed}\n"
            f"re-embedded by the pre-commit hook, so the new text is searchable now")


@mcp.tool(structured_output=False)
def list_vault(para_root: str = "", match: str = "") -> list[dict]:
    """Browse the vault's *structure*, subfolders included — call BEFORE add_note to decide where a note goes.

    With no argument: the PARA roots and how many notes each holds. With a `para_root`
    (projects / areas / resources / archive): the notes filed under it, so you can file a new note
    next to its siblings. `match` filters note titles by a case-insensitive substring.

    This lists paths and titles only. To answer *"does a note like this already exist?"* — a
    question about **meaning**, not names — use `search_second_brain`, which is far better at it than
    scanning titles here. Long results are **capped**; the reply says so and how to narrow (`match`).
    The glossary is not listed here (it has `list_glossary_terms`); tags have `list_tags`.
    """
    if para_root and para_root not in PARA_ROOTS:
        raise ValueError(f"para_root must be one of {PARA_ROOTS}, got {para_root!r}")

    if not para_root:
        return [{"para_root": r,
                 "notes": sum(1 for _ in (VAULT / r).rglob("*.md")) if (VAULT / r).is_dir() else 0}
                for r in PARA_ROOTS]

    root = VAULT / para_root
    if not root.is_dir():
        return []
    needle = match.lower()
    notes = [{"title": p.stem, "source_file": str(p.resolve()),
              "path": str(p.relative_to(VAULT))}
             for p in sorted(root.rglob("*.md")) if needle in p.stem.lower()]
    return _cap(notes, match=match, kind=f"notes in {para_root}",
                hint="pass match= to filter by title, or search_second_brain to find by meaning")


# What changed in this brain's INTERFACE, newest first. Dated, and deliberately the first
# thing `second_brain_overview` prints.
#
# Every other section of the overview describes the interface as it is now — which a model
# with a confident, stale picture of this brain will read straight past, because it already
# "knows" that. Only a dated list of what MOVED can contradict a memory, and it is the reason
# the overview tool exists at all. Keep entries short, in the caller's vocabulary (tool and
# parameter names), and prune anything older than a few releases: this is a corrective for
# stale memory, not a changelog.
# --- Status files: the inbox and the dashboard (task #71) ------------------------------------
# Two files at the vault root, outside every PARA root, so search never returns them. An agent in
# the repo learns them from CLAUDE.md; an MCP client never sees CLAUDE.md, so the overview has to
# name them or a Desktop client never reads the inbox and answers "what next?" from search.
#
# The rule text below is DELIBERATELY DUPLICATED from CLAUDE.md, for the reason the note gate is:
# the two readers are disjoint. CLAUDE.md is canonical. A devkit CI gate fails the build if a copy
# here differs from the block between CLAUDE.md's `status-file` markers, and its `--sync` rewrites
# these from CLAUDE.md. Only the MCP-specific lines in _status_files_section() live here alone.
STATUS_FILES = {"inbox": VAULT / "inbox.md", "dashboard": VAULT / "dashboard-index.md"}

# [status-file:inbox: BEGIN]
_INBOX_RULE = """\
[`vault/inbox.md`](vault/inbox.md) holds messages the owner left for the next session. **Read
it before anything else.** For each line under *Messages*: do it if it is small, otherwise turn
it into something that lasts (a note, a checkbox in the project note that owns it, a dashboard
row). Then **delete the line in the same commit**. It is a queue, not a log; git keeps the
history. If a message cannot be handled yet, leave it and append a short reason, so the next
session does not retry it blind. Like the dashboard it sits at the vault root, so it is never
embedded and you reach it by path.
"""
# [status-file:inbox: END]

# [status-file:dashboard: BEGIN]
_DASHBOARD_RULE = """\
[`vault/dashboard-index.md`](vault/dashboard-index.md) is the brain's status page: one
row per **active** effort, each naming its next action and what it is blocked on.
**Read it whenever the question is "what is live", "what should I do next", or "where
did we leave off"** — search cannot answer those. Similarity is not state: an
embedding will never know that an item is unchecked or that a reply is three weeks
late.

It deliberately sits at the **vault root, outside every PARA root**, so it is never
embedded and never appears in search results. You will not stumble across it — come
here by path. **Point at the note that owns a task rather than copying its checklist**;
the file itself explains why.

**Keep it current in the same commit as the work.** When a commit changes a project, update
that project's row — its next action and *Last touched* — alongside it. A project under
`vault/projects/` with open `- [ ]` items needs a row; an archived one must lose its row.
"""
# [status-file:dashboard: END]


def _indent(text: str, pad: str = "      ") -> list[str]:
    return [pad + line if line else "" for line in text.rstrip("\n").splitlines()]


def _status_files_section() -> list[str]:
    """The overview's *Status files* section. Each file gets its own instruction, and a file this
    brain does not have is reported absent rather than pointed at. Reads nothing but existence."""
    inbox, dash = STATUS_FILES["inbox"].is_file(), STATUS_FILES["dashboard"].is_file()
    lines = ["", "## Status files — read these by path; search never returns them",
             "  Both sit at the vault root, outside every PARA root, so they are never embedded.",
             "  get_note reads them; replace_note edits them. Neither is a note: do not search "
             "for them.", ""]
    lines.append("  INBOX — vault/inbox.md. Read it at the START of every session, before "
                 "anything else.")
    if inbox:
        lines += [
            '    1. Call get_note("vault/inbox.md", with_hash=True).',
            "    2. For each line under Messages: do it if it is small. Otherwise turn it into "
            "something that lasts —",
            "       a note (add_note), a checkbox in the project note that owns it "
            "(replace_note), or a dashboard row.",
            "    3. Then delete the handled line with replace_note, passing that hash as "
            "expected_hash. Each MCP",
            "       write is its own commit, so delete the line right after the write that "
            "handled it.",
            "    4. If a message cannot be handled yet, leave it and append a short reason.",
        ]
    else:
        lines += [
            "    ABSENT: this brain has no vault/inbox.md, so there are no messages to read. Do "
            "not call get_note",
            "    for it. It cannot be created over MCP (replace_note edits only an existing "
            "file); if the owner",
            "    mentions a message they left, tell them the inbox file is missing.",
        ]
    lines += ["    The rule, as this brain's CLAUDE.md states it:", *_indent(_INBOX_RULE), ""]
    lines.append('  DASHBOARD — vault/dashboard-index.md. Read it for "what is live", "what should '
                 'I do next" and "where did we leave off".')
    if dash:
        lines += [
            '    1. Call get_note("vault/dashboard-index.md"). Search cannot answer these '
            "questions: it ranks by",
            "       similarity and never knows that an item is unchecked or a reply is late.",
            "    2. When a write changes a project, update that project's row — its next action "
            "and Last touched —",
            "       with replace_note (get_note(..., with_hash=True) first).",
            "    3. A row points at the note that owns a task. It does not copy that note's "
            "checklist.",
        ]
    else:
        lines += [
            "    ABSENT: this brain has no vault/dashboard-index.md. Do not call get_note for it, "
            "and do not answer",
            "    a status question from search as if it were the dashboard: say there is no "
            "dashboard, and that",
            "    search results are similar notes, not current status.",
        ]
    lines += ["    The rule, as this brain's CLAUDE.md states it:", *_indent(_DASHBOARD_RULE)]
    return lines


INTERFACE_CHANGES = [
    ("2026-11-25", "The overview now names two STATUS FILES search never returns: vault/inbox.md "
                   "(owner messages — read it at the start of every session, delete each "
                   "handled line with replace_note) and vault/dashboard-index.md (read it for "
                   "\"what next?\" instead of searching). See Status files below."),
    ("2026-10-27", "replace_note is NEW — a client can now CHANGE an existing note, not "
                   "only create one. Call get_note(path, with_hash=True) and pass the "
                   "hash back as expected_hash; the edit is refused if the file moved "
                   "under you. add_note stays create-only."),
    ("2026-09-01", "NEW fence `<!-- second-brain:lexical-only:begin/end -->` — keeps a region "
                   "out of the VECTOR but in KEYWORD search, for IDs, contacts and checklists. "
                   "`no-embed` still removes a region from both. Fences do not nest."),
    ("2026-08-31", "add_note gained `entry=True` and `descriptor=...` — pass the file's name "
                   "as STRUCTURE, not inside `title`. `title` is now the H1 only. A name that "
                   "does not fit its folder is refused BEFORE the write."),
    ("2026-08-31", "second_brain_overview is NEW — this tool. Call it before any write; "
                   "it is generated from the live registry, so it cannot be stale."),
    ("2026-08-30", "add_note gained `subpath` (nest under projects/ or archive/) and "
                   "`embed=False` (write the `embed: false` opt-out for a non-note)."),
    ("2026-08-30", "add_asset is NEW — put a diagram, image or data file beside its note. "
                   "Never embedded."),
    ("2026-08-30", "add_pdf gained `subpath`, so a PDF can sit in a project folder."),
    ("2026-08-30", "get_note_template gained `variant` — \"note\" or \"not-a-note\"."),
    ("2026-08-30", "Note filenames must now be UNIQUE vault-wide; the pre-commit hook refuses "
                   "a duplicate rather than letting [[wikilinks]] misroute silently."),
]


@mcp.tool(structured_output=False)
async def second_brain_overview() -> str:
    """READ THIS FIRST, before any write — the current interface contract for this brain.

    One call gives you: what changed recently, every tool that exists right now, and the
    naming and filing conventions a write has to satisfy. It is generated from the live tool
    registry, so it cannot describe a tool this server does not have.

    **Call it before `add_note`, `add_asset` or `add_pdf`, and prefer it over what you
    remember.** This brain's interface changes; a capability you cannot recall is more likely
    new than absent, and the failure mode is silent — you write a plausible note the slow way,
    or in the wrong shape, and nothing reports a problem. The dated list at the top is the part
    that can actually contradict a stale memory, which is why it comes first.

    **Call it at the start of a session, too.** It names the two status files search never
    returns: the inbox, holding messages the owner left for you, and the dashboard, which
    answers "what should I work on?".

    Read-only: it writes nothing and commits nothing.
    """
    lines = ["# This brain's interface, as it is right now.",
             "# Generated from the live tool registry. If this disagrees with what you "
             "remember, this is right.",
             "",
             "## Recent changes (newest first) — check these against what you assumed"]
    for date, change in INTERFACE_CHANGES:
        lines.append(f"  {date}  {change}")

    lines += _status_files_section()

    lines += ["", "## Tools available right now"]
    for tool in sorted(await mcp.list_tools(), key=lambda x: x.name):
        summary = " ".join((tool.description or "").strip().splitlines()[:1])
        params = ", ".join((tool.inputSchema or {}).get("properties", {}))
        lines.append(f"  {tool.name}({params})")
        lines.append(f"      {summary}")

    lines += ["", "## Conventions a write must satisfy", f"""
  FILING. Four PARA roots by actionability: projects/ (a goal-bound effort), areas/ (an
  ongoing responsibility), resources/ (durable reference), archive/ (inactive). Roots are
  walked recursively, so a nested note behaves exactly like one at the root.

  NESTING. `subpath` works under projects/ and archive/ ONLY. A project ends, so its note and
  material archive as one unit — that is the whole motive. A resource is filed by topic and an
  area never ends, so both refuse.

  ENTRY NOTES. Every folder holding material carries a note named after it, at every level:
  projects/algebra-1/algebra-1.md,
  projects/algebra-1/algebra-1--chapter-1/algebra-1--chapter-1.md. Obsidian resolves
  [[wikilinks]] by NAME, so this is what keeps a link working after the folder moves to
  archive/. Create one with add_note(..., subpath=<the folder>, entry=True) — the filename
  comes from the folder, so the title is free to be a readable heading.

  NAMING A FILE IN A FOLDER. Pass structure as structure, never in the title. entry=True names
  the file after its folder; descriptor="worked-solutions" names one inside it, giving
  {{folder}}--{{descriptor}}.md. The `--` join is added AFTER slugification, which is why it
  survives — no title can produce a double dash, because _slugify collapses any run of
  non-alphanumerics to one hyphen. A name that fits neither shape is REFUSED before the write.

  NAMING A FLAT NOTE. With no subpath, `title` still becomes the kebab-case filename:
  "Vector Search" -> vector-search.md.

  UNIQUENESS. Note filenames must be unique across the whole vault — the pre-commit hook
  REFUSES a duplicate. entry/descriptor are how you satisfy it: they scope the name to its
  folder, so two projects can each have a chapter 1 without colliding.

  FENCES. Two, and they exclude different things. `no-embed` removes a region from the vector
  AND from keyword search — for content with no meaning to retrieve by, like ASCII art.
  `lexical-only` removes it from the vector but KEEPS it in keyword search — for reference data
  (IDs, phone numbers, contacts) and volatile checklists, since an identifier is a token rather
  than a meaning. A lexical-only region is also outside the content hash, so editing it
  re-indexes without re-embedding. One layer only: fences never nest, and the pre-commit hook
  refuses a malformed one.

  WHAT IS NOT A NOTE. Markdown that is material rather than a note takes `embed=False`
  (frontmatter `embed: false`): kept in the vault, never embedded, never searchable. A file
  that is not Markdown at all — a diagram, an image, data — goes in with `add_asset` and is
  never embedded either way. Embedding is the DEFAULT deliberately: a wrong inclusion shows up
  in a search result where it is obvious, a wrong exclusion is invisible.

  IMAGES. Reference an asset from a note with a relative markdown link,
  ![a tiling of the plane](tile-pattern.svg) — never ![[tile-pattern.svg]]. Both render in
  Obsidian; only the relative form renders on GitHub and resolves by path rather than by
  filename. Write real alt text: the filename is stripped from the embedding, the alt text is
  kept, so the alt text is what makes the picture findable.

  ORDER. list_vault (where does it belong?) -> search_second_brain (does it already exist?)
  -> get_note_template (the house style + the bar for what earns a note) -> add_note ->
  add_asset for any file beside it."""]
    return "\n".join(lines)


@mcp.tool(structured_output=False)
def get_note_template(variant: str = "note") -> str:
    """Return a note template — `variant`: "note" (default) or "not-a-note" (the `embed: false` opt-out).

    Read it before composing a note so a new note looks like the ones already here. These are
    the vault's live templates, which the brain's owner may have edited, so they are the
    authority on shape — not any convention you might assume.

    `variant` is one of:

    * `note` (default) — a durable, embedded PARA note. Carries this brain's bar for **what
      earns a note at all**; apply that gate before writing.
    * `not-a-note` — Markdown that lives *inside* a PARA root without being a note, via
      `embed: false` in its frontmatter: project scratch, a colocated README, a draft, a
      hand-maintained table. Never embedded, never cached, never returned by search.

    Reach for `not-a-note` when the material belongs **beside** a note rather than **as** one,
    so a project folder archives as one unit. But embedding is the default for a reason: an
    unmarked file turns up in a search result, where a wrong inclusion is obvious and one line
    fixes it, whereas wrongly excluding something makes it silently unfindable. When unsure,
    write a note.
    """
    path = TEMPLATES.get(variant)
    if path is None:
        raise ValueError(f"variant must be one of {sorted(TEMPLATES)}, got {variant!r}")
    if not path.exists():
        if variant == "not-a-note":
            return ("This brain has no vault/templates/not-a-note.md. Put `embed: false` on its "
                    "own line in the YAML frontmatter — that is the whole mechanism — and write "
                    "ordinary Markdown below it.")
        return ("This brain has no vault/templates/new-note.md. Use a short H1 title, a "
                "paragraph or two of durable content, and [[wikilinks]] to related notes.")
    return path.read_text(encoding="utf-8")


@mcp.tool(structured_output=False)
def add_glossary_term(term: str, definition: str, aliases: list[str] | None = None) -> str:
    """Define a NEW glossary term, link it across the vault, then commit and push. A write tool.

    The glossary is a **controlled vocabulary** — a short, curated set of exact terms the brain
    agrees to define once and reuse. **What earns a term:** a word or phrase whose *precise*
    meaning matters and recurs (a piece of jargon, a named method, an acronym), where a one-line
    canonical definition is worth pinning. NOT: a whole topic (that is a PARA note — use
    `add_note`), a passing mention, or anything you would not look up twice. A controlled
    vocabulary an assistant mints into freely stops being controlled — if in doubt, don't.
    Call `list_glossary_terms` first to see what exists and avoid a near-duplicate.

    `term` is the natural form ("ablation study"); it becomes the note title and its filename
    slug. `definition` is one atomic line. `aliases` are other surface forms that should resolve
    to this term in `lookup_glossary_term` **and** get auto-linked (e.g. ["ablations"]). Put
    acronyms and abbreviations in `aliases` too — `["DDL"]` for a term titled *Data Definition
    Language* — never in the title and never as a tag. The note lands with `tags: [glossary]`;
    topical tags (e.g. `sql`) are a deliberate hand-curation step in Obsidian, kept out of this
    write path so the controlled vocabulary is not minted into freely.

    On success this **links the term's first occurrence in every note that already mentions it**
    (the vault-wide "link on use" sweep) and commits the term note plus every note it linked, then
    pushes. That cascade is intended — it is how the brain wires a new term into what you have
    already written. It stages **only** the files it created or linked, so your in-progress work is
    never swept in. The glossary is deliberately **excluded from `search_second_brain`**, so a term
    is reachable only through the glossary tools, never semantic search. Refuses if the term or any
    alias already exists.
    """
    slug = glossary_new.slugify(term)
    if not slug:
        raise ValueError(f"term {term!r} has no usable characters for a name")
    path = GLOSSARY / f"{slug}.md"
    if path.resolve().parent != GLOSSARY.resolve():
        raise ValueError(f"refusing to write outside the glossary: {term!r}")

    # Refuse on a collision with the term's slug OR any alias — the glossary is a controlled
    # vocabulary, so a duplicate key is a vault bug, not a merge. (Server-side the index warns on
    # collision and picks first-writer; over MCP that warning is invisible, so refuse loudly.)
    by_key, _ = _glossary_index()
    for key in [slug, *[_normalize(a) for a in (aliases or [])]]:
        if key and key in by_key:
            raise ValueError(f"'{key}' already maps to {by_key[key]['path'].name} — "
                             "add_glossary_term defines NEW terms only; edit the existing note "
                             "to extend it")
    if path.exists():
        raise ValueError(f"glossary note already exists: {path.relative_to(BRAIN)}")

    # Non-blocking hygiene for the controlled vocabulary: an EXACT collision was refused above,
    # but a near-duplicate term (`ablations` when `ablation` exists) splits the glossary the same
    # way a near-miss tag splits the tag set. Surface close existing terms so the caller can
    # confirm this is genuinely new before it lands.
    term_hints: list[str] = []
    for surface in [term, *(aliases or [])]:
        for hit in _near_misses(_normalize(surface), by_key):
            if hit not in term_hints:
                term_hints.append(hit)

    # Build the note from the shared scaffold (single source of the term shape), then fill in the
    # definition line and declared aliases — so a term added over MCP is identical to one added by
    # glossary_new.py on the CLI. Substitute on the stable `Term ? …` marker, not the placeholder's
    # wording, so this does not silently ship the placeholder if the scaffold text ever drifts.
    text = glossary_new.scaffold(term)
    filled, n = re.subn(rf"(?m)^{re.escape(term)} \? .*$",
                        f"{term} ? {definition.strip()}", text)
    if n != 1:
        raise ValueError("could not place the definition — the glossary scaffold shape changed; "
                         "glossary_new.scaffold and add_glossary_term have drifted apart")
    text = filled
    if aliases:
        text = text.replace("aliases: []", "aliases: [" + ", ".join(aliases) + "]")
    path.write_text(text, encoding="utf-8")

    # The sweep IS the feature: link the new term's first occurrence in every PARA note. Collect
    # the exact files touched so we stage only those (never `git add -A`) — the term note plus each
    # linked note. Thanks to the wikilink-invariant embed view, a linked note's vector is unchanged,
    # so committing it does NOT re-embed it.
    one = [(slug, term), *[(slug, a) for a in (aliases or [])]]
    linked: list[str] = []
    for note in glossary_scan.para_notes():
        if glossary_scan.link_note_file(note, one):
            linked.append(str(note.relative_to(BRAIN)))
    touched = [str(path.relative_to(BRAIN)), *linked]

    try:
        _git("add", "--", *touched)
        _git("commit", "-m", f"glossary: add {term}", "--", *touched)
        _git("add", "--", *touched, check=False)  # re-sync real index after the partial commit (#28)
    except subprocess.CalledProcessError as exc:
        # Roll back the term note; leave already-linked notes (committed-or-not they're valid edits,
        # and unlinking them is a worse mess than a clean re-run, which is idempotent).
        path.unlink(missing_ok=True)
        raise ValueError(f"git commit failed, term not added: {_why(exc)}") from exc

    branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    pushed = _push(branch)

    link_report = (f"linked into {len(linked)} note(s)" if linked else
                   "no existing note mentioned it yet (nothing to link)")
    problems = [pushed] if pushed.startswith(("NOT PUSHED", "not pushed")) else []
    head = (f"PARTIAL SUCCESS — ACTION NEEDED (tell the user, do not just say 'saved'): "
            f"{' | '.join(problems)}\n" if problems else "")
    term_hint = ("\nTERM HINT: close to existing glossary term(s): " + ", ".join(term_hints)
                 + " — confirm this is not a duplicate" if term_hints else "")
    return (f"{head}defined {slug} in the glossary; {link_report}\n"
            f"committed to {branch}\n{pushed}\n"
            f"reachable via lookup_glossary_term (NOT search — the glossary is excluded by design)"
            f"{term_hint}")


# --- PDF ingestion (task #7) --------------------------------------------------------------
# Chat-baseline selection: list the source folders -> list the PDFs in one -> add_pdf(path, para).
# MCP *elicitation* (a client-rendered form) is a future enhancement — Claude Desktop's Chat
# surface does not implement it today (docs/pdf-ingestion.md §2), and chat selection works
# everywhere. Passage search is a SEPARATE tool from search_second_brain (notes), so the note
# search contract the CLI and skill depend on is untouched.

def _rel_source(source_file: str) -> str:
    """Normalize a PDF path to the brain-relative form stored in the chunk tables."""
    p = Path(source_file)
    if p.is_absolute():
        try:
            return p.resolve().relative_to(BRAIN.resolve()).as_posix()
        except ValueError:
            return source_file
    return source_file


def _under_inbox(path: Path) -> bool:
    """True if ``path`` is inside a configured source folder — the ingest security boundary."""
    p = path.resolve()
    for folder in _add_pdf.inbox_folders():
        f = folder.resolve()
        if p == f or f in p.parents:
            return True
    return False


@mcp.tool(structured_output=False)
def list_inbox_pdfs(folder: str = "") -> list[dict]:
    """List the configured PDF source folders, or the PDFs inside one (folder-first selection).

    Call with no ``folder`` to see the source folders (from the ``[pdf]`` config, priority order),
    then call again with one folder's ``path`` to list its PDFs (sorted + paginated per config).
    Pick a PDF's ``path`` and ingest it with ``add_pdf``. Empty if a folder holds no PDFs.

    Each source folder reports ``exists`` **and** ``readable``. A folder can exist yet be
    unreadable — macOS protects ``~/Downloads``, ``~/Desktop`` and ``~/Documents`` by default —
    and listing one raises rather than reporting it as empty, so "no PDFs here" always means
    what it says. Grant the app hosting this server file access, or use a folder outside the
    protected set (the brain's own ``vault/pdf-inbox``).
    """
    if not folder:
        _add_pdf.ensure_brain_inboxes()  # git cannot carry the brain's own inbox (#74)
        return [{"folder": str(f), "exists": f.is_dir(),
                 "readable": _add_pdf.folder_readable(f)} for f in _add_pdf.inbox_folders()]
    try:
        pdfs = _add_pdf.list_pdfs(folder)
    except PermissionError as exc:
        raise ValueError(
            f"cannot read {folder}: permission denied. The folder exists but its contents are "
            f"not listable, so this is NOT an empty folder — do not report it as one. On macOS, "
            f"Downloads/Desktop/Documents are protected by default: grant file access to the app "
            f"hosting this server, or use a source folder outside the protected set."
        ) from exc
    return [{"filename": p.name, "path": str(p)} for p in pdfs]


@mcp.tool(structured_output=False)
def add_pdf(pdf_path: str, para_root: str, subpath: str = "") -> str:
    """Ingest a PDF — `subpath` nests it beside a note; chunks, embeds and indexes its passages.

    ``pdf_path`` must be a file inside one of the configured source folders (see
    ``list_inbox_pdfs``); ``para_root`` is one of projects/areas/resources/archive. On success the
    PDF's passages become searchable via ``search_pdf_passages``. Needs the optional pypdf
    dependency (``pip install -r requirements-pdf.txt``). Does **not** commit or push — the PDF and
    its index are git-ignored.

    ``subpath`` (optional) nests the PDF under the PARA root, lowercase kebab-case, e.g.
    ``algebra/chapter-1`` -> ``vault/projects/algebra/chapter-1/``. Allowed under projects/ and
    archive/ only. Use it to put a PDF beside the note it belongs to — a project's paperwork
    trail living with its project note, so the folder archives as one unit.
    """
    p = Path(pdf_path)
    if not p.is_absolute():
        p = BRAIN / pdf_path
    if not _under_inbox(p):
        raise ValueError(f"refusing to ingest a file outside the configured source folders: "
                         f"{pdf_path} (call list_inbox_pdfs to see them)")
    try:
        _safe_subpath(para_root, subpath)   # one rule for where nesting is allowed
        s = _add_pdf.add_pdf(p, para_root, subpath=subpath)
    except SystemExit as exc:  # pypdf missing surfaces as SystemExit; make it a normal tool error
        raise ValueError(str(exc)) from exc
    return (f"ingested {s['source_file']} — {s['pages']} page(s), {s['chunks']} chunk(s) now "
            f"searchable ({'moved' if s['moved'] else 'copied'}). Not committed (PDFs are git-ignored).")


@mcp.tool(structured_output=False)
def search_pdf_passages(query: str, k: int = 5, source_file: str = "") -> list[dict]:
    """Search ingested PDFs and return the best passages — which document, page, and a snippet.

    Complements ``search_second_brain`` (which searches notes): this returns *passages* from PDFs,
    each with the PDF's **absolute** path, its ``chunk_id`` and ``page``, a ``snippet``, and a
    ``score``. Pass ``source_file`` (a PDF path from a hit) to search WITHIN one document ("where in
    this PDF is X"). Read a passage in full with ``get_pdf_passage``. Empty if no PDFs are ingested.
    """
    hits = _pdf_search.search_pdf(query, k, source_file=_rel_source(source_file) or None)
    return [{"source_file": str(BRAIN / h.source_file), "chunk_id": h.chunk_id, "page": h.page,
             "snippet": h.snippet, "score": round(h.score, 4)} for h in hits]


@mcp.tool(structured_output=False)
def get_pdf_passage(source_file: str, chunk_id: int) -> str:
    """Return the FULL text of one PDF passage, by ``source_file`` + ``chunk_id`` from a search hit."""
    passage = _pdf_search.get_passage(_rel_source(source_file), chunk_id)
    if passage is None:
        return f"No passage {chunk_id} in {source_file}."
    return (f"[{passage['source_file']} p.{passage['page']} chunk {passage['chunk_id']}]\n\n"
            f"{passage['text']}")


# --- interactive ingest via elicitation (task #7 follow-up, docs/pdf-elicitation.md) -------
# A guided picker for clients that implement MCP elicitation (the Claude Code CLI). On a client
# that does not (Claude Desktop chat today), the elicit calls error/cancel and this falls back to
# the chat-baseline tools — same emitted tool, richer where the client allows it.

_CHAT_FLOW_HINT = (
    "Use the chat flow instead: call list_inbox_pdfs to see the source folders, "
    "list_inbox_pdfs(<folder>) for its PDFs, then add_pdf(<path>, <para_root>)."
)


def _client_desc(ctx: Context) -> str:
    """``name vX`` for the connected client, or ``unknown client`` (task #40).

    Named in every diagnostic: the whole point is to learn *which* surface we were talking to
    when a guided pass falls back, which is the evidence the 2026-07-20 investigation lacked.
    """
    try:
        info = ctx.session.client_params.clientInfo
        return f"{info.name} v{info.version}"
    except Exception:  # noqa: BLE001 — diagnostics must never be the thing that breaks
        return "unknown client"


def _supports_elicitation(ctx: Context) -> bool | None:
    """Did the client *declare* elicitation at initialize? ``None`` if we cannot tell (task #40).

    This is the question the old code guessed at. It must be asked **before** eliciting, because
    the wire cannot answer it afterwards: a client without the capability returns a synthetic
    ``{"action": "cancel"}`` that is byte-identical to a human pressing Escape (see
    docs/pdf-elicitation.md). Capability is declared once at initialize, so ask there instead.
    """
    try:
        return ctx.session.client_params.capabilities.elicitation is not None
    except Exception:  # noqa: BLE001
        return None


async def _elicit_choice(ctx: Context, message: str, field: str, choices: list[str]):
    """Ask the client to pick one of ``choices``; returns ``(ok, value, why)``.

    Elicitation allows **primitive** fields only, so a choice is a string field with an ``enum``.
    The options are runtime values, so the one-field schema is built per call.

    ``why`` distinguishes the ways this can fail, which the caller reports verbatim. The old
    version collapsed all of them into one outcome and then asserted the client lacked
    elicitation — a diagnosis it had no basis for, and simply wrong whenever a user cancelled
    on a client that supports it. The four outcomes are now distinct: ``unsupported`` (the
    client never declared the capability), ``cancel``/``decline`` (it did, and the answer was
    no), and ``error: …`` (the request itself failed, with the reason attached).
    """
    from pydantic import Field, create_model

    if _supports_elicitation(ctx) is False:
        return False, None, "unsupported"

    # A ``str`` field with an ``enum`` in json_schema_extra — NOT ``Literal[...]``. The MCP SDK's
    # elicitation validator accepts only str/int/float/bool (and list[str]) annotations and rejects
    # a ``Literal`` before anything reaches the wire, so the enum must ride on a plain ``str``.
    schema = create_model(
        "Selection", **{field: (str, Field(..., json_schema_extra={"enum": list(choices)}))}
    )
    try:
        result = await ctx.elicit(message=message, schema=schema)
    except Exception as exc:  # noqa: BLE001 — degrade, but say what happened
        return False, None, f"error: {type(exc).__name__}: {exc}"
    action = getattr(result, "action", None)
    if action != "accept":
        return False, None, str(action or "no-action")
    if result.data is None:
        return False, None, "accepted but returned no data"
    return True, getattr(result.data, field), "accept"


def _guided_fallback(ctx: Context, step: str, why: str) -> str:
    """Explain *why* the guided pass stopped, naming the client (task #40).

    Never claims "your client does not support elicitation" unless the client actually failed to
    declare the capability — the old message asserted that unconditionally, so a user who simply
    pressed Escape was told their client lacked a feature it has.
    """
    client = _client_desc(ctx)
    if why == "unsupported":
        head = (f"{client} did not declare MCP elicitation support, so the interactive picker "
                f"cannot render.")
    elif why in ("cancel", "decline"):
        head = (f"Selection {why}led at the '{step}' step. NOTE: {client} *does* support "
                f"elicitation — if you did not cancel this yourself, the client sent a synthetic "
                f"cancel, which is indistinguishable on the wire from a real one.")
    elif why.startswith("error:"):
        head = f"The elicitation request to {client} failed at the '{step}' step — {why[7:]}."
    else:
        head = f"Elicitation at the '{step}' step returned '{why}' from {client}."
    return f"{head} {_CHAT_FLOW_HINT}"


@mcp.tool(structured_output=False)
async def add_pdf_guided(ctx: Context) -> str:
    """Ingest a PDF by picking it interactively: source folder → PDF → PARA destination.

    A guided alternative to the list/add chat flow, using MCP elicitation (client-rendered forms).
    Works where elicitation is supported (e.g. the Claude Code CLI); on a client that does not
    support it (Claude Desktop chat today) it falls back to instructing the `list_inbox_pdfs` /
    `add_pdf` flow. Needs the optional pypdf dependency. Does not commit or push.
    """
    # Only offer folders we can actually read — a denied folder would otherwise be picked and
    # then present as "No PDFs in <folder>", sending the user to look for a file that is there.
    _add_pdf.ensure_brain_inboxes()  # git cannot carry the brain's own inbox (#74)
    present = [f for f in _add_pdf.inbox_folders() if f.is_dir()]
    folders = [str(f) for f in present if _add_pdf.folder_readable(f)]
    denied = [str(f) for f in present if not _add_pdf.folder_readable(f)]
    if not folders:
        tail = (f" {len(denied)} folder(s) exist but cannot be read (permission denied): "
                f"{', '.join(denied)}." if denied else "")
        return ("No configured source folder is available. Set [pdf].inbox_dirs in "
                f"config/features.toml, then try again.{tail}")
    ok, folder, why = await _elicit_choice(ctx, "Which source folder?", "folder", folders)
    if not ok:
        return _guided_fallback(ctx, "source folder", why)

    try:
        pdfs = [p.name for p in _add_pdf.list_pdfs(folder)]
    except PermissionError:
        return (f"Cannot read {folder} — permission denied. This is not an empty folder; grant "
                f"file access to the app hosting this server, or pick another source folder.")
    if not pdfs:
        return f"No PDFs in {folder}."
    ok, filename, why = await _elicit_choice(ctx, f"Which PDF in {folder}?", "pdf", pdfs)
    if not ok:
        return _guided_fallback(ctx, "PDF", why)

    ok, para, why = await _elicit_choice(ctx, "Into which PARA folder?", "para_root",
                                         list(_add_pdf.PARA_ROOTS))
    if not ok:
        return _guided_fallback(ctx, "PARA destination", why)

    try:
        s = _add_pdf.add_pdf(Path(folder) / filename, para)
    except SystemExit as exc:  # pypdf missing surfaces as SystemExit; make it a normal tool error
        raise ValueError(str(exc)) from exc
    return (f"ingested {s['source_file']} — {s['pages']} page(s), {s['chunks']} chunk(s) now "
            f"searchable. Not committed (PDFs are git-ignored).")


def main() -> int:
    # The cache is derived — rebuild it from the vault's sidecars if it's missing, so
    # a freshly-installed brain answers the first query (same policy as the skill).
    # Redirect hydrate's progress to stderr: on stdio, stdout is the JSON-RPC channel
    # and any stray bytes there would corrupt the protocol handshake.
    if not DB_PATH.exists():
        with contextlib.redirect_stdout(sys.stderr):
            hydrate_cache.main()
    # Git cannot carry the brain's own PDF inbox (an empty folder; its PDFs are ignored), so a
    # clone or an upgraded brain lacks it. Create it before a client asks for it (task #74).
    _add_pdf.ensure_brain_inboxes()
    mcp.run()  # stdio transport by default
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
