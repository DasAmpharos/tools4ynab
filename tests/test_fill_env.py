"""Runs scripts/fill_env.py against a fake `bw` command."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from dotenv import dotenv_values

SCRIPT = Path(__file__).parent.parent / "scripts" / "fill_env.py"
PASSWORD = "p'a\\s $X#1"
ITEM = {
    "name": "Fake item",
    "login": {"username": "me@example.com", "password": PASSWORD},
    "fields": [{"name": "token", "value": "tok-1"}],
    "notes": None,
}


@pytest.fixture
def run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    items, calls = tmp_path / "items.json", tmp_path / "calls"
    items.write_text(json.dumps([ITEM]))
    bw = bin_dir / "bw"
    bw.write_text(
        f'#!/bin/sh\necho "$1" >> "{calls}"\n'
        '[ "$1" = unlock ] && echo sess\n[ "$1" = list ] || exit 0\n'
        '[ "$BW_SESSION" = sess ] || exit 1\n'
        # "missing" matches nothing except an archived item.
        f'case "$*" in *archived*missing*) cat "{items}";; *missing*) echo "[]";; '
        f'*) cat "{items}";; esac\n'
    )
    bw.chmod(0o755)

    def _run(env_file: Path, answers: list[str]):
        done = subprocess.run(
            [sys.executable, str(SCRIPT), str(env_file)],
            input="".join(f"{a}\n" for a in answers),
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        )
        return done, calls.read_text().split() if calls.exists() else []

    return _run


def test_fills_empty_settings_without_showing_secrets(run, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("# comment\nYNAB_API_KEY=\nYNAB_BUDGET_ID=budget-abc\nSMTP_PASSWORD=\n")
    # Search, item, part for each vault setting ("-" skips), then the typed recipients.
    answers = ["", "1", "3", "-", "-", "", "1", "1", "", "1", "2", "a@example.com, b@example.com"]
    done, calls = run(env_file, answers)

    assert done.returncode == 0, done.stderr
    assert "tok-1" not in done.stdout and PASSWORD not in done.stdout
    assert calls[0] == "unlock" and calls[-1] == "lock"
    assert env_file.stat().st_mode & 0o777 == 0o600
    assert env_file.read_text().startswith("# comment\n")
    assert dotenv_values(env_file) == {
        "YNAB_API_KEY": "tok-1",
        "YNAB_BUDGET_ID": "budget-abc",  # already set, so left alone
        "SMTP_USER": "me@example.com",
        "SMTP_PASSWORD": PASSWORD,
        "NOTIFY_EMAIL_TO": "a@example.com, b@example.com",
    }


def test_cancelling_changes_nothing_and_locks_the_vault(run, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("YNAB_API_KEY=\n")
    done, calls = run(env_file, ["", "1"])  # input ends partway through
    assert done.returncode == 1 and "not changed" in done.stderr
    assert env_file.read_text() == "YNAB_API_KEY=\n"
    assert calls[-1] == "lock"


def test_failed_search_explains_and_star_lists_everything(run, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("YNAB_API_KEY=\n")
    done, _ = run(env_file, ["missing", "*", "1", "3", "-", "-", "-", "-", "", ""])
    assert done.returncode == 0, done.stderr
    assert "No items found" in done.stdout
    assert "Found in archived" in done.stdout and "Found in trash" not in done.stdout
    assert dotenv_values(env_file) == {"YNAB_API_KEY": "tok-1"}
