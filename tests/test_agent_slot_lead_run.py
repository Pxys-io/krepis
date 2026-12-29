"""The host half of an API lead run: claim each start once, prove isolation before the run, and record or apply
only a plan for the run's own repository and listed track through the bot."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from krepis.agent_slot import agent_folder, lead_run, network, swap
from krepis.agent_slot.settings import LeadBot

AGENT = "gen"
FIRE = "0123456789abcdef"
BOT = LeadBot(function="example-bot:leads", role="example-invoke", owner="example")
RUNS_TARGET = f"/var/lib/agent/{lead_run.RUNS}"
TRACKS = [{"runner": "api", "repo": "example/tools", "number": 7},
          {"runner": "api", "repo": "example/library", "number": 9},
          {"runner": "routine", "repo": "example/tools", "number": 8}]


def done(argv, stdout="", code=0):
    return subprocess.CompletedProcess(argv, code, stdout, "")


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    runs = tmp_path / "state" / lead_run.RUNS
    runs.mkdir(parents=True)
    return runs


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "agens.json"
    path.write_text(json.dumps({"leads": {"tracks": TRACKS, "run": {"out_path": f"/var/lib/agent/{lead_run.RUNS}"}}}))
    return path


@pytest.fixture(autouse=True)
def isolated_probe(monkeypatch):
    monkeypatch.setattr(network, "probe", lambda *a, **k: network.Isolation((), (), {"probed": 5}))


def plan(*actions):
    """A plan as Agens writes it: each action named by `kind` or `action`, its repository optional."""
    return list(actions) or [
        {"kind": "comment", "number": 12, "body": "Done."},
        {"kind": "edit_issue", "number": 12, "labels_add": ["done"]},
        {"action": "blocked_by", "repo": "example/tools", "number": 12, "by": 3},
    ]


def sent():
    """The bot requests the default plan becomes."""
    return [
        {"action": "issue-comment", "repo": "tools", "number": 12, "body": "Done."},
        {"action": "issue-edit", "repo": "tools", "number": 12, "labels_add": ["done"]},
        {"action": "issue-blocked-by", "repo": "tools", "number": 12, "by": 3},
    ]


def result(**fields):
    return {"fire": FIRE, "track": "example/tools#7", "actions": plan(), "stopped": "Planned #12.", **fields}


def setup_run(folder, written=None, aws=None):
    """A claimed start, and a command that answers the AWS probe and writes the run's result."""
    (folder / f"claimed-{FIRE}.json").write_text(json.dumps({"fire": FIRE, "track": "example/tools#7"}))
    calls = []

    def command(argv, *, timeout):
        calls.append(argv)
        if argv[-2:] == ["-e", lead_run.AWS_PROBE]:
            return done(argv, json.dumps(aws or {"env": [], "files": []}))
        if "lead" in argv and "run" in argv:
            (folder / f"{FIRE}.json").write_text(written if isinstance(written, str) else json.dumps(
                written if written is not None else result()))
            return done(argv)
        raise AssertionError(argv)
    return calls, command


def finish(folder, config, command, asked, ask=None, apply="record"):
    def answer(request):
        asked.append(request)
        return {"outcome": "ok", "run_id": f"run-{len(asked)}"}
    return lead_run.finish(agent=AGENT, fire=FIRE, command=command, podman="podman", container="agent-gen",
                           entrypoint=["node", "cli.js"], config_target="/etc/agens.json", config_source=config,
                           folder=folder, runs_target=RUNS_TARGET, bot=BOT, ask=ask or answer, apply=apply)


def test_each_start_is_claimed_once_and_starts_its_own_run_unit(folder: Path) -> None:
    (folder / f"start-{FIRE}.json").write_text("{}")
    (folder / "start-..%2f.json").write_text("{}")
    calls = []
    started, failed = lead_run.dispatch(folder, AGENT, lambda argv, *, timeout: calls.append(argv) or done(argv),
                                      swap_root=folder.parent / "swap")
    assert (started, failed) == ([FIRE], ["start_name_refused"])
    assert calls == [["systemctl", "start", "--no-block", f"agent-lead-{AGENT}@run-{FIRE}.service"]]
    assert (folder / f"claimed-{FIRE}.json").exists()
    assert lead_run.dispatch(folder, AGENT, lambda argv, *, timeout: done(argv), swap_root=folder.parent / "swap") == ([], ["start_name_refused"])


def test_leads_apply_defaults_to_record_and_accepts_only_record_or_apply():
    from krepis.agent_slot.settings import LeadSettings

    assert LeadSettings().apply == "record"
    assert LeadSettings(apply="apply").apply == "apply"
    with pytest.raises(ValueError, match="apply"):
        LeadSettings(apply="send")


def test_a_run_records_its_plan_as_planned_and_sends_nothing_under_record(folder, config):
    calls, command = setup_run(folder)
    asked = []
    outcome = finish(folder, config, command, asked)
    assert asked == [] and outcome["aws_visible"] == 0
    assert (outcome["planned"], outcome["applied"], outcome["refused"]) == (3, 0, 0)
    assert outcome["run_id"] == FIRE
    assert calls[1][:4] == ["podman", "exec", "agent-gen", "node"] and calls[1][-5:-2] == ["run", "--fire", FIRE]
    assert sorted(path.name for path in folder.iterdir()) == [f"done-{FIRE}.json", f"outcome-{FIRE}.json"]
    assert json.loads((folder / f"outcome-{FIRE}.json").read_text()) == {
        "fire": FIRE, "outcome": "planned", "item": 12, "track": "example/tools#7",
        "actions": [{**action, "outcome": "planned"} for action in sent()]}


