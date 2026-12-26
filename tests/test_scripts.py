"""Custom Script connections: real child processes, no network."""

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from fake_webhook import HOOK_URL, FakeWebhook
from periodicool import downloads, notify, scripts
from periodicool.models import Issue, Notification

from fake_prowlarr import KEY
from test_downloads import L311, TODAY, finish, issue, seen
from test_downloads import env as env  # noqa: F401  (fixture)

posix_only = pytest.mark.skipif(os.name == "nt", reason="needs Unix permissions and signals")

DUMP = """
import json, os, pathlib
out = pathlib.Path(__file__).with_name("ran.jsonl")
own = {k.lower(): v for k, v in os.environ.items()}
with out.open("a", encoding="utf-8") as f:
    f.write(json.dumps(own) + "\\n")
"""


def make_script(folder: Path, body: str, name: str = "hook") -> Path:
    """An executable that runs `body` as Python: a shebang on Unix, a .cmd on Windows."""
    folder.mkdir(parents=True, exist_ok=True)
    code = folder / f"{name}.py"
    code.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8", newline="\n")
    if os.name != "nt":
        code.chmod(0o755)
        return code
    wrapper = folder / f"{name}.cmd"
    wrapper.write_text(f'@"{sys.executable}" "{code}"\n', encoding="utf-8")
    return wrapper


def runs(folder: Path) -> list[dict]:
    out = folder / "ran.jsonl"
    return [json.loads(x) for x in out.read_text("utf-8").splitlines()] if out.exists() else []


@pytest.fixture
def hook(env, tmp_path):
    env.folder = tmp_path / "scripts"
    env.webhook = FakeWebhook()
    notify.start(
        sessionmaker(env.session.bind, expire_on_commit=False),
        env.webhook,
        inline=True,
        settings=env.settings,
    )
    yield env
    notify.stop()


def add_script(e, body=DUMP, events=("Download",), **kw):
    options = {"path": str(make_script(e.folder, body)), "timeout_s": 30} | kw.pop("options", {})
    row = Notification(
        name=kw.pop("name", "Fix titles"),
        kind="script",
        url="",
        events=list(events),
        settings=options,
        **kw,
    )
    e.session.add(row)
    e.session.commit()
    return row


def do_import(e):
    g = downloads.grab(e.session, seen(e, L311)[L311], e.prowlarr, e.sab, TODAY).grab
    e.session.commit()
    finish(e, g, {"Linux311.pdf": b"magazine"})
    downloads.monitor(e.session, e.sab, e.settings, e.prowlarr, TODAY)
    return g


# Events


def test_import_runs_the_script_after_the_commit(hook, monkeypatch):
    e = hook
    monkeypatch.setenv("PROWLARR_API_KEY", "env-prowlarr-key")
    monkeypatch.setenv("SABNZBD_API_KEY", "env-sab-key")
    monkeypatch.setenv("PERIODICOOL_SECRET", "env-secret")
    row = add_script(e)
    g = do_import(e)
    assert runs(e.folder) == []  # not before the commit
    e.session.commit()
    [ran] = runs(e.folder)
    path = e.settings.library_dir / issue(e).file_path
    assert ran["periodicool_eventtype"] == "Download"
    assert Path(ran["periodicool_issuefile_path"]) == path.absolute() and path.is_file()
    assert ran["periodicool_issuefile_relativepath"] == issue(e).file_path
    assert ran["periodicool_issuefile_format"] == "pdf"
    assert ran["periodicool_issuefile_size"] == "8"
    assert ran["periodicool_issuefile_hardlinked"] == "False"
    assert ran["periodicool_magazine_title"] == "Linux Magazine"
    assert ran["periodicool_issue_key"] == "n311" and ran["periodicool_issue_number"] == "311"
    assert ran["periodicool_issue_date"] and ran["periodicool_issue_volume"] == ""
    assert ran["periodicool_release_title"] == L311
    assert ran["periodicool_download_client"] == "SABnzbd"
    assert ran["periodicool_download_id"] == g.job_id
    # None of PeriodiCool's own secrets reach the script.
    assert "prowlarr_api_key" not in ran and "sabnzbd_api_key" not in ran
    assert "periodicool_secret" not in ran and "path" in ran
    assert KEY not in str(ran) and "env-" not in str(ran)
    e.session.refresh(row)
    assert row.last_status == "sent" and row.last_error is None
    assert e.webhook.calls == []  # a script entry is never posted to


def test_rollback_runs_nothing(hook):
    e = hook
    add_script(e)
    do_import(e)
    e.session.rollback()
    e.session.commit()
    assert runs(e.folder) == []


def test_only_wanted_events_and_enabled_scripts(hook):
    e = hook
    row = add_script(e, events=("Grab",))
    do_import(e)
    e.session.commit()
    assert [r["periodicool_eventtype"] for r in runs(e.folder)] == ["Grab"]
    row.enabled = False
    e.session.commit()
    notify.queue_event(e.session, "Grab", {"eventType": "Grab"})
    e.session.commit()
    assert len(runs(e.folder)) == 1


