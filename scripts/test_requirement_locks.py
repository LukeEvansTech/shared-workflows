"""Check the Python locks and the workflow steps that install from them.

The steps run from the workflow files with stand-ins for `python` and, for the
Ansible lock, a server on this machine, so nothing is downloaded.
"""

import os
import re
import shlex
import subprocess
import sys
import textwrap
import threading
import venv
import zipfile
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
WORKFLOWS = ROOT / ".github/workflows"
LOCKS = sorted((ROOT / "requirements").glob("*.lock"))
HASHED = "--require-hashes --only-binary :all: -r"
# The docs environment already has pip, which must match the lock as well.
DOCS_HASHED = f"--force-reinstall {HASHED}"
PIN = re.compile(r"^([A-Za-z0-9._-]+)==([^\s;\\]+)", re.M)


def pins(text):
    return {
        re.sub(r"[-_.]+", "-", name).lower(): version
        for name, version in PIN.findall(text)
    }


def input_pins(text):
    """Like `pins`, but every line that is not a comment must be a plain pin."""
    lines = [re.sub(r"(^|\s)#.*", "", line).strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    for line in lines:
        assert PIN.fullmatch(line), f"not a plain name==version line: {line}"
    found = pins("\n".join(lines))
    assert len(found) == len(lines), "a name has more than one line"
    return found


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
    wanted = input_pins(lock.with_suffix(".in").read_text())
    locked = pins(lock.read_text())
    assert wanted
    assert wanted == {name: locked.get(name) for name in wanted}


def test_input_lines_are_all_read():
    text = "# a comment\n\nPytest_Cov==7.0.0  # why\nother==1\n"
    assert input_pins(text) == {"pytest-cov": "7.0.0", "other": "1"}
    for line in (
        "pytest-cov ==7.0.0",
        "pytest-cov>=7",
        "pytest-cov",
        "pytest-cov==7.0.0 --hash=sha256:00",
        "-r other.in",
    ):
        with pytest.raises(AssertionError, match="not a plain"):
            input_pins(f"other==1\n{line}\n")
    with pytest.raises(AssertionError, match="more than one line"):
        input_pins("PYTEST_COV==8.0.0\npytest-cov==7.0.0\n")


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
            if path.name == "zensical.yml":
                good = (
                    command.startswith(DOCS_HASHED) or command == "-r requirements.txt"
                )
            else:
                good = command.startswith(HASHED)
            assert good, f"{path.name}: {line.strip()}"


def test_callers_folder_supplies_no_python_modules():
    # `python -m` without -I looks for the module in the current folder first.
    for name in ("super-linter.yml", "zensical.yml"):
        text = (WORKFLOWS / name).read_text()
        assert re.findall(r'\bpython"? -I -m (?:venv|pip)\b', text)
        assert not re.findall(r'\bpython3?"? -m\b', text)


def test_v1_moves_with_the_ansible_lock():
    release = (WORKFLOWS / "release-v1.yml").read_text()
    assert '      - "requirements/ansible.lock"\n' in release


HASH = "--hash=sha256:" + "0a" * 32
LOCK = f"# uv pip compile\nzensical==0.0.1 \\\n    {HASH} \\\n    {HASH}\n    # via x\n"


class Docs:  # pylint: disable=too-many-instance-attributes
    """The docs install step, with a stand-in for `python` and for pip."""

    def __init__(self, tmp_path):
        # Both jobs hold the same step.
        first, second = step("zensical.yml", "Install zensical")
        assert first == second
        self.program = script(first)
        self.bin = tmp_path / "bin"
        self.log = tmp_path / "log"
        self.path_file = tmp_path / "path"
        self.temp = tmp_path / "temp"
        self.site = tmp_path / "site"
        self.docs = tmp_path / "docs"
        for folder in (self.temp, self.site, self.docs):
            folder.mkdir()
        # The `python` of the new environment: it logs a pip call and does
        # nothing else, and runs the comparison on the packages in `site`.
        # With USE_PIP it also runs pip, which sees those packages as installed.
        stand_in(
            tmp_path / "venv-python",
            'if [ "$2" = "$RUNNER_TEMP/docs_lock.py" ]; then\n'
            '  PYTHONPATH="$SITE" exec "$REAL_PYTHON" "$2" "$3"\nfi\n'
            'echo "$*" >>"$LOG"\n[ -z "${REFUSE:-}" ] || exit 1\n'
            'if [ -n "${USE_PIP:-}" ]; then\n'
            '  shift\n  PYTHONPATH="$SITE" exec "$REAL_PYTHON" "$@"\nfi\n',
        )
        # The `python` of the runner: it only makes the environment.
        stand_in(
            self.bin / "python",
            'echo "$*" >>"$LOG"\n[ "$1 $2 $3 $4" = "-I -m venv --clear" ] || exit 1\n'
            'mkdir -p "$5/$BIN_NAME"\ncp "$VENV_PYTHON" "$5/$BIN_NAME/python"\n',
        )
        self.env = {
            "LOG": str(self.log),
            "SITE": str(self.site),
            "RUNNER_TEMP": str(self.temp),
            "GITHUB_PATH": str(self.path_file),
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "REAL_PYTHON": sys.executable,
            "VENV_PYTHON": str(tmp_path / "venv-python"),
            "BIN_NAME": "bin",
        }

    def package(self, name, version, *lines):
        folder = self.site / f"{name}-{version}.dist-info"
        folder.mkdir()
        head = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
        (folder / "METADATA").write_text("\n".join([*head, *lines]) + "\n")

    def run(self, requirements, lock=LOCK, **env):
        self.log.unlink(missing_ok=True)
        self.path_file.unlink(missing_ok=True)
        (self.docs / "requirements.txt").write_text(requirements)
        if lock is not None:
            (self.docs / "requirements.lock").write_text(lock)
        return run(self.program, self.docs, self.bin, **{**self.env, **env})


@pytest.mark.parametrize("bin_name", ["bin", "Scripts"])
@pytest.mark.parametrize("lock", [LOCK, None], ids=["lock", "no-lock"])
def test_docs_install_uses_a_new_environment(tmp_path, bin_name, lock):
    docs = Docs(tmp_path)
    docs.package("zensical", "0.0.1")
    result = docs.run("zensical==0.0.1\n", lock=lock, BIN_NAME=bin_name)
    assert result.returncode == 0, result.stderr
    checked = docs.temp / "requirements.lock"
    wanted = f"{DOCS_HASHED} {checked}" if lock else "-r requirements.txt"
    assert docs.log.read_text().splitlines() == [
        f"-I -m venv --clear {docs.temp}/zensical",
        f"-I -m pip install {wanted}",
    ]
    # pip reads the checked lines, not the caller's file.
    if lock:
        assert checked.read_text().split() == ["zensical==0.0.1", HASH, HASH]
    folder = f"{docs.temp}/zensical/{bin_name}"
    assert docs.path_file.read_text() == f"{folder}\n"
    assert (
        Path(docs.env["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == f"bin={folder}\n"
    )


def test_docs_build_runs_the_installed_zensical(tmp_path):
    first, second = step("zensical.yml", "Build site")
    assert first == second
    assert "DOCS_BIN: ${{ steps.docs.outputs.bin }}\n" in first
    text = (WORKFLOWS / "zensical.yml").read_text()
    assert text.count("- name: Install zensical\n        id: docs\n") == 2
    program = script(first).replace(
        "${{ inputs.strict && ' --strict' || '' }}", " --strict"
    )
    assert "${{" not in program
    # The runner has a zensical of its own, first on PATH.
    stand_in(tmp_path / "bin/zensical", 'echo "runner $*"\n')
    env = {"DOCS_BIN": str(tmp_path / "venv")}
    result = run(program, tmp_path, tmp_path / "bin", **env)
    assert result.returncode != 0
    assert "::error::zensical is not installed" in result.stdout
    assert "runner" not in result.stdout

    stand_in(tmp_path / "venv/zensical", 'echo "installed $*"\n')
    result = run(program, tmp_path, tmp_path / "bin", **env)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "installed build --strict\n"


@pytest.mark.parametrize("lock", [LOCK, None], ids=["lock", "no-lock"])
def test_docs_install_fails_when_pip_fails(tmp_path, lock):
    docs = Docs(tmp_path)
    docs.package("zensical", "0.0.1")
    assert docs.run("zensical==0.0.1\n", lock=lock, REFUSE="yes").returncode != 0


@pytest.mark.parametrize(
    "requirements",
    [
        "# a comment \\\nzensical==0.0.1  # another\n\n",
        "Zensical >= 0.0.1, < 1\n",
        "zensical\n",
        "zensical \\\n    ==0.0.1\n",
        "zensical[more]==0.0.1\n",
        'zensical==0.0.1\nabsent==1; python_version < "3"\n',
    ],
)
def test_docs_lock_that_matches(tmp_path, requirements):
    docs = Docs(tmp_path)
    docs.package(
        "zensical",
        "0.0.1",
        "Provides-Extra: more",
        'Requires-Dist: extra-part>=2; extra == "more"',
    )
    docs.package("extra_part", "2.1")
    result = docs.run(requirements, lock=f"{LOCK}extra-part==2.1 {HASH}\n")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("requirements", "message"),
    [
        ("zensical==0.0.2\n", "holds zensical 0.0.1, not zensical==0.0.2"),
        ("# note \\\nzensical==0.0.2\n", "holds zensical 0.0.1"),
        ("zensical==0.0.1\nabsent==1\n", "does not hold absent==1"),
        ("zensical[more]==0.0.1\n", "does not hold extra-part"),
        ("zensical @ https://example.invalid/z.whl\n", "cannot compare this line"),
        ("https://example.invalid/z.whl\n", "cannot compare this line"),
        ("./z.whl\n", "cannot compare this line"),
        ("-r other.txt\n", "cannot compare this line"),
        ("-e .\n", "cannot compare this line"),
        ("--no-index -r other.txt\n", "cannot compare this line"),
        ("--index-url https://example.invalid/\n", "cannot compare this line"),
        ("zensical==0.0.1 -r other.txt\n", "cannot compare this line"),
        (f"zensical==0.0.1 {HASH}\n", "hashes belong in requirements.lock"),
        (f"zensical==0.0.1 \\\n  {HASH}\n", "hashes belong in requirements.lock"),
    ],
)
def test_docs_lock_that_does_not_match(tmp_path, requirements, message):
    docs = Docs(tmp_path)
    docs.package(
        "zensical",
        "0.0.1",
        "Provides-Extra: more",
        'Requires-Dist: extra-part>=2; extra == "more"',
    )
    # A file that a pip call could pick up through find-links or a path.
    (docs.docs / "z.whl").write_text("")
    result = docs.run(requirements)
    assert result.returncode != 0
    assert "::error::" in result.stderr and message in result.stderr
    # One pip call, for the lock. The comparison installs nothing.
    assert docs.log.read_text().count("pip install") == 1


@pytest.mark.parametrize("name", ["pip", "other"])
def test_docs_lock_needs_an_entry_for_what_is_installed(tmp_path, name):
    docs = Docs(tmp_path)
    docs.package("zensical", "0.0.1")
    docs.package(name, "99.1")
    requirements = f"zensical==0.0.1\n{name}>=21\n"
    # Installed, but the lock has no line for it, or one for another platform.
    for line in ("", f"{name}==99.1 ; python_version < '3' {HASH}\n"):
        result = docs.run(requirements, lock=LOCK + line)
        assert result.returncode != 0
        assert f"does not hold {name}>=21 for this platform" in result.stderr
    result = docs.run(requirements, lock=f"{LOCK}{name}==99.1 {HASH}\n")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "line",
    [
        f"b[c,d]==1!2.0rc1.post2.dev3 {HASH}",
        f"b==1 ; python_full_version < '3.15' and sys_platform == 'win32' {HASH}",
        f'b==1; (os_name != "nt") {HASH}',
    ],
)
def test_docs_lock_lines_that_pass(tmp_path, line):
    docs = Docs(tmp_path)
    docs.package("zensical", "0.0.1")
    result = docs.run("zensical==0.0.1\n", lock=f"{LOCK}{line}\n")
    assert result.returncode == 0, result.stderr
    assert (docs.temp / "requirements.lock").read_text().endswith(f"\n{line}\n")


@pytest.mark.parametrize(
    "line",
    [
        "--no-binary b",
        "--no-binary=b",
        f"--no-binary==1 {HASH}",
        "--index-url https://example.invalid/",
        "-r other.txt",
        "b==1",
        f"b>=1 {HASH}",
        f"b==1 {HASH} --no-binary b",
        f"b==1 --no-binary b {HASH}",
        f"b==1 ; os_name == ' --no-binary b' {HASH}",
        f"b @ https://example.invalid/b.whl {HASH}",
        f"https://example.invalid/b.whl {HASH}",
        f"./b.whl {HASH}",
        f"b==1.tar.gz {HASH}",
        f"b==1+a.zip {HASH}",
        f"b==${{VERSION}} {HASH}",
        "b==1 --hash=md5:00",
    ],
)
def test_docs_lock_lines_that_stop_the_job(tmp_path, line):
    docs = Docs(tmp_path)
    docs.package("zensical", "0.0.1")
    result = docs.run("zensical==0.0.1\n", lock=f"{LOCK}{line}\n")
    assert result.returncode != 0
    assert "::error::requirements.lock: only name==version" in result.stderr
    # The job stops before pip runs.
    assert "pip install" not in docs.log.read_text()


@pytest.mark.parametrize(
    "kind", ["dangling", "loop", "folder", "link-to-folder", "pipe"]
)
def test_docs_lock_that_is_not_a_file(tmp_path, kind):
    docs = Docs(tmp_path)
    docs.package("zensical", "0.0.1")
    lock = docs.docs / "requirements.lock"
    if kind == "folder":
        lock.mkdir()
    elif kind == "pipe":
        os.mkfifo(lock)
    else:
        target = {"dangling": "absent", "loop": lock.name, "link-to-folder": "."}
        lock.symlink_to(target[kind])
    result = docs.run("zensical==0.0.1\n", lock=None)
    assert result.returncode != 0
    assert "::error::requirements.lock is not a regular file" in result.stdout
    # No fallback to requirements.txt.
    assert "pip install" not in docs.log.read_text()


def test_docs_lock_that_is_a_link_to_a_file(tmp_path):
    docs = Docs(tmp_path)
    docs.package("zensical", "0.0.1")
    (docs.docs / "other.lock").write_text(LOCK)
    (docs.docs / "requirements.lock").symlink_to("other.lock")
    result = docs.run("zensical==0.0.1\n", lock=None)
    assert result.returncode == 0, result.stderr
    assert f"pip install {DOCS_HASHED} " in docs.log.read_text()


@pytest.mark.parametrize("name", ["pip", "zensical"])
def test_docs_lock_hash_counts_for_what_is_already_there(tmp_path, name):
    """Run pip itself, on a local wheel and without installing anything."""
    pip = pytest.importorskip("pip")
    docs = Docs(tmp_path)
    docs.package(name, "99.1")
    # An environment of its own, so that pip never works on the one of the tests.
    venv.create(tmp_path / "own", with_pip=False, symlinks=True)
    (docs.site / "pip").symlink_to(Path(pip.__file__).parent)
    wheel = tmp_path / f"wheels/{name}-99.1-py3-none-any.whl"
    wheel.parent.mkdir()
    with zipfile.ZipFile(wheel, "w") as file:
        info = f"{name}-99.1.dist-info"
        file.writestr(
            f"{info}/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: 99.1\n"
        )
        file.writestr(
            f"{info}/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        file.writestr(f"{info}/RECORD", "")
    env = {
        "REAL_PYTHON": str(tmp_path / "own/bin/python"),
        "USE_PIP": "yes",
        "PIP_CONFIG_FILE": os.devnull,
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_DRY_RUN": "1",
        "PIP_FIND_LINKS": str(wheel.parent),
        "PIP_NO_CACHE_DIR": "1",
        "PIP_NO_INDEX": "1",
    }
    good = f"--hash=sha256:{sha256(wheel.read_bytes()).hexdigest()}"
    result = docs.run(f"{name}==99.1\n", lock=f"{name}==99.1 {good}\n", **env)
    assert result.returncode == 0, result.stderr
    assert f"Would install {name}-99.1" in result.stdout
    result = docs.run(f"{name}==99.1\n", lock=f"{name}==99.1 {HASH}\n", **env)
    assert result.returncode != 0
    assert "DO NOT MATCH THE HASHES" in result.stderr


def test_docs_cache_key_reads_both_files():
    text = (WORKFLOWS / "zensical.yml").read_text()
    prefix = " " * 12 + "${{ inputs.working-directory }}/requirements"
    block = f"cache-dependency-path: |\n{prefix}.txt\n{prefix}.lock\n"
    assert text.count("cache: pip\n") == text.count(block) == 2


@pytest.fixture(name="server")
def lock_server():
    """Answer like the contents API, and keep what was asked for."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.seen.append((self.path, self.headers["Authorization"]))
            self.send_response(self.server.status)
            self.end_headers()
            self.wfile.write(b"the lock\n")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.seen, server.status = [], 200
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield server
    server.shutdown()
    thread.join()
    server.server_close()


def test_ansible_lock_fetch(tmp_path, server):
    text = (WORKFLOWS / "super-linter.yml").read_text()
    # The caller's tree is the only checkout, and the lock is there in time.
    assert text.count("uses: actions/checkout@") == 1
    assert text.index("- name: Fetch the Ansible tooling lock") < text.index(
        "- name: Install Ansible collections for syntax-check"
    )
    (fetch,) = step("super-linter.yml", "Fetch the Ansible tooling lock")
    assert "if: hashFiles('ansible/requirements.yml') != ''" in fetch
    assert "LOCK_REPO: ${{ job.workflow_repository }}\n" in fetch
    assert "LOCK_SHA: ${{ job.workflow_sha }}\n" in fetch
    program = script(fetch)
    stand_in(tmp_path / "bin/python", 'exec "$REAL_PYTHON" "$@"\n')
    stand_in(tmp_path / "bin/sleep", "")

    # A caller's tree with a link out of the workspace and a module of its own.
    repo, temp, outside = (tmp_path / name for name in ("repo", "temp", "outside"))
    for folder in (repo, temp, outside):
        folder.mkdir()
    (outside / "keep").write_text("keep\n")
    (repo / ".shared-workflows").symlink_to(outside)
    (repo / "urllib").mkdir()
    (repo / "urllib/__init__.py").write_text("raise SystemExit(9)\n")
    before = sorted(repo.rglob("*"))
    env = {
        "REAL_PYTHON": sys.executable,
        "RUNNER_TEMP": str(temp),
        "GITHUB_API_URL": f"http://127.0.0.1:{server.server_port}",
        "NO_PROXY": "127.0.0.1",
        "GH_TOKEN": "a-token",
        "LOCK_REPO": "owner/name",
        "LOCK_SHA": "0123abc",
    }
    result = run(program, repo, tmp_path / "bin", **env)
    assert result.returncode == 0, result.stderr
    path = "/repos/owner/name/contents/requirements/ansible.lock?ref=0123abc"
    assert server.seen == [(path, "Bearer a-token")]
    assert (temp / "ansible.lock").read_text() == "the lock\n"
    assert sorted(repo.rglob("*")) == before
    assert (outside / "keep").read_text() == "keep\n"

    # An answer that is not the file: three tries, then the job fails.
    (temp / "ansible.lock").unlink()
    server.seen.clear()
    server.status = 404
    result = run(program, repo, tmp_path / "bin", **env)
    assert result.returncode != 0 and "::error::" in result.stdout
    assert len(server.seen) == 3
    assert not (temp / "ansible.lock").exists()

    # A runner without job.workflow_sha: no request for another version.
    server.seen.clear()
    result = run(program, repo, tmp_path / "bin", **{**env, "LOCK_SHA": ""})
    assert result.returncode != 0 and "2.334.0" in result.stdout
    assert not server.seen


def test_ansible_install(tmp_path):
    (install,) = step(
        "super-linter.yml", "Install Ansible collections for syntax-check"
    )
    program = script(install)
    log = tmp_path / "log"
    # `python -I -m venv DIR` puts stand-ins for the tools of the environment in DIR.
    stand_in(
        tmp_path / "bin/python",
        'echo "python $*" >>"$LOG"\n'
        'mkdir -p "$4/bin"\n'
        "for tool in python ansible-galaxy; do\n"
        '  printf \'#!/usr/bin/env bash\\necho "%s $*" >>"$LOG"\\n\' "$tool" >"$4/bin/$tool"\n'
        '  chmod +x "$4/bin/$tool"\n'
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
    result = run(program, repo, tmp_path / "bin", **env)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        f"python -I -m venv {temp}/ansible",
        f"python -I -m pip install {HASHED} {temp}/ansible.lock",
        "ansible-galaxy collection install -r ansible/requirements.yml"
        " -p ansible/collections --force",
    ]
