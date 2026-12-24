"""remote_wake.sh: a flag on another machine wakes a bot here."""

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "remote_wake.sh"


@pytest.fixture
def world(tmp_path):
    # An "ssh" that runs the command on this machine.
    fake = tmp_path / "bin" / "ssh"
    fake.parent.mkdir()
    fake.write_text('#!/bin/bash\nexec bash -c "${@: -1}"\n')
    fake.chmod(0o755)
    env = dict(
        os.environ,
        PATH=f"{fake.parent}:{os.environ['PATH']}",
        HOME=str(tmp_path / "home"),
        INJECT_DIR=str(tmp_path / "inject"),
        REMOTE_WAKE_POLL="1",
        WAKE_WHEN_POLL="1",
    )
    flag = tmp_path / "far away" / "job.flag"
    flag.parent.mkdir()

    def run(*args):
        return subprocess.run(
            [str(SCRIPT), "--host", "box", "--flag", str(flag), "--bot", "t", *args],
            env=env, capture_output=True, text=True, timeout=30,
        )

    yield run, flag, tmp_path / "inject" / "t"
    run("--cancel")


def wakes(spool, wait):
    end = time.time() + wait
    while time.time() < end and not list(spool.glob("*.json")):
        time.sleep(0.2)
    time.sleep(1.5)
    return [json.loads(p.read_text())["text"] for p in spool.glob("*.json")]


def test_it_fires_once_with_the_log_and_the_last_message(world):
    run, flag, spool = world
    log = flag.with_name("job.log")
    log.write_text("almost\nfinished\n")
    assert run("--timeout", "1m", "--message", "first").returncode == 0
    assert run("--timeout", "1m", "--message", "it's \"second\"", "--log", str(log)).returncode == 0
    assert wakes(spool, 2) == []
    flag.write_text("true\n")
    [text] = wakes(spool, 15)
    assert "condition met" in text and "it's \"second\"" in text and "finished" in text


def test_cancel_and_timeout(world):
    run, flag, spool = world
    run("--timeout", "1m", "--message", "x")
    assert "cancelled" in run("--cancel").stdout
    flag.write_text("true")
    assert wakes(spool, 3) == []
    flag.unlink()
    run("--timeout", "2", "--message", "late")
    [text] = wakes(spool, 15)
    assert "TIMED OUT" in text


@pytest.mark.parametrize("path", ["relative.flag", "~/x.flag"])
def test_paths_that_would_mean_the_wrong_machine(world, path):
    run, _, _ = world
    assert run("--flag", path, "--timeout", "1m", "--message", "x").returncode == 2
