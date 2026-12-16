"""Pre-commit hook that generates DDL via alembic upgrade --sql and lints with squawk."""

import argparse
import ast
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
from configparser import ConfigParser, NoOptionError, NoSectionError
from dataclasses import dataclass
from pathlib import Path

_BRANCH_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/\-]*$")


def _read_alembic_config() -> ConfigParser | None:
    config_path = Path("alembic.ini")
    if not config_path.exists():
        return None

    # Alembic defines %(here)s as the directory holding the config file.
    # find_migrations_path must keep returning a relative Path, and its tests assert that.
    config = ConfigParser(defaults={"here": config_path.parent.as_posix()})
    config.read(config_path)
    return config


def find_migrations_path() -> Path | None:
    """Auto-detect the alembic migrations versions directory from alembic.ini."""
    config = _read_alembic_config()
    if config is None:
        return None

    try:
        script_location = config.get("alembic", "script_location")
    except (NoSectionError, NoOptionError):
        return None

    script_location = script_location.removeprefix("./")
    versions_path = Path(script_location) / "versions"

    if versions_path.is_dir():
        return versions_path

    return None


# Keys are the option names Alembic accepts for path_separator.
_PATH_SEPARATORS = {"space": " ", "newline": "\n", "os": os.pathsep, ":": ":", ";": ";"}

# Alembic splits an unconfigured version_locations on commas and spaces.
_LEGACY_LOCATION_SPLIT = re.compile(r", *|(?: +)")


def _version_locations(config: ConfigParser) -> list[str]:
    """Return the version_locations entries from the config, in order.

    path_separator wins over the older version_path_separator.
    With no separator, this mirrors Alembic's own comma-and-space split.
    An unknown separator name falls back to that same split.
    """
    try:
        raw = config.get("alembic", "version_locations")
    except (NoSectionError, NoOptionError):
        return []

    separator_name = None
    for option in ("path_separator", "version_path_separator"):
        if config.has_option("alembic", option):
            separator_name = config.get("alembic", option)
            break

    separator = _PATH_SEPARATORS.get(separator_name) if separator_name else None
    if separator is None:
        parts = _LEGACY_LOCATION_SPLIT.split(raw.strip())
    else:
        parts = raw.split(separator)

    return [part.strip() for part in parts if part.strip()]


# Alembic splits an unconfigured prepend_sys_path on commas, spaces and colons.
_LEGACY_SYS_PATH_SPLIT = re.compile(r", *|(?: +)|:")


def _prepend_sys_path(config: ConfigParser) -> list[str]:
    """Return the prepend_sys_path entries, split the way Alembic splits them.

    Alembic reads only path_separator here, not version_path_separator.
    """
    try:
        raw = config.get("alembic", "prepend_sys_path")
    except (NoSectionError, NoOptionError):
        return []

    separator_name = (
        config.get("alembic", "path_separator")
        if config.has_option("alembic", "path_separator")
        else None
    )
    separator = _PATH_SEPARATORS.get(separator_name) if separator_name else None
    if separator is None:
        parts = _LEGACY_SYS_PATH_SPLIT.split(raw)
    else:
        parts = [part.strip() for part in raw.split(separator)]
    return [part for part in parts if part]


def _resolve_location(raw: str) -> Path:
    """Turn one version_locations entry into a path.

    Alembic reads a non-absolute entry with a colon as a package resource,
    such as `mypkg:versions`. Its coerce_resource_to_filename helper is not
    public API, so this mirrors it. This finds the directory without importing
    the package, so the hook needs none of the consumer's dependencies.
    A namespace package can span several directories, so this returns the
    first candidate that is a directory. A plain module resolves next to its
    file, as Alembic does on Python 3.12 and later. On 3.10 and 3.11 Alembic
    raises for a plain module, and this hook is more lenient. A zipped package,
    a module without a file, or a package missing from sys.path gives a path
    that is not a directory. The caller warns and skips it.
    """
    if not os.path.isabs(raw) and ":" in raw:
        package, *parts = raw.split(":")
        top_level, *subpackages = package.split(".")
        try:
            # A top-level name only: find_spec imports the parent of a dotted name.
            spec = importlib.util.find_spec(top_level)
        except ValueError:
            # An empty name such as ":versions", or a module without a spec.
            return Path(raw)
        if spec is None:
            return Path(raw)
        if spec.submodule_search_locations:
            roots = [Path(root) for root in spec.submodule_search_locations]
        elif spec.origin and spec.origin.endswith(".py"):
            roots = [Path(spec.origin).parent]
        else:
            return Path(raw)
        candidates = [Path(root, *subpackages, *parts) for root in roots]
        return next((c for c in candidates if c.is_dir()), candidates[0])
    return Path(raw.removeprefix("./"))


