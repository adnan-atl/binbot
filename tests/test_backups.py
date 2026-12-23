"""A failed backup is never kept as a good one, and somebody hears about it."""
import gzip
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.services import backups, jobs
from tests.test_inbox import _on, slack  # noqa: F401

COMPOSE = Path(__file__).resolve().parent.parent / "deploy" / "docker-compose.prod.yml"
GOOD = "COPY public.users (id) FROM stdin;\n1\n\\.\n--\n-- PostgreSQL database dump complete\n--\n"
NOON = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)

# Stands in for pg_dump: writes $DUMP, compressed, where -f says, and exits with $CODE.
PG_DUMP = """#!/bin/sh
while [ $# -gt 0 ]; do [ "$1" = -f ] && out=$2; shift; done
printf '%s' "$DUMP" | gzip > "$out"
[ -n "$CUT" ] && head -c 40 "$out" > "$out.cut" && mv "$out.cut" "$out"
exit $CODE
"""


@pytest.fixture
def run(tmp_path):
    """The backup container's own script, one time round."""
    yaml = pytest.importorskip("yaml")
    [script] = yaml.safe_load(COMPOSE.read_text())["services"]["backup"]["command"]
    folder, bin_ = tmp_path / "backups", tmp_path / "bin"
    folder.mkdir()
    bin_.mkdir()
    # sleep ends the script, and says how long it would have waited
    for name, body in {"pg_dump": PG_DUMP, "pg_isready": "#!/bin/sh\n",
                       "sleep": '#!/bin/sh\necho "slept $1"\nkill $PPID\n'}.items():
        (bin_ / name).write_text(body)
        (bin_ / name).chmod(0o755)
    script = script.replace("$$", "$").replace("/backups", str(folder))

    def once(dump=GOOD, code=0, cut=""):
        return subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, timeout=20, env={
            "PATH": f"{bin_}:{os.environ['PATH']}", "DUMP": dump, "CODE": str(code), "CUT": cut}).stdout

    once.folder = folder
    return once


def _old(folder: Path, days: int) -> Path:
    f = folder / f"binny-old-{days}.sql.gz"
    f.write_bytes(b"x")
    at = (datetime.now() - timedelta(days=days)).timestamp()
    os.utime(f, (at, at))
    return f


def test_a_good_dump_is_kept_and_old_ones_go(run):
    old, recent = _old(run.folder, 20), _old(run.folder, 5)
    (run.folder / "failed").touch()
    assert "slept 86400" in run()
    [new] = [f for f in run.folder.iterdir() if f != recent]
    assert gzip.decompress(new.read_bytes()).decode() == GOOD
    assert not old.exists() and recent.exists()


@pytest.mark.parametrize("bad", [
    {"code": 1},  # pg_dump failed, whatever it wrote first
    {"dump": "", "code": 1},
    {"dump": ""},
    {"dump": "--\n-- PostgreSQL database dump complete\n--\n"},  # an empty database
    {"dump": GOOD.split("--")[0]},  # stopped part way
    {"cut": "yes"},  # a damaged file
])
def test_a_bad_dump_is_never_kept_and_costs_nothing_older(run, bad):
    old = _old(run.folder, 20)
    run()
    [today] = [f for f in run.folder.iterdir() if f != old] or [None]
    assert today is not None and not old.exists()  # a good one from earlier the same day
    before, old = today.read_bytes(), _old(run.folder, 20)
    assert "slept 900" in run(**bad)
    assert {f.name for f in run.folder.iterdir()} == {today.name, old.name, "failed"}
    assert today.read_bytes() == before
    started = (run.folder / "failed").stat().st_mtime_ns
    run(**bad)
    assert (run.folder / "failed").stat().st_mtime_ns == started  # when it began, not the last try


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "backups_dir", str(tmp_path))

    def put(name, hours_ago):
        f = tmp_path / name
        f.touch()
        at = (NOON - timedelta(hours=hours_ago)).timestamp()
        os.utime(f, (at, at))
        return f

    return put


def test_adnan_is_told_once_and_it_comes_off_when_mended(db, slack, folder):  # noqa: F811
    folder("binny-2026-12-22.sql.gz", 22)
    marker = folder("failed", 0.5)
    assert backups.check(db, NOON) == "ok" and jobs.open_jobs(db) == []  # it may mend itself yet
    marker = folder("failed", 2)
    assert backups.check(db, NOON) == "failing"
    jobs.show_board(db, NOON)
    assert backups.check(db, NOON) == "failing"
    jobs.show_board(db, NOON + timedelta(hours=1))
    [told] = [p for p in slack.posts if "<@" in p["text"]]
    assert "backup isn't working" in told["text"] and "Tue 22 Dec, 14:00" in told["text"]
    marker.unlink()
    folder("binny-2026-12-23.sql.gz", 0)
    assert backups.check(db, NOON) == "ok" and jobs.open_jobs(db) == []


def test_no_backup_for_a_day_is_said_too(db, folder):
    assert backups.check(db, NOON) == "late"
    folder("binny-2026-12-22.sql.gz", 27)
    folder("binny-manual.sql.gz", 1)  # taken by hand: the daily one is still missing
    assert backups.check(db, NOON) == "late"
    [job] = jobs.open_jobs(db)
    assert job.diff["needs"] == "adnan"


def test_off_where_there_are_no_backups(db):
    assert backups.check(db) == "off"


def test_the_worker_can_read_the_backups_but_not_change_them():
    yaml = pytest.importorskip("yaml")
    worker = yaml.safe_load(COMPOSE.read_text())["services"]["worker"]
    assert worker["volumes"] == ["backups:/backups:ro"] and worker["environment"]["BACKUPS_DIR"] == "/backups"
