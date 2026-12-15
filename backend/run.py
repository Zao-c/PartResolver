# -*- coding: utf-8 -*-
"""Repository CLI launcher with guarded audit-file output."""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for candidate in (HERE, HERE.parent):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))


from partresolver import cli  # noqa: E402

# The only place --json-out may write. Everything else is refused.
DEFAULT_OUTPUT_ROOT = HERE.parent / "experiments" / "maintenance_agent" / "output"

# Paths that must never be written even if they sit inside the output root.
PROTECTED = (
    "experiments/w3_document_versioning/data",
    "experiments/d_003/artifacts",
    "experiments/eval_004",
    "experiments/eval_005",
    "data/private",
    "A1-EM.pdf",
    "A1-SPC.pdf",
)


class OutputRefused(RuntimeError):
    pass


def _repo_root() -> Path:
    return HERE.parent


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _reserved_names() -> set:
    return {"w3_versions.sqlite", "d003_joint.sqlite", "eval005_freeze.json",
            "A1-EM.pdf", "A1-SPC.pdf"}


def resolve_output(out, root=None, overwrite=False) -> Path:
    """Turn a requested path into a safe absolute target, or refuse.

    The audit root is fixed by configuration: a caller-supplied root is refused.
    Resolution happens BEFORE the checks so ../.. cannot escape.
    """
    if root is not None:
        raise OutputRefused(
            "--out-root is not accepted: the audit root is fixed by configuration "
            "(%s)" % DEFAULT_OUTPUT_ROOT)
    base = Path(DEFAULT_OUTPUT_ROOT).resolve()
    target = Path(out)
    resolved = (target if target.is_absolute() else (base / target)).resolve()

    if not _is_within(resolved, base):
        raise OutputRefused(
            "--json-out target escapes the output root: %s (root=%s)" % (resolved, base)
        )

    repo = _repo_root().resolve()
    for rel in PROTECTED:
        guarded = (repo / rel).resolve()
        if resolved == guarded or _is_within(resolved, guarded):
            raise OutputRefused("--json-out target is a protected asset: %s" % resolved)

    if resolved.name in _reserved_names():
        raise OutputRefused("reserved audit file name: %s" % resolved.name)
    if resolved.suffix.lower() not in (".json", ".txt", ".log"):
        raise OutputRefused("refusing non-audit output extension: %s" % resolved.suffix)
    if resolved.exists() and not overwrite:
        raise OutputRefused(
            "refusing to overwrite existing file: %s (pass --overwrite to allow)" % resolved
        )
    return resolved


def write_audit(target: Path, text: str, overwrite: bool = False) -> int:
    """Write the audit file, refusing to clobber anything that appeared meanwhile.

    R01-B (round 3): the old code checked existence, then called write_text. A
    file created between those two steps was silently overwritten. Exclusive
    creation ("x") makes the filesystem the arbiter, not a prior check.
    Returns the number of bytes written; raises OutputRefused on collision.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    if overwrite:
        target.write_bytes(data)
        return len(data)
    try:
        with open(str(target), "xb") as handle:
            handle.write(data)
    except FileExistsError:
        raise OutputRefused(
            "conflict: %s appeared while the command was running; its content is "
            "preserved (pass --overwrite to replace)" % target)
    return len(data)

def _strip_json_out(argv):
    """Allow --json-out PATH: tee stdout to a file without shell redirection."""
    out = None
    overwrite = False
    root = None
    rest = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--json-out":
            if i + 1 >= len(argv):
                raise SystemExit("--json-out needs a path")
            out = argv[i + 1]
            i += 2
            continue
        if arg == "--overwrite":
            overwrite = True
            i += 1
            continue
        if arg == "--out-root":
            if i + 1 >= len(argv):
                raise SystemExit("--out-root needs a path")
            root = argv[i + 1]
            i += 2
            continue
        rest.append(arg)
        i += 1
    return out, overwrite, root, rest


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    out, overwrite, root, rest = _strip_json_out(argv)
    if out is None:
        return cli.main(rest)

    # Refuse BEFORE running the command: no point computing output we cannot store.
    try:
        target = resolve_output(out, root, overwrite)
    except OutputRefused as exc:
        print("refused: %s" % exc, file=sys.stderr)
        return 2

    import io
    buffer = io.StringIO()
    stdout = sys.stdout
    sys.stdout = buffer
    try:
        code = cli.main(rest)
    finally:
        sys.stdout = stdout
    text = buffer.getvalue()
    try:
        written = write_audit(target, text, overwrite)
    except OutputRefused as exc:
        # The command already ran; the data is lost on purpose rather than
        # destroying a file we do not own.
        print("refused: %s" % exc, file=sys.stderr)
        return 3
    print("wrote %s (%d bytes)" % (target, written))
    return code


if __name__ == "__main__":
    raise SystemExit(main())