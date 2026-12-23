"""FIFO integration reservations shared by waiters and outgoing push checks."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import tempfile
import time
import uuid

import commits
import waiters


def directory():
    shared = os.environ.get("AGENT_MERGE_DIR")
    if shared:
        return Path(shared)
    common = commits.git(".", "rev-parse", "--git-common-dir", text=True)
    if common:
        return Path(common.strip()) / "agent-guards" / "merge"
    return Path(os.environ.get("XDG_RUNTIME_DIR") or Path.home() / ".cache") / "agent-merge"


def queue_path(repo):
    return directory() / (repo.lower().replace("/", "@") + ".json")


def live(tickets):
    now = time.time()
    return [dict(item) for item in tickets if item["expires"] > now]


@contextmanager
def transaction(repo):
    """Serialize ticket changes and publish the queue with an atomic rename."""
    path = queue_path(repo)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        tickets = live(original)
        yield tickets
        if tickets != original:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                tmp.write(json.dumps(tickets).encode())
            os.replace(tmp.name, path)


def reservations(repo):
    owners = {}
    path = queue_path(repo)
    if not path.exists():
        return []
    tickets = live(json.loads(path.read_text(encoding="utf-8")))
    for ticket in tickets:
        base = ticket["base"]
        if base in owners:
            owners[base]["waiting"][ticket["branch"]] = ticket["number"]
        else:
            owners[base] = dict(ticket, waiting={})
    return list(owners.values())


class Turn:
    """A live waiter owns its ticket until release or an explicit rebase handoff."""

    def __init__(self, repo, number):
        self.repo = repo
        self.number = int(number)
        self.token = uuid.uuid4().hex
        self.active = False
        self.owner = None
        self.wait_seconds = 0

    def update(self, pull, eligible):
        """Renew an existing ticket or enqueue a PR ready for integration."""
        base = pull["base"]["ref"]
        with transaction(self.repo) as tickets:
            ticket = next((t for t in tickets if t["number"] == self.number), None)
            if ticket and ticket["token"] not in (None, self.token):
                raise ValueError(f"another merge waiter holds PR #{self.number}")
            if ticket and ticket["base"] != base:
                tickets.remove(ticket)
                ticket = None
            if not ticket:
                if not eligible:
                    return None
                ticket = {"number": self.number, "base": base, "since": time.time()}
                tickets.append(ticket)
            self.active = True
            ticket.update(
                token=self.token,
                expires=time.time() + waiters.QUEUE_LIMIT,
                branch=pull["head"]["ref"],
                head=pull["head"]["sha"],
                base_sha=pull["base"].get("sha"),
            )
            owner = next(t["number"] for t in tickets if t["base"] == base)
            if owner == self.number:
                ticket.setdefault("acquired", time.time())
                self.wait_seconds = max(0, ticket["acquired"] - ticket["since"])
            self.owner = owner
            return owner

    def finish(self, handoff=False):
        if self.active:
            with transaction(self.repo) as tickets:
                for ticket in tickets:
                    if ticket["token"] == self.token:
                        if handoff:
                            ticket["token"] = None
                        else:
                            tickets.remove(ticket)
                        break
