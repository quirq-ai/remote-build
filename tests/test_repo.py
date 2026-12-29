"""Repo-shape checks that hold from the first commit."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_codeowners_names_suraj_for_exactly_the_trust_paths():
    # suraj names the owners (V0-ORG-02); agents must not change them.
    rules = {}
    for line in (ROOT / ".github" / "CODEOWNERS").read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            path, *owners = line.split()
            rules[path] = owners
    # Exactly these paths: no catch-all and no later line that could leave one unowned (the last
    # match wins).
    owned = {"/.github/", "/pyproject.toml"}
    assert rules == {path: ["@sharmasuraj0123"] for path in owned}
    # A renamed path would leave its rule matching nothing.
    assert all((ROOT / path.strip("/")).exists() for path in owned)


def test_cache_actions_pin_by_commit_and_refuse_pull_request_target():
    import re

    for name in ("restore", "save"):
        text = (ROOT / "cache" / name / "action.yml").read_text()
        uses = re.findall(r"uses:\s*(\S+)", text)
        assert uses and all(re.fullmatch(r"actions/cache/" + name + r"@[0-9a-f]{40}", u) for u in uses)
        assert 'if [ "$EVENT" = pull_request_target ]' in text
        # Both halves must build the same key, or a save is never restored.
        assert "key: qqrbe-ac-1-${{ inputs.name }}-${{ runner.os }}-${{ runner.arch }}-${{ github.sha }}" in text


def test_cache_save_refuses_dispatched_runs():
    text = (ROOT / "cache" / "save" / "action.yml").read_text()
    assert "push|pull_request|merge_group|schedule) ;;" in text
