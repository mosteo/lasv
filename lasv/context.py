"""
Shared context and type definitions for LASV.
"""

import atexit
import datetime
import functools
import hashlib
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from enum import Enum

import semver
import yaml
from tqdm import tqdm

from lasv import prompts
from lasv.llm import Endpoint, LlmUsage


# PyYAML's C implementation, when present, is ~5x faster on large files
# pylint: disable=invalid-name  # aliases of classes, used as constants
YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)
YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
# pylint: enable=invalid-name
CHECKPOINT_SECONDS = 60


class CostLimitReached(Exception):
    """The run reached its cost ceiling; stop cleanly."""


class ContextLocked(Exception):
    """Another live LASV process is using the same context file."""


def _process_alive(pid: int) -> bool:
    """True if a process with this id exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@functools.cache
def lasv_version() -> str:
    """git describe of the LASV checkout, or 'unknown'."""
    try:
        return subprocess.run(
            ["git", "describe", "--always", "--dirty", "--tags"],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


class ChangeType(Enum):
    """Enumeration for the type of change."""
    MAJOR = "MAJOR"
    MINOR = "minor"


class Compliance(Enum):
    """Enumeration for compliance status."""
    STRICT = "strict"
    LAX = "lax"
    NO = "no"
    INCOMPLETE = "incomplete"  # A changed spec could not be analyzed
    NOT_APPLICABLE = "n/a"     # No version bump (e.g. prerelease -> release)
    ERROR = "error"  # Error during analysis


class BumpType(Enum):
    """Enumeration for version bump types."""
    MAJOR = "major"
    MINOR = "minor"
    PATCH = "patch"
    NONE = "none"


def normalize_model_name(model: str | None) -> str | None:
    """
    Normalize model name for storage so ':free' variants map to the same key.
    """
    if not model:
        return None
    if model.endswith(":free"):
        return model[:-5]
    return model


def fix_context_data(context: "LasvContext") -> int:
    """
    Normalize stored model keys by removing ':free' suffixes.
    Returns the number of keys updated.
    """
    # Imported here: releases imports this module
    from lasv import releases  # pylint: disable=import-outside-toplevel
    fixed_count = 0
    crates_data = context.data.get("crates", {})
    release_entries = []
    for crate_name, crate_data in crates_data.items():
        releases_dict = crate_data.get("releases", {})
        for release_version, release_data in releases_dict.items():
            release_entries.append((crate_name, release_version, release_data))
    for crate_name, release_version, release_data in tqdm(
        release_entries, desc="Normalizing model keys"
    ):
        diagnosis = release_data.get("diagnosis")
        if not isinstance(diagnosis, dict):
            continue
        prev_version = None
        for key in list(diagnosis.keys()):
            if key.endswith(":free"):
                new_key = normalize_model_name(key)
                if new_key and new_key != key:
                    diagnosis[new_key] = diagnosis.pop(key)
                    fixed_count += 1
        for analyzer_key, analyzer_data in list(diagnosis.items()):
            if analyzer_key == "from_version":
                continue
            if not isinstance(analyzer_data, dict):
                continue
            if "compliant" not in analyzer_data:
                del diagnosis[analyzer_key]
                fixed_count += 1
                continue
            if "from_version" in analyzer_data:
                del analyzer_data["from_version"]
                fixed_count += 1
        if "from_version" not in diagnosis:
            if prev_version is None:
                prev_version = releases.find_previous_version(
                    crate_name, release_version
                )
            if prev_version:
                diagnosis["from_version"] = prev_version
                fixed_count += 1
    return fixed_count


@dataclass
class ChangeInfo:
    """Information about a detected change."""
    severity: ChangeType
    line: int
    col: int
    description: str
    filename: str = ""  # File where the change occurred (new version)
    old_filename: str = ""  # File of the old version (for diffs)
    entity: str = ""  # Affected declaration (structured replies)
    category: str = ""  # Change category (structured replies)


class LasvContext:
    """Encapsulates lasv context data with load/save functionality."""

    def __init__(self, filename: str = "lasv.yaml") -> None:
        self.filename = filename
        self.data = {}
        self.model: str | None = None
        self.model_key: str | None = None
        self.all_releases = False
        self.all_specs = False
        self.blacklist: set = set()
        self.prompt_name: str = "detailed"  # Default prompt name
        self.endpoints: dict[str, Endpoint] = {}
        self.max_cost: float | None = None
        self.repetitions = 1
        self._last_save = time.monotonic()
        self.detector = False
        self.hybrid = False
        self.max_unknown_costs = 3
        self.run_cost = 0.0
        self.unknown_costs = 0

    def lock(self) -> None:
        """
        Take an exclusive lock on the context file for this process, so
        that two runs cannot overwrite each other's results. A lock left
        by a process that no longer exists is taken over.
        """
        lock_file = self.filename + ".lock"
        while True:
            try:
                fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    with open(lock_file, encoding="utf-8") as f:
                        pid = int(f.read().strip() or 0)
                except (OSError, ValueError):
                    pid = 0
                if pid and _process_alive(pid):
                    raise ContextLocked(
                        f"{self.filename} is in use by process {pid} "
                        f"(remove {lock_file} if that is wrong)") from None
                os.remove(lock_file)
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
            atexit.register(self.unlock)
            return

    def unlock(self) -> None:
        """Release the lock taken by this process, if any."""
        lock_file = self.filename + ".lock"
        try:
            with open(lock_file, encoding="utf-8") as f:
                if f.read().strip() == str(os.getpid()):
                    os.remove(lock_file)
        except OSError:
            pass

    def load(self) -> dict:
        """Load context from YAML file."""
        if os.path.exists(self.filename):
            print(f"Loading context from {self.filename}...")
            with open(self.filename, "r", encoding="utf-8") as f:
                loaded = yaml.load(f, Loader=YAML_LOADER)
                self.data = loaded if loaded else {}

        if 'crates' not in self.data:
            self.data['crates'] = {}

        return self.data

    def load_config(self, filename: str = "config.yaml") -> None:
        """
        Load optional configuration data.
        Currently supports:
        - blacklist: list of crate names to skip
        - prompt: name of the prompt to use for LLM analysis
        - models: per-model endpoint, e.g.
            models:
              inkling-2-mini:
                api_base: http://localhost:1234/v1
                api_key_env: null    # no key needed
                params: {temperature: 0, max_tokens: 8192}
                context_tokens: 131072   # model's context window
        - max_unknown_costs: queries without a reported cost tolerated
          under --max-cost (default 3)
        """
        if not os.path.exists(filename):
            return
        try:
            with open(filename, "r", encoding="utf-8") as f:
                config = yaml.safe_load(f) or {}
        except (OSError, yaml.YAMLError) as e:
            print(f"Warning: could not load {filename}: {e}")
            return

        blacklist = config.get("blacklist", [])
        if isinstance(blacklist, list):
            self.blacklist = {str(name) for name in blacklist}
        else:
            print(f"Warning: {filename} blacklist must be a list.")

        prompt = config.get("prompt")
        if prompt is not None:
            if isinstance(prompt, str):
                self.prompt_name = prompt
            else:
                print(f"Warning: {filename} prompt must be a string.")

        models = config.get("models") or {}
        if not isinstance(models, dict):
            print(f"Warning: {filename} models must be a mapping.")
            models = {}
        for name, settings in models.items():
            settings = settings or {}
            self.endpoints[str(name)] = Endpoint(
                api_base=settings.get("api_base", Endpoint.api_base),
                api_key_env=settings.get("api_key_env",
                                         Endpoint.api_key_env),
                params=dict(settings.get("params") or {}),
                context_tokens=int(settings.get(
                    "context_tokens", Endpoint.context_tokens)))

        if "max_unknown_costs" in config:
            self.max_unknown_costs = int(config["max_unknown_costs"])

    def endpoint(self) -> Endpoint:
        """Endpoint of the current model (OpenRouter unless configured)."""
        return self.endpoints.get(self.model_key or self.model or "",
                                  Endpoint())

    def analyzer_key(self) -> str:
        """
        Key under which the current model's diagnoses are stored: the
        normalized model name plus the prompt actually used.
        """
        key = f"{self.model_key or self.model}({self.prompt_name})"
        return key + "+lal" if self.hybrid else key

    def analyzer_keys(self) -> list[str]:
        """
        Keys of all repetitions of the current model: the plain key for
        the first, then key#2, key#3, ...
        """
        base = self.analyzer_key()
        return [base] + [f"{base}#{k}"
                         for k in range(2, self.repetitions + 1)]

    def get_diagnosis(self, crate: str, version: str,
                      analyzer: str) -> dict | None:
        """The stored diagnosis of one analyzer for a release, if any."""
        diag = (
            self.data.get('crates', {})
            .get(crate, {})
            .get('releases', {})
            .get(version, {})
            .get('diagnosis', {})
            .get(analyzer)
        )
        return diag if isinstance(diag, dict) else None

    def diagnosis_is_complete(self, crate: str, version: str,
                              analyzer: str,
                              from_version: str | None = None) -> bool:
        """
        True for a finished diagnosis of the pair from_version -> version.
        Interrupted runs (no verdict), failed ones (error) and those made
        against another previous release (the index changed) are not.
        """
        diag = self.get_diagnosis(crate, version, analyzer)
        if diag is None or 'compliant' not in diag \
                or diag['compliant'] == Compliance.ERROR.value:
            return False
        if from_version is None:
            return True
        stored = diag.get('run', {}).get('from_version') or (
            self.data['crates'][crate]['releases'][version]
            .get('diagnosis', {}).get('from_version'))
        return stored == from_version

    def remove_diagnosis(self, crate: str, version: str,
                         analyzer: str) -> None:
        """Remove one analyzer's diagnosis of a release."""
        release = (self.data.get('crates', {}).get(crate, {})
                   .get('releases', {}).get(version, {}))
        release.get('diagnosis', {}).pop(analyzer, None)

    def record_retrieve_failure(self, crate: str, version: str,
                                message: str) -> None:
        """Remember that a release could not be downloaded."""
        self.ensure_release(crate, version)
        self.data['crates'][crate]['releases'][version][
            'retrieve_error'] = message
        self.checkpoint()

    def clear_retrieve_failure(self, crate: str, version: str) -> None:
        """Forget a past download failure once the release is on disk."""
        release = (self.data.get('crates', {}).get(crate, {})
                   .get('releases', {}).get(version))
        if isinstance(release, dict) and 'retrieve_error' in release:
            del release['retrieve_error']
            self.checkpoint()

    def retrieve_failures(self) -> list[tuple[str, str, str]]:
        """All recorded download failures as (crate, version, message)."""
        failures = []
        for crate, crate_data in self.data.get('crates', {}).items():
            releases = (crate_data or {}).get('releases', {}) or {}
            for version, release in releases.items():
                if isinstance(release, dict) and 'retrieve_error' in release:
                    failures.append((crate, version,
                                     release['retrieve_error']))
        return failures

    def clear_diagnosis(self, crate: str) -> None:
        """Remove all diagnosis data for a given crate."""
        if 'crates' in self.data and crate in self.data['crates']:
            crate_data = self.data['crates'][crate]
            if 'releases' in crate_data:
                for release in crate_data['releases'].values():
                    if 'diagnosis' in release:
                        del release['diagnosis']
                self.checkpoint()

    def ensure_release(self, crate: str, version: str) -> None:
        """Ensure a release entry exists (without diagnosis)."""
        if 'crates' not in self.data:
            self.data['crates'] = {}
        if crate not in self.data['crates']:
            self.data['crates'][crate] = {}
        if 'releases' not in self.data['crates'][crate]:
            self.data['crates'][crate]['releases'] = {}
        if version not in self.data['crates'][crate]['releases']:
            self.data['crates'][crate]['releases'][version] = {}
            self.checkpoint()

    def start_diagnosis(
        self, crate: str, version: str, analyzer: str,
        from_version: str | None = None
    ) -> None:
        """Initialize diagnosis structure for a specific analyzer."""
        if 'crates' not in self.data:
            self.data['crates'] = {}
        if crate not in self.data['crates']:
            self.data['crates'][crate] = {}
        if 'releases' not in self.data['crates'][crate]:
            self.data['crates'][crate]['releases'] = {}
        if version not in self.data['crates'][crate]['releases']:
            self.data['crates'][crate]['releases'][version] = {}

        rel_data = self.data['crates'][crate]['releases'][version]
        if 'diagnosis' not in rel_data:
            rel_data['diagnosis'] = {}

        diag_data = {'changes': [], 'run': self.run_metadata(from_version)}
        if from_version:
            # The latest pairing; each analyzer keeps its own in 'run'
            rel_data['diagnosis']['from_version'] = from_version
        rel_data['diagnosis'][analyzer] = diag_data
        self.checkpoint()

    def record_query(
        self, crate: str, version: str, analyzer: str, spec: str,
        usage: LlmUsage, reply: str,
    ) -> float | None:
        """
        Store one model query (tokens, cost, parameters, raw reply) in a
        diagnosis, update its totals and the run's cost. Returns the
        accumulated cost of the diagnosis.
        """
        if usage.cost is None:
            self.unknown_costs += 1
        else:
            self.run_cost += usage.cost
        diag = self.get_diagnosis(crate, version, analyzer)
        if diag is None:
            return None
        diag.setdefault('queries', []).append({
            'spec': spec,
            'model': usage.model,
            'params': usage.params,
            'prompt_tokens': usage.prompt_tokens,
            'completion_tokens': usage.completion_tokens,
            'reasoning_tokens': usage.reasoning_tokens,
            'cached_tokens': usage.cached_tokens,
            'cost': usage.cost,
            'latency_s': usage.latency_s,
            'finish_reason': usage.finish_reason,
            'reply': reply,
        })
        diag['llm_spec_chars'] = diag.get('llm_spec_chars', 0) \
            + usage.spec_chars
        diag['llm_system_chars'] = diag.get('llm_system_chars', 0) \
            + usage.system_chars
        diag['llm_chars'] = diag['llm_spec_chars'] + diag['llm_system_chars']
        if usage.cost is not None:
            diag['llm_cost'] = diag.get('llm_cost', 0.0) + usage.cost
        self.checkpoint()
        return diag.get('llm_cost')

    def check_budget(self) -> None:
        """
        Raise CostLimitReached before a query once the run has spent
        max_cost, or once too many queries reported no cost.
        """
        if self.max_cost is None:
            return
        if self.run_cost >= self.max_cost:
            raise CostLimitReached(
                f"Run cost ${self.run_cost:.4f} reached the limit "
                f"${self.max_cost:.4f}.")
        if self.unknown_costs > self.max_unknown_costs:
            raise CostLimitReached(
                f"{self.unknown_costs} queries reported no cost "
                f"(limit {self.max_unknown_costs}).")

    def run_metadata(self, from_version: str | None) -> dict:
        """What is needed to know how a diagnosis was produced."""
        meta = {
            'lasv_version': lasv_version(),
            'date': datetime.datetime.now(datetime.timezone.utc)
                    .isoformat(timespec='seconds'),
            'from_version': from_version,
            'all_releases': self.all_releases,
            'all_specs': self.all_specs,
        }
        if self.model:
            prompt = prompts.INSTRUCTIONS.get(self.prompt_name, '')
            endpoint = self.endpoint()
            meta.update({
                'model': self.model,
                'prompt': self.prompt_name,
                'prompt_sha256': hashlib.sha256(
                    prompt.encode('utf-8')).hexdigest(),
                'api_base': endpoint.api_base,
                'params': endpoint.params,
                'context_tokens': endpoint.context_tokens,
            })
        return meta

    def emit_change(self, crate: str, version: str, analyzer: str,
                    change: ChangeInfo) -> None:
        """
        Record a detected change.
        """
        print(f"            {change.severity.value} ({change.line}, "
              f"{change.col}): {change.description}")

        # Ensure all required parent keys exist before storing anything new.
        # Up to release must already exist as it was created during fetching.
        release_data = self.data['crates'][crate]['releases'][version]
        diagnosis = release_data.setdefault('diagnosis', {})
        analyzer_data = diagnosis.setdefault(analyzer, {'changes': []})
        changes = analyzer_data['changes']
        change_dict = {
            'severity': change.severity.value,
            'line': change.line,
            'col': change.col,
            'description': change.description
        }
        if change.filename:
            change_dict['filename'] = change.filename
        if change.old_filename:
            change_dict['old_filename'] = change.old_filename
        if change.entity:
            change_dict['entity'] = change.entity
        if change.category:
            change_dict['category'] = change.category
        changes.append(change_dict)

    def finish_diagnosis(
        self, crate: str, prev_version: str, curr_version: str, analyzer: str
    ) -> None:
        """
        Computes compliance based on stored changes and version bump.
        """
        try:
            v1 = semver.Version.parse(prev_version)
            v2 = semver.Version.parse(curr_version)
        except ValueError:
            print(f"Non-semver version found: {prev_version} -> "
                  f"{curr_version}")
            raise

        diag = self.get_diagnosis(crate, curr_version, analyzer)
        assert diag is not None
        major_changes = [c for c in diag['changes']
                         if c['severity'] == "MAJOR"]
        minor_changes = [c for c in diag['changes']
                         if c['severity'] == "minor"]

        bump_type = _detect_version_bump(v1, v2)
        compliance, reason = _calculate_compliance(
            bump_type, major_changes, minor_changes
        )
        decisive = (compliance == Compliance.NO or
                    (bump_type == BumpType.MAJOR and bool(major_changes)))
        unanalyzed = (diag.get('specs_too_large', 0)
                      + diag.get('specs_suspect', 0)
                      + diag.get('specs_abstained', 0)
                      + diag.get('specs_unmatched', 0)
                      + diag.get('specs_no_model', 0))
        if unanalyzed and not decisive \
                and compliance != Compliance.NOT_APPLICABLE:
            compliance = Compliance.INCOMPLETE
            reason = (f"{unanalyzed} changed spec(s) not decided (no "
                      "model, too large, unparseable reply, detector "
                      "abstained or unmatched).")

        diag['compliant'] = compliance.value
        if compliance == Compliance.NO:
            diag['noncompliance'] = reason
            print(f"      [{analyzer}: NON-COMPLIANT] {reason}")
        elif compliance in (Compliance.INCOMPLETE,
                            Compliance.NOT_APPLICABLE):
            diag['noncompliance'] = reason
            print(f"      [{analyzer}: {compliance.value.upper()}] "
                  f"{reason}")
        elif compliance == Compliance.LAX:
            diag['noncompliance'] = reason
            print(f"      [{analyzer}: COMPLIANT (lax)] {reason}")
        else:  # strict
            if 'noncompliance' in diag:
                del diag['noncompliance']
            print(f"      [{analyzer}: COMPLIANT (strict)]")

        self.checkpoint()

    def finish_diagnosis_with_error(
        self, crate: str, curr_version: str, analyzer: str, error_message: str
    ) -> None:
        """
        Keep error status but remove any partial changes.
        """
        diag = self.data['crates'][crate]['releases'][curr_version] \
                        ['diagnosis'][analyzer]
        if 'changes' in diag:
            del diag['changes']
        diag['compliant'] = Compliance.ERROR.value
        diag['error_message'] = error_message
        print(f"      [{analyzer}: ERROR] {error_message}")
        self.checkpoint()

    def checkpoint(self) -> None:
        """
        Save if the last save is older than CHECKPOINT_SECONDS. Rewriting
        a multi-megabyte file after every step dominated run time; the
        final save happens at exit (see lasv_main), and an interruption
        loses at most one interval of work, whose unfinished diagnoses
        are redone by the next run.
        """
        if time.monotonic() - self._last_save >= CHECKPOINT_SECONDS:
            self.save()

    def save(self) -> None:
        """
        Save context to YAML atomically: write a temporary file, keep the
        previous version as .old, then replace. An interruption at any
        point leaves a complete file behind.
        """
        tmp_filename = self.filename + ".tmp"
        with open(tmp_filename, "w", encoding="utf-8") as f:
            yaml.dump(self.data, f, Dumper=YAML_DUMPER)
        self._last_save = time.monotonic()
        if os.path.exists(self.filename):
            shutil.copy2(self.filename, self.filename + ".old")
        os.replace(tmp_filename, self.filename)