def test_a_long_comment_is_kept_in_the_run_s_file_and_never_splits_its_journal_line(folder, config):
    comment = {**plan()[0], "body": "é" * 60000}
    written = json.dumps(result(actions=[comment]), ensure_ascii=False)
    assert len(json.dumps(finish(folder, config, setup_run(folder, written)[1], []))) < 1000
    path = folder / f"outcome-{FIRE}.json"
    assert json.loads(path.read_text())["actions"] == [{**sent()[0], "body": "é" * 60000, "outcome": "planned"}]
    ended = path.stat().st_mtime
    [row] = lead_run.ledger(folder, AGENT, ended)
    assert (row["step"], row["item"]) == ("review", "example/tools#12")
    assert lead_run.ledger(folder, AGENT, ended + lead_run.LEDGER_KEEP_S + 1) == []


def test_a_run_applies_its_plan_as_ordered_bot_requests_under_apply(folder, config):
    calls, command = setup_run(folder)
    asked = []
    outcome = finish(folder, config, command, asked, apply="apply")
    assert asked == sent()
    assert (outcome["planned"], outcome["applied"], outcome["refused"]) == (3, 3, 0)
    assert outcome["run_id"] == FIRE
    assert json.loads((folder / f"outcome-{FIRE}.json").read_text()) == {
        "fire": FIRE, "outcome": "applied", "item": 12, "track": "example/tools#7",
        "actions": [{**action, "outcome": "applied"} for action in sent()]}


@pytest.mark.parametrize(("written", "code"), [
    (result(actions=plan({"kind": "comment", "repo": "other/tools", "number": 12, "body": "No."})),
     "lead_repo_refused"),
    (result(repo="other/tools"), "lead_repo_refused"),
    (result(actions=plan({"kind": "merge", "number": 12})), "lead_result_refused"),
    (result(actions=plan({"action": "comment", "repo": "tools", "issue": 12, "body": "an old name"},
                         {"kind": "close", "number": 12})), "lead_result_refused"),
    (result(actions=[{"kind": "comment", "number": i, "body": "x"} for i in range(1, lead_run.MAX_ACTIONS + 2)]),
     "lead_result_refused"),
    (result(actions={"kind": "comment", "number": 12, "body": "x"}), "lead_result_refused"),
    (result(track="example/library#9"), "lead_result_refused"),
    (result(fire="fedcba9876543210"), "lead_result_refused"),
    (result(stopped=None), "lead_result_refused"),
    ("[1, 2]", "lead_result_refused"),
    ("not json", "lead_result_refused"),
])
def test_a_run_naming_another_repository_or_an_unknown_action_sends_nothing(folder, config, written, code):
    asked = []
    with pytest.raises(lead_run.Refused) as refused:
        finish(folder, config, setup_run(folder, written=written)[1], asked, apply="apply")
    assert refused.value.code == code and asked == []
    detail = refused.value.detail
    assert (detail["fire"], detail["run_id"], detail["planned"], detail["applied"], detail["refused"]) == (
        FIRE, FIRE, 0, 0, 0)


def test_a_track_owned_elsewhere_or_unlisted_sends_nothing(folder, config):
    asked = []
    with pytest.raises(lead_run.Refused, match="lead_repo_refused"):
        lead_run.finish(agent=AGENT, fire=FIRE, command=setup_run(folder)[1], podman="podman", container="c",
                        entrypoint=["node"], config_target="/c", config_source=config, folder=folder,
                        runs_target=RUNS_TARGET, bot=BOT.model_copy(update={"owner": "other"}), ask=lambda r: asked.append(r) or {})
    config.write_text(json.dumps({"leads": {"tracks": TRACKS[2:], "run": {"out_path": RUNS_TARGET}}}))
    with pytest.raises(lead_run.Refused, match="track_not_listed"):
        finish(folder, config, setup_run(folder)[1], asked)
    assert asked == []


@pytest.mark.parametrize("kind", ["folder", "pipe"])
def test_a_result_that_is_not_a_file_is_refused_and_leaves_nothing_open(tmp_path, kind):
    (os.mkdir if kind == "folder" else os.mkfifo)(tmp_path / "x.json")
    folder = agent_folder.open_folder(tmp_path)
    before = os.listdir("/proc/self/fd")
    with pytest.raises(ValueError, match="regular"):
        agent_folder.read(folder, "x.json", 10)
    assert len(os.listdir("/proc/self/fd")) == len(before)
    os.close(folder)


def test_a_link_left_in_place_of_the_result_is_never_followed(folder, config, tmp_path):
    secret = tmp_path / "elsewhere"
    secret.write_text(json.dumps(result()))
    calls, command = setup_run(folder)

    def linked(argv, *, timeout):
        answer = command(argv, timeout=timeout)
        if "lead" in argv and "run" in argv:
            (folder / f"{FIRE}.json").unlink()
            (folder / f"{FIRE}.json").symlink_to(secret)
        return answer
    with pytest.raises(lead_run.Refused, match="lead_result_missing"):
        finish(folder, config, linked, [])


def test_no_run_starts_while_the_container_can_see_aws_credentials_or_reach_the_metadata_service(folder, config,
                                                                                                 monkeypatch):
    calls, command = setup_run(folder, aws={"env": ["AWS_ACCESS_KEY_ID"], "files": []})
    with pytest.raises(lead_run.Refused, match="aws_credentials_visible"):
        finish(folder, config, command, [])
    assert not any("run" in argv for argv in calls)
    monkeypatch.setattr(network, "probe", lambda *a, **k: network.Isolation(
        (f"{network.ISOLATION_BREACHED}: 169.254.169.254",), (), {}))
    calls, command = setup_run(folder)
    with pytest.raises(lead_run.Refused, match="isolation_unproven"):
        finish(folder, config, command, [])
    assert calls == []


