#!/usr/bin/python3
"""PreToolUse guard denying git commits whose content fails a required formatter.
Checks the bytes the commit would record -- index, worktree or pathspec -- with the
formatter version CI runs, so a style failure surfaces here rather than in CI;
pre_commit.py runs the same check."""

import collections
import functools
import subprocess
import sys
from pathlib import Path

import ci_versions
import commits
import rust_format

Formatter = collections.namedtuple("Formatter", "name argv trailer fix per_path", defaults=(True,))

BLACK = Formatter(
    "black",
    ("black", "--check", "--quiet", "--stdin-filename"),
    ("-",),
    "black",
)
CLANG_FORMAT = Formatter(
    "clang-format",
    (
        "clang-format",
        "--dry-run",
        "-Werror",
        "--style=file",
        "--fallback-style=LLVM",
        "--assume-filename",
    ),
    (),
    "clang-format -i",
)

RUSTFMT = Formatter("rustfmt", ("rustfmt", "--emit", "stdout"), (), "rustfmt")

PY_SUFFIXES = "py pyi".split()
CXX_SUFFIXES = "c cc cpp cxx c++ cu h hh hpp hxx h++ cuh ipp inl".split()
FORMATTERS = {s: BLACK for s in PY_SUFFIXES} | {s: CLANG_FORMAT for s in CXX_SUFFIXES}

FORMATTERS["rs"] = RUSTFMT

DIRECTIVE = (
    "Blocked: this commit would record unformatted files. Per directive, Python must "
    "pass black, C/C++ must pass clang-format (LLVM style), and Rust must pass rustfmt. "
    "Format the files, restage them, then commit."
)


def formatter_for(path):
    suffix = path.rsplit(".", 1)
    return FORMATTERS.get(suffix[1].lower()) if len(suffix) == 2 else None


def check(repo, formatter, path, content):
    """Return a complaint for content that the formatter would rewrite, else None."""
    argv = list(formatter.argv)
    if formatter.name == "rustfmt":
        directory = (Path(repo) / path).parent
        if directory.is_dir():
            repo = directory
    else:
        argv.extend((path, *formatter.trailer))
    try:
        proc = subprocess.run(argv, input=content, cwd=repo, capture_output=True, check=False)
    except OSError:
        return f"{formatter.name} is not installed -- install it, do not skip the check"
    if proc.returncode == 0:
        if formatter.name == "rustfmt" and proc.stdout != content:
            return "rustfmt would reformat it"
        return None
    detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
    return detail[0] if detail else f"{formatter.name} would reformat it"


def violations(repo, contents):
    """Return [(path, formatter, complaint)] for every file failing its formatter."""
    found = []
    for path, content in sorted(contents.items()):
        formatter = formatter_for(path)
        if formatter is RUSTFMT:
            try:
                edition = rust_format.edition(repo, path)
            except (OSError, KeyError, ValueError, TypeError) as error:
                found.append((path, formatter, f"cannot resolve Cargo edition: {error}"))
                continue
            if edition is not None and (not isinstance(edition, str) or not edition.isdecimal()):
                found.append((path, formatter, "invalid Cargo edition"))
                continue
            if edition:
                formatter = formatter._replace(
                    argv=formatter.argv + ("--edition", edition),
                    fix=f"rustfmt --edition {edition}",
                )
        stale = formatter.name in ci_versions.TOOLS and ci_versions.mismatch(
            repo, path, formatter.name
        )
        if stale:
            found.append((path, formatter._replace(fix=stale.fix, per_path=False), stale.complaint))
            continue
        complaint = check(repo, formatter, path, content)
        if complaint is not None:
            found.append((path, formatter, complaint))
    return found


def reason(found):
    """Name each failure and the command that fixes them all."""
    detail = "; ".join(f"{path}: {complaint}" for path, _, complaint in found)
    fixes = collections.defaultdict(list)
    for path, formatter, _ in found:
        fixes[formatter.per_path, formatter.fix].append(path)
    commands = " && ".join(
        f"{fix} {' '.join(paths)}" if per_path else fix
        for (per_path, fix), paths in sorted(fixes.items(), key=lambda item: item[0][0])
    )
    return f"{DIRECTIVE}\nFailures: {detail}\nFix: {commands}"


def formattable(path):
    return formatter_for(path) is not None


def verdict(repo, contents):
    """Return the deny reason for {path: bytes} about to be committed in repo, else None."""
    return commits.judge(contents, formattable, functools.partial(violations, repo), reason)


def main():
    return commits.deny_commits(formattable, verdict)


if __name__ == "__main__":
    sys.exit(main())
