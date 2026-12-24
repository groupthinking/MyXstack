"""Exercise the checked-in workflow without credentials or GitHub writes."""

import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml


WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


def workflow(name):
    return yaml.load((WORKFLOWS / f"{name}.yml").read_text(), Loader=yaml.BaseLoader)


def test_build_and_bot_have_separate_permissions():
    ci = workflow("agent-ci")
    assert ci["permissions"] == {"contents": "read"}
    build = ci["jobs"]["detect-and-build"]
    assert "permissions" not in build
    assert not any("continue-on-error" in step or "|| true" in step.get("run", "") for step in build["steps"])
    assert "gh pr" not in str(ci)
    bot = ci["jobs"]["bot-review"]
    assert "github.actor == 'dependabot[bot]'" in bot["if"]
    assert "github.actor == 'github-actions[bot]'" in bot["if"]
    assert bot["uses"] == "./.github/workflows/auto-merge.yml"
    assert bot["needs"] == "detect-and-build"
    assert bot["if"].startswith("vars.ENABLE_BOT_APPROVALS == 'true' &&")
    assert "github.event_name == 'pull_request'" in bot["if"]
    assert "github.event.pull_request.head.repo.full_name == github.repository" in bot["if"]
    assert "github.event.pull_request.user.login == github.actor" in bot["if"]


def test_one_labeler_handles_pr_updates():
    ci = workflow("agent-ci")
    assert "actions/labeler" not in str(ci)
    labels = workflow("auto-label")
    assert set(labels["on"]["pull_request"]["types"]) == {"opened", "reopened", "synchronize"}
    assert "addLabels" in str(labels["jobs"]["label"])


def test_write_job_does_not_check_out_pr_code():
    bot = workflow("auto-merge")
    assert bot["on"] == "workflow_call"
    job = bot["jobs"]["review"]
    assert "vars.ENABLE_BOT_APPROVALS == 'true'" in job["if"]
    assert "github.event.pull_request.user.login == github.actor" in job["if"]
    assert "github.event.pull_request.head.repo.full_name == github.repository" in job["if"]
    assert "github.event.pull_request.base.ref == github.event.repository.default_branch" in job["if"]
    assert "!github.event.pull_request.draft" in job["if"]
    assert len(job["steps"]) == 1
    assert "uses" not in job["steps"][0]
    assert job["steps"][0]["env"]["ALLOW_MERGE"] == "${{ vars.ENABLE_DEPENDABOT_AUTO_MERGE }}"
    assert "continue-on-error" not in job["steps"][0]


def run_review(tmp_path, *, actor="dependabot[bot]", merge="false", python="success", change=None, tested=None):
    repo, head, base = "groupthinking/MyXstack", "b" * 40, "a" * 40
    pr = {
        "node_id": "PR_TEST", "state": "open", "draft": False, "user": {"login": actor},
        "head": {"repo": {"full_name": repo}, "sha": head},
        "base": {"ref": "main", "sha": base},
    }
    pr.update(change or {})
    log = tmp_path / "writes"
    script = workflow("auto-merge")["jobs"]["review"]["steps"][0]["run"]
    stub = """
    sleep() { :; }
    gh() {
      case "$*" in
        'api repos/groupthinking/MyXstack/actions/workflows/python-tests.yml/runs?'*) echo "$RUNS" ;;
        'api repos/groupthinking/MyXstack/pulls/223') echo "$PR" ;;
        'api --method POST '*) echo "$*" >> "$LOG" ;;
        'api graphql '*) echo "$*" | tr '\\n' ' ' >> "$LOG"; echo >> "$LOG" ;;
        *) echo "unexpected invocation" >&2; return 1 ;;
      esac
    }
    """
    run = {"head_sha": head, "run_number": 5, "conclusion": python, "pull_requests": [{"number": 223}]}
    run.update(tested or {})
    result = subprocess.run(
        ["bash", "-c", stub + script], capture_output=True, text=True, timeout=10,
        env={
            "PATH": os.environ["PATH"], "PR": json.dumps(pr), "LOG": str(log),
            "GITHUB_ACTOR": actor, "GITHUB_REPOSITORY": repo, "PR_NUMBER": "223",
            "PR_HEAD": head, "PR_BASE": base, "BASE_BRANCH": "main", "ALLOW_MERGE": merge,
            "RUNS": json.dumps({"workflow_runs": [run]}),
        },
    )
    return result.returncode, log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize("change", [
    {"head": {"repo": {"full_name": "foreign/MyXstack"}, "sha": "b" * 40}},
    {"draft": True}, {"state": "closed"}, {"user": {"login": "someone-else"}},
    {"head": {"repo": {"full_name": "groupthinking/MyXstack"}, "sha": "d" * 40}},
    {"base": {"ref": "main", "sha": "e" * 40}},
])
def test_rejects_stale_or_ineligible_pr(tmp_path, change):
    status, writes = run_review(tmp_path, change=change, merge="true")
    assert status != 0 and writes == []


@pytest.mark.parametrize("state", ["failure", None, "cancelled"])
def test_requires_passing_python_tests(tmp_path, state):
    status, writes = run_review(tmp_path, python=state, merge="true")
    assert status != 0 and writes == []


@pytest.mark.parametrize("tested", [
    {"head_sha": "d" * 40}, {"pull_requests": [{"number": 224}]},
])
def test_another_revision_or_pr_cannot_supply_the_python_result(tmp_path, tested):
    status, writes = run_review(tmp_path, tested=tested, merge="true")
    assert status != 0 and writes == []


@pytest.mark.parametrize("actor,merge,count", [
    ("dependabot[bot]", "false", 1), ("dependabot[bot]", "true", 2), ("github-actions[bot]", "true", 1),
])
def test_approval_and_merge_are_distinct_opt_ins(tmp_path, actor, merge, count):
    status, writes = run_review(tmp_path, actor=actor, merge=merge)
    assert status == 0 and len(writes) == count
    assert "event=APPROVE" in writes[0] and "commit_id=" + "b" * 40 in writes[0]
    if count == 2:
        assert "enablePullRequestAutoMerge" in writes[1] and "id=PR_TEST" in writes[1]
        assert "expectedHeadOid: $head" in writes[1] and "head=" + "b" * 40 in writes[1]
