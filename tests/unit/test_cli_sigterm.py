"""``recotem train`` must stop on SIGTERM when it is a container's PID 1.

The kernel discards a signal sent to PID 1 while its disposition is the
default, so ``docker stop`` waited out the grace period and then SIGKILLed.
A test cannot become PID 1, so the child below only reports that it is one.
Any other process still dies *by* the signal, which is what tells the two
apart: exit status 143 against a returncode of -15.
"""

from __future__ import annotations

import signal
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX signal semantics"
)

_CHILD = """
import os, signal, sys, time
import recotem.training.pipeline as pipeline

if sys.argv[2] == "pid1":
    os.getpid = lambda: 1

def _run_training(*args, **kwargs):
    signal.raise_signal(signal.SIGTERM)
    time.sleep(30)

pipeline.run_training = _run_training

from recotem.cli import app

app(["train", sys.argv[1]])
"""


def _train_and_sigterm(tmp_path: Path, mode: str) -> int:
    recipe = tmp_path / "recipe.yaml"
    recipe.write_text(
        f"""\
name: sigterm
source:
  type: csv
  path: {tmp_path / "data.csv"}
schema:
  user_column: user_id
  item_column: item_id
training:
  algorithms: [TopPop]
  n_trials: 1
output:
  path: {tmp_path / "sigterm.recotem"}
"""
    )
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, str(recipe), mode],
        capture_output=True,
        timeout=60,
    )
    return proc.returncode


def test_train_as_pid1_exits_143_on_sigterm(tmp_path: Path) -> None:
    assert _train_and_sigterm(tmp_path, "pid1") == 128 + signal.SIGTERM


def test_train_elsewhere_keeps_the_default_sigterm_action(tmp_path: Path) -> None:
    assert _train_and_sigterm(tmp_path, "normal") == -signal.SIGTERM