def _detect_version_bump(v1: semver.Version, v2: semver.Version) -> BumpType:
    """
    Detect the type of version bump between two versions.
    Returns a BumpType enum value.
    """
    is_major_bump = v2.major > v1.major
    is_minor_bump = v2.minor > v1.minor and v2.major == v1.major
    is_patch_bump = (v2.patch > v1.patch and v2.major == v1.major
                     and v2.minor == v1.minor)

    result = BumpType.NONE

    if v1.major == 0:
        # 0.x.y follows Alire's caret convention (as Cargo does), not
        # SemVer itself, under which 0.x may change anything at any time:
        # - minor bump acts as MAJOR bump (breaking changes)
        # - patch bump acts as minor bump (backwards compatible additions)
        if is_minor_bump or is_major_bump:
            result = BumpType.MAJOR
        elif is_patch_bump:
            result = BumpType.MINOR
    else:
        if is_major_bump:
            result = BumpType.MAJOR
        elif is_minor_bump:
            result = BumpType.MINOR
        elif is_patch_bump:
            result = BumpType.PATCH

    return result


def _calculate_compliance(
    bump_type: BumpType,
    major_changes: list,
    minor_changes: list,
) -> tuple[Compliance, str]:
    """
    Calculate compliance from the version bump and the detected changes.
    Returns (compliance, reason).
    """
    compliance = Compliance.STRICT
    reason = ""

    if bump_type == BumpType.NONE:
        compliance = Compliance.NOT_APPLICABLE
        reason = "No version bump between the two releases."
    elif bump_type == BumpType.MAJOR:
        if not major_changes:
            compliance = Compliance.LAX
            reason = "Major version bump but no MAJOR changes found."
    elif bump_type == BumpType.MINOR:
        if major_changes:
            compliance = Compliance.NO
            reason = "Minor version bump but MAJOR changes found."
        elif not minor_changes:
            compliance = Compliance.LAX
            reason = "Minor version bump but no minor changes found."
    elif bump_type == BumpType.PATCH:
        if major_changes or minor_changes:
            compliance = Compliance.NO
            reason = "Patch version bump but API changes found."

    return compliance, reason