def test_health_warnings_only_when_asked_for(hook):
    e = hook
    row = add_script(e, events=("Health",))
    warning = {"kind": "warn", "name": "Clock", "message": "Off by 3 minutes."}
    notify.health_event(e.session, False, warning)
    e.session.commit()
    assert runs(e.folder) == []
    row.settings = row.settings | {"include_health_warnings": True}
    e.session.commit()
    notify.health_event(e.session, False, warning)
    e.session.commit()
    [ran] = runs(e.folder)
    assert ran["periodicool_health_issue_name"] == "Clock"
    assert ran["periodicool_health_issue_level"] == "warn"
    assert ran["periodicool_health_issue_message"] == "Off by 3 minutes."


def test_a_failing_script_is_noted_and_the_next_one_still_runs(hook, caplog):
    e = hook
    bad = add_script(e, "print('first'); print('no such tag'); raise SystemExit(3)", name="Bad")
    good = Notification(
        name="Good",
        kind="script",
        url="",
        events=["Download"],
        settings={"path": str(make_script(e.folder / "b", DUMP)), "timeout_s": 30},
    )
    e.session.add(good)
    e.session.commit()
    do_import(e)
    e.session.commit()
    e.session.refresh(bad)
    e.session.refresh(good)
    assert bad.last_status == "failed" and bad.last_error == "exit code 3: no such tag"
    assert good.last_status == "sent" and len(runs(e.folder / "b")) == 1
    assert "first" in caplog.text


# Values


def test_hostile_values_arrive_as_plain_text(hook):
    e = hook
    nasty = "Mag $(touch pwned) `id` \"q\" 'q' ; rm -rf / & echo %PATH%"
    path = make_script(e.folder, DUMP)
    payload = {"eventType": "Grab", "release": {"title": nasty + "\nsecond\0line"}}
    own = scripts.variables(payload, e.settings.library_dir)
    result = scripts.run(str(path), own, e.settings, 30)
    assert result.ok, result
    [ran] = runs(e.folder)
    assert ran["periodicool_release_title"] == nasty + " second line"
    assert sorted(p.name for p in e.folder.iterdir() if p.suffix != ".cmd") == [
        "hook.py",
        "ran.jsonl",
    ]


# Which files may run


def test_paths_that_may_not_run(env, tmp_path):
    settings = replace(env.settings, import_dir=tmp_path / "import")
    good = make_script(tmp_path / "scripts", DUMP)
    assert scripts.check_path(str(good), settings) is None
    assert "Enter" in scripts.check_path("", settings)
    assert "full path" in scripts.check_path("scripts/hook.sh", settings)
    assert "does not exist" in scripts.check_path(str(tmp_path / "nope.sh"), settings)
    assert "does not exist" in scripts.check_path(str(tmp_path) + "/a\0b", settings)
    assert "not a file" in scripts.check_path(str(tmp_path / "scripts"), settings)
    for name, folder in (
        ("library", settings.library_dir),
        ("downloads", settings.downloads_dir),
        ("import", settings.import_dir),
    ):
        inside = make_script(folder / "deep", DUMP)
        assert f"inside the {name} folder" in scripts.check_path(str(inside), settings)
        sneaky = f"{tmp_path / 'scripts'}/../{inside.relative_to(tmp_path).as_posix()}"
        assert f"inside the {name} folder" in scripts.check_path(sneaky, settings)
        link = tmp_path / "scripts" / f"{name}-link"
        try:
            link.symlink_to(inside)
        except OSError:
            continue  # Windows without the right to make links
        assert f"inside the {name} folder" in scripts.check_path(str(link), settings)


@posix_only
def test_a_script_must_be_executable(env, tmp_path):
    path = make_script(tmp_path / "scripts", DUMP)
    path.chmod(0o644)
    assert "chmod +x" in scripts.check_path(str(path), env.settings)


@posix_only
def test_a_script_without_a_first_line_says_so(env, tmp_path):
    path = tmp_path / "plain"
    path.write_text("echo hi\n")
    path.chmod(0o755)
    result = scripts.run(str(path), {}, env.settings, 5)
    assert not result.ok and "#!/bin/sh" in result.what


def test_the_path_is_checked_again_at_run_time(hook):
    e = hook
    row = add_script(e)
    row.settings = row.settings | {"path": str(make_script(e.settings.downloads_dir / "job", DUMP))}
    e.session.commit()
    do_import(e)
    e.session.commit()
    e.session.refresh(row)
    assert row.last_status == "failed" and "inside the downloads folder" in row.last_error
    assert runs(e.settings.downloads_dir / "job") == []


# Time, output and threads


