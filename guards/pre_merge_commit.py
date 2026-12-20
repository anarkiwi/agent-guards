#!/usr/bin/python3
"""git pre-merge-commit hook: the pre-commit checks for a merge git commits by itself,
on the files the merge result changes from every merged parent; then runs the repo's
own pre-merge-commit hook."""

import sys

import pre_commit

HOOK = "pre-merge-commit"


def main(argv=None):
    return pre_commit.main(argv, HOOK)


if __name__ == "__main__":
    sys.exit(main())
