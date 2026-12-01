#!/usr/bin/env python3
"""Pre-commit helper: (re)generate ``.embed.json`` sidecars for staged notes.

For every staged Markdown note under the vault's PARA roots, compute its
embedding and write the **derived** sidecar ``<dir>/.<stem>.embed.json``, keeping
the machine-readable vectors in lockstep with the human-authored Markdown.

Vault sidecars are **derived and git-ignored** — this hook refreshes them locally
so the cache can be rebuilt; it does **not** commit them. (Only the deterministic
``tests/fixtures/vault`` sidecars are committed — see tests/README.md.)
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from embedder import backend_id, embed, is_deterministic  # noqa: E402
from note_selection import notes_for_commit  # noqa: E402
from note_view import (  # noqa: E402
    EMBED_TOKEN_BUDGET,
    canonical_body, content_hash, embed_excluded, estimate_tokens, fence_errors,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
VAULT_DIR = "vault"
PARA_ROOTS = ("projects", "areas", "resources", "archive")


def sidecar_path(note: str) -> Path:
    p = Path(note)
    return REPO_ROOT / p.parent / f".{p.stem}.embed.json"


def sidecar_bytes(note: str) -> str:
    """Render a note's sidecar JSON exactly as written to disk.

    ``type`` stamps the embedder that produced the vector (so mixing is
    detectable). ``embedded_at`` is added only for **non-deterministic** backends
    — deterministic (``test``) sidecars stay byte-stable so the committed fixtures
    and the self-test byte-diff cleanly.

    The embedder sees the note's **canonical substance view** (body only, no
    frontmatter — see note_view.py), so metadata never enters the vector.
    """
    text = (REPO_ROOT / note).read_text(encoding="utf-8")
    payload = {"source_file": note, "type": backend_id(),
               "content_hash": content_hash(text),
               "vector": embed(canonical_body(text), task="document")}
    if not is_deterministic():
        payload["embedded_at"] = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    return json.dumps(payload, indent=2) + "\n"


def write_sidecar(note: str, force: bool = False) -> tuple[Path, bool]:
    """Write ``note``'s ``.embed.json`` sidecar; return ``(path, wrote)``.

    No-op gate: if a sidecar already exists whose ``content_hash`` matches the note's
    current substance **and** was produced by the active backend, the vector cannot have
    changed, so skip the re-embed (with Ollama, re-embedding unchanged text would only
    churn the sidecar with fresh floating-point noise). This is also what stops an
    auto-linker's ``related_auto:`` frontmatter edit from triggering a re-embed — the body
    is unchanged, so the hash is unchanged. ``force`` bypasses the gate; ``doctor
    --repair`` uses it to rewrite even a hash-matching but corrupt sidecar.
    """
    dest = sidecar_path(note)
    if not force and dest.exists():
        try:
            prev = json.loads(dest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            prev = {}
        text = (REPO_ROOT / note).read_text(encoding="utf-8")
        if prev.get("type") == backend_id() and prev.get("content_hash") == content_hash(text):
            return dest, False
    dest.write_text(sidecar_bytes(note), encoding="utf-8")
    return dest, True


def warn_embed_input(note: str) -> None:
    """Print (never raise) anything wrong with what ``note`` is about to embed as.

    Both warnings describe the *canonical view*, not the file, because that is what the
    model sees — and both are advisory: the commit proceeds either way, since a note the
    hook refuses is a note the user cannot save.

    - **Malformed fence** — a block that never closes excludes nothing, and a nested one has
      no defined meaning, so the region the human fenced off is embedded anyway. Silent
      without this: the note commits and searches fine, just polluted.
    - **Over the token budget** — the note is close enough to the embedder's context that
      the embed may fail outright. Said *here* rather than left to the backend's
      ``input length exceeds the context length`` error, because this message can name
      the fix.
    """
    text = (REPO_ROOT / note).read_text(encoding="utf-8")
    # One validator for both fences, shared with scripts/check_fences.py — the hook and the
    # scanner disagreeing about what "valid" means is its own small version of this feature's
    # central risk.
    for problem in fence_errors(text):
        print(f"  ⚠️  {note}: {problem}")
    tokens = estimate_tokens(canonical_body(text))
    if tokens > EMBED_TOKEN_BUDGET:
        print(f"  ⚠️  {note}: ~{tokens} tokens of embed input (budget {EMBED_TOKEN_BUDGET}) — "
              f"the embed may fail. Fence decorative regions (diagrams, ASCII art, wide "
              f"tables) in a no-embed block, reference data (IDs, contacts, checklists) in a "
              f"lexical-only block, or split the note.")


def drop_sidecar(note: str) -> bool:
    """Remove ``note``'s sidecar if it has one; return whether anything was deleted.

    Adding ``embed: false`` to a file that was **already embedded** must retract the vector,
    not merely stop refreshing it. Left in place, the stale sidecar keeps being hydrated into
    the cache, so the file goes on answering searches while its frontmatter says it is not a
    note — the exclusion would appear to work and silently not.
    """
    dest = sidecar_path(note)
    if not dest.exists():
        return False
    dest.unlink()
    return True


def prune_orphan_sidecars() -> list[str]:
    """Delete sidecars under the PARA roots whose note is gone. Returns what was removed.

    A sidecar lives *beside* its note and is git-ignored, so moving a note takes the ``.md``
    and leaves the vector behind at the old path (task #47). Left there, the next
    ``hydrate_cache`` — which rebuilds from sidecars, not from the vault — inserts a row for
    a file that no longer exists, and search starts answering with a dead path.

    On a **plaintext** brain ``update_cache.delete()`` already unlinks it as part of dropping
    the old row. On an **encrypted** one it never runs: the commit contains an opaque blob,
    not a PARA note, so nothing on the post-commit side ever sees the old path. This sweep is
    what makes the two modes agree, and it is cheap — a stat walk of the vault, the same one
    ``doctor`` already does on every scan.

    An orphan under a PARA root is always garbage: the sidecar is derived, so there is no
    case where keeping one without its source is correct.

    **Two kinds of sidecar share this name pattern, with two different sources.** A note's
    sidecar ``.<stem>.embed.json`` belongs to ``<stem>.md``. A chunked source's sidecar (a
    PDF, task #7) is named for the *full* filename, ``.<name>.pdf.embed.json``, and belongs
    to ``<name>.pdf`` — there is no ``<name>.pdf.md``. Mapping every sidecar to a note made
    every PDF sidecar look orphaned, so every commit deleted them all (task #75). The search
    rows survived, which hid it until a ``hydrate_cache`` rebuilt the cache without any PDF.
    The kind is read from the payload (a ``chunks`` list), the same test ``doctor`` and
    ``hydrate_cache`` use, and only for a sidecar whose note is missing, so the common case
    stays a stat walk.
    """
    removed: list[str] = []
    for root in PARA_ROOTS:
        base = REPO_ROOT / "vault" / root
        if not base.is_dir():
            continue
        for side in base.rglob(".*.embed.json"):
            name = side.name[1:-len(".embed.json")]
            if (side.parent / f"{name}.md").exists():
                continue
            if _is_chunked(side) and (side.parent / name).exists():
                continue  # a PDF sidecar whose PDF is still here
            side.unlink()
            removed.append(side.relative_to(REPO_ROOT).as_posix())
    return sorted(removed)


def _is_chunked(side: Path) -> bool:
    """Is this a chunked-source (PDF) sidecar? An unreadable file counts as a note sidecar,
    as in ``doctor``: it cannot be loaded either way, and ``doctor`` reports it."""
    try:
        return "chunks" in json.loads(side.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False


def main() -> int:
    # Vault sidecars are derived + git-ignored: refresh them locally, never commit.
    # The note list comes from note_selection, NOT from `git diff --cached`: with
    # encryption on the vault is git-ignored, so asking git what is staged returns
    # nothing and every note silently stops being embedded.
    for note in notes_for_commit():
        if embed_excluded((REPO_ROOT / note).read_text(encoding="utf-8")):
            if drop_sidecar(note):
                print(f"  embed: false -> {note} (excluded; stale sidecar removed)")
            else:
                print(f"  embed: false -> {note} (excluded, not a note)")
            continue
        warn_embed_input(note)
        dest, wrote = write_sidecar(note)
        if wrote:
            print(f"  embed: {note} -> {dest.relative_to(REPO_ROOT)} (derived, not committed)")
        else:
            print(f"  skip (substance unchanged): {note}")

    # Last, so a note that moved has already been re-embedded at its new path and only the
    # genuinely abandoned vector is left to collect.
    for orphan in prune_orphan_sidecars():
        print(f"  prune: {orphan} (its source is gone)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
