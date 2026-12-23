import fcntl
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clean-cache"


@pytest.fixture
def run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("bash", "numfmt", "du", "rm", "cat", "flock", "lslocks", "readlink", "ps"):
        (bin_dir / name).symlink_to(shutil.which(name))

    def invoke(*args, commands=()):
        for name in commands:
            command = bin_dir / name
            command.write_text("""#!/bin/bash
case "$*" in
    "cache dir"|"env GOCACHE") echo "$HOME/cache dir" ;;
    "cache purge") exit 1 ;;
    *) echo "${0##*/} $*" >> "$HOME/log"
       rm -f "$HOME/cache dir/data" ;;
esac
""")
            command.chmod(0o755)
        script = tmp_path / "clean-cache"
        script.write_text(
            SCRIPT.read_text().replace("/var/cache/", f"{tmp_path}/system/").replace("/var/lib/pacman", f"{tmp_path}/db")
        )
        return subprocess.run(["bash", script, *args], env={"HOME": str(tmp_path), "PATH": str(bin_dir)}, capture_output=True, text=True)

    cache = tmp_path / "cache dir"
    cache.mkdir()
    (cache / "data").write_bytes(os.urandom(65536))
    return invoke


def test_preview(run, tmp_path):
    result = run(commands=["uv", "pip3", "go"])
    assert result.returncode == 0
    assert "\x1b" not in result.stdout
    assert "Preview" in result.stdout
    assert all(cmd in result.stdout for cmd in ("Prune unused entries", "Clear downloads and wheels", "Clear build cache"))
    assert "To clean: clean-cache --apply" in result.stdout
    assert "clean-cache --all" in result.stdout
    assert not (tmp_path / "log").exists()


def test_partial_failure(run, tmp_path):
    result = run("--apply", commands=["pip", "go"])
    assert result.returncode == 1
    assert "Failed: pip cache purge" in result.stderr
    assert (tmp_path / "log").read_text() == "go clean -cache\n"
    assert "Total saved: 64KiB" in result.stdout


@pytest.mark.parametrize(
    ("tool", "directory", "action"),
    [
        ("paccache", "pacman/pkg", "paccache -r -k 3"),
        ("apt-get", "apt/archives", "apt-get clean"),
    ],
)
def test_system(run, tmp_path, tool, directory, action):
    (tmp_path / "system" / directory).mkdir(parents=True)
    result = run("--system", "--apply", commands=[tool, "sudo", "uv"])
    assert result.returncode == 0
    log = (tmp_path / "log").read_text()
    assert action in log
    assert "uv" not in log


def test_invalid_option_before_cleanup(run, tmp_path):
    assert run("--apply", "--typo", commands=["uv"]).returncode == 2
    assert not (tmp_path / "log").exists()


@pytest.mark.parametrize(
    ("tool", "directory", "staging"),
    [("paccache", "pacman/pkg", "download-sUWc3J"), ("apt-get", "apt/archives", "partial")],
)
def test_system_preview_skips_private_downloads(run, tmp_path, tool, directory, staging):
    cache = tmp_path / "system" / directory
    cache.mkdir(parents=True)
    (cache / "download-tool-1.pkg.tar.zst").write_bytes(os.urandom(65536))
    commands = [tool, "sudo"]
    baseline = run("--system", commands=commands)
    private = cache / staging
    private.mkdir()
    (private / "unfinished").write_bytes(os.urandom(65536))
    private.chmod(0o700 if os.geteuid() == 0 else 0)
    try:
        result = run("--system", commands=commands)
        assert result.returncode == 0
        assert result.stderr == ""
        assert ("pacman" if tool == "paccache" else "APT") in result.stdout
        assert "clean-cache --system --apply" in result.stdout
        assert result.stdout == baseline.stdout
        assert not (tmp_path / "log").exists()
        applied = run("--system", "--apply", commands=commands)
        assert applied.returncode == 0
        assert "Total saved: 0B" in applied.stdout
        assert (tmp_path / "log").read_text().startswith(("sudo " if os.geteuid() else "") + tool)
    finally:
        private.chmod(0o700)


