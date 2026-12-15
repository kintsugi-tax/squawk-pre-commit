"""Tests for alembic.ini auto-detection."""

from pathlib import Path

from pytest import fixture

from squawk_alembic.hook import find_migrations_path, find_migrations_paths


@fixture()
def repo(tmp_path, monkeypatch):
    """Set up a fake repo directory and chdir into it."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_standard_layout(repo):
    (repo / "migrations" / "versions").mkdir(parents=True)
    (repo / "alembic.ini").write_text("[alembic]\nscript_location = ./migrations\n")
    result = find_migrations_path()
    assert result is not None
    assert result.name == "versions"
    assert result.parent.name == "migrations"


def test_nested_layout(repo):
    (repo / "backend" / "migrations" / "versions").mkdir(parents=True)
    (repo / "alembic.ini").write_text(
        "[alembic]\nscript_location = ./backend/migrations\n"
    )
    result = find_migrations_path()
    assert result is not None
    assert result.name == "versions"
    assert result.parent.name == "migrations"


def test_no_dot_slash_prefix(repo):
    (repo / "migrations" / "versions").mkdir(parents=True)
    (repo / "alembic.ini").write_text("[alembic]\nscript_location = migrations\n")
    assert find_migrations_path() is not None


def test_no_alembic_ini(repo):
    assert find_migrations_path() is None


def test_missing_script_location(repo):
    (repo / "alembic.ini").write_text("[alembic]\n")
    assert find_migrations_path() is None


def test_missing_alembic_section(repo):
    (repo / "alembic.ini").write_text("[other]\nkey = value\n")
    assert find_migrations_path() is None


def test_versions_dir_missing(repo):
    (repo / "migrations").mkdir()
    (repo / "alembic.ini").write_text("[alembic]\nscript_location = ./migrations\n")
    assert find_migrations_path() is None


def test_here_interpolation(repo):
    (repo / "alembic" / "versions").mkdir(parents=True)
    (repo / "alembic.ini").write_text("[alembic]\nscript_location = %(here)s/alembic\n")
    result = find_migrations_path()
    assert result is not None
    assert result.resolve() == (repo / "alembic" / "versions").resolve()


def test_version_locations_replace_default_versions_dir(repo):
    (repo / "migrations" / "versions").mkdir(parents=True)
    (repo / "one").mkdir()
    (repo / "two").mkdir()
    (repo / "alembic.ini").write_text(
        "[alembic]\nscript_location = migrations\nversion_locations = one two\n"
    )
    assert find_migrations_paths() == [Path("one"), Path("two")]


def test_version_locations_honor_path_separator(repo):
    (repo / "one dir").mkdir()
    (repo / "two").mkdir()
    (repo / "alembic.ini").write_text(
        "[alembic]\nscript_location = migrations\n"
        "path_separator = :\n"
        "version_locations = one dir:two\n"
    )
    assert find_migrations_paths() == [Path("one dir"), Path("two")]


def test_version_locations_unset_falls_back_to_script_location(repo):
    (repo / "migrations" / "versions").mkdir(parents=True)
    (repo / "alembic.ini").write_text("[alembic]\nscript_location = migrations\n")
    assert find_migrations_paths() == [Path("migrations/versions")]