def test_time_limit_stops_the_script_and_its_children(env, tmp_path):
    folder = tmp_path / "scripts"
    child = "import time, pathlib; time.sleep(4); pathlib.Path('late').write_text('x')"
    body = f"""
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", {child!r}])
print("started", flush=True)
time.sleep(60)
"""
    path = make_script(folder, body)
    started = time.monotonic()
    result = scripts.run(str(path), {}, env.settings, 1.5)
    assert not result.ok and "stopped after 1.5 seconds" in result.what
    assert time.monotonic() - started < 10
    time.sleep(4)
    assert not (folder / "late").exists()
    assert not scripts._running


def test_only_the_end_of_the_output_is_kept(env, tmp_path):
    path = make_script(tmp_path / "s", "print('start ' + 'x' * 3_000_000)\nprint('the end')")
    result = scripts.run(str(path), {}, env.settings, 30)
    assert result.ok and result.output.endswith("the end")
    assert len(result.output) <= scripts.OUTPUT_LIMIT and "start" not in result.output


def test_a_slow_script_does_not_hold_up_a_webhook(env, tmp_path):
    e = env
    e.folder = tmp_path / "scripts"
    body = "import pathlib, time\npathlib.Path('began').write_text('x')\ntime.sleep(60)"
    row = add_script(e, body, events=("Grab",), options={"timeout_s": 60})
    e.session.add(Notification(name="Hook", url=HOOK_URL, events=["Grab"]))
    e.session.commit()
    posted = threading.Event()
    fake = FakeWebhook()

    def transport(*args):
        posted.set()
        return fake(*args)

    sessions = sessionmaker(e.session.bind, expire_on_commit=False)
    sender = notify.start(sessions, transport, settings=e.settings)
    try:
        sender.submit("Grab", {"eventType": "Grab"})
        assert posted.wait(10)
        until = time.monotonic() + 10
        while not (e.folder / "began").exists() and time.monotonic() < until:
            time.sleep(0.05)
        assert (e.folder / "began").exists()
        sender.submit("Grab", {"eventType": "Grab"})  # never gets its turn
        # The database is free while the script runs.
        row.name = "Renamed"
        e.session.commit()
    finally:
        started = time.monotonic()
        notify.stop()
    assert time.monotonic() - started < 8  # stopping does not wait out the script
    assert not scripts._running


# The imported file


def test_stored_size_follows_a_script_that_rewrites_the_file(hook):
    e = hook
    body = """
import os
path = os.environ["periodicool_issuefile_path"]
with open(path, "rb") as f:
    data = f.read()
with open(path + ".new", "wb") as f:
    f.write(data + b" and a title")
os.replace(path + ".new", path)
"""
    add_script(e, body)
    do_import(e)
    e.session.commit()
    e.session.expire_all()
    assert issue(e).file_size == len(b"magazine and a title")
    assert (e.settings.library_dir / issue(e).file_path).stat().st_size == issue(e).file_size


def test_a_script_that_deletes_the_file_is_only_logged(hook, caplog):
    e = hook
    add_script(e, "import os\nos.remove(os.environ['periodicool_issuefile_path'])")
    do_import(e)
    e.session.commit()
    e.session.expire_all()
    assert isinstance(issue(e), Issue) and issue(e).file_size == 8
    assert "is gone after a custom script ran" in caplog.text


def test_hard_link_is_reported_and_a_safe_replace_leaves_the_seed_alone(env, tmp_path):
    seed, library = tmp_path / "seed.pdf", env.settings.library_dir
    seed.write_bytes(b"seeding")
    try:
        os.link(seed, library / "a.pdf")
    except OSError:
        pytest.skip("no hard links here")
    payload = {"eventType": "Download", "file": {"path": "a.pdf"}}
    own = scripts.variables(payload, library)
    assert own["periodicool_issuefile_hardlinked"] == "True"
    body = """
import os
path = os.environ["periodicool_issuefile_path"]
with open(path + ".new", "wb") as f:
    f.write(b"changed")
os.replace(path + ".new", path)
"""
    assert scripts.run(str(make_script(tmp_path / "s", body)), own, env.settings, 30).ok
    assert (library / "a.pdf").read_bytes() == b"changed" and seed.read_bytes() == b"seeding"


# Command line


def test_cli_notify_test_runs_a_script(env, tmp_path):
    env.folder = tmp_path / "scripts"
    row = add_script(env)
    env_vars = os.environ | {
        "PERIODICOOL_CONFIG_DIR": str(env.settings.config_dir),
        "PERIODICOOL_LIBRARY_DIR": str(env.settings.library_dir),
        "PERIODICOOL_DOWNLOADS_DIR": str(env.settings.downloads_dir),
    }
    done = subprocess.run(
        [sys.executable, "-m", "periodicool", "notify", "test", str(row.id)],
        env=env_vars,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "the script finished in" in done.stdout
    assert runs(env.folder)[0]["periodicool_eventtype"] == "Test"