def test_a_run_refuses_without_the_bot_or_an_out_path_the_host_reads(folder, config):
    with pytest.raises(lead_run.Refused, match="lead_bot_not_configured"):
        lead_run.finish(agent=AGENT, fire=FIRE, command=setup_run(folder)[1], podman="podman", container="c",
                        entrypoint=["node"], config_target="/c", config_source=config, folder=folder,
                        runs_target=RUNS_TARGET, bot=None,
                        ask=lambda r: {})
    for elsewhere in ("/var/lib/agent/elsewhere", f"/var/lib/other/{lead_run.RUNS}"):
        config.write_text(json.dumps({"leads": {"tracks": TRACKS, "run": {"out_path": elsewhere}}}))
        with pytest.raises(lead_run.Refused, match="lead_out_path_refused"):
            finish(folder, config, setup_run(folder)[1], [])


def test_the_lead_brief_and_run_folder_are_pinned_by_the_host_never_named_in_the_committed_config(tmp_path):
    from krepis.agent_slot import slot

    role = tmp_path / "role"
    (role / "jobs").mkdir(parents=True)
    (role / "CONTEXT.md").write_text("brief")
    committed = {"state_path": "/var/lib/agent/state.db", "leads": {"tracks": TRACKS[:1], "run": {"model": "m"}}}
    with pytest.raises(ValueError, match="live.lead_brief"):
        slot.pin_role(committed, role)
    (role / "lead-brief.md").write_text("work one item")
    run = slot.pin_role(committed, role)["leads"]["run"]
    assert run["brief_path"] == f"{slot.ROLE_DIR}/lead-brief.md" and len(run["brief_sha256"]) == 64
    assert run["out_path"] == f"/var/lib/agent/{lead_run.RUNS}" and run["workdir"] == f"/var/lib/agent/{lead_run.WORK}"
    assert slot.slot_config(committed, role)["leads"]["run"]["out_path"] == f"{slot.SLOT_MOUNT}/state/{lead_run.RUNS}"
    for named in ({"out_path": "/elsewhere"}, {"brief_path": "/x"}, {"workdir": "/w"}):
        with pytest.raises(ValueError, match="takes its brief"):
            slot.pin_role({**committed, "leads": {"run": {"model": "m", **named}}}, role)
    with pytest.raises(ValueError, match="needs config leads.run"):
        slot.pin_role({"state_path": "/s/state.db"}, role)


def test_the_run_folder_replaced_by_a_link_is_never_followed(folder: Path, config: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / f"start-{FIRE}.json").write_text("{}")
    folder.rmdir()
    folder.symlink_to(elsewhere)
    assert lead_run.dispatch(folder, AGENT, lambda argv, *, timeout: done(argv), swap_root=folder.parent / "swap") == ([], ["runs_folder_refused"])
    assert (elsewhere / f"start-{FIRE}.json").exists()
    with pytest.raises(lead_run.Refused, match="runs_folder_refused"):
        finish(folder, config, lambda argv, *, timeout: done(argv), [])


def test_a_bot_call_that_raises_is_a_fixed_reason_and_applies_nothing(folder, config):
    asked = []

    def broken(request):
        asked.append(request)
        raise TimeoutError("read timed out")
    with pytest.raises(lead_run.Refused, match="bot_issue_comment_unanswered"):
        finish(folder, config, setup_run(folder)[1], [], ask=broken, apply="apply")
    assert [request["action"] for request in asked] == ["issue-comment"]


def test_an_unanswered_call_preserves_earlier_changes_and_stops_the_plan(folder, config):
    asked = []

    def broken(request):
        asked.append(request)
        if len(asked) == 2:
            raise TimeoutError("read timed out")
        return {"outcome": "ok"}

    command = setup_run(folder)[1]
    with pytest.raises(lead_run.Refused, match="bot_issue_edit_unanswered") as failed:
        finish(folder, config, command, asked, ask=broken, apply="apply")
    assert asked == sent()[:2]
    detail = failed.value.detail
    assert (detail["fire"], detail["run_id"], detail["planned"], detail["applied"], detail["refused"]) == (
        FIRE, FIRE, 3, 1, 0)
    outcome = json.loads((folder / f"outcome-{FIRE}.json").read_text())
    assert (outcome["outcome"], outcome["reason"]) == ("failed", "bot_issue_edit_unanswered")
    assert outcome["actions"] == [{**sent()[0], "outcome": "applied"},
                                  {**sent()[1], "outcome": "unanswered"},
                                  {**sent()[2], "outcome": "planned"}]


@pytest.mark.parametrize("denied", [1, 3])
def test_bot_refusals_fail_the_run_and_stop_its_ledger_row(folder, config, denied):
    asked = []

    def answer(request):
        asked.append(request)
        if len(asked) <= denied:
            return {"outcome": "refused", "reason": "denied"}
        return {"outcome": "ok"}

    with pytest.raises(lead_run.Refused, match="bot_issue_comment_refused") as failed:
        finish(folder, config, setup_run(folder)[1], asked, ask=answer, apply="apply")
    assert asked == sent()
    detail = failed.value.detail
    assert (detail["planned"], detail["applied"], detail["refused"]) == (3, 3 - denied, denied)
    outcome = json.loads((folder / f"outcome-{FIRE}.json").read_text())
    assert outcome["outcome"] == "failed"
    assert outcome["actions"][:denied] == [
        {**action, "outcome": "refused", "reason": "denied"} for action in sent()[:denied]]
    assert outcome["actions"][denied:] == [{**action, "outcome": "applied"} for action in sent()[denied:]]
    [row] = lead_run.ledger(folder, AGENT, time.time())
    assert (row["step"], row["reason"], row["item"]) == ("stopped", "bot_issue_comment_refused", "example/tools#12")


