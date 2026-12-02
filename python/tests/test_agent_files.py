"""`python -m phytograph agent-files` and `skills install`: the guidance an agent
finds in a user's project. No backend needed."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import phytograph as pg
from phytograph import __main__ as cli
from phytograph import _agent_files as af

SKILL_DIR = pg.skills_dir() / "phytograph"


def _run(*argv) -> int:
    return cli.main(list(map(str, argv)))


def test_agents_md_is_the_installed_skill_plus_generated_facts(tmp_path):
    assert _run("agent-files", tmp_path) == 0
    text = (tmp_path / "AGENTS.md").read_text()
    lines = text.splitlines()
    assert lines[0] == af.MARKER_LINE
    assert f"`phytograph` {pg.__version__}" in text
    assert f"engine {pg.EXPECTED_BACKEND_VERSION}" in text
    assert SKILL_DIR.as_posix() in text
    # The body IS the skill (one source): every non-heading line of SKILL.md's
    # body appears, with references/ links made absolute.
    body = af.skill_body(SKILL_DIR)
    for line in body.splitlines()[1:]:
        assert line in lines, f"AGENTS.md is missing a skill line: {line!r}"
    for link in re.findall(r"\]\(([^)]+)\)", text):
        if link.startswith("/"):
            assert (SKILL_DIR / "references").as_posix() in link
            assert Path(link).is_file(), link
    assert "](references/" not in text
    assert text.count("\n# ") == 1, "one H1 only"


def test_claude_md_imports_agents_md(tmp_path):
    _run("agent-files", tmp_path)
    assert (tmp_path / "CLAUDE.md").read_text() == f"{af.MARKER_LINE}\n\n@AGENTS.md\n"


def test_the_marker_rule(tmp_path, capsys):
    _run("agent-files", tmp_path)
    capsys.readouterr()
    _run("agent-files", tmp_path)
    assert capsys.readouterr().out.count(": unchanged") == 2
    # A managed file whose content is stale is rewritten.
    p = tmp_path / "AGENTS.md"
    p.write_text(af.MARKER_LINE + "\n\nold guidance\n")
    _run("agent-files", tmp_path)
    assert p.read_text() == af.agents_md()
    # Without the marker on the first line the file is the user's.
    own = "My notes\n" + af.MARKER_LINE + "\n"
    p.write_text(own)
    _run("agent-files", tmp_path)
    assert p.read_text() == own
    assert "user-owned" in capsys.readouterr().out


def test_a_users_claude_md_without_the_import_gets_a_note(tmp_path, capsys):
    (tmp_path / "CLAUDE.md").write_text("# my project\n")
    _run("agent-files", tmp_path)
    err = capsys.readouterr().err
    assert "@AGENTS.md" in err
    assert (tmp_path / "CLAUDE.md").read_text() == "# my project\n"
    (tmp_path / "CLAUDE.md").write_text("# my project\n@AGENTS.md\n")
    _run("agent-files", tmp_path)
    assert "@AGENTS.md" not in capsys.readouterr().err


@pytest.mark.parametrize("value", ["0", "off", "false", "no"])
def test_the_opt_out_writes_nothing(tmp_path, monkeypatch, value):
    monkeypatch.setenv(af.ENV_OPT_OUT, value)
    assert _run("agent-files", tmp_path) == 0
    assert list(tmp_path.iterdir()) == []


def test_dry_run_writes_nothing(tmp_path, capsys):
    _run("agent-files", tmp_path, "--dry-run")
    assert list(tmp_path.iterdir()) == []
    assert "would be written" in capsys.readouterr().out


def test_a_missing_directory_is_an_error(tmp_path, capsys):
    assert _run("agent-files", tmp_path / "nope") == 1
    assert "not a directory" in capsys.readouterr().err


def test_skills_install_copies_every_file_and_stamps_it(tmp_path):
    dest = tmp_path / ".claude" / "skills"
    assert _run("skills", "install", "--to", dest) == 0
    for src in SKILL_DIR.rglob("*"):
        if src.is_file() and "__pycache__" not in src.parts:
            dst = dest / "phytograph" / src.relative_to(SKILL_DIR)
            assert dst.read_bytes() == src.read_bytes(), dst
    assert pg.__version__ in (dest / "phytograph" / af.STAMP).read_text()
    # Re-running replaces what it installed.
    (dest / "phytograph" / "SKILL.md").write_text("stale")
    assert _run("skills", "install", "--to", dest) == 0
    assert (dest / "phytograph" / "SKILL.md").read_bytes() == (SKILL_DIR / "SKILL.md").read_bytes()


def test_skills_install_refuses_a_folder_it_did_not_install(tmp_path, capsys):
    mine = tmp_path / "phytograph"
    mine.mkdir()
    (mine / "SKILL.md").write_text("mine")
    assert _run("skills", "install", "--to", tmp_path) == 1
    assert "--force" in capsys.readouterr().err
    assert (mine / "SKILL.md").read_text() == "mine"
    assert _run("skills", "install", "--to", tmp_path, "--force") == 0
    assert (mine / "SKILL.md").read_bytes() == (SKILL_DIR / "SKILL.md").read_bytes()


# -- hints: what an agent that only ran `pip install phytograph` gets to see --
@pytest.fixture
def fresh_hint(monkeypatch, tmp_path):
    monkeypatch.setattr(af, "_hint_shown", False)
    monkeypatch.delenv(af.ENV_OPT_OUT, raising=False)
    monkeypatch.setenv("PHYTOGRAPH_BACKEND_CACHE", str(tmp_path / "cache"))
    project = tmp_path / "project" / "src"
    project.mkdir(parents=True)
    monkeypatch.chdir(project)
    return project


def test_a_project_without_guidance_gets_the_startup_hint_once(fresh_hint, monkeypatch):
    msg = af.startup_hint()
    assert msg and af.skill_entry().as_posix() in msg and "agent-files" in msg
    assert af.skill_entry().is_file()
    assert af.startup_hint() is None, "once per process"
    monkeypatch.setattr(af, "_hint_shown", False)   # a later process, same project
    assert af.startup_hint() is None, "once per project"


def test_the_hint_is_once_per_project_not_per_folder(fresh_hint, monkeypatch, tmp_path):
    # `src/` and `tests/` under one pyproject.toml are one project...
    (tmp_path / "project" / "pyproject.toml").write_text("[project]\nname = 'demo'\n")
    assert af.startup_hint() is not None
    monkeypatch.setattr(af, "_hint_shown", False)
    (tmp_path / "project" / "tests").mkdir()
    monkeypatch.chdir(tmp_path / "project" / "tests")
    assert af.startup_hint() is None
    # ...and another project still gets it.
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    monkeypatch.chdir(other)
    assert af.startup_hint() is not None


def test_an_unwritable_cache_still_shows_the_hint(fresh_hint, monkeypatch, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    monkeypatch.setenv("PHYTOGRAPH_BACKEND_CACHE", str(blocker))
    assert af.startup_hint() is not None


def test_agent_files_silences_the_startup_hint(fresh_hint):
    assert _run("agent-files", fresh_hint.parent) == 0  # a folder ABOVE the cwd counts
    assert af.startup_hint() is None


@pytest.mark.parametrize("rel", [".claude/skills/phytograph", ".agents/skills/phytograph"])
def test_an_installed_skill_silences_the_startup_hint(fresh_hint, rel):
    (fresh_hint / rel).mkdir(parents=True)
    (fresh_hint / rel / "SKILL.md").write_text("---\nname: phytograph\n---\n")
    assert af.startup_hint() is None


def test_an_unrelated_agents_md_does_not_silence_the_hint(fresh_hint):
    (fresh_hint / "AGENTS.md").write_text("# Use tabs.\n")
    assert af.startup_hint() is not None


def test_the_opt_out_silences_the_startup_hint(fresh_hint, monkeypatch):
    monkeypatch.setenv(af.ENV_OPT_OUT, "0")
    assert af.startup_hint() is None


@pytest.mark.parametrize("status,hinted", [(400, True), (422, True), (409, False), (500, False)])
def test_a_refused_request_points_at_the_skill_only_for_caller_errors(status, hinted):
    import httpx
    from phytograph._transport import Transport

    client = httpx.Client(base_url="http://test", transport=httpx.MockTransport(
        lambda req: httpx.Response(status, json={"detail": "bad voxel_size"})))
    t = Transport("http://test", None, client=client)
    with pytest.raises(pg.PhytographError) as e:
        t.get_json("/api/x")
    assert e.value.status == status and e.value.detail == "bad voxel_size"
    assert str(e.value).startswith("/api/x: bad voxel_size")
    assert (af.skill_entry().as_posix() in str(e.value)) is hinted
