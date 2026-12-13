# -*- coding: utf-8 -*-
"""Launcher that works from any CWD and on either interpreter.

R01-B (round 3): the pre-check race. A file that appears BETWEEN the check and
the write used to be overwritten. The write is now an exclusive create, so a
collision is detected by the filesystem, not by a TOCTOU check.

N-1 (round 3): src/partresolver and this app package share a name. A plain
"from partresolver import cli" picks up whichever is already in sys.modules.
The package is loaded by path into a private name so a preloaded src package
cannot shadow it.
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for candidate in (HERE, HERE.parent):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))


def _load_cli():
    """Import partresolver.cli from THIS app directory, by path, under a unique name.

    Plain "import partresolver" resolves through sys.modules first, so a process
    that already imported src/partresolver gets that module instead (N-1).
    """
    import importlib.util

    existing = sys.modules.get("partresolver")
    if existing is not None and Path(getattr(existing, "__file__", "") or ".").resolve().parent == HERE:
        from partresolver import cli
        return cli

    pkg_dir = HERE / "partresolver"
    spec = importlib.util.spec_from_file_location(
        "_pr_app_partresolver", pkg_dir / "__init__.py",
        submodule_search_locations=[str(pkg_dir)])
    module = importlib.util.module_from_spec(spec)
    sys.modules["_pr_app_partresolver"] = module
    spec.loader.exec_module(module)
    # __init__ does not import submodules; load cli explicitly under the same
    # private namespace so its relative imports resolve to this package.
    cli_spec = importlib.util.spec_from_file_location(
        "_pr_app_partresolver.cli", pkg_dir / "cli.py")
    cli_module = importlib.util.module_from_spec(cli_spec)
    sys.modules["_pr_app_partresolver.cli"] = cli_module
    cli_spec.loader.exec_module(cli_module)
    return cli_module


cli = _load_cli()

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