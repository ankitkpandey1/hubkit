"""PR identity is owner/repo#N: the same number in two repos is two PRs, in routed work and in alert keys.

The one stand-in is the `gh` binary: a /bin/sh script that answers `pr view <url>` from a file named for the owner, repo and
number in the URL, so two repos can hold the same number in different states (tests/ghkit.py keys by number alone).
Everything else is the real CLI, hooks and files."""

import ghkit
from ghkit import HEAD, OLD, review
from test_hubkit import LONG, routed_items, send

ONE = "https://github.com/acme/one/pull/427"
TWO = "https://github.com/acme/two/pull/427"


def install(env, default_repo=""):
    gh = env.root / "gh"
    gh.write_text(f'#!/bin/sh\necho "$@" >> {env.root}/gh.log\n'
                  f'case "$1 $2" in\n'
                  f'"pr view") k=$(echo "$3" | sed -e "s#https://github.com/##" -e "s#/pull/#_#" -e "s#/#_#g"); f={env.root}/pr_$k.json; [ -f "$f" ] && cat "$f" || exit 1;;\n'
                  f'*) exit 1;;\nesac\n')
    gh.chmod(0o755)
    extra = f'[routed]\nrepo="{default_repo}"\n' if default_repo else ""
    env.cfg.write_text(env.cfg.read_text() + f'[tools]\ngh="{gh}"\n' + extra)


def track(env, url, owner="peer-a"):
    r = env.run("work", "add", "--kind", "routed", "--owner", owner, "--title", "review", "--pr", url, "--head", OLD)
    assert r.returncode == 0, r.stderr


def test_a_repo_name_before_a_number_keys_the_pr_to_that_repo_not_the_default_repo(env):
    install(env, default_repo="acme/main")
    track(env, ONE)
    env.bind()
    send(env, "peer-a", "Please review one #427 at its head and send the verdict. " + LONG, "review one 427")
    urls = sorted(u for i in routed_items(env) for u in [*i["prs"], *i.get("queue", [])])
    assert urls == [ONE], urls  # not https://github.com/acme/main/pull/427, and not a second item for it


def test_a_merged_pr_with_the_same_number_in_another_repo_does_not_close_the_routed_review(env):
    install(env, default_repo="acme/main")
    track(env, ONE)
    env.bind()
    ghkit.pr(env, "acme_one_427", head=HEAD)  # open, no review
    ghkit.pr(env, "acme_main_427", head=HEAD, state="MERGED", merged_ago=60)  # the other repo's #427 merged
    send(env, "peer-a", "Please review one #427 at its head and send the verdict. " + LONG, "review one 427")
    out = env.run("tick", "--no-notify")
    assert out.returncode == 0, out.stderr
    assert "MERGED" not in out.stdout, out.stdout
    assert [u for i in routed_items(env) for u in i["prs"]] == [ONE]


def test_the_standing_alert_of_one_repo_does_not_silence_the_same_number_in_another_repo(env):
    install(env)
    track(env, ONE)
    track(env, TWO, owner="peer-c")
    ghkit.pr(env, "acme_one_427", reviews=[review(HEAD, "peer-b")])
    ghkit.pr(env, "acme_two_427")  # open, not approved yet
    r = env.run("standing", "add", "--on", "approved", "--quote", "when peer-b approves, merge it", "--action", "merge it")
    assert r.returncode == 0, r.stderr
    first = env.run("tick", "--no-notify")
    assert ONE in first.stdout and TWO not in first.stdout, first.stdout
    ghkit.pr(env, "acme_two_427", reviews=[review(HEAD, "peer-b")])  # the other repo's #427 is approved at the same sha
    second = env.run("tick", "--no-notify")
    assert second.returncode == 0, second.stderr
    assert f"STANDING S1 fired: peer-b approved {TWO}" in second.stdout, second.stdout  # its alert key is its own, not #427's


THREE = "https://github.com/acme/three/pull/430"


def test_a_queue_advance_alert_for_one_repo_does_not_silence_the_same_number_in_another_repo(env):
    install(env)
    env.bind()
    send(env, "peer-a", f"Gated review of the queue: {ONE} {TWO} {THREE}", "review the queue")
    ghkit.pr(env, "acme_one_427", reviews=[review(HEAD, "peer-b", ago=-5)])
    ghkit.pr(env, "acme_two_427")
    ghkit.pr(env, "acme_three_430")
    first = env.run("tick", "--no-notify")
    assert "restarts on the next PR" in first.stdout, first.stdout
    ghkit.pr(env, "acme_two_427", reviews=[review(HEAD, "peer-b", ago=-5)])
    second = env.run("tick", "--no-notify")
    assert second.returncode == 0, second.stderr
    assert "restarts on the next PR" in second.stdout, second.stdout
