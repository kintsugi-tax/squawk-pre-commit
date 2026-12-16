"""Tests for alembic.ini auto-detection."""

import importlib
import os
import sys
from pathlib import Path

from pytest import fixture

from squawk_alembic.hook import find_migrations_path, find_migrations_paths


@fixture()
def repo(tmp_path, monkeypatch):
    """Set up a fake repo directory and chdir into it."""
    monkeypatch.chdir(tmp_path)
    # Python 3.10 keeps a finder for a relative sys.path entry such as "libs"
    # with the cwd of an earlier test, and invalidate_caches does not drop it.
    for entry in [key for key in sys.path_importer_cache if not os.path.isabs(key)]:
        monkeypatch.delitem(sys.path_importer_cache, entry)
    importlib.invalidate_caches()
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


def _write_locations(repo, names, ini_options, value):
    for name in names:
        (repo / name).mkdir()
    (repo / "alembic.ini").write_text(
        "[alembic]\nscript_location = migrations\n"
        f"{ini_options}version_locations = {value}\n"
    )


def test_version_path_separator_alias(repo):
    _write_locations(
        repo, ["one dir", "two"], "version_path_separator = :\n", "one dir:two"
    )
    assert find_migrations_paths() == [Path("one dir"), Path("two")]


def test_path_separator_wins_over_version_path_separator(repo):
    _write_locations(
        repo,
        ["one dir", "two"],
        "path_separator = ;\nversion_path_separator = :\n",
        "one dir;two",
    )
    assert find_migrations_paths() == [Path("one dir"), Path("two")]


def test_os_path_separator(repo):
    _write_locations(
        repo, ["one dir", "two"], "path_separator = os\n", f"one dir{os.pathsep}two"
    )
    assert find_migrations_paths() == [Path("one dir"), Path("two")]


def test_semicolon_path_separator(repo):
    _write_locations(repo, ["one dir", "two"], "path_separator = ;\n", "one dir;two")
    assert find_migrations_paths() == [Path("one dir"), Path("two")]


def test_newline_path_separator(repo):
    _write_locations(
        repo, ["one dir", "two"], "path_separator = newline\n", "\n    one dir\n    two"
    )
    assert find_migrations_paths() == [Path("one dir"), Path("two")]


def test_unknown_separator_name_falls_back_to_legacy_split(repo):
    _write_locations(repo, ["one", "two"], "path_separator = bogus\n", "one, two")
    assert find_migrations_paths() == [Path("one"), Path("two")]


def test_here_interpolation_in_version_locations(repo):
    _write_locations(repo, ["one dir"], "path_separator = :\n", "%(here)s/one dir")
    assert find_migrations_paths() == [Path("one dir")]


def test_missing_version_location_warns_and_is_dropped(repo, capsys):
    _write_locations(repo, ["one"], "path_separator = :\n", "one:typo")
    assert find_migrations_paths() == [Path("one")]
    assert "ignoring version_locations entry 'typo'" in capsys.readouterr().err


def test_version_locations_set_but_all_missing_does_not_fall_back(repo, capsys):
    (repo / "migrations" / "versions").mkdir(parents=True)
    _write_locations(repo, [], "path_separator = :\n", "typo:other")
    assert find_migrations_paths() == []
    assert "ignoring version_locations entry 'typo'" in capsys.readouterr().err


def _make_package(repo, monkeypatch, name, with_versions):
    monkeypatch.delitem(sys.modules, name, raising=False)
    package_dir = repo / "libs" / name
    package_dir.mkdir(parents=True)
    (package_dir / "__init__.py").write_text("")
    if with_versions:
        (package_dir / "versions").mkdir()
    return package_dir


def test_package_resource_found_through_prepend_sys_path(repo, monkeypatch):
    package_dir = _make_package(repo, monkeypatch, "versionedpkg", True)
    _write_locations(
        repo,
        ["one"],
        "path_separator = ;\nprepend_sys_path = libs\n",
        "one;versionedpkg:versions",
    )
    original = sys.path[:]
    assert find_migrations_paths() == [
        Path("one"),
        (package_dir / "versions").resolve(),
    ]
    assert sys.path == original


