"""Stop-hook gate: reasons the hub may not end its turn yet (arm the watch, stalled item, unfounded question, unverified verdict)."""

from __future__ import annotations

import os
import re
import time

from . import (
    claims,
    compat,
    gatectl,
    lessons,
    logwatch,
    mergestate,
    playbooks,
    priority,
    replies,
    reportcheck,
    routed,
    slow,
    store,
)
from .orders import PR_REF, Orders
from .status import work_load

VERDICT = re.compile(r"(?i)\b(approved?|changes requested|request_changes|verdict|review(\s+(of|on|for)\s+\S+)?\s+(is\s+)?(done|complete|finished|landed))\b")
_V = r"(?:verdict|review|approval)"
AWAITING = re.compile(
    rf"(?i)\b(?:wait(?:s|ing)?\s+(?:on|for)|awaiting|expect(?:s|ing|ed)?)\s+(?:\S+\s+){{0,3}}?{_V}\b"
    rf"|\bpending\s+(?:an?\s+|the\s+)?{_V}\b|\bno\s+{_V}\b|\b(?:until|still\s+need\w*|yet\s+to\s+(?:get|have|receive|see))\s+(?:\S+\s+){{0,2}}?{_V}\b"
)
REPO_PR = re.compile(r"[\w.-]+(?:/[\w.-]+)?#\d{2,6}|\b[A-Za-z][\w.-]*\s+\d{2,6}\b")
WATCH_CMD = "python3 ~/.claude/skills/hub/scripts/hubkit watch --interval 120 --max-cycles 30"


def watch_live(cfg: dict) -> bool:
    """A `hubkit watch` is running: its pidfile names a process that is still the same process."""
    from . import hooks

    p = store.state(cfg) / "watch.pid"
    try:
        pid, start = p.read_text(encoding="utf-8").split()
    except ValueError, OSError:
        return False
    return hooks.proc_start(int(pid)) == start


def inbox_watch_live(cfg: dict) -> bool:
    """True when `mep watch` (or `miseenplace watch`) runs. Always True when mep is off or not installed: nothing to arm."""
    from . import status

    exe = status.mep_binary(cfg) if cfg["mep"]["enabled"] else None
    if not exe:
        return True
    want = os.path.realpath(exe)
    return any(
        os.path.realpath(a[i]) == want and "watch" in a[i + 1 : i + 3]
        for a in compat.cmdlines()
        for i in range(min(2, len(a)))
    )


INBOX_WATCH_CMD = "mep watch --cursor hub --interval 120 --max-cycles 30"


def open_work(cfg: dict) -> bool:
    """True while routed work or a live open order exists."""
    from . import tasks

    return bool(routed.items(cfg)) or any(o["state"] == "open" for o in Orders(cfg).live()) or bool(tasks.open_tasks(cfg))


def blocked_on_user(cfg: dict) -> bool:
    """True when an `ask` work item says something really waits on the user."""
    return any(i.get("kind") == "ask" for i in work_load(store.state(cfg)))


def is_question(cfg: dict, last: str) -> bool:
    """True when the final message ends in a question or holds a configured stop-guard phrase."""
    tail = last.splitlines()[-1] if last else ""
    return tail.endswith("?") or any(p in last.lower() for p in cfg["stop_guard"]["phrases"])


def unverified_verdict(cfg: dict, last: str) -> list[str]:
    """PRs of a tracked review item that a sentence of the message gives a verdict on, while GitHub shows no
    review at the PR's current head that counts (routed.counts_as_review). A verdict word and a PR number count only in the same sentence."""
    named: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n", last):
        if VERDICT.search(sentence) and (PR_REF.search(sentence) or REPO_PR.search(sentence)) and not AWAITING.search(sentence):
            named += routed.refs(cfg, sentence)
    urls = {
        routed.pr_key(p): p
        for i in routed.items(cfg)
        if i.get("review")
        for p in [*i["prs"], *i.get("queue", [])]
        if any(routed.same_pr(p, r) for r in named)
    }
    timeout = float(routed.opts(cfg)["gh_timeout_s"])
    return sorted(routed.pr_num(u) for u in urls.values() if not _reviewed_at_head(cfg, u, timeout))


