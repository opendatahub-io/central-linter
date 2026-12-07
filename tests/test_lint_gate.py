"""The quality gate must report formatting problems without failing the build.

RHAI-5758: the format check lives inside `linter-ruff-check` rather than in a
separate target, so `linter-central` and every CI entry point report it. It is
advisory on purpose: making it blocking would break every consumer repository
as soon as they move to a new image tag. A failing `ruff check`, on the other
hand, must still fail the build.

The tests that matter run the real Makefile against a stub `ruff`, once per
configuration branch of the target, so a branch that forgets the warning
fallback fails its test. The string-level checks only guard wiring that
cannot be exercised without the container image.
"""

import os
import pathlib
import re
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
MAKEFILE = ROOT / "Makefile"
CI_GATES = [
    ".github/workflows/ci.yml",
    "templates/lint.gitlab-ci.yml",
    "templates/linter-central.yml",
]

FORMAT_STEP = "ruff format $(RUFF_FORMAT_ARGS)"


def target_recipe(name):
    """Return the tab-indented recipe lines of a Makefile target."""
    lines = MAKEFILE.read_text().splitlines()
    try:
        start = next(
            i
            for i, line in enumerate(lines)
            if re.match(rf"^{re.escape(name)}\s*:", line)
        )
    except StopIteration:
        raise AssertionError(f"Makefile has no {name} target")

    recipe = []
    for line in lines[start + 1 :]:
        if not line.startswith("\t"):
            break
        recipe.append(line)
    return "\n".join(recipe)


def stub_ruff_env(tmp_path, check_exit=0, format_exit=0):
    """Prepare a stub `ruff` first on PATH, plus an isolated workspace and HOME.

    The stub scans its arguments for the `check` or `format` subcommand and
    exits with the configured code, printing the "Would reformat" line the
    real ruff emits so assertions run against realistic output. Returns
    (env, workspace, home).
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "ruff"
    stub.write_text(
        "#!/bin/sh\n"
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "check" ]; then\n'
        f"    exit {check_exit}\n"
        "  fi\n"
        '  if [ "$arg" = "format" ]; then\n'
        '    echo "Would reformat: example.py"\n'
        f"    exit {format_exit}\n"
        "  fi\n"
        "done\n"
        "exit 0\n"
    )
    stub.chmod(0o755)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    home.mkdir()

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
    env["HOME"] = str(home)
    return env, workspace, home


def run_gate(env, workspace, *make_variables):
    command = ["make", "-f", str(MAKEFILE), "linter-ruff-check"]
    command.extend(make_variables)
    return subprocess.run(
        command,
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
    )


def seed_repo_config(workspace, home):
    (workspace / "ruff.toml").write_text("")


def seed_shared_config(workspace, home):
    config_dir = home / ".config"
    config_dir.mkdir()
    (config_dir / "ruff.toml").write_text("")


CONFIG_BRANCHES = {
    "explicit-config": (
        lambda workspace, home: None,
        ("RUFF_CONFIG=--config custom.toml",),
    ),
    "no-config": (lambda workspace, home: None, ()),
    "repo-config": (seed_repo_config, ()),
    "shared-container-config": (seed_shared_config, ()),
}


@pytest.mark.parametrize("branch", sorted(CONFIG_BRANCHES))
def test_format_problems_only_warn(tmp_path, branch):
    """A failing format check exits 0 with a warning, in every config branch."""
    seed, make_variables = CONFIG_BRANCHES[branch]
    env, workspace, home = stub_ruff_env(tmp_path, format_exit=1)
    seed(workspace, home)

    result = run_gate(env, workspace, *make_variables)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Would reformat: example.py" in result.stdout
    assert "WARNING: Ruff format check failed" in result.stdout
    assert "this does not fail the build" in result.stdout


def test_check_failures_still_fail_the_build(tmp_path):
    """A failing ruff check is blocking: the gate stops before the format step."""
    env, workspace, _ = stub_ruff_env(tmp_path, check_exit=1)

    result = run_gate(env, workspace)

    assert result.returncode != 0
    assert "ERROR: Ruff check failed" in result.stdout
    assert "Would reformat" not in result.stdout


def test_every_format_invocation_falls_back_to_a_warning():
    """Catch a new config branch added without the `|| echo "WARNING:"` fallback.

    The behavioral tests cover the branches that exist today; this tripwire
    keeps a future branch from silently making formatting blocking.
    """
    for line in target_recipe("linter-ruff-check").splitlines():
        if FORMAT_STEP in line:
            assert '|| echo "WARNING:' in line, (
                "every ruff format invocation must fall back to a warning, "
                f"not a build failure: {line.strip()}"
            )


def test_ruff_check_target_runs_ruff_format_check():
    assert FORMAT_STEP in target_recipe("linter-ruff-check")
    assert re.search(
        r"^RUFF_FORMAT_ARGS\s*\?=\s*--check\b",
        MAKEFILE.read_text(),
        re.MULTILINE,
    ), "RUFF_FORMAT_ARGS must default to --check"


def test_linter_central_depends_on_ruff_check_target():
    assert re.search(
        r"^linter-central\s*:.*\blinter-ruff-check\b",
        MAKEFILE.read_text(),
        re.MULTILINE,
    )


def test_every_ci_gate_runs_the_ruff_check_target():
    for gate in CI_GATES:
        content = (ROOT / gate).read_text()
        invocations = [
            line
            for line in content.splitlines()
            if "make" in line
            and ("linter-ruff-check" in line or "linter-central" in line)
        ]
        assert invocations, (
            f"{gate} does not run linter-ruff-check (directly or via "
            "linter-central), so formatting is not reported there"
        )