def test_package_resource_without_prepend_sys_path_is_dropped(
    repo, monkeypatch, capsys
):
    _make_package(repo, monkeypatch, "hiddenpkg", True)
    (repo / "migrations" / "versions").mkdir(parents=True)
    _write_locations(repo, [], "", "hiddenpkg:versions")
    assert find_migrations_paths() == []
    assert "ignoring version_locations entry 'hiddenpkg:versions'" in (
        capsys.readouterr().err
    )


def test_package_resource_pointing_at_a_missing_directory_is_dropped(
    repo, monkeypatch, capsys
):
    _make_package(repo, monkeypatch, "emptypkg", False)
    (repo / "migrations" / "versions").mkdir(parents=True)
    _write_locations(repo, [], "prepend_sys_path = libs\n", "emptypkg:versions")
    assert find_migrations_paths() == []
    assert "ignoring version_locations entry 'emptypkg:versions'" in (
        capsys.readouterr().err
    )


def test_package_resource_for_an_unimportable_package_is_dropped(repo, capsys):
    (repo / "migrations" / "versions").mkdir(parents=True)
    _write_locations(repo, [], "", "nosuchpkg_xyz:versions")
    assert find_migrations_paths() == []
    assert "ignoring version_locations entry 'nosuchpkg_xyz:versions'" in (
        capsys.readouterr().err
    )


def test_package_resource_with_empty_package_name_is_dropped(repo, capsys):
    (repo / "migrations" / "versions").mkdir(parents=True)
    _write_locations(repo, [], "", ":versions")
    assert find_migrations_paths() == []
    assert "ignoring version_locations entry ':versions'" in capsys.readouterr().err


def test_package_resource_is_found_without_running_its_init(repo, monkeypatch):
    package_dir = _make_package(repo, monkeypatch, "heavypkg", True)
    (package_dir / "__init__.py").write_text(
        "import definitely_not_installed_xyz\nraise RuntimeError('executed')\n"
    )
    _write_locations(repo, [], "prepend_sys_path = libs\n", "heavypkg:versions")
    assert find_migrations_paths() == [(package_dir / "versions").resolve()]
    assert "heavypkg" not in sys.modules


def test_plain_module_package_resource_resolves_next_to_the_file(repo, monkeypatch):
    monkeypatch.delitem(sys.modules, "settingsmod", raising=False)
    (repo / "libs" / "versions").mkdir(parents=True)
    (repo / "libs" / "settingsmod.py").write_text("")
    _write_locations(repo, [], "prepend_sys_path = libs\n", "settingsmod:versions")
    assert find_migrations_paths() == [(repo / "libs" / "versions").resolve()]


def test_module_without_a_file_is_warned_and_skipped(repo, capsys):
    (repo / "migrations" / "versions").mkdir(parents=True)
    _write_locations(repo, [], "", "sys:versions")
    assert find_migrations_paths() == []
    assert "ignoring version_locations entry 'sys:versions'" in capsys.readouterr().err


def test_namespace_package_uses_the_directory_that_has_the_entry(repo, monkeypatch):
    monkeypatch.delitem(sys.modules, "nspkg", raising=False)
    (repo / "a" / "nspkg").mkdir(parents=True)
    (repo / "b" / "nspkg" / "versions").mkdir(parents=True)
    _write_locations(repo, [], "prepend_sys_path = a b\n", "nspkg:versions")
    assert find_migrations_paths() == [(repo / "b" / "nspkg" / "versions").resolve()]


def test_dotted_package_resource_joins_subpackages(repo, monkeypatch):
    package_dir = _make_package(repo, monkeypatch, "outerpkg", False)
    (package_dir / "inner" / "versions").mkdir(parents=True)
    _write_locations(repo, [], "prepend_sys_path = libs\n", "outerpkg.inner:versions")
    assert find_migrations_paths() == [(package_dir / "inner" / "versions").resolve()]