def test_a_run_unit_outlasts_its_setup_run_and_every_bot_call():
    assert lead_run.UNIT_LIMIT_S >= lead_run.SETUP_S + lead_run.RUN_LIMIT_S + lead_run.MAX_ACTIONS * lead_run.BOT_CALL_S


def test_a_start_whose_claim_cannot_be_taken_fails_the_check(folder: Path) -> None:
    (folder / f"start-{FIRE}.json").write_text("{}")
    (folder / f"claimed-{FIRE}.json").mkdir()
    (folder / f"claimed-{FIRE}.json" / "x").write_text("")
    assert lead_run.dispatch(folder, AGENT, lambda argv, *, timeout: done(argv), swap_root=folder.parent / "swap") == (
        [], [f"start_claim_failed: {FIRE}"])


def test_a_run_that_stops_without_a_change_keeps_agens_s_code_in_the_failure(folder, config):
    """The run's own code reaches the journal, so the failure page's reason is there, not only an exit status."""
    calls, command = setup_run(folder)
    settled = {"event": "lead_run_settled", "fire": FIRE, "outcome": "failed", "error": "lead_no_change"}

    def stopped(argv, *, timeout):
        if "lead" in argv and "run" in argv:
            return done(argv, "noise\n" + json.dumps(settled) + "\n", 1)
        return command(argv, timeout=timeout)
    with pytest.raises(lead_run.Refused) as refused:
        finish(folder, config, stopped, [])
    assert (refused.value.code, refused.value.detail["agens"]) == ("lead_failed", settled)
    # The host's refusal reaches Agens, so its lead check never counts a run that opened nothing as done.
    assert json.loads((folder / f"outcome-{FIRE}.json").read_text()) == {
        "fire": FIRE, "outcome": "failed", "reason": "lead_failed"}


def test_the_wiki_prompt_scan_rules_and_folders_are_pinned_by_the_host_never_named_in_the_committed_config(tmp_path):
    """A committed wiki path could drift from the folders the nightly job mounts, and the bench would read live notes."""
    from krepis.agent_slot import slot

    role = tmp_path / "role"
    (role / "jobs").mkdir(parents=True)
    (role / "CONTEXT.md").write_text("brief")
    committed = {"state_path": "/var/lib/agent/state.db", "wiki": {"author": "gen", "notes_bytes": 4096}}
    with pytest.raises(ValueError, match="live.wiki"):
        slot.pin_role(committed, role)
    (role / "wiki-prompt.md").write_text("merge the notes")
    (role / "wiki-scan-rules.toml").write_text("[extend]\nuseDefault = true\n")
    wiki = slot.pin_role(committed, role)["wiki"]
    assert wiki == {"author": "gen", "notes_bytes": 4096, "repo_path": "/var/lib/agent/wiki",
                    "inbox_path": "/var/lib/agent/wiki-inbox", "prompt_path": f"{slot.ROLE_DIR}/wiki-prompt.md",
                    "prompt_sha256": wiki["prompt_sha256"], "secret_scan_config": f"{slot.ROLE_DIR}/wiki-scan-rules.toml"}
    assert len(wiki["prompt_sha256"]) == 64
    assert slot.slot_config(committed, role)["wiki"]["inbox_path"] == f"{slot.SLOT_MOUNT}/state/wiki-inbox"
    for named in ({"repo_path": "/x"}, {"inbox_path": "/x"}, {"prompt_path": "/x"}, {"secret_scan_config": "/x"}):
        with pytest.raises(ValueError, match="takes its prompt"):
            slot.pin_role({**committed, "wiki": {"author": "gen", **named}}, role)
    with pytest.raises(ValueError, match="needs config wiki"):
        slot.pin_role({"state_path": "/s/state.db"}, role)


def test_report_rules_and_outbox_are_pinned_by_the_host_never_named_in_the_committed_config(tmp_path):
    """A committed outbox could drift from the state folder the wiki job mounts, and reports would never publish."""
    from krepis.agent_slot import slot

    role = tmp_path / "role"
    (role / "jobs").mkdir(parents=True)
    (role / "CONTEXT.md").write_text("brief")
    committed = {"state_path": "/var/lib/agent/state.db", "reports": {"link_base": "https://example.com/reports"}}
    with pytest.raises(ValueError, match="live.reports"):
        slot.pin_role(committed, role)
    (role / "report-rules.md").write_text("one or two pages")
    reports = slot.pin_role(committed, role)["reports"]
    assert reports == {"link_base": "https://example.com/reports", "rules_path": f"{slot.ROLE_DIR}/report-rules.md",
                       "rules_sha256": reports["rules_sha256"], "outbox_path": "/var/lib/agent/reports-outbox"}
    assert slot.slot_config(committed, role)["reports"]["outbox_path"] == f"{slot.SLOT_MOUNT}/state/reports-outbox"
    for named in ({"rules_path": "/x"}, {"outbox_path": "/x"}):
        with pytest.raises(ValueError, match="takes its rules"):
            slot.pin_role({**committed, "reports": named}, role)
    with pytest.raises(ValueError, match="needs config reports"):
        slot.pin_role({"state_path": "/s/state.db"}, role)


