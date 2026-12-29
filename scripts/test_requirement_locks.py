"""Check the Python locks and the workflow steps that install from them.

The steps run from the workflow files with stand-ins for `pip` and `python`, so
nothing is downloaded.
"""

import os
import re
import shlex
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
WORKFLOWS = ROOT / ".github/workflows"
LOCKS = sorted((ROOT / "requirements").glob("*.lock"))
HASHED = "--require-hashes --only-binary :all: -r"
PIN = re.compile(r"^([A-Za-z0-9._-]+)==([^\s;\\]+)", re.M)


def pins(text):
    return {name.lower(): version for name, version in PIN.findall(text)}


def step(workflow, name):
    """Return every step called `name` in a workflow, as text."""
    text = (WORKFLOWS / workflow).read_text()
    parts = text.split(f"      - name: {name}\n")[1:]
    return [re.split(r"\n      - |\n\n  \S", part)[0] for part in parts]


def script(text):
    return textwrap.dedent(text.split("        run: |\n")[1])


def stand_in(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


def run(program, cwd, bin_dir, **env):
    return subprocess.run(
        ["bash", "-e", "-c", program],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", **env},
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def test_every_input_has_a_lock():
    inputs = sorted((ROOT / "requirements").glob("*.in"))
    assert [p.stem for p in inputs] == [p.stem for p in LOCKS]
    assert {"ansible", "test"} <= {p.stem for p in LOCKS}


@pytest.mark.parametrize("lock", LOCKS, ids=lambda p: p.stem)
def test_lock_matches_its_input(lock):
    wanted = pins(lock.with_suffix(".in").read_text())
    locked = pins(lock.read_text())
    assert wanted
    assert wanted == {name: locked.get(name) for name in wanted}


@pytest.mark.parametrize("lock", LOCKS, ids=lambda p: p.stem)
def test_every_locked_package_has_a_hash(lock):
    text = lock.read_text()
    entries = re.split(r"^(?=[A-Za-z0-9])", text, flags=re.M)[1:]
    assert len(entries) == len(pins(text))
    for entry in entries:
        assert re.search(r"--hash=sha256:[0-9a-f]{64}\b", entry), entry


@pytest.mark.parametrize("lock", LOCKS, ids=lambda p: p.stem)
def test_renovate_can_repeat_the_lock_command(lock):
    # Renovate runs the command in the header and refuses `--option value`.
    command = shlex.split(lock.read_text().splitlines()[1].lstrip("# "))
    assert command[:3] == ["uv", "pip", "compile"]
    options = [arg for arg in command[3:] if arg.startswith("-")]
    files = [arg for arg in command[3:] if not arg.startswith("-")]
    assert files == [f"requirements/{lock.stem}.in"]
    assert f"--output-file=requirements/{lock.name}" in options
    for option in ("--universal", "--generate-hashes", "--exclude-newer=P2D"):
        assert option in options
    config = (ROOT / ".renovaterc.json5").read_text()
    assert r'managerFilePatterns: ["/^requirements/[^/]+\\.lock$/"]' in config


def test_workflows_install_only_from_locks():
    # A caller without a lock is the one exception (`requirements.txt`).
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text().replace("\\\n", " ")
        for line in text.splitlines():
            if line.lstrip().startswith("#") or "pip install" not in line:
                continue
            command = " ".join(line.split("pip install", 1)[1].split())
            assert command.startswith(HASHED) or (
                path.name == "zensical.yml"
                and command in ("-r requirements.txt", "--no-index -r requirements.txt")
            ), f"{path.name}: {line.strip()}"


def test_v1_moves_with_the_ansible_lock():
    release = (WORKFLOWS / "release-v1.yml").read_text()
    assert '      - "requirements/ansible.lock"\n' in release


@pytest.mark.parametrize("index", [0, 1], ids=["build", "link-check"])
def test_docs_install(tmp_path, index):
    steps = step("zensical.yml", "Install zensical")
    assert len(steps) == 2
    program = script(steps[index])
    log = tmp_path / "log"
    stand_in(
        tmp_path / "bin/pip",
        'echo "$*" >>"$LOG"\n[[ "$*" != *"${REFUSE:-none}"* ]]\n',
    )
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "requirements.txt").write_text("zensical==0.0.1\n")

    # No lock: the same command as always, and nothing else.
    assert run(program, docs, tmp_path / "bin", LOG=str(log)).returncode == 0
    assert log.read_text().splitlines() == ["install -r requirements.txt"]

    log.unlink()
    (docs / "requirements.lock").write_text("")
    assert run(program, docs, tmp_path / "bin", LOG=str(log)).returncode == 0
    assert log.read_text().splitlines() == [
        f"install {HASHED} requirements.lock",
        "install --no-index -r requirements.txt",
    ]

    # A hash mismatch, or a lock that does not match requirements.txt.
    for refused in ("--require-hashes", "--no-index"):
        result = run(program, docs, tmp_path / "bin", LOG=str(log), REFUSE=refused)
        assert result.returncode != 0


def test_docs_cache_key_reads_both_files():
    text = (WORKFLOWS / "zensical.yml").read_text()
    prefix = " " * 12 + "${{ inputs.working-directory }}/requirements"
    block = f"cache-dependency-path: |\n{prefix}.txt\n{prefix}.lock\n"
    assert text.count("cache: pip\n") == text.count(block) == 2


def test_ansible_install(tmp_path):
    (checkout,) = step(
        "super-linter.yml",
        "Checkout shared-workflows (for the Ansible tooling lock)",
    )
    assert "if: hashFiles('ansible/requirements.yml') != ''" in checkout
    assert "repository: ${{ job.workflow_repository }}" in checkout
    assert "ref: ${{ job.workflow_sha }}" in checkout
    assert "path: .shared-workflows\n" in checkout
    assert checkout.endswith("persist-credentials: false\n")

    (install,) = step(
        "super-linter.yml", "Install Ansible collections for syntax-check"
    )
    program = script(install)
    log = tmp_path / "log"
    # `python -m venv DIR` puts stand-ins for the tools of the environment in DIR.
    stand_in(
        tmp_path / "bin/python",
        'echo "python $*" >>"$LOG"\n'
        'mkdir -p "$3/bin"\n'
        "for tool in python ansible-galaxy; do\n"
        '  printf \'#!/usr/bin/env bash\\necho "%s $*" >>"$LOG"\\n\' "$tool" >"$3/bin/$tool"\n'
        '  chmod +x "$3/bin/$tool"\n'
        "done\n",
    )
    repo, temp = tmp_path / "repo", tmp_path / "temp"
    repo.mkdir()
    temp.mkdir()
    env = {"LOG": str(log), "RUNNER_TEMP": str(temp)}

    # No collections: nothing is installed.
    assert run(program, repo, tmp_path / "bin", **env).returncode == 0
    assert not log.exists()

    (repo / "ansible").mkdir()
    (repo / "ansible/requirements.yml").write_text("collections: []\n")
    folder = repo / ".shared-workflows/requirements"
    folder.mkdir(parents=True)
    (folder / "ansible.lock").write_text("the lock\n")
    result = run(program, repo, tmp_path / "bin", **env)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        f"python -m venv {temp}/ansible",
        f"python -m pip install {HASHED} {temp}/ansible.lock",
        "ansible-galaxy collection install -r ansible/requirements.yml"
        " -p ansible/collections --force",
    ]
    assert (temp / "ansible.lock").read_text() == "the lock\n"
    # Super-Linter reads the tree next: the extra checkout must be gone.
    assert not (repo / ".shared-workflows").exists()