def find_migrations_paths() -> list[Path]:
    """Return every directory Alembic reads revisions from.

    Alembic ignores script_location/versions once version_locations is set, so
    the two are alternatives, not a union. A version_locations entry that is
    not a directory is skipped with a warning and never replaced by the default.
    """
    config = _read_alembic_config()
    if config is None:
        return []

    raw_locations = _version_locations(config)
    if not raw_locations:
        default = find_migrations_path()
        return [default] if default else []

    # pre-commit runs this hook in an isolated venv, so a package that
    # Alembic finds through prepend_sys_path is not importable without this.
    original_sys_path = sys.path[:]
    sys.path[:0] = _prepend_sys_path(config)
    try:
        resolved = [(raw, _resolve_location(raw)) for raw in raw_locations]
    finally:
        sys.path[:] = original_sys_path

    locations: list[Path] = []
    for raw, path in resolved:
        if path.is_dir():
            locations.append(path)
        else:
            # A silent drop would hide a typo and lint the wrong directory.
            print(
                f"squawk-alembic: ignoring version_locations entry {raw!r}: not a directory",
                file=sys.stderr,
            )
    return locations


@dataclass(frozen=True, slots=True)
class RevisionInfo:
    revision: str
    down_revision: str | tuple[str, ...] | None
    is_merge: bool


def extract_revision_info(filepath: str | Path) -> RevisionInfo | None:
    """Parse a migration file to extract revision and down_revision from module-level assignments."""
    with open(filepath) as f:
        try:
            tree = ast.parse(f.read())
        except SyntaxError:
            return None

    revision: str | None = None
    down_revision: str | tuple[str, ...] | None = None

    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.AnnAssign):
            if not isinstance(node.target, ast.Name) or node.value is None:
                continue
            name = node.target.id
        elif isinstance(node, ast.Assign):
            if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
                continue
            name = node.targets[0].id
        else:
            continue
        if name == "revision":
            if isinstance(node.value, ast.Constant) and isinstance(
                node.value.value, str
            ):
                revision = node.value.value
        elif name == "down_revision":
            if isinstance(node.value, ast.Constant):
                if isinstance(node.value.value, str):
                    down_revision = node.value.value
                elif node.value.value is None:
                    down_revision = None
            elif isinstance(node.value, ast.Tuple):
                values: list[str] = []
                for elt in node.value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        values.append(elt.value)
                down_revision = tuple(values)

    if revision is None:
        return None

    is_merge = isinstance(down_revision, tuple)
    return RevisionInfo(
        revision=revision, down_revision=down_revision, is_merge=is_merge
    )


class GenerateSqlError(Exception):
    """Raised when alembic upgrade --sql fails."""


def generate_sql(filepath: str | Path) -> str | None:
    """Run alembic upgrade --sql to generate the complete DDL for a migration.

    Returns the SQL string, or None if the file should be skipped (merge migration,
    unparseable revision). Raises GenerateSqlError if alembic fails.
    """
    info = extract_revision_info(filepath)
    if info is None:
        return None

    if info.is_merge:
        return None

    base = info.down_revision if isinstance(info.down_revision, str) else "base"
    target = f"{base}:{info.revision}"

    env = os.environ.copy()
    if "DATABASE_URL" not in env:
        env["DATABASE_URL"] = "postgresql://localhost/lint"

    try:
        result = subprocess.run(
            ["alembic", "upgrade", target, "--sql"],
            capture_output=True,
            text=True,
            env=env,
        )
    except FileNotFoundError as exc:
        raise GenerateSqlError(
            "squawk-alembic: alembic not found. Ensure alembic is installed in your environment."
        ) from exc

    if result.returncode != 0:
        raise GenerateSqlError(
            f"squawk-alembic: alembic upgrade --sql failed for {filepath}:\n{result.stderr}"
        )

    return result.stdout