def _file(folder: Path, name: str, body: dict[str, object], *, mtime: float | None = None) -> None:
    path = folder / name
    path.write_text(json.dumps(body))
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def test_the_leads_record_shows_each_run_s_step_from_the_host_s_own_files(tmp_path: Path) -> None:
    """Brian could not see where Gen's lead runs stood (2026-12-26): each run is one row, written without a model."""
    runs = tmp_path / "lead-runs"
    runs.mkdir()
    now = time.time()
    track = "acme/widgets#7"
    _file(runs, "start-" + "a" * 16 + ".json", {"fire": "a" * 16, "track": track, "run": 2, "runs": 3})
    _file(runs, "claimed-" + "b" * 16 + ".json", {"fire": "b" * 16, "track": track})
    _file(runs, "done-" + "c" * 16 + ".json", {"fire": "c" * 16, "track": track})
    _file(runs, "outcome-" + "c" * 16 + ".json", {"fire": "c" * 16, "outcome": "opened", "item": 12,
                                                    "url": "https://example.com/pull/5", "track": track})
    _file(runs, "claimed-" + "d" * 16 + ".json", {"fire": "d" * 16, "track": track})
    _file(runs, "outcome-" + "d" * 16 + ".json", {"fire": "d" * 16, "outcome": "failed", "reason": "lead_result_refused"})
    _file(runs, "claimed-" + "e" * 16 + ".json", {"fire": "e" * 16, "track": track})
    _file(runs, "outcome-" + "e" * 16 + ".json", {"fire": "e" * 16, "outcome": "failed", "reason": "x"},
          mtime=now - lead_run.LEDGER_KEEP_S - 60)
    (runs / "notes.txt").write_text("ignored")
    rows = {row["fire"]: row for row in lead_run.ledger(runs, "gen", now)}
    assert {fire: row["step"] for fire, row in rows.items()} == {
        "a" * 16: "waiting", "b" * 16: "working", "c" * 16: "review", "d" * 16: "stopped"}
    assert (rows["a" * 16]["run"], rows["a" * 16]["runs"], rows["a" * 16]["item"]) == (2, 3, None)
    assert (rows["c" * 16]["item"], rows["c" * 16]["pull"]) == ("acme/widgets#12", "https://example.com/pull/5")
    assert rows["d" * 16]["reason"] == "lead_result_refused" and rows["d" * 16]["ended"] is not None
    assert all(row["who"] == "gen" and row["track"] == track for row in rows.values())


def test_a_run_whose_unit_died_without_an_outcome_reads_as_stopped_not_working_forever(tmp_path: Path) -> None:
    runs = tmp_path / "lead-runs"
    runs.mkdir()
    _file(runs, "claimed-" + "b" * 16 + ".json", {"fire": "b" * 16, "track": "acme/widgets#7"})
    [row] = lead_run.ledger(runs, "gen", time.time() + lead_run.UNIT_LIMIT_S + 1)
    assert (row["step"], row["reason"]) == ("stopped", "run_unit_lost")


def test_an_unreadable_run_file_fails_the_record_instead_of_dropping_the_run(tmp_path: Path) -> None:
    runs = tmp_path / "lead-runs"
    runs.mkdir()
    (runs / ("claimed-" + "b" * 16 + ".json")).write_text("not json")
    with pytest.raises(lead_run.Refused, match="lead_ledger_unreadable"):
        lead_run.ledger(runs, "gen", time.time())


def test_a_start_waits_while_a_swap_holds_the_leads_lock_or_its_transaction_is_pending(folder: Path) -> None:
    (folder / ("start-" + "a" * 16 + ".json")).write_text("{}")
    root = folder.parent / "swap"
    calls: list[list[str]] = []

    def command(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    with swap.leads_lock(root, shared=False):
        assert lead_run.dispatch(folder, AGENT, command, swap_root=root) == ([], [])
    assert (folder / ("start-" + "a" * 16 + ".json")).exists() and not calls
    # A swap killed mid-watch leaves its transaction pending until recover restarts the container: no run starts.
    swap.atomic_json(root / "pointer.json", {"current": None, "previous": None, "pending": True})
    assert lead_run.dispatch(folder, AGENT, command, swap_root=root) == ([], []) and not calls
    (root / "pointer.json").write_text("not json")
    assert lead_run.dispatch(folder, AGENT, command, swap_root=root) == ([], []) and not calls
    swap.atomic_json(root / "pointer.json", {"current": None, "previous": None, "pending": False})
    assert lead_run.dispatch(folder, AGENT, command, swap_root=root) == (["a" * 16], [])


def test_a_busy_server_does_not_refuse_a_run_whose_isolation_probes_take_longer_than_the_health_units_bound(
        folder, config, monkeypatch):
    # 12-27: two runs started with a heavy job on two cores; their probe exec passed 30 s and both were refused.
    bounds: list[float] = []
    monkeypatch.setattr(network, "probe", lambda *a, **k: bounds.append(k["exec_timeout"]) or network.Isolation(
        (), (), {"probed": 5}))
    calls, command = setup_run(folder)

    def timed(argv, *, timeout):
        if argv[-2:] == ["-e", lead_run.AWS_PROBE]:
            bounds.append(timeout)
        return command(argv, timeout=timeout)
    finish(folder, config, timed, [])
    assert bounds == [lead_run.EXEC_TIMEOUT_S] * 2 and lead_run.EXEC_TIMEOUT_S > network.EXEC_TIMEOUT_S
    assert lead_run.SETUP_S >= 60 + network.NFT_TIMEOUT_S + network.IP_TIMEOUT_S + network.INSPECT_TIMEOUT_S \
        + 2 * lead_run.EXEC_TIMEOUT_S


def _write(folder: Path, proposal: str, body: dict[str, object]) -> None:
    (folder / f"write-{proposal}.json").write_text(json.dumps(body))


def test_agent_write_applied(folder: Path, config: Path, capsys) -> None:
    """A write file the agent left becomes one bot request and an outcome file with the issue URL."""
    proposal = "write-0001"
    _write(folder, proposal, {
        "proposal": proposal, "run_id": "run-0001", "repo": "example/tools",
        "action": {"action": "issue-create", "title": "T", "body": "B"}})
    asked = []

    def ask(request):
        asked.append(request)
        return {"outcome": "ok", "url": "https://github.com/example/tools/issues/12"}

    records = lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT, ask=ask, apply="apply")
    assert asked == [{"action": "issue-create", "repo": "tools", "title": "T", "body": "B"}]
    assert json.loads((folder / f"outcome-{proposal}.json").read_text()) == {
        "proposal": proposal, "outcome": "done", "url": "https://github.com/example/tools/issues/12"}
    assert sorted(path.name for path in folder.iterdir()) == [f"outcome-{proposal}.json"]
    line = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert {key: line[key] for key in ("agent", "proposal", "repo", "outcome", "run_id")} == {
        "agent": AGENT, "proposal": proposal, "repo": "example/tools", "outcome": "done", "run_id": "run-0001"}
    assert records == [line]


