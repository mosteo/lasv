"""
Discovery of the public Ada specs of a release on disk.

The crate's own folder is located by its manifest (alire.toml with a
matching name), which also handles crates published from a subfolder of
a shared repository. Source folders come from the project files the
manifest names (Source_Dirs). When they cannot be resolved, every .ads
outside test/demo/example/proof folders is taken instead. The method
used is reported so that results can be qualified.
"""
import os
import re
import tomllib
from dataclasses import dataclass, field

# Folders never considered part of the public API (case-insensitive)
EXCLUDED_FOLDERS = {
    'demo', 'demos',
    'example', 'examples',
    'impl', 'implementation',
    'private', 'priv',
    'prover', 'provers', 'proof', 'proofs',
    'test', 'tester', 'tests', 'testsuite', 'testsuites', 'regtests',
    'bench', 'benchmark', 'benchmarks',
    'sample', 'samples', 'tutorial', 'tutorials',
    'alire', 'obj', 'lib',
}

# How deep to look for the crate manifest inside a release folder
MAX_MANIFEST_DEPTH = 5


class ReleaseMissingError(Exception):
    """A release folder that should be on disk is not there."""


@dataclass
class DiscoveredSpecs:
    """Specs of one release, keyed by declared unit name."""
    specs: dict[str, str] = field(default_factory=dict)
    method: str = "none"          # gpr | gpr-partial | scan | none
    collisions: list[str] = field(default_factory=list)


def comparable(old: 'DiscoveredSpecs', new: 'DiscoveredSpecs') -> bool:
    """
    Whether file-level differences between two releases mean anything:
    a release found through its project files and one found by scanning
    (or not found) differ in what they include, not in their API.
    """
    gpr = {'gpr', 'gpr-partial'}
    return old.method == new.method or {old.method, new.method} <= gpr


def _is_excluded(name: str) -> bool:
    """True for folders that never hold public API sources."""
    return name.lower() in EXCLUDED_FOLDERS or name.startswith('.')


def _is_nested_crate(folder: str) -> bool:
    """A subfolder with its own manifest is another crate (vendored)."""
    return os.path.isfile(os.path.join(folder, 'alire.toml'))


def find_crate_root(release_path: str, crate: str) -> str | None:
    """
    Return the shallowest folder under release_path whose alire.toml
    declares the given crate name, or None.
    """
    base_depth = release_path.rstrip(os.sep).count(os.sep)
    found: list[tuple[int, str]] = []
    for root, dirs, files in os.walk(release_path):
        depth = root.count(os.sep) - base_depth
        if depth >= MAX_MANIFEST_DEPTH:
            dirs[:] = []
        # Older alr versions placed subfolder crates under .alire/
        dirs[:] = sorted(d for d in dirs
                         if d == '.alire' or not _is_excluded(d))
        if 'alire.toml' in files:
            try:
                with open(os.path.join(root, 'alire.toml'), 'rb') as f:
                    name = tomllib.load(f).get('name')
            except (OSError, tomllib.TOMLDecodeError):
                continue
            if name == crate:
                found.append((depth, root))
    return min(found)[1] if found else None


def project_files(crate_root: str, crate: str) -> list[str]:
    """Project files named by the manifest (default: <crate>.gpr)."""
    try:
        with open(os.path.join(crate_root, 'alire.toml'), 'rb') as f:
            manifest = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        manifest = {}
    names = manifest.get('project-files', [f"{crate}.gpr"])
    if not isinstance(names, list):
        names = [f"{crate}.gpr"]
    return [os.path.join(crate_root, n) for n in names
            if isinstance(n, str)]


def _strip_gpr_comments(text: str) -> str:
    """Remove -- comments from project file text (no strings with --)."""
    return re.sub(r'--[^\n]*', '', text)


def gpr_source_dirs(gpr_path: str) -> tuple[list[tuple[str, bool]], bool]:
    """
    Source folders declared in a project file, as (path, recursive)
    pairs relative to the file's folder, and whether they were fully
    resolved. Every Source_Dirs declaration counts (union over scenario
    case arms), and lists appended to Project'Source_Dirs are taken
    too. Literals joined by string concatenation ("src/" & Target) and
    variables cannot be resolved here and make the result incomplete.
    """
    with open(gpr_path, 'rb') as f:
        text = _strip_gpr_comments(f.read().decode('utf-8', 'replace'))
    decls = re.findall(r'for\s+Source_Dirs\s+use\s+(.*?);', text,
                       flags=re.IGNORECASE | re.DOTALL)
    if not decls:
        # Not declared: the project's own folder, non-recursive
        return [('.', False)], True
    dirs: list[tuple[str, bool]] = []
    complete = True
    for expr in decls:
        for match in re.finditer(r'"([^"]*)"', expr):
            before = expr[:match.start()].rstrip()
            after = expr[match.end():].lstrip()
            if before.endswith('&') or after.startswith('&'):
                complete = False      # part of a string concatenation
                continue
            path = match.group(1)
            recursive = path.endswith('**')
            path = path[:-2] if recursive else path
            dirs.append((path.rstrip('/') or '.', recursive))
        rest = re.sub(r'"[^"]*"', '', expr)
        rest = re.sub(r"project\s*'\s*source_dirs", '', rest,
                      flags=re.IGNORECASE)
        if re.search(r'[A-Za-z_]', rest):
            complete = False          # variables or other attributes
    return dirs, complete