def validate_branch(branch: str) -> bool:
    """Validate that a branch name is safe and exists in git.

    For remote refs (origin/...), attempts a shallow fetch when the ref is
    missing locally, common in CI shallow clones.
    """
    if not _BRANCH_RE.match(branch) or ".." in branch:
        print(
            f"squawk-alembic: invalid branch name: {branch!r}",
            file=sys.stderr,
        )
        return False
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", branch],
            capture_output=True,
        )
    except FileNotFoundError:
        print("squawk-alembic: git not found", file=sys.stderr)
        return False
    if result.returncode == 0:
        return True

    if branch.startswith("origin/"):
        remote_branch = branch.removeprefix("origin/")
        # A bare "git fetch origin <branch>" only writes FETCH_HEAD in a
        # single-branch clone, so name the tracking ref to populate.
        fetch = subprocess.run(
            [
                "git",
                "fetch",
                "origin",
                f"refs/heads/{remote_branch}:refs/remotes/{branch}",
                "--depth=1",
            ],
            capture_output=True,
        )
        if fetch.returncode == 0:
            verify = subprocess.run(
                ["git", "rev-parse", "--verify", branch],
                capture_output=True,
            )
            if verify.returncode == 0:
                return True

    print(
        f"squawk-alembic: branch '{branch}' not found in git",
        file=sys.stderr,
    )
    return False


def file_exists_on_branch(filepath: str, branch: str) -> bool:
    """Check if a file exists on the given git branch."""
    try:
        result = subprocess.run(
            ["git", "cat-file", "-e", f"{branch}:{filepath}"],
            capture_output=True,
        )
    except FileNotFoundError:
        return False
    return result.returncode == 0


class _SquawkNotFound(Exception):
    pass


def _lint_file(
    filepath: str, migrations_paths: list[Path], diff_branch: str | None
) -> int:
    """Lint a single migration file. Returns 0 on success/skip, 1 on failure.

    Raises _SquawkNotFound if the squawk binary is missing.
    """
    # Resolve both sides against the working directory so an absolute filename
    # matches the relative migrations directory.
    absolute_path = Path(os.path.abspath(filepath))
    if not any(
        absolute_path.is_relative_to(os.path.abspath(path)) for path in migrations_paths
    ):
        return 0

    # git reads "<branch>:<path>" relative to the repository root, so an absolute
    # filename would never match and every migration would look new.
    # The relative path agrees with that only when the hook runs from the repo
    # root, where alembic.ini is expected.
    git_path = Path(os.path.relpath(filepath)).as_posix()
    if diff_branch and file_exists_on_branch(git_path, diff_branch):
        return 0

    try:
        sql = generate_sql(filepath)
    except GenerateSqlError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except OSError as exc:
        print(
            f"squawk-alembic: cannot read migration file: {exc}",
            file=sys.stderr,
        )
        return 1

    if not sql:
        return 0

    with tempfile.NamedTemporaryFile(mode="w", suffix=".sql", delete=False) as tmp:
        tmp.write(sql)
        tmp_path = tmp.name

    try:
        result = subprocess.run(
            ["squawk", tmp_path],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            output = result.stdout.replace(tmp_path, filepath)
            error = result.stderr.replace(tmp_path, filepath)
            if output:
                print(output)
            if error:
                print(error, file=sys.stderr)
            return 1
    except FileNotFoundError:
        # Translate the low-level "squawk binary missing" OSError into our domain
        # error; the original FileNotFoundError is an implementation detail, so
        # suppress its chain with `from None`.
        raise _SquawkNotFound from None
    finally:
        Path(tmp_path).unlink(missing_ok=True)

    return 0


def main() -> int:
    """CLI entrypoint. Returns 0 on success, 1 on any failure."""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--diff-branch",
        default=None,
        help="Only lint migration files that don't exist on this branch.",
    )
    parser.add_argument("files", nargs="*")
    args = parser.parse_args()

    if not args.files:
        return 0

    if args.diff_branch and not validate_branch(args.diff_branch):
        return 1

    migrations_paths = find_migrations_paths()
    if not migrations_paths:
        print(
            "squawk-alembic: could not find alembic.ini or a versions directory "
            "from script_location or version_locations",
            file=sys.stderr,
        )
        return 1

    exit_code = 0

    for filepath in args.files:
        try:
            result = _lint_file(filepath, migrations_paths, args.diff_branch)
        except _SquawkNotFound:
            print(
                "squawk-alembic: squawk not found. Install with: pip install squawk-cli",
                file=sys.stderr,
            )
            return 1
        if result != 0:
            exit_code = 1

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