def test_agent_write_outside_repos_refused(folder: Path, config: Path, capsys) -> None:
    """A write naming a repository outside the bot's lead repositories is refused without a request."""
    proposal = "write-0002"
    _write(folder, proposal, {
        "proposal": proposal, "run_id": "run-0002", "repo": "example/other",
        "action": {"action": "issue-comment", "number": 12, "body": "No."}})
    asked = []
    records = lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                                    ask=lambda request: asked.append(request) or {"outcome": "ok"}, apply="apply")
    assert asked == []
    assert json.loads((folder / f"outcome-{proposal}.json").read_text()) == {
        "proposal": proposal, "outcome": "failed", "reason": "lead_repo_refused"}
    line = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (line["proposal"], line["repo"], line["outcome"], line["run_id"]) == (
        proposal, "example/other", "failed", "run-0002")
    assert records == [line]


def test_agent_write_record_mode(folder: Path, config: Path, capsys) -> None:
    """Under `apply: record` nothing is sent and the write's outcome says planned."""
    proposal = "write-0003"
    _write(folder, proposal, {
        "proposal": proposal, "run_id": "run-0003", "repo": "example/library",
        "action": {"action": "issue-edit", "number": 9, "labels_add": ["ready:shipru"]}})
    asked = []
    lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                          ask=lambda request: asked.append(request) or {"outcome": "ok"}, apply="record")
    assert asked == []
    assert json.loads((folder / f"outcome-{proposal}.json").read_text()) == {
        "proposal": proposal, "outcome": "planned"}
    line = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (line["proposal"], line["repo"], line["outcome"], line["run_id"]) == (
        proposal, "example/library", "planned", "run-0003")


def test_agent_write_requires_an_owner_and_name_match_and_readable_config(folder: Path, config: Path, capsys) -> None:
    """A same-named repository under another owner is refused, and unreadable config leaves the write pending."""
    proposal = "write-0004"
    body = {"proposal": proposal, "run_id": "run-0004", "repo": "other/tools",
            "action": {"action": "issue-comment", "number": 12, "body": "No."}}
    _write(folder, proposal, body)
    lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT, ask=lambda r: {"outcome": "ok"},
                          apply="apply")
    assert json.loads((folder / f"outcome-{proposal}.json").read_text())["reason"] == "lead_repo_refused"
    (folder / f"outcome-{proposal}.json").unlink()
    _write(folder, proposal, {**body, "repo": "example/tools"})
    config.write_text("not json")
    with pytest.raises(lead_run.Refused, match="lead_config_refused"):
        lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT, ask=lambda r: {"outcome": "ok"},
                              apply="apply")
    assert (folder / f"write-{proposal}.json").exists()
    assert not (folder / f"outcome-{proposal}.json").exists()


def test_agent_write_is_idempotent_and_recovers_its_claim(folder: Path, config: Path) -> None:
    """A leftover claim is processed once, and an outcome already present is never sent again."""
    proposal = "write-0005"
    claim = folder / f"claimed-write-{proposal}.json"
    claim.write_text(json.dumps({
        "proposal": proposal, "repo": "example/tools",
        "action": {"action": "issue-comment", "number": 12, "body": "Done."}}))
    asked = []

    def ask(request):
        asked.append(request)
        return {"outcome": "ok", "run_id": "run-bot", "number": 12}

    lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT, ask=ask, apply="apply")
    assert asked == [{"action": "issue-comment", "repo": "tools", "number": 12, "body": "Done."}]
    assert json.loads((folder / f"outcome-{proposal}.json").read_text()) == {
        "proposal": proposal, "outcome": "done", "url": "https://github.com/example/tools/issues/12"}
    _write(folder, proposal, {"proposal": proposal, "repo": "example/tools",
                              "action": {"action": "issue-comment", "number": 12, "body": "Done."}})
    lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT, ask=ask, apply="apply")
    assert len(asked) == 1