def ci_not_green(cfg: dict, last: str) -> list[str]:
    """PRs the message gives an approving verdict on while CI at the head is failing or pending. A PR is resolved from
    its URL, a repo-qualified ref or `routed.repo`; a bare number is matched to a tracked item's PR."""
    out: list[str] = []
    timeout = float(routed.opts(cfg)["gh_timeout_s"])
    tracked = [u for i in routed.items(cfg) for u in [*i["prs"], *i.get("queue", [])]]
    for sentence in re.split(r"(?<=[.!?])\s+|\n", last):
        if not (re.search(r"(?i)\bapprov", sentence) and (PR_REF.search(sentence) or REPO_PR.search(sentence)) and not AWAITING.search(sentence)):
            continue
        for ref in routed.refs(cfg, sentence):
            for u in [ref] if ref.startswith("http") else [t for t in tracked if routed.same_pr(t, ref)]:
                info = routed.pr_info(cfg, u, timeout)
                if info and info.get("ci") in ("failing", "pending"):
                    out.append(f"#{routed.pr_num(u)} ({info['ci']})")
    return sorted(set(out))


def _reviewed_at_head(cfg: dict, url: str, timeout: float) -> bool:
    """True when GitHub shows a non-author review at the head, or cannot be read (an unreadable PR proves nothing)."""
    info = routed.pr_info(cfg, url, timeout)
    if info is None:
        return True
    return any(routed.counts_as_review(cfg, r, info) and routed.same_head(r["commit"], info["head"]) for r in info["reviews"])


BLOCKED_WORDS = ["blocked", "is down", "are down", "failed", "failing", "no host", "cannot reach", "can't reach", "unreachable",
                 "not available", "waiting on", "waiting for", "stuck", "needs a person", "needs his call", "needs her call"]


NEGATION = re.compile(r"(?i)\b(no|not|nothing|nobody|none|never|nor|without|isn't|aren't|wasn't|weren't|hasn't|haven't|doesn't|don't)\s+(?:\w+\s+){0,3}$")


# A wait that is the user's own stop or hold is not a blocker to solve: waiting on their word, or work they put on hold.
USER_WAIT = re.compile(
    r"(?i)\b(?:wait(?:s|ing)?|awaiting)\s+(?:on|for)\s+(?:your|you|his|her|the user'?s?)\b"
    r"|\b(?:on\s+hold|held|(?:you|he|she)\s+(?:asked|told|said|ordered)\s+(?:me\s+)?to\s+(?:hold|stop|wait|pause))\b"
)


def _asserted(low: str, word: str) -> bool:
    """The word is in the sentence and not negated ("nothing is stuck", "not blocked", "no failed runs" assert nothing)."""
    return any(not NEGATION.search(low[: m.start()]) for m in re.finditer(rf"(?<!\w){re.escape(word)}(?!\w)", low))


def blocked_claim(cfg: dict, last: str) -> str | None:
    """The sentence of the final message that says live work is blocked, down, failed or waiting on a host, tool or
    person, or None. Review-verdict waits are the verdict check's business. Words come from intents.toml [stop_gate]."""
    words = [w.lower() for w in Orders(cfg).intents.get("stop_gate", {}).get("blocked_words", BLOCKED_WORDS)]
    for sentence in re.split(r"(?<=[.!?])\s+|\n", last):
        low = sentence.lower()
        if any(_asserted(low, w) for w in words) and not AWAITING.search(sentence) and not USER_WAIT.search(sentence):
            return sentence.strip()[:100]
    return None