# First library unit declared in a spec, skipping generic formals
# ("with procedure ...") and access-to-subprogram types
_UNIT_DECL = re.compile(
    r'(?<![\w.])(?<!with )(?<!access )(?<!protected )'
    r'(package|procedure|function)\s+(?!body\b)([A-Za-z][\w.]*)',
    re.IGNORECASE)


def unit_name(path: str) -> str | None:
    """
    The Ada unit a spec file declares, lower-cased (e.g.
    "interfaces.rp2350.clocks"), or None if it cannot be found. File
    names are not reliable identities: GNAT's runtime files use
    shortened ("krunched") names that change between releases.
    """
    # Imported here: specs imports nothing from this module, but keep
    # discovery importable on its own
    from lasv.specs import read_spec, strip_comments  # pylint: disable=C0415
    try:
        text = strip_comments(read_spec(path))
    except OSError:
        return None
    text = re.sub(r'"[^"]*"', '""', text)
    match = _UNIT_DECL.search(' '.join(text.split()))
    return match.group(2).lower() if match else None


def _sources_in(folder: str, recursive: bool,
                suffixes: tuple[str, ...] = ('.ads',)) -> list[str]:
    """Source files in a folder, skipping excluded subfolders and nested
    crates."""
    if not os.path.isdir(folder):
        return []
    if not recursive:
        return sorted(os.path.join(folder, f) for f in os.listdir(folder)
                      if f.endswith(suffixes)
                      and os.path.isfile(os.path.join(folder, f)))
    result = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not _is_excluded(d)
                         and not _is_nested_crate(os.path.join(root, d)))
        result.extend(os.path.join(root, f) for f in sorted(files)
                      if f.endswith(suffixes))
    return result


def _is_generated_config(path: str, crate: str) -> bool:
    """Alire's generated <crate>_config.ads changes with every release."""
    return os.path.basename(path).lower() == f"{crate.lower()}_config.ads"


def source_files(release_path: str, crate: str,
                 suffixes: tuple[str, ...] = ('.ads',)
                 ) -> tuple[list[str], str]:
    """
    Source files of a release's crate with the given suffixes, and the
    method used to find them (gpr, gpr-partial, scan, none). Raises
    ReleaseMissingError when the release folder does not exist.
    """
    if not os.path.isdir(release_path):
        raise ReleaseMissingError(f"Release folder missing: {release_path}")

    crate_root = find_crate_root(release_path, crate) or release_path
    files: list[str] = []
    method = 'scan'
    gprs = [g for g in project_files(crate_root, crate)
            if os.path.isfile(g)]
    default_gpr = os.path.join(crate_root, f"{crate}.gpr")
    if not gprs and os.path.isfile(default_gpr):
        # Declared project files may only exist after a build/install
        gprs = [default_gpr]
    if gprs:
        complete = True
        for gpr in gprs:
            dirs, gpr_complete = gpr_source_dirs(gpr)
            complete = complete and gpr_complete
            base = os.path.dirname(gpr)
            for path, recursive in dirs:
                folder = os.path.normpath(os.path.join(base, path))
                files.extend(_sources_in(folder, recursive, suffixes))
        if files:
            # Unresolvable entries (variables, concatenations) are lost;
            # scanning the whole crate instead would pull in examples
            # and vendored code, which is worse
            method = 'gpr' if complete else 'gpr-partial'
    if not files:
        files.extend(_sources_in(crate_root, True, suffixes))
    return sorted(set(files)), (method if files else 'none')


def discover_specs(release_path: str, crate: str) -> DiscoveredSpecs:
    """
    Find the public specs of a release, keyed by unit name. Raises
    ReleaseMissingError when the release folder does not exist.
    """
    files, method = source_files(release_path, crate)
    result = DiscoveredSpecs(method=method)
    for path in files:
        if _is_generated_config(path, crate):
            continue
        name = unit_name(path) or os.path.basename(path)
        if name in result.specs:
            # Same unit in several folders (e.g. per-platform variants):
            # keep the first in sorted order, deterministically
            result.collisions.append(path)
            continue
        result.specs[name] = path
    return result
