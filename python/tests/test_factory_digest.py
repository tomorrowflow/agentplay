"""`agentplay factory-digest`: factory session maps joined with Workboard cards."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from agentplay import cli, pipeline
from agentplay import factory_digest as fd
from agentplay.store import Store

CARD_A = "aaaaaaaa-1111-4000-8000-000000000001"
CARD_B = "bbbbbbbb-2222-4000-8000-000000000002"
CARD_GONE = "cccccccc-3333-4000-8000-000000000003"
NOW = datetime(2026, 10, 17, 6, 0, tzinfo=UTC)
DAY = datetime(2026, 10, 15, tzinfo=UTC)


def _at(hh: int, mm: int, ss: int = 0) -> datetime:
    return DAY.replace(hour=hh, minute=mm, second=ss)


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# One step is (when, what, context tokens). `what` is a Bash command, "edit",
# "deny" (a refused `rm -rf build`), "deny <command>" (that command, refused) or
# "skill <name>" (a Skill tool call; "skill <name> --fail" fails to load).
Step = tuple[datetime, str, int]


def _write_session(claude_home: Path, project: str, stem: str, steps: list[Step]) -> None:
    proj = claude_home / "projects" / project
    proj.mkdir(parents=True, exist_ok=True)
    cwd = "/home/factory/factory-worktrees/wb"

    def rec(when: datetime, **d: Any) -> str:
        return json.dumps({"timestamp": _iso(when), "cwd": cwd, "sessionId": stem, **d}) + "\n"

    first = steps[0][0] - timedelta(seconds=5)
    lines = [rec(first, type="user", message={"role": "user", "content": "do the card"})]
    for i, (when, what, tokens) in enumerate(steps):
        tid = f"t{i}"
        if what == "edit":
            name, inp = "Edit", {"file_path": f"{cwd}/src/a{i}.py", "old_string": "a", "new_string": "b"}
        elif what.startswith("skill "):
            name, inp = "Skill", {"skill": what.split()[1]}
        else:
            name, inp = "Bash", {"command": "rm -rf build" if what == "deny" else what.removeprefix("deny ").removeprefix("refuse ")}
        denied = what == "deny" or what.startswith("deny ")
        refused = what.startswith("refuse ")
        failed = denied or refused or what.endswith("--fail")
        out = "Permission denied: the user doesn't want to proceed" if denied else "ok"
        if refused:
            out = "This Bash command contains multiple operations. The following part requires approval: pytest -q"
        lines.append(rec(when, type="assistant", message={
            "id": f"m{i}", "model": "claude-sonnet-5-5", "role": "assistant",
            "usage": {"input_tokens": tokens, "output_tokens": 5},
            "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}))
        lines.append(rec(when + timedelta(seconds=1), type="user", message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "content": out, "is_error": failed}]}))
    (proj / f"{stem}.jsonl").write_text("".join(lines))


def _wb(card: str) -> str:
    return f"-home-factory-factory-worktrees-wb-{card}"


def _stem(n: int) -> str:
    return f"55555555-0000-4000-8000-{n:012d}"


def _sid(n: int) -> str:
    return f"local:claude-code:{_stem(n)}"


def _attempt(aid: str, status: str, start: datetime, end: datetime | None) -> dict[str, Any]:
    a: dict[str, Any] = {"id": aid, "status": status, "startedAt": _ms(start)}
    if end is not None:
        a["endedAt"] = _ms(end)
    return a


def _card(cid: str, title: str, attempts: list[dict[str, Any]], *, published: datetime | None = None,
          accepted: datetime | None = None, base: str = "b" * 40, **extra: Any) -> dict[str, Any]:
    worktree: dict[str, Any] = {"branch": f"wb/{cid[:8]}", "baseCommit": base}
    if published is not None:
        worktree["handoff"] = {"phase": "published", "publishedAt": _ms(published), "headCommit": "h" * 40,
                               "pullRequestUrl": "https://github.com/acme/app/pull/12"}
    if accepted is not None:
        worktree["handoff"] = {"phase": "imported"}
        worktree["rework"] = {"round": 1, "pullRequestUrl": "https://github.com/acme/app/pull/13",
                              "acceptedAt": _ms(accepted)}
    return {"id": cid, "title": title, "labels": ["factory"], "status": "review", "unknownField": 1,
            "metadata": {"attempts": attempts, "automation": {"target": {"worktree": worktree}}}, **extra}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("AGENTPLAY_HOME", str(tmp_path / "sm"))
    monkeypatch.delenv("AGENTPLAY_CLAUDE_HOMES", raising=False)

    def build(sessions: dict[str, tuple[str, list[Step]]], nodes: dict[str, Path] | None = None) -> Store:
        """``nodes`` maps a session stem to the archive node folder it lives in, instead of ~/.claude."""
        nodes = nodes or {}
        for stem, (project, steps) in sessions.items():
            _write_session(nodes.get(stem, home / ".claude"), project, stem, steps)
        if nodes:
            monkeypatch.setenv("AGENTPLAY_CLAUDE_HOMES", ",".join(str(p) for p in {*nodes.values(), home / ".claude"}))
        st = Store(tmp_path / "sm")
        pipeline.build_all(agents={"claude-code"}, store=st)
        return Store(tmp_path / "sm")

    return {"build": build, "tmp": tmp_path, "sm": tmp_path / "sm"}


def _digest(st: Store, cards: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
    return fd.build_digest(fd.parse_cards({"cards": cards}), fd.load_sessions(st), now_ms=_ms(NOW),
                           days=kw.get("days", 7), prefixes=kw.get("prefixes", []), repo_path=kw.get("repo_path"))


def _by_id(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["cardId"]: c for c in doc["cards"]}


# ---------------------------------------------------------------- join
def test_sessions_join_cards_by_worktree_and_the_rest_is_reported(env):
    st = env["build"]({
        _stem(1): (_wb(CARD_A), [(_at(10, 1), "edit", 1000)]),
        _stem(2): (_wb(CARD_GONE), [(_at(10, 1), "edit", 1000)]),
        _stem(3): ("-work-app", [(_at(10, 1), "edit", 1000)]),
    })
    doc = _digest(st, [
        _card(CARD_A, "Card A", [_attempt("a1", "succeeded", _at(10, 0), _at(10, 30))], published=_at(11, 0)),
        _card(CARD_B, "Card B", [_attempt("b1", "succeeded", _at(10, 0), _at(10, 30))], published=_at(11, 0)),
    ])
    cards = _by_id(doc)
    assert cards[CARD_A]["sessions"] == [_sid(1)] and cards[CARD_A]["totals"]["edits"] == 1
    assert cards[CARD_A]["flags"] == ["no-verify-after-edit"]
    assert cards[CARD_B]["sessions"] == [] and cards[CARD_B]["totals"] is None
    assert cards[CARD_B]["flags"] == ["no-transcript"]
    assert cards[CARD_B]["attempts"][0]["fidelity"] == "no_events"
    assert doc["unmatchedSessions"] == [_sid(2)]


# ---------------------------------------------------------------- attempt split
def test_one_transcript_resumed_for_rework_splits_into_its_attempts(env):
    st = env["build"]({_stem(1): (_wb(CARD_A), [
        (_at(9, 59, 10), "echo warmup", 100),
        (_at(10, 1), "edit", 5000),
        (_at(10, 2), "pytest -q", 8000),
        (_at(10, 31), "pytest -q", 20000),
        (_at(10, 32), "edit", 30000),
    ])})
    doc = _digest(st, [_card(CARD_A, "Card A", [
        _attempt("first", "succeeded", _at(10, 0), _at(10, 5)),
        _attempt("rework", "succeeded", _at(10, 30), _at(10, 40)),
    ], published=_at(11, 0))])
    card = _by_id(doc)[CARD_A]
    first, rework = (a["metrics"] for a in card["attempts"])
    assert (first["peakContext"], first["tokens"], first["requests"]) == (8000, 13010, 2)
    assert (rework["peakContext"], rework["tokens"], rework["requests"]) == (30000, 50010, 2)
    assert first["edits"] == rework["edits"] == 1
    assert first["verify"]["afterLastEdit"] is True and first["verify"]["verbsAfterLastEdit"] == ["pytest"]
    assert rework["verify"]["afterLastEdit"] is False
    assert 0 < first["costUsd"] < rework["costUsd"]
    unattributed = card["unattributed"]
    assert (unattributed["requests"], unattributed["peakContext"], unattributed["calls"]) == (1, 100, 1)
    total = card["totals"]
    assert total["costUsd"] == pytest.approx(first["costUsd"] + rework["costUsd"] + unattributed["costUsd"], abs=2e-4)
    assert total["verify"]["afterLastEdit"] is False


def test_digest_counts_proof_runs_and_failures_after_the_last_edit_not_bookkeeping(env):
    st = env["build"]({_stem(1): (_wb(CARD_A), [
        (_at(10, 1), "edit", 1000),
        (_at(10, 2), "git add -A && git status --porcelain", 2000),
        (_at(10, 3), "ls tests/", 3000),
        (_at(10, 4), "pytest -q", 4000),
        (_at(10, 5), "pytest --collect-only", 5000),
    ])})
    doc = _digest(st, [_card(CARD_A, "Card A", [
        _attempt("only", "succeeded", _at(10, 0), _at(10, 10)),
    ], published=_at(11, 0))])
    verify = _by_id(doc)[CARD_A]["totals"]["verify"]
    assert verify["verbsAfterLastEdit"] == ["pytest"]
    assert (verify["runsAfterLastEdit"], verify["failedAfterLastEdit"]) == (1, 0)


def test_an_event_in_the_overlap_goes_to_the_later_attempt_and_slack_covers_whole_seconds(env):
    st = env["build"]({_stem(1): (_wb(CARD_A), [
        (_at(10, 1), "edit", 1000),
        (_at(10, 10), "pytest -q", 2000),
    ])})
    doc = _digest(st, [_card(CARD_A, "Card A", [
        _attempt("outer", "failed", _at(10, 0), None),
        # the map's start has no milliseconds, so the first call can sit just before the attempt's start
        _attempt("inner", "succeeded", _at(10, 10) + timedelta(milliseconds=500), _at(10, 20)),
    ], published=_at(11, 0))])
    outer, inner = _by_id(doc)[CARD_A]["attempts"]
    assert (outer["metrics"]["edits"], outer["metrics"]["requests"]) == (1, 1)
    assert (inner["metrics"]["requests"], inner["metrics"]["calls"]) == (1, 1)
    assert inner["metrics"]["verify"]["lastVerifyFailed"] is False


def test_a_card_with_two_sessions_is_one_timeline(env):
    st = env["build"]({
        _stem(1): (_wb(CARD_A), [(_at(10, 1), "pytest", 1), (_at(10, 2), "pytest", 1), (_at(10, 3), "edit", 7)]),
        _stem(2): (_wb(CARD_A), [(_at(10, 21), "pytest", 9)]),
    })
    doc = _digest(st, [_card(CARD_A, "A", [
        _attempt("first", "failed", _at(10, 0), _at(10, 10)),
        _attempt("second", "succeeded", _at(10, 20), _at(10, 30)),
    ], published=_at(11, 0))])
    card = _by_id(doc)[CARD_A]
    assert card["sessions"] == [_sid(1), _sid(2)]
    assert card["totals"]["verify"]["afterLastEdit"] is True and card["totals"]["peakContext"] == 9
    assert [a["metrics"]["requests"] for a in card["attempts"]] == [3, 1]
    assert card["flags"] == []


# ---------------------------------------------------------------- verify after the last edit
def test_verify_after_last_edit_and_a_failing_last_verify(env):
    cards = {n: f"dddddddd-0000-4000-8000-00000000000{n}" for n in range(1, 5)}
    st = env["build"]({
        _stem(1): (_wb(cards[1]), [(_at(10, 1), "edit", 1), (_at(10, 2), "git diff --check", 1)]),
        _stem(2): (_wb(cards[2]), [(_at(10, 1), "pytest", 1), (_at(10, 2), "edit", 1)]),
        _stem(3): (_wb(cards[3]), [(_at(10, 1), "pytest", 1)]),
        _stem(4): (_wb(cards[4]), [(_at(10, 1), "edit", 1), (_at(10, 2), "pytest --fail", 1)]),
    })
    doc = _digest(st, [
        _card(cid, f"V{n}", [_attempt(f"a{n}", "succeeded", _at(10, 0), _at(10, 30))], published=_at(11, 0))
        for n, cid in cards.items()
    ])
    got = {c["title"]: (c["totals"]["verify"], c["flags"]) for c in doc["cards"]}
    assert got["V1"] == ({"afterLastEdit": True, "verbsAfterLastEdit": ["git diff"], "runsAfterLastEdit": 1,
                          "failedAfterLastEdit": 0, "lastVerifyFailed": False}, [])
    assert got["V2"] == ({"afterLastEdit": False, "verbsAfterLastEdit": [], "runsAfterLastEdit": 0,
                          "failedAfterLastEdit": 0, "lastVerifyFailed": False},
                         ["no-verify-after-edit"])
    assert got["V3"] == ({"afterLastEdit": None, "verbsAfterLastEdit": [], "runsAfterLastEdit": 0,
                          "failedAfterLastEdit": 0, "lastVerifyFailed": False}, [])
    assert got["V4"] == ({"afterLastEdit": True, "verbsAfterLastEdit": ["pytest"], "runsAfterLastEdit": 1,
                          "failedAfterLastEdit": 1, "lastVerifyFailed": True},
                         ["verify-failed-last"])


def test_skills_are_counted_by_name_and_a_failed_load_flags_the_card(env):
    st = env["build"]({
        _stem(1): (_wb(CARD_A), [(_at(10, 1), "skill pstack:tdd", 1), (_at(10, 2), "skill missing --fail", 1),
                                 (_at(10, 3), "skill pstack:tdd", 1), (_at(10, 4), "pytest", 1)]),
        _stem(2): (_wb(CARD_B), [(_at(10, 1), "skill pstack:how", 1)]),
    })
    doc = _digest(st, [
        _card(CARD_A, "Skills", [_attempt("a", "succeeded", _at(10, 0), _at(10, 30))], published=_at(11, 0)),
        _card(CARD_B, "Clean", [_attempt("b", "succeeded", _at(10, 0), _at(10, 30))], published=_at(11, 0)),
    ])
    cards = _by_id(doc)
    assert cards[CARD_A]["totals"]["skills"] == {
        "missing": {"calls": 1, "failed": 1},
        "pstack:tdd": {"calls": 2, "failed": 0},
    }
    assert cards[CARD_A]["flags"] == ["skill-load-failed"]
    assert cards[CARD_B]["totals"]["skills"] == {"pstack:how": {"calls": 1, "failed": 0}}
    assert cards[CARD_B]["flags"] == []
    md = fd.render_markdown(doc)
    assert "- **skill-load-failed**: Skills (missing on .claude: no inventory)" in md.splitlines()


def _node_home(archive: Path, node: str, *, plugin_skills: list[str], stamped: bool = True) -> Path:
    home = archive / node
    root = home / "plugins" / "cache" / "mattpocock" / "mattpocock-skills" / "1.0.0"
    for skill in plugin_skills:
        (root / "skills" / skill).mkdir(parents=True)
        (root / "skills" / skill / "SKILL.md").write_text("---\nname: x\n---\n")
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "mattpocock-skills"}))
    (home / "plugins" / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": {
        "mattpocock-skills@mattpocock": [{"installPath": f"/home/factory/.claude/{root.relative_to(home)}"}]}}))
    if stamped:
        (home / "skills-pulled-at").write_text("2026-10-16T02:00:00Z\n")
    return home


def test_a_failed_skill_says_whether_its_node_had_it_installed_and_under_which_name(env):
    archive = env["tmp"] / "factory-transcripts"
    mini = _node_home(archive, "linux-factory-mini", plugin_skills=["grilling", "tdd"])
    bare = _node_home(archive, "linux-factory-bare", plugin_skills=["grilling"], stamped=False)
    st = env["build"]({
        _stem(1): (_wb(CARD_A), [(_at(10, 1), "skill grilling --fail", 1), (_at(10, 2), "skill mattpocock-skills:tdd --fail", 1)]),
        _stem(2): (_wb(CARD_B), [(_at(10, 1), "skill grilling --fail", 1)]),
        _stem(3): (_wb(CARD_A), [(_at(10, 0, 30), "pytest", 1)]),
    }, nodes={_stem(1): mini, _stem(2): bare, _stem(3): bare})
    doc = _digest(st, [
        _card(CARD_A, "Mini", [_attempt("a", "succeeded", _at(10, 0), _at(10, 30))], published=_at(11, 0)),
        _card(CARD_B, "Bare", [_attempt("b", "succeeded", _at(10, 0), _at(10, 30))], published=_at(11, 0)),
    ])
    cards = _by_id(doc)
    assert cards[CARD_A]["skillLoadFailures"] == [
        {"name": "grilling", "node": "linux-factory-mini", "installed": False,
         "installedAs": ["mattpocock-skills:grilling"], "inRepo": None},
        {"name": "mattpocock-skills:tdd", "node": "linux-factory-mini", "installed": True, "installedAs": [],
         "inRepo": None},
    ]
    assert cards[CARD_B]["skillLoadFailures"] == [
        {"name": "grilling", "node": "linux-factory-bare", "installed": None, "installedAs": [], "inRepo": None},
    ]
    assert doc["nodes"] == {
        "linux-factory-bare": {"pulledAt": None, "skills": []},
        "linux-factory-mini": {"pulledAt": "2026-10-16T02:00:00Z",
                               "skills": ["mattpocock-skills:grilling", "mattpocock-skills:tdd"]},
    }
    md = fd.render_markdown(doc).splitlines()
    assert ("- **skill-load-failed**: Mini (grilling on linux-factory-mini: not installed, installed as "
            "mattpocock-skills:grilling; mattpocock-skills:tdd on linux-factory-mini: installed); "
            "Bare (grilling on linux-factory-bare: no inventory)") in md
    assert md[md.index("## Node skills"):] == [
        "## Node skills", "", "- linux-factory-bare (no inventory)", "- linux-factory-mini (2 skills, pulled 2026-10-16)",
    ]


def test_a_failed_skill_says_whether_the_repo_had_it_at_the_cards_base_commit(env, skills_repo):
    repo, first, _ = skills_repo
    st = env["build"]({
        _stem(1): (_wb(CARD_A), [(_at(10, 1), "skill late --fail", 1), (_at(10, 2), "skill a --fail", 1),
                                 (_at(10, 3), "skill acme:c --fail", 1)]),
        _stem(2): (_wb(CARD_B), [(_at(10, 1), "skill late --fail", 1)]),
    })
    cards = [
        _card(CARD_A, "Early", [_attempt("a", "succeeded", _at(10, 0), _at(10, 30))], published=_at(11, 0), base=first),
        _card(CARD_B, "Unknown base", [_attempt("b", "succeeded", _at(10, 0), _at(10, 30))], published=_at(11, 0)),
    ]

    def in_repo(doc: dict[str, Any]) -> dict[str, dict[str, bool | None]]:
        return {c["cardId"]: {f["name"]: f["inRepo"] for f in c["skillLoadFailures"]} for c in doc["cards"]}

    doc = _digest(st, cards, repo_path=repo)
    assert in_repo(doc) == {CARD_A: {"a": True, "acme:c": True, "late": False}, CARD_B: {"late": None}}
    assert in_repo(_digest(st, cards)) == {CARD_A: {"a": None, "acme:c": None, "late": None}, CARD_B: {"late": None}}
    project = f"project skill at {first[:7]}, which factory runs cannot load"
    assert (f"- **skill-load-failed**: Early (a on .claude: {project}; acme:c on .claude: {project}; "
            f"late on .claude: no inventory, not in repo at {first[:7]}); "
            "Unknown base (late on .claude: no inventory)") in fd.render_markdown(doc).splitlines()


def test_a_refused_check_is_not_a_check_that_ran(env):
    st = env["build"]({_stem(1): (_wb(CARD_A), [
        (_at(10, 1), "edit", 1), (_at(10, 2), "pytest", 1), (_at(10, 3), "edit", 1), (_at(10, 4), "deny pytest", 1),
    ])})
    doc = _digest(st, [_card(CARD_A, "A", [_attempt("a", "failed", _at(10, 0), _at(10, 30))], published=_at(11, 0))])
    card = _by_id(doc)[CARD_A]
    assert card["totals"]["verify"] == {
        "afterLastEdit": False, "verbsAfterLastEdit": [], "runsAfterLastEdit": 0, "failedAfterLastEdit": 0,
        "lastVerifyFailed": False}
    assert card["totals"]["stops"]["permissionDenied"] == 1
    assert card["flags"] == ["no-verify-after-edit", "stopped-on-permission"]


def test_a_check_claude_code_refused_without_running_it_is_not_a_failed_proof_run(env):
    st = env["build"]({_stem(1): (_wb(CARD_A), [
        (_at(10, 1), "edit", 1), (_at(10, 2), "pytest -q", 1), (_at(10, 3), "refuse cd x && pytest -q", 1),
    ])})
    doc = _digest(st, [_card(CARD_A, "A", [_attempt("a", "failed", _at(10, 0), _at(10, 30))], published=_at(11, 0))])
    verify = _by_id(doc)[CARD_A]["totals"]["verify"]
    assert (verify["runsAfterLastEdit"], verify["failedAfterLastEdit"], verify["lastVerifyFailed"]) == (1, 0, False)


def test_a_command_that_needs_approval_counts_as_a_permission_stop(env):
    st = env["build"]({_stem(1): (_wb(CARD_A), [
        (_at(10, 1), "edit", 1), (_at(10, 2), "refuse cd x && pytest -q", 1),
    ])})
    doc = _digest(st, [_card(CARD_A, "A", [_attempt("a", "stopped", _at(10, 0), _at(10, 30))], published=_at(11, 0))])
    card = _by_id(doc)[CARD_A]
    attempt = card["attempts"][0]
    assert card["totals"]["stops"]["permissionDenied"] == 1
    assert attempt["metrics"]["stops"]["permissionDenied"] == 1
    assert (attempt["stoppedOnDenial"], attempt["fidelity"]) == (True, "mismatch")
    assert "stopped-on-permission" in card["flags"]


# ---------------------------------------------------------------- fidelity
def test_a_stopped_attempt_that_ends_on_permission_denials_is_a_mismatch(env):
    steps: list[Step] = [(_at(10, 1), "edit", 1), (_at(10, 2), "deny", 1), (_at(10, 3), "deny", 1)]
    st = env["build"]({_stem(1): (_wb(CARD_A), steps), _stem(2): (_wb(CARD_B), steps)})
    doc = _digest(st, [
        _card(CARD_A, "stopped", [_attempt("s", "stopped", _at(10, 0), _at(10, 30))], published=_at(11, 0)),
        _card(CARD_B, "failed", [_attempt("f", "failed", _at(10, 0), _at(10, 30))], published=_at(11, 0)),
    ])
    stopped, failed = (_by_id(doc)[c] for c in (CARD_A, CARD_B))
    attempt = stopped["attempts"][0]
    assert (attempt["transcriptOutcome"], attempt["stoppedOnDenial"], attempt["fidelity"]) == (
        "blocked", True, "mismatch")
    assert attempt["metrics"]["stops"] == {"permissionDenied": 2, "blocked": 0}
    assert stopped["flags"] == ["no-verify-after-edit", "stopped-on-permission", "attempt-fidelity-mismatch"]
    assert (failed["attempts"][0]["stoppedOnDenial"], failed["attempts"][0]["fidelity"]) == (True, "ok")
    assert failed["flags"] == ["no-verify-after-edit", "stopped-on-permission"]


def test_stopped_on_permission_means_an_attempt_ended_on_a_denial(env):
    recovered: list[Step] = [(_at(10, 1), "deny", 1), (_at(10, 2), "edit", 1), (_at(10, 3), "pytest", 1)]
    retried: list[Step] = [(_at(10, 1), "deny", 1), (_at(10, 31), "edit", 1), (_at(10, 32), "pytest", 1)]
    st = env["build"]({_stem(1): (_wb(CARD_A), recovered), _stem(2): (_wb(CARD_B), retried)})
    doc = _digest(st, [
        _card(CARD_A, "recovered", [_attempt("only", "succeeded", _at(10, 0), _at(10, 10))], published=_at(11, 0)),
        _card(CARD_B, "stopped then retried", [_attempt("one", "failed", _at(10, 0), _at(10, 10)),
                                               _attempt("two", "succeeded", _at(10, 30), _at(10, 40))],
              published=_at(11, 0)),
    ])
    recovered_card, retried_card = (_by_id(doc)[c] for c in (CARD_A, CARD_B))
    [only] = recovered_card["attempts"]
    assert only["metrics"]["stops"]["permissionDenied"] == 1
    assert (only["stoppedOnDenial"], only["fidelity"]) == (False, "ok")
    assert recovered_card["flags"] == []
    assert [a["stoppedOnDenial"] for a in retried_card["attempts"]] == [True, False]
    assert retried_card["flags"] == ["stopped-on-permission"]


@pytest.mark.parametrize(
    ("status", "outcome", "denied_last", "expected"),
    [("stopped", "blocked", True, "mismatch"), ("succeeded", "blocked", True, "mismatch"),
     ("succeeded", "interrupted", False, "mismatch"), ("succeeded", "verified", False, "ok"),
     ("succeeded", "blocked", False, "ok"), ("stopped", "blocked", False, "ok"),
     ("failed", "blocked", True, "ok")],
)
def test_fidelity_table(status, outcome, denied_last, expected):
    assert fd.fidelity(status, outcome, denied_last, True) == expected
    assert fd.fidelity(status, outcome, denied_last, False) == "no_events"


# ---------------------------------------------------------------- selection
def test_window_selects_by_publish_or_rework_acceptance_and_card_picks_by_prefix():
    raw = {"cards": [
        _card(CARD_A, "recent", [], published=NOW - timedelta(days=2)),
        _card(CARD_B, "old", [], published=NOW - timedelta(days=10)),
        _card(CARD_GONE, "in rework", [], accepted=NOW - timedelta(days=3)),
        _card("eeeeeeee-0000-4000-8000-000000000001", "unpublished", []),
    ]}
    cards = fd.parse_cards(raw)

    def pick(**kw: Any) -> list[str]:
        return [c.title for c in fd.select_cards(cards, now_ms=_ms(NOW), **kw)]

    assert pick(days=7, prefixes=[]) == ["recent", "in rework"]
    assert pick(days=11, prefixes=[]) == ["recent", "old", "in rework"]
    assert pick(days=7, prefixes=["bbbb"]) == ["old"]
    assert pick(days=7, prefixes=["eeee"]) == ["unpublished"]
    in_rework = next(c for c in cards if c.title == "in rework")
    assert in_rework.pull_request_url == "https://github.com/acme/app/pull/13" and in_rework.rework_round == 1
    with pytest.raises(fd.DigestError, match="matches 0 cards"):
        pick(days=7, prefixes=["ffff"])
    with pytest.raises(fd.DigestError, match="matches 2 cards"):
        fd.select_cards(fd.parse_cards({"cards": [_card(CARD_A, "x", []), _card(CARD_A[:-1] + "9", "y", [])]}),
                        now_ms=_ms(NOW), days=7, prefixes=[CARD_A[:8]])


@pytest.mark.parametrize(
    "raw",
    [[], {"cards": "x"}, {"cards": [{"title": "no id"}]},
     {"card": {"id": "x", "metadata": {"attempts": [{"id": "a", "status": "running", "startedAt": "soon"}]}}},
     {"card": {"id": "x", "metadata": {"attempts": [{"id": "a", "status": "weird", "startedAt": 1}]}}},
     {"card": {"id": "x", "metadata": {"attempts": [{"id": "a", "status": "running", "startedAt": True}]}}}],
)
def test_malformed_cards_raise_the_digest_error(raw):
    with pytest.raises(fd.DigestError):
        fd.parse_cards(raw)


def test_show_json_shape_is_one_card():
    [card] = fd.parse_cards({"card": _card(CARD_A, "one", [_attempt("a", "running", _at(10, 0), None)])})
    assert card.id == CARD_A and card.attempts[0].ended_at is None and card.published_at is None


# ---------------------------------------------------------------- quota and verifier runs
def _usage_status(*windows: dict[str, Any], error: str | None = None) -> dict[str, Any]:
    """``openclaw gateway call usage.status`` output for one provider."""
    provider: dict[str, Any] = {"provider": "openai", "displayName": "OpenAI", "windows": list(windows)}
    if error is not None:
        provider["error"] = error
    return {"updatedAt": _ms(NOW), "providers": [provider]}


@pytest.mark.parametrize(
    ("used", "reset_in", "low"),
    [
        (70, timedelta(days=3), True),
        (69, timedelta(days=3), False),
        (100, timedelta(days=1), True),
        (90, timedelta(hours=23), False),
        (90, None, True),
    ],
)
def test_a_week_with_30_percent_or_less_left_warns_unless_it_resets_before_the_next_digest(used, reset_in, low):
    week: dict[str, Any] = {"label": "Week", "usedPercent": used}
    if reset_in is not None:
        week["resetAt"] = _ms(NOW + reset_in)
    quota = fd.parse_quota(_usage_status({"label": "5h", "usedPercent": 99, "resetAt": _ms(NOW)}, week), _ms(NOW))
    doc = fd.build_digest([], [], now_ms=_ms(NOW), days=7, prefixes=[], quota=quota)
    [window] = doc["quota"]["windows"]
    assert (window["window"], window["usedPercent"], window["low"]) == ("Week", used, low)
    md = fd.render_markdown(doc).splitlines()
    warning = [line for line in md if line.startswith("**Quota warning:**")]
    assert bool(warning) == low
    if low:
        assert md.index(warning[0]) == 2
        assert f"OpenAI Week has {100 - used}% left" in warning[0]


def test_the_quota_section_shows_each_weekly_window_and_provider_errors():
    raw = _usage_status({"label": "Week", "usedPercent": 45, "resetAt": _ms(NOW + timedelta(days=4, hours=7))})
    raw["providers"].append({"provider": "anthropic", "displayName": "Claude", "windows": [], "error": "HTTP 401"})
    doc = fd.build_digest([], [], now_ms=_ms(NOW), days=7, prefixes=[], quota=fd.parse_quota(raw, _ms(NOW)))
    assert doc["quota"]["checkedAt"] == _iso(NOW)
    md = fd.render_markdown(doc)
    assert "## Model quota" in md
    assert "- OpenAI Week: 45% used, resets 2026-10-21 (4.3 days), checked " + _iso(NOW) in md
    assert "- Claude: HTTP 401" in md
    assert "Quota warning" not in md
    assert "## Model quota" not in fd.render_markdown(fd.build_digest([], [], now_ms=_ms(NOW), days=7, prefixes=[]))


def _usage_row(key: str, total: int | None, *, fresh: int = 0, cost: float = 0.0, priced: bool = False) -> dict[str, Any]:
    """One ``sessions.usage`` row; ``total`` None is a row the Gateway was still computing."""
    row: dict[str, Any] = {"key": key, "agentId": key.split(":")[1], "modelProvider": "openai", "model": "gpt-6.1-sol"}
    if total is None:
        row.update(usage=None, computing=True)
    else:
        row["usage"] = {"totalTokens": total, "input": fresh - 10, "output": 10, "totalCost": cost,
                        "missingCostEntries": 0 if priced else 3}
    return row


def test_verifier_runs_are_reported_per_round_from_the_gateway_session_usage():
    a8, b8 = CARD_A[:8], CARD_B[:8]
    rows = [
        _usage_row(f"agent:verifier:verify-{a8}-r1-v0", 1_200_000, fresh=46_000),
        _usage_row(f"agent:verifier:verify-{a8}-r0-v0", 900_000, fresh=30_000),
        _usage_row(f"agent:verifier-claude:verify-{a8}-r1-x1", 2_100_000, fresh=80_000, cost=1.234, priced=True),
        _usage_row(f"agent:verifier:verify-{a8}-r1-v1", None),
        _usage_row(f"agent:verifier:verify-{a8}-r1-v0-f2", 300_000, fresh=10_000),
        _usage_row(f"agent:verifier:verify-{a8}-r1-v2-f1-p1", 100_000, fresh=5_000),
        _usage_row(f"agent:verifier:verify-{b8}-r0-v0", 5),
        _usage_row(f"agent:chef:verify-{a8}-notes", 7),
    ]
    runs = fd.parse_verifier_runs({"sessions": rows})
    cards = fd.parse_cards({"cards": [_card(CARD_A, "Card A", [], published=_at(11, 0)),
                                      _card(CARD_GONE, "Card C", [], published=_at(11, 0))]})
    doc = fd.build_digest(cards, [], now_ms=_ms(NOW), days=7, prefixes=[], verifier_runs=runs)
    by = _by_id(doc)
    assert by[CARD_GONE]["verifierRuns"] == []
    got = [(r["round"], r["slot"], r["tokens"], r["freshTokens"], r["costUsd"]) for r in by[CARD_A]["verifierRuns"]]
    assert got == [
        (0, "verifier", 900_000, 30_000, None),
        (1, "verifier", 1_200_000, 46_000, None),
        (1, "verifier", 300_000, 10_000, None),
        (1, "verifier", None, None, None),
        (1, "verifier", 100_000, 5_000, None),
        (1, "cross", 2_100_000, 80_000, 1.234),
    ]
    assert by[CARD_A]["verifierRuns"][0]["model"] == "openai/gpt-6.1-sol"
    md = fd.render_markdown(doc)
    assert "## Verifier runs" in md
    assert "- Card A round 0: verifier 900k tokens (30k fresh)\n" in md
    assert ("- Card A round 1: verifier 1.20M tokens (46k fresh); "
            "verifier 300k tokens (10k fresh); verifier usage not computed yet; "
            "verifier 100k tokens (5k fresh); cross-verifier 2.10M tokens (80k fresh), $1.23") in md
    assert "Card C" not in md.split("## Verifier runs")[1]
    assert "6 verifier runs, 4.60M tokens (171k fresh); 1 not computed yet." in md
    no_input = fd.build_digest(cards, [], now_ms=_ms(NOW), days=7, prefixes=[])
    assert all(c["verifierRuns"] is None for c in no_input["cards"])
    assert "## Verifier runs" not in fd.render_markdown(no_input)


@pytest.mark.parametrize("raw", [[], {"providers": "x"}])
def test_malformed_quota_raises_the_digest_error(raw):
    with pytest.raises(fd.DigestError, match="usage.status"):
        fd.parse_quota(raw, _ms(NOW))


@pytest.mark.parametrize("raw", [[], {"sessions": "x"}])
def test_malformed_session_usage_raises_the_digest_error(raw):
    with pytest.raises(fd.DigestError, match="sessions.usage"):
        fd.parse_verifier_runs(raw)


# ---------------------------------------------------------------- CLI
_METRICS = {
    "type": ["object", "null"],
    "additionalProperties": False,
    "required": ["peakContext", "compactions", "costUsd", "tokens", "requests", "calls", "errors", "retries",
                 "delays", "edits", "verify", "stops", "skills"],
    "properties": {
        **{k: {"type": "integer"} for k in ("peakContext", "compactions", "tokens", "requests", "calls",
                                            "retries", "delays", "edits")},
        "costUsd": {"type": "number"},
        "errors": {"type": "object", "additionalProperties": False, "required": ["total", "bySource", "byClass"],
                   "properties": {"total": {"type": "integer"},
                                  "bySource": {"type": "object", "additionalProperties": {"type": "integer"}},
                                  "byClass": {"type": "object", "additionalProperties": {"type": "integer"}}}},
        "verify": {"type": "object", "additionalProperties": False,
                   "required": ["afterLastEdit", "verbsAfterLastEdit", "runsAfterLastEdit",
                                "failedAfterLastEdit", "lastVerifyFailed"],
                   "properties": {"afterLastEdit": {"type": ["boolean", "null"]},
                                  "verbsAfterLastEdit": {"type": "array", "items": {"type": "string"}},
                                  "runsAfterLastEdit": {"type": "integer"},
                                  "failedAfterLastEdit": {"type": "integer"},
                                  "lastVerifyFailed": {"type": ["boolean", "null"]}}},
        "stops": {"type": "object", "additionalProperties": False, "required": ["permissionDenied", "blocked"],
                  "properties": {"permissionDenied": {"type": "integer"}, "blocked": {"type": "integer"}}},
        "skills": {"type": "object", "additionalProperties": {
            "type": "object", "additionalProperties": False, "required": ["calls", "failed"],
            "properties": {"calls": {"type": "integer"}, "failed": {"type": "integer"}}}},
    },
}
_STR_OR_NULL = {"type": ["string", "null"]}
DIGEST_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["schema", "builtAt", "window", "cards", "unmatchedSessions", "nodes", "quota"],
    "properties": {
        "schema": {"const": "agentplay-factory-digest/v1"},
        "builtAt": {"type": "string"},
        "window": {"type": "object", "additionalProperties": False, "required": ["from", "to", "days"],
                   "properties": {"from": {"type": "string"}, "to": {"type": "string"}, "days": {"type": "integer"}}},
        "unmatchedSessions": {"type": "array", "items": {"type": "string"}},
        "quota": {"type": ["object", "null"], "additionalProperties": False,
                  "required": ["checkedAt", "windows", "errors"],
                  "properties": {
                      "checkedAt": _STR_OR_NULL,
                      "windows": {"type": "array", "items": {
                          "type": "object", "additionalProperties": False,
                          "required": ["provider", "displayName", "window", "usedPercent", "resetAt", "daysToReset",
                                       "low"],
                          "properties": {"provider": {"type": "string"}, "displayName": {"type": "string"},
                                         "window": {"type": "string"}, "usedPercent": {"type": "number"},
                                         "resetAt": _STR_OR_NULL, "daysToReset": {"type": ["number", "null"]},
                                         "low": {"type": "boolean"}}}},
                      "errors": {"type": "object", "additionalProperties": {"type": "string"}}}},
        "nodes": {"type": "object", "additionalProperties": {
            "type": "object", "additionalProperties": False, "required": ["pulledAt", "skills"],
            "properties": {"pulledAt": _STR_OR_NULL, "skills": {"type": "array", "items": {"type": "string"}}}}},
        "cards": {"type": "array", "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["cardId", "title", "labels", "status", "publishedAt", "pullRequestUrl", "headCommit",
                         "baseCommit", "reworkRound", "reviews", "sessions", "totals", "attempts", "unattributed",
                         "flags", "skillLoadFailures", "verifierRuns"],
            "properties": {
                "cardId": {"type": "string"}, "title": {"type": "string"}, "status": {"type": "string"},
                "labels": {"type": "array", "items": {"type": "string"}},
                "publishedAt": _STR_OR_NULL, "pullRequestUrl": _STR_OR_NULL, "headCommit": _STR_OR_NULL,
                "baseCommit": _STR_OR_NULL, "reworkRound": {"type": ["integer", "null"]},
                "reviews": {"type": "array", "items": {"type": "object"}},
                "sessions": {"type": "array", "items": {"type": "string"}},
                "totals": _METRICS, "unattributed": _METRICS,
                "flags": {"type": "array", "items": {"enum": list(fd.FLAGS)}},
                "verifierRuns": {"type": ["array", "null"], "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["round", "slot", "sessionKey", "model", "tokens", "freshTokens", "costUsd"],
                    "properties": {"round": {"type": "integer"}, "slot": {"enum": ["verifier", "cross"]},
                                   "sessionKey": {"type": "string"}, "model": _STR_OR_NULL,
                                   "tokens": {"type": ["integer", "null"]},
                                   "freshTokens": {"type": ["integer", "null"]},
                                   "costUsd": {"type": ["number", "null"]}}}},
                "skillLoadFailures": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["name", "node", "installed", "installedAs", "inRepo"],
                    "properties": {"name": {"type": "string"}, "node": {"type": "string"},
                                   "installed": {"type": ["boolean", "null"]},
                                   "installedAs": {"type": "array", "items": {"type": "string"}},
                                   "inRepo": {"type": ["boolean", "null"]}}}},
                "attempts": {"type": "array", "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["id", "status", "startedAt", "endedAt", "error", "contextTokens",
                                 "transcriptOutcome", "stoppedOnDenial", "fidelity", "metrics"],
                    "properties": {
                        "id": {"type": "string"},
                        "status": {"enum": ["running", "succeeded", "failed", "blocked", "stopped"]},
                        "startedAt": {"type": "string"}, "endedAt": _STR_OR_NULL, "error": _STR_OR_NULL,
                        "contextTokens": {"type": ["integer", "null"]},
                        "transcriptOutcome": {"type": "string"},
                        "stoppedOnDenial": {"type": "boolean"},
                        "fidelity": {"enum": ["ok", "mismatch", "no_events"]},
                        "metrics": _METRICS,
                    },
                }},
            },
        }},
    },
}


def test_cli_writes_dated_and_latest_json_and_markdown(env, capsys):
    env["build"]({_stem(1): (_wb(CARD_A), [(_at(10, 1), "edit", 42000), (_at(10, 2), "pytest", 1)])})
    cards = env["tmp"] / "cards.json"
    cards.write_text(json.dumps({"cards": [
        _card(CARD_A, "Add | the rate limiter " + "x" * 80,
              [_attempt("a1", "succeeded", _at(10, 0), _at(10, 30))], published=_at(11, 0),
              pullRequestUrl="https://github.com/acme/app/pull/77"),
        _card(CARD_B, "Card B", [], published=_at(11, 0)),
    ]}))
    out = env["tmp"] / "out"
    assert cli.main(["factory-digest", "--cards", str(cards), "--out", str(out), "--now", _iso(NOW)]) == 0
    assert "2 cards" in capsys.readouterr().out
    names = sorted(p.name for p in out.iterdir())
    assert names == ["factory-2026-10-17.json", "factory-2026-10-17.md", "factory-latest.json", "factory-latest.md"]
    doc = json.loads((out / "factory-2026-10-17.json").read_text())
    jsonschema.validate(doc, DIGEST_SCHEMA)
    assert (out / "factory-latest.json").read_text() == (out / "factory-2026-10-17.json").read_text()
    md = (out / "factory-latest.md").read_text()
    assert "# Factory digest 2026-10-10 to 2026-10-17" in md
    row = next(line for line in md.splitlines() if "rate limiter" in line)
    assert "Add \\| the rate limiter" in row and "x" * 60 not in row
    assert "[#77](https://github.com/acme/app/pull/77)" in row
    assert "| 1 (succeeded) | 42k |" in row and "| yes |" in row
    assert "- **no-transcript**: Card B" in md

    assert cli.main(["factory-digest", "--cards", str(cards), "--out", str(out), "--now", _iso(NOW),
                     "--json", "--card", CARD_A[:8]]) == 0
    printed = json.loads(capsys.readouterr().out)
    jsonschema.validate(printed, DIGEST_SCHEMA)
    assert [c["cardId"] for c in printed["cards"]] == [CARD_A]
    assert printed["cards"][0]["totals"]["peakContext"] == 42000
    assert sorted(p.name for p in out.iterdir()) == sorted(
        [*names, "factory-cards-2026-10-17.json", "factory-cards-2026-10-17.md"])
    assert json.loads((out / "factory-cards-2026-10-17.json").read_text()) == printed
    assert json.loads((out / "factory-latest.json").read_text()) == doc


def test_card_prints_and_leaves_the_nightly_files_alone(env, capsys):
    env["build"]({_stem(1): (_wb(CARD_A), [(_at(10, 1), "edit", 1)])})
    cards = env["tmp"] / "cards.json"
    cards.write_text(json.dumps({"cards": [_card(CARD_A, "Card A", [], published=_at(11, 0)),
                                           _card(CARD_B, "Card B", [], published=_at(11, 0))]}))
    digests = env["sm"] / "digests"
    assert cli.main(["factory-digest", "--cards", str(cards), "--now", _iso(NOW)]) == 0
    nightly = sorted(digests.iterdir())
    capsys.readouterr()

    assert cli.main(["factory-digest", "--cards", str(cards), "--now", _iso(NOW), "--card", CARD_B[:8]]) == 0
    printed = capsys.readouterr().out
    assert printed.startswith("# Factory digest") and "Card B" in printed and "Card A" not in printed
    assert sorted(digests.iterdir()) == nightly
    latest = json.loads((digests / "factory-latest.json").read_text())
    assert [c["cardId"] for c in latest["cards"]] == [CARD_A, CARD_B]


def test_cli_reads_stdin_and_defaults_to_the_store(env, monkeypatch, capsys):
    env["build"]({_stem(1): (_wb(CARD_A), [(_at(10, 1), "edit", 1)])})
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"card": _card(CARD_A, "A", [], published=_at(11, 0))})))
    assert cli.main(["factory-digest", "--cards", "-", "--now", _iso(NOW), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["cards"][0]["sessions"] == [_sid(1)]
    assert (env["sm"] / "digests" / "factory-latest.md").is_file()


def test_cli_reads_quota_and_session_usage_files(env, capsys):
    cards = env["tmp"] / "cards.json"
    cards.write_text(json.dumps({"cards": [_card(CARD_A, "Card A", [], published=_at(11, 0))]}))
    quota = env["tmp"] / "quota.json"
    quota.write_text(json.dumps(_usage_status({"label": "Week", "usedPercent": 75,
                                               "resetAt": _ms(NOW + timedelta(days=2))})))
    usage = env["tmp"] / "usage.json"
    usage.write_text(json.dumps({"sessions": [_usage_row(f"agent:verifier:verify-{CARD_A[:8]}-r0-v0", 10)]}))
    argv = ["factory-digest", "--cards", str(cards), "--now", _iso(NOW), "--out", str(env["tmp"] / "out"),
            "--quota", str(quota), "--session-usage", str(usage)]
    assert cli.main(argv) == 0
    doc = json.loads((env["tmp"] / "out" / "factory-latest.json").read_text())
    jsonschema.validate(doc, DIGEST_SCHEMA)
    assert doc["quota"]["windows"][0]["low"] is True
    assert [r["tokens"] for r in doc["cards"][0]["verifierRuns"]] == [10]
    capsys.readouterr()

    usage.write_text("not json")
    assert cli.main(argv) == 1
    assert "can't read sessions.usage" in capsys.readouterr().err


def test_cli_reports_a_malformed_cards_file(env, capsys):
    bad = env["tmp"] / "bad.json"
    bad.write_text('{"cards": [{"title": "no id"}]}')
    assert cli.main(["factory-digest", "--cards", str(bad), "--now", _iso(NOW)]) == 1
    assert "has no id" in capsys.readouterr().err
    assert not (env["sm"] / "digests").exists()


@pytest.mark.parametrize("picked", [[], ["--card", CARD_A[:8]]])
def test_cli_reports_an_unwritable_out_folder(env, capsys, picked):
    cards = env["tmp"] / "cards.json"
    cards.write_text(json.dumps({"cards": [_card(CARD_A, "A", [], published=_at(11, 0))]}))
    blocker = env["tmp"] / "a-file"
    blocker.write_text("")
    argv = ["factory-digest", "--cards", str(cards), "--now", _iso(NOW), "--out", str(blocker / "digests"), *picked]
    assert cli.main(argv) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("agentplay: can't write the digest:") and captured.out == ""


def test_the_factory_model_is_priced(env):
    st = env["build"]({_stem(1): (_wb(CARD_A), [(_at(10, 1), "edit", 1_000_000)])})
    doc = _digest(st, [_card(CARD_A, "priced", [], published=_at(11, 0))])
    # 1M input tokens at Sonnet 5.5's $2/MTok, plus 5 output tokens
    assert _by_id(doc)[CARD_A]["totals"]["costUsd"] == pytest.approx(2.0, abs=0.001)