def blocker_reasons(cfg: dict, last: str, now: float) -> list[str]:
    """Blocked work must be solved, not reported: an open blocker without a running fix, a fix past its limit, a
    stop-loss with no result since, or a message that calls an open order blocked when no fix is on record."""
    orders = Orders(cfg)
    out = []
    live = [o for o in orders.live() if o["state"] == "open"]
    for o in live:
        why = orders.blocker_problem(o, now)
        if why:
            out.append(f"hubkit BLOCKER: {why}. NEXT: start the fix now on a free owner, record it: hubkit order block {o['id']} --on \"..\" "
                       f"--fix \"<action running>\" --holder <who>; when it ran: hubkit order result {o['id']} --note \"<what came of it>\"")
    if chased := [o["id"] for o in live if orders.stoploss_pending(o)]:
        out.append(f"hubkit STOP-LOSS: {len(chased)} orders chased past limit: {', '.join(chased)} (hubkit order ls). A reply is not a result. "
                   "NEXT: hubkit order result <id> --note \"..\", or hubkit order close <id> --why \"..\"")
    claim = blocked_claim(cfg, last) if live else None
    if claim and not any((o.get("blocker") or {}).get("fix") for o in live):
        out.append(f"hubkit: your message says work is blocked ({claim!r}) but no order has a fix on record. Solve it, do not report it. "
                   f"NEXT: start the fix on a free owner, then: hubkit order block <id> --on \"..\" --fix \"<action running>\" --holder <who>")
    return out


PERMISSION_WORDS = ["shall i", "should i", "do you want me to", "waiting for your go", "waiting on your go", "let me know if", "want me to proceed", "want me to"]


def no_question_orders(cfg: dict) -> list[dict]:
    """Open orders (not held) of a kind with `no_questions = true` that have no recorded blocker waiting on the user."""
    orders = Orders(cfg)
    out = []
    for o in orders.live():
        if o["state"] != "open" or not orders.intents.get("kinds", {}).get(o["kind"], {}).get("no_questions"):
            continue
        b = o.get("blocker") or {}
        if b and re.search(r"(?i)\b(user|you)\b", f"{b.get('holder', '')} {b.get('on', '')}"):
            continue
        out.append(o)
    return out


def urgent_ask(cfg: dict, last: str) -> list[str]:
    """A final message that asks permission, waits for a go or ends in a question while an urgent order is open: the user already ordered it.
    A work item of kind `ask` does not lift this."""
    held = no_question_orders(cfg)
    if not held or not last:
        return []
    words = Orders(cfg).intents.get("stop_gate", {}).get("permission_words", PERMISSION_WORDS)
    low = last.lower()
    if not (last.rstrip().endswith("?") or is_question(cfg, last) or any(w.lower() in low for w in words)):
        return []
    oid = held[0]["id"]
    return [f"hubkit: the order {oid} is urgent and the user already ordered it; do not ask. NEXT: take the action; if it truly cannot proceed, "
            f'record the blocker: hubkit order block {oid} --on "..." --fix "..." --holder ...']


