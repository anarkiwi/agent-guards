"""Compare Gateburner precision findings per Python file across Git revisions."""

from collections import Counter


def check(path, before, after, *parents):
    """Allow inherited findings up to the largest count in any one parent."""
    try:
        from gateburner import policy  # pylint: disable=import-outside-toplevel

        analyze = policy.precision_violations
    except (ImportError, AttributeError) as exc:
        return [f"{path}: precision check unavailable ({exc}). Rebuild the agent image."]

    try:
        current = list(analyze(after, str(path)))
    except SyntaxError as exc:
        return [f"{path}:{exc.lineno}: precision check cannot parse source: {exc.msg}"]
    if not current:
        return []
    inherited = Counter()
    for source in (before, *parents):
        try:
            inherited |= Counter(item.fingerprint for item in analyze(source, str(path)))
        except SyntaxError:
            continue
    errors = []
    for item in current:
        if inherited[item.fingerprint]:
            inherited[item.fingerprint] -= 1
        else:
            errors.append(
                f"{path}:{item.line}: precision check: {item.kind} ({item.operation}). "
                "Specify a narrow dtype at the source or transfer, e.g. float32 or complex64."
            )
    return errors


def verify(changes, blobs):
    """Fail a push with diagnostics from the exact outgoing objects."""
    errors = [
        error
        for path, old, new in changes
        if path.suffix == ".py"
        for error in check(path, blobs[old] if old else b"", blobs[new])
    ]
    if errors:
        raise ValueError("\n".join(errors))