def test_agent_write_logs_the_bot_run_id_and_accepts_a_create_answer_without_a_url(folder: Path, config: Path, capsys) -> None:
    """A missing input run id comes from the bot; an ok answer without a URL is still done."""
    proposal = "write-0006"
    _write(folder, proposal, {"proposal": proposal, "repo": "example/tools",
                              "action": {"action": "issue-create", "title": "T", "body": "B"}})
    lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                          ask=lambda r: {"outcome": "ok", "run_id": "run-bot"}, apply="apply")
    assert json.loads((folder / f"outcome-{proposal}.json").read_text()) == {
        "proposal": proposal, "outcome": "done"}
    line = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (line["outcome"], line["run_id"]) == ("done", "run-bot")


def test_agent_write_proposal_must_match_its_file_and_a_16_hex_proposal_is_not_a_fire(folder: Path, config: Path) -> None:
    """The file name owns the proposal id; its outcome is not read as a lead run's outcome."""
    proposal = "a" * 16
    _write(folder, proposal, {"proposal": "other", "repo": "example/tools",
                              "action": {"action": "issue-comment", "number": 12, "body": "Done."}})
    asked = []
    lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                          ask=lambda r: asked.append(r) or {"outcome": "ok", "number": 12}, apply="apply")
    assert asked == []
    assert json.loads((folder / f"outcome-{proposal}.json").read_text())["reason"] == "lead_result_refused"
    (folder / f"outcome-{proposal}.json").unlink()
    _write(folder, proposal, {"proposal": proposal, "repo": "example/tools",
                              "action": {"action": "issue-comment", "number": 12, "body": "Done."}})
    lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                          ask=lambda r: {"outcome": "ok", "number": 12}, apply="apply")
    assert lead_run.ledger(folder, AGENT, time.time()) == []


def test_agent_write_whose_name_is_a_directory_fails_without_crashing(folder: Path, config: Path, capsys) -> None:
    proposal = "write-0007"
    (folder / f"write-{proposal}.json").mkdir()
    lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                          ask=lambda r: {"outcome": "ok"}, apply="apply")
    assert json.loads((folder / f"outcome-{proposal}.json").read_text()) == {
        "proposal": proposal, "outcome": "failed", "reason": "lead_result_refused"}
    line = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (line["proposal"], line["outcome"]) == (proposal, "failed")


def test_agent_write_does_not_overwrite_a_run_outcome_with_the_same_16_hex_name(folder: Path, config: Path) -> None:
    """A run outcome and a write outcome never share a file; the run outcome stays and the write is not sent."""
    proposal = "b" * 16
    run_outcome = folder / f"outcome-{proposal}.json"
    run_outcome.write_text(json.dumps({"fire": proposal, "outcome": "applied"}))
    _write(folder, proposal, {"proposal": proposal, "repo": "example/tools",
                              "action": {"action": "issue-comment", "number": 12, "body": "Done."}})
    asked = []
    records = lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                                    ask=lambda r: asked.append(r) or {"outcome": "ok", "number": 12}, apply="apply")
    assert asked == []
    assert json.loads(run_outcome.read_text()) == {"fire": proposal, "outcome": "applied"}
    assert (folder / f"write-{proposal}.json").exists()
    assert records[-1]["outcome"] == "failed"
    assert records[-1]["reason"] == "lead_write_outcome_refused"


def test_agent_write_accepts_a_routine_only_track_repository(folder: Path, config: Path) -> None:
    """The bot's lead repositories are every track repository under its owner, including routine tracks."""
    config.write_text(json.dumps({"leads": {"tracks": [
        {"runner": "routine", "repo": "example/routine", "number": 3}]}}))
    proposal = "write-0008"
    _write(folder, proposal, {"proposal": proposal, "repo": "example/routine",
                              "action": {"action": "issue-comment", "number": 3, "body": "No."}})
    asked = []
    lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                          ask=lambda r: asked.append(r) or {"outcome": "ok", "number": 3}, apply="apply")
    assert asked == [{"action": "issue-comment", "repo": "routine", "number": 3, "body": "No."}]
    assert json.loads((folder / f"outcome-{proposal}.json").read_text()) == {
        "proposal": proposal, "outcome": "done", "url": "https://github.com/example/routine/issues/3"}


def test_agent_write_malformed_track_config_preserves_the_write(folder: Path, config: Path) -> None:
    """A listed track missing its repo is a config error, not a repository refusal that consumes the write."""
    config.write_text(json.dumps({"leads": {"tracks": [{"runner": "api", "number": 7}]}}))
    proposal = "write-0010"
    _write(folder, proposal, {"proposal": proposal, "repo": "example/tools",
                              "action": {"action": "issue-comment", "number": 12, "body": "Done."}})
    asked = []
    with pytest.raises(lead_run.Refused, match="lead_config_refused"):
        lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                              ask=lambda r: asked.append(r) or {"outcome": "ok"}, apply="apply")
    assert asked == []
    assert (folder / f"write-{proposal}.json").exists()
    assert not (folder / f"outcome-{proposal}.json").exists()


def test_agent_write_malformed_filename_is_reported_not_ignored(folder: Path, config: Path, capsys) -> None:
    (folder / "write-.json").write_text("{}")
    records = lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                                    ask=lambda r: {"outcome": "ok"}, apply="apply")
    assert (folder / "write-.json").exists()
    assert records[-1]["outcome"] == "failed"
    assert records[-1]["reason"] == lead_run.WRITE_NAME_REFUSED
    line = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert line["reason"] == lead_run.WRITE_NAME_REFUSED and line["proposal"] == ""