def test_all(run, tmp_path):
    (tmp_path / "system/pacman/pkg").mkdir(parents=True)
    commands = ["uv", "paccache", "sudo"]
    preview = run("--all", commands=commands)
    assert preview.returncode == 0
    assert "User caches" in preview.stdout and "System caches" in preview.stdout
    assert "Keep the newest 3 versions" in preview.stdout
    assert "To clean: clean-cache --all --apply" in preview.stdout
    assert not (tmp_path / "log").exists()

    applied = run("--apply", "--all", commands=commands)
    assert applied.returncode == 0
    user, system = (tmp_path / "log").read_text().splitlines()
    assert user == "uv cache prune"
    assert system.startswith(("sudo " if os.geteuid() else "") + "paccache -r")
    assert applied.stdout.count("Total saved:") == 1


def test_conflicting_scopes(run, tmp_path):
    result = run("--apply", "--system", "--all", commands=["uv"])
    assert result.returncode == 2
    assert not (tmp_path / "log").exists()


def test_empty_scope(run):
    result = run("--system")
    assert "No supported caches" in result.stdout
    assert "--apply" not in result.stdout


def test_busy_uv_cache(run, tmp_path):
    lock = tmp_path / "cache dir/.lock"
    with lock.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_SH)
        result = run("--apply", commands=["uv", "go"])
        assert result.returncode == 1
        assert "Skipped uv" in result.stderr
        assert str(lock) in result.stderr
        assert f"PID {os.getpid()}" in result.stderr
        assert "running for" in result.stderr
        assert (tmp_path / "log").read_text() == "go clean -cache\n"

    assert run("--apply", commands=["uv"]).returncode == 0
    assert "uv cache prune" in (tmp_path / "log").read_text()


def test_busy_uv_without_lslocks(run, tmp_path):
    (tmp_path / "bin/lslocks").unlink()
    with (tmp_path / "cache dir/.lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        result = run("--apply", commands=["uv"])
        assert result.returncode == 1
        assert "Lock holder unavailable" in result.stderr
        assert not (tmp_path / "log").exists()


def test_pacman_transaction_skips_sudo(run, tmp_path):
    (tmp_path / "system/pacman/pkg").mkdir(parents=True)
    (tmp_path / "db").mkdir()
    marker = tmp_path / "db/db.lck"
    marker.touch()
    result = run("--system", "--apply", commands=["paccache", "sudo"])
    assert result.returncode == 1
    assert "Skipped pacman" in result.stderr and marker.exists()
    assert not (tmp_path / "log").exists()


def test_apt_archive_lock(run, tmp_path):
    cache = tmp_path / "system/apt/archives"
    cache.mkdir(parents=True)
    with (cache / "lock").open("w") as handle:
        fcntl.lockf(handle, fcntl.LOCK_EX)
        result = run("--system", "--apply", commands=["apt-get", "sudo"])
        assert result.returncode == 1
        assert "Skipped APT" in result.stderr and f"PID {os.getpid()}" in result.stderr
        assert not (tmp_path / "log").exists()
    assert run("--system", "--apply").returncode == 0
    assert "apt-get clean" in (tmp_path / "log").read_text()


@pytest.mark.parametrize(("tool", "label"), [("pip", "pip"), ("go", "Go")])
def test_open_cache_files(run, tmp_path, tool, label):
    (tmp_path / "bin/awk").symlink_to(shutil.which("awk"))
    lsof = tmp_path / "bin/lsof"
    lsof.write_text('#!/bin/bash\nprintf "p12345\\ntDIR\\nn$HOME/cache dir/sub\\ntREG\\nn$HOME/cache dir-other/data\\n"\n')
    lsof.chmod(0o755)
    unrelated = run("--apply", commands=[tool])
    assert "Skipped" not in unrelated.stderr
    lsof.write_text('#!/bin/bash\nprintf "p12345\\ntREG\\nn$HOME/cache dir/sub/data\\n"\n')
    result = run("--apply")
    assert result.returncode == 1
    assert f"Skipped {label}" in result.stderr
    assert "PID 12345" in result.stderr
