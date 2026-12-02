"""Spec discovery from manifests and project files."""
# pylint: disable=missing-function-docstring
import pytest
from conftest import write

from lasv.discovery import (
    discover_specs, gpr_source_dirs, ReleaseMissingError)

SPEC = "package P is end P;\n"


def _manifest(root, crate: str, extra: str = "") -> None:
    write(root / "alire.toml",
          f'name = "{crate}"\nversion = "1.0.0"\n{extra}')


def test_gpr_source_dirs_literals_and_recursion(tmp_path):
    gpr = write(tmp_path / "c.gpr", """project C is
   --  for Source_Dirs use ("commented");
   case Os is
      when "linux" => for Source_Dirs use ("src", "src/linux");
      when others => for Source_Dirs use ("src", "src/win/**");
   end case;
end C;
""")
    dirs, complete = gpr_source_dirs(gpr)
    assert complete
    assert ("src", False) in dirs
    assert ("src/linux", False) in dirs
    assert ("src/win", True) in dirs
    assert ("commented", False) not in dirs


def test_gpr_source_dirs_unresolvable(tmp_path):
    gpr = write(tmp_path / "c.gpr",
                'project C is\n   for Source_Dirs use ("src", Extra);\n'
                'end C;\n')
    dirs, complete = gpr_source_dirs(gpr)
    assert dirs == [("src", False)] and not complete


def test_gpr_without_source_dirs_means_project_folder(tmp_path):
    gpr = write(tmp_path / "c.gpr", "project C is\nend C;\n")
    assert gpr_source_dirs(gpr) == ([(".", False)], True)


def test_discovery_uses_project_files(tmp_path):
    rel = tmp_path / "c_1.0.0_abc"
    _manifest(rel, "c", 'project-files = ["gnat/c.gpr"]\n')
    write(rel / "gnat" / "c.gpr",
          'project C is for Source_Dirs use ("../src", "../config");'
          '\nend C;\n')
    write(rel / "src" / "c.ads", SPEC)
    write(rel / "config" / "c_config.ads", SPEC)
    write(rel / "tests" / "t.ads", SPEC)
    found = discover_specs(str(rel), "c")
    assert found.method == "gpr"
    assert sorted(found.specs) == ["c.ads"]


def test_discovery_finds_subdir_crate(tmp_path):
    rel = tmp_path / "repo_abc"
    _manifest(rel / "mysql" / "repo_abc", "repo")
    write(rel / "mysql" / "repo_abc" / "src" / "repo.ads", SPEC)
    crate_root = rel / "mysql" / "repo_abc" / "mysql"
    _manifest(crate_root, "repo_mysql")
    write(crate_root / "repo_mysql.gpr",
          'project Repo_Mysql is for Source_Dirs use ("src");\nend R;\n')
    write(crate_root / "src" / "repo-mysql.ads", SPEC)
    found = discover_specs(str(rel), "repo_mysql")
    assert list(found.specs) == ["repo-mysql.ads"]
    assert found.method == "gpr"


def test_discovery_falls_back_to_scan(tmp_path):
    rel = tmp_path / "c_1.0.0_abc"
    _manifest(rel, "c")
    write(rel / "include" / "c.ads", SPEC)
    write(rel / "examples" / "e.ads", SPEC)
    found = discover_specs(str(rel), "c")
    assert found.method == "scan"
    assert list(found.specs) == ["c.ads"]


def test_collisions_are_deterministic(tmp_path):
    rel = tmp_path / "c_1.0.0_abc"
    _manifest(rel, "c")
    write(rel / "c.gpr", 'project C is for Source_Dirs use '
          '("src/windows", "src/linux");\nend C;\n')
    write(rel / "src" / "linux" / "c-os.ads", SPEC)
    write(rel / "src" / "windows" / "c-os.ads", SPEC)
    found = discover_specs(str(rel), "c")
    assert found.specs["c-os.ads"].endswith("linux/c-os.ads")
    assert len(found.collisions) == 1


def test_missing_release_raises(tmp_path):
    with pytest.raises(ReleaseMissingError):
        discover_specs(str(tmp_path / "absent"), "c")


def test_scan_skips_vendored_crates(tmp_path):
    rel = tmp_path / "c_1.0.0_abc"
    _manifest(rel, "c")
    write(rel / "src" / "c.ads", SPEC)
    _manifest(rel / "deps" / "util", "util")
    write(rel / "deps" / "util" / "src" / "util.ads", SPEC)
    found = discover_specs(str(rel), "c")
    assert list(found.specs) == ["c.ads"]


def test_partial_gpr_is_not_padded_with_a_scan(tmp_path):
    rel = tmp_path / "c_1.0.0_abc"
    _manifest(rel, "c")
    write(rel / "c.gpr", 'project C is for Source_Dirs use ("src", X);\n'
          'end C;\n')
    write(rel / "src" / "c.ads", SPEC)
    write(rel / "tutorial" / "lesson.ads", SPEC)
    found = discover_specs(str(rel), "c")
    assert found.method == "gpr-partial"
    assert list(found.specs) == ["c.ads"]


def test_missing_declared_gpr_falls_back_to_crate_gpr(tmp_path):
    rel = tmp_path / "c_1.0.0_abc"
    _manifest(rel, "c", 'project-files = ["install/share/gpr/c.gpr"]\n')
    write(rel / "c.gpr", 'project C is for Source_Dirs use ("src");\n'
          'end C;\n')
    write(rel / "src" / "c.ads", SPEC)
    write(rel / "regtests" / "t.ads", SPEC)
    found = discover_specs(str(rel), "c")
    assert found.method == "gpr"
    assert list(found.specs) == ["c.ads"]


def test_release_dir_from_new_and_old_alr_names(tmp_path, monkeypatch):
    from lasv import releases  # pylint: disable=import-outside-toplevel
    monkeypatch.chdir(tmp_path)
    (tmp_path / "releases" / "ado_mysql" / "ada_ado_9071ae7c").mkdir(
        parents=True)
    (tmp_path / "releases" / "hello" / "hello_1.0.0_abcdef12").mkdir(
        parents=True)
    assert releases.resolve_release_dir(
        "ado_mysql", "ada_ado_6880300b_9071ae7c/./mysql/") == \
        "releases/ado_mysql/ada_ado_9071ae7c"
    assert releases.resolve_release_dir(
        "hello", "hello_1.0.0_abcdef12") == \
        "releases/hello/hello_1.0.0_abcdef12"
    assert releases.resolve_release_dir(
        "hello", "hello_1.0.1_99999999") == \
        "releases/hello/hello_1.0.1_99999999"