def test_agent_write_invalid_or_unrelated_outcome_preserves_the_write(folder: Path, config: Path) -> None:
    """A directory, link, malformed JSON or a run outcome is not the write's outcome and never consumes it."""
    proposal = "write-0011"
    outcome = folder / f"outcome-{proposal}.json"
    outcome.mkdir()
    _write(folder, proposal, {"proposal": proposal, "repo": "example/tools",
                              "action": {"action": "issue-comment", "number": 12, "body": "Done."}})
    asked = []
    records = lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                                    ask=lambda r: asked.append(r) or {"outcome": "ok"}, apply="apply")
    assert asked == []
    assert (folder / f"write-{proposal}.json").exists()
    assert records[-1]["reason"] == lead_run.WRITE_OUTCOME_REFUSED
    outcome.rmdir()
    outcome.write_text(json.dumps({"fire": "a" * 16, "outcome": "applied"}))
    records = lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                                    ask=lambda r: asked.append(r) or {"outcome": "ok"}, apply="apply")
    assert asked == [] and (folder / f"write-{proposal}.json").exists()
    assert records[-1]["reason"] == lead_run.WRITE_OUTCOME_REFUSED


def test_agent_write_incomplete_or_conflicting_action_is_refused_before_sending(folder: Path, config: Path) -> None:
    for proposal, action in (
        ("write-0012", {"action": "issue-comment", "body": "No number."}),
        ("write-0013", {"kind": "comment", "action": "issue-create", "number": 12, "body": "Conflict."}),
    ):
        _write(folder, proposal, {"proposal": proposal, "repo": "example/tools", "action": action})
    asked = []
    records = lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                                    ask=lambda r: asked.append(r) or {"outcome": "ok"}, apply="apply")
    assert asked == []
    assert {r["proposal"]: r["reason"] for r in records} == {
        "write-0012": "lead_result_refused", "write-0013": "lead_result_refused"}


def test_agent_write_never_logs_rejected_input_or_bot_reason_text(folder: Path, config: Path, capsys) -> None:
    for proposal, body in (
        ("write-0014", {"proposal": "write-0014", "run_id": "SECRET RID", "repo": "example/tools",
                        "action": {"action": "issue-comment", "number": 12, "body": "Done."}}),
        ("write-0015", {"proposal": "write-0015", "run_id": "run-0015",
                        "repo": "https://user:SECRET@github.com/example/tools",
                        "action": {"action": "issue-comment", "number": 12, "body": "Done."}}),
        ("write-0016", {"proposal": "write-0016", "run_id": "run-0016", "repo": "example/tools",
                        "action": {"action": "issue-comment", "number": 12, "body": "Done."}}),
    ):
        _write(folder, proposal, body)
    asked = []
    records = lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                                    ask=lambda r: asked.append(r) or {"outcome": "refused", "reason": "SECRET reason"},
                                    apply="apply")
    assert len(asked) == 1 and asked[0]["repo"] == "tools"
    assert {r["proposal"]: r["reason"] for r in records} == {
        "write-0014": "lead_result_refused",
        "write-0015": "lead_repo_refused",
        "write-0016": "bot_issue-comment_refused",
    }
    captured = capsys.readouterr().out
    assert "SECRET" not in captured
    assert json.loads(captured.splitlines()[-1])["outcome"] == "failed"


def test_agent_write_recovers_from_a_failed_outcome_write_without_resending(folder: Path, config: Path, monkeypatch) -> None:
    proposal = "write-0017"
    _write(folder, proposal, {"proposal": proposal, "repo": "example/tools",
                              "action": {"action": "issue-comment", "number": 12, "body": "Done."}})
    asked = []
    original = lead_run._write_outcome
    calls = [0]

    def flaky(folder: int, proposal: str, result: dict[str, object]) -> None:
        calls[0] += 1
        if calls[0] == 1:
            raise OSError("disk full")
        original(folder, proposal, result)

    monkeypatch.setattr(lead_run, "_write_outcome", flaky)
    with pytest.raises(lead_run.Refused, match="lead_outcome_write_failed"):
        lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                              ask=lambda r: asked.append(r) or {"outcome": "ok", "number": 12}, apply="apply")
    assert len(asked) == 1
    lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                          ask=lambda r: asked.append(r) or {"outcome": "ok", "number": 12}, apply="apply")
    assert len(asked) == 1
    assert json.loads((folder / f"outcome-{proposal}.json").read_text()) == {
        "proposal": proposal, "outcome": "done", "url": "https://github.com/example/tools/issues/12"}


def test_agent_write_conflicting_markers_and_lost_send_do_not_send_twice(folder: Path, config: Path) -> None:
    proposal = "write-0018"
    body = {"proposal": proposal, "repo": "example/tools",
            "action": {"action": "issue-comment", "number": 12, "body": "Done."}}
    _write(folder, proposal, body)
    (folder / f"claimed-write-{proposal}.json").write_text(json.dumps(body))
    asked = []
    records = lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                                    ask=lambda r: asked.append(r) or {"outcome": "ok"}, apply="apply")
    assert asked == [] and records[-1]["reason"] == lead_run.WRITE_CONFLICT
    (folder / f"write-{proposal}.json").unlink()
    (folder / f"claimed-write-{proposal}.json").unlink()
    (folder / f"sending-write-{proposal}.json").write_text(json.dumps(body))
    records = lead_run.apply_writes(folder, AGENT, config_source=config, bot=BOT,
                                    ask=lambda r: asked.append(r) or {"outcome": "ok"}, apply="apply")
    assert asked == [] and records[-1]["reason"] == lead_run.WRITE_SEND_UNKNOWN
    assert json.loads((folder / f"outcome-{proposal}.json").read_text())["reason"] == lead_run.WRITE_SEND_UNKNOWN