def stop_checks(cfg: dict, last: str, now: float | None = None, transcript: str | None = None, cwd: str | None = None) -> list[tuple[str, str]]:
    """(check id, reason) for everything that would hold the turn, before the per-check mode is applied."""
    now = now or time.time()
    out: list[tuple[str, str]] = []

    def add(cid: str, items: list[str] | str | None) -> None:
        out.extend((cid, x) for x in ([items] if isinstance(items, str) else items or []) if x)

    ci_bad = ci_not_green(cfg, last)  # before prompt_lines: a reviewed item closes there
    lead = priority.lead_lines(cfg, now, transcript, tasks=False)  # his urgent ask leads; old STALLED/OVERDUE lines fold under it
    add("urgent", lead)
    add("routed", priority.fold(cfg, routed.prompt_lines(cfg, now), lead))
    add("blocker", blocker_reasons(cfg, last, now))
    add("unpushed", lessons.unpushed_work(last, cwd, transcript))
    add("unswept-asks", lessons.unswept_asks(cfg, last, now))
    add("unchecked-claim", lessons.unchecked_claim(cfg, last, transcript))
    add("pending-claim", lessons.pending_claim(cfg, last, transcript))
    add("unrun-claim", lessons.unrun_claim(cfg, last, transcript))
    add("utc-time", reportcheck.utc_time(cfg, last))
    out += reportcheck.form(cfg, last)
    if refs := lessons.bare_refs(cfg, last):
        urls = [u for r in refs[:4] for u in routed.refs(cfg, r) if u.startswith("http")]
        add("bare-refs", f"hubkit: your message names {', '.join(refs[:4])} with no link. NEXT: give the full URL of each PR or issue so the user can click it"
                         + (f", paste: {' '.join(urls)}" if urls else ""))
    try:
        add("slow", slow.gate_lines(cfg, now))
    except Exception as e:  # a failing estimate check must not wedge the hub's turn end
        store.append_row(store.state(cfg) / "hook-errors.jsonl", {"where": "slow.gate", "error": repr(e)[:200]})
    from . import owed

    add("requests", owed.gate_lines(cfg, last, now))
    from . import tasks

    try:
        add("task", tasks.gate_reasons(cfg, now))
    except Exception as e:  # a failing task check must not wedge the hub's turn end
        store.append_row(store.state(cfg) / "hook-errors.jsonl", {"where": "tasks.gate", "error": repr(e)[:200]})
    if open_work(cfg) and not watch_live(cfg):
        add("watch", f"hubkit: nothing will wake you when routed work stalls. NEXT: start in the background: {WATCH_CMD}")
    if open_work(cfg) and not inbox_watch_live(cfg):
        add("inbox-watch", f"hubkit: no inbox watcher runs, so asks on the user's chat go unseen. NEXT: start in the background: {INBOX_WATCH_CMD}")
    from .hooks import checkup_line

    add("checkup", checkup_line(cfg, now))
    add("logwatch", logwatch.gate_lines(cfg, Orders(cfg)))
    acts = claims.unordered_acts(cfg, transcript)
    if r := claims.act_reason(acts):
        add("unordered-act", r)
        claims.flag_acts(cfg, acts)
    add("claims", [r for r in (claims.unread_pr_claim(last, transcript), claims.unchecked_blame(last, transcript), claims.future_time(cfg, last, now)) if r])
    if ask := claims.never_ask(cfg, last):
        add("never-ask", f"hubkit: your message asks the user {ask!r}. Starting or stopping a box is the hub's job (server-control), not the user's decision. NEXT: do it and report; do not ask")
    add("ask-stale", [f"hubkit: the ask {i['id']} ({i['title'][:50]}) was asked {i['asked']} times with no answer. Stop asking. NEXT: take the safest default, record it with the reason, "
                      f"and go on: hubkit work done {i['id']} --note \"defaulted to ...\"" for i in work_load(store.state(cfg)) if i.get("kind") == "ask" and int(i.get("asked", 1)) >= 3])
    add("verdict", [f"hubkit: your message gives a verdict on #{n}, but GitHub shows no review at its current head "
                    "(agent words are not evidence). NEXT: correct the message; relay a verdict only after the item closes itself" for n in unverified_verdict(cfg, last)])
    if ci_bad:
        add("ci", f"hubkit: your message approves {', '.join(ci_bad)} but CI at the head is not green. NEXT: say CI is not green, or wait for it, before relaying an approval")
    add("reply-owed", replies.owed_reasons(cfg, last))
    add("merge-state", mergestate.not_mergeable(cfg, last))
    if cmd := playbooks.missing(cfg):
        add("playbook", f"hubkit: '{cmd}' was done with no playbook to follow, and none was saved. NEXT: hubkit how save <name> --trigger <word> --steps-file <file> --quote \"<their words>\"")
    add("prose-ask", lessons.prose_ask(last, transcript, is_question(cfg, last) and blocked_on_user(cfg)))
    add("urgent-ask", urgent_ask(cfg, last))
    if is_question(cfg, last) and not blocked_on_user(cfg):
        add("question", "hubkit: you ended on a question to the user but nothing is blocked on them. NEXT: settle it from the record "
                        "or route it; only if it truly needs them run: hubkit work add --kind ask --title \"<the one question>\" --note \"<ordered work it blocks>\"")
    return out


def stop_reasons(cfg: dict, last: str, now: float | None = None, transcript: str | None = None, cwd: str | None = None) -> list[str]:
    """Every reason the turn cannot end yet, each with its exact action and its check id. Empty = the turn may end.
    A check in warn mode is queued as a warning for the next prompt instead (see gatectl)."""
    now = now or time.time()
    return gatectl.apply(cfg, stop_checks(cfg, last, now, transcript, cwd), now)
