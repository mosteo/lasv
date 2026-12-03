"""
This module handles the listing and processing of Alire crates.
"""
import subprocess
import json
from tqdm import tqdm
from lasv.context import CostLimitReached, LasvContext
from lasv import releases
from lasv import colors


def origin_is_binary(origin: object) -> bool:
    """
    True if the release origin declares a binary archive anywhere, also
    inside case(os)/case(host-arch) alternatives.
    """
    if isinstance(origin, dict):
        if origin.get('binary') is True:
            return True
        return any(origin_is_binary(v) for v in origin.values())
    if isinstance(origin, list):
        return any(origin_is_binary(v) for v in origin)
    return False


def list_crate(context: 'LasvContext', crate_name: str) -> None:
    """
    Retrieve information about one crate with 'alr show' into the context.

    Args:
        context: The LasvContext to store the crate information in
        crate_name: The name of the crate to query
    """
    is_external = False
    is_binary = False
    crate_entry = {}
    show_result = None

    # If the crate is already listed, skip it
    if 'crates' in context.data and crate_name in context.data['crates']:
        print(f"Crate {crate_name} already listed in context.")
        return

    try:
        show_result = subprocess.run(
            ["alr", "--format", "show", crate_name],
            capture_output=True,
            text=True,
            check=True
        )
        show_info = json.loads(show_result.stdout)

        is_binary = origin_is_binary(show_info.get('origin'))

        # Add the 'version' field under the crate name, as 'last_version'
        crate_entry['last_version'] = show_info.get('version')

    except subprocess.CalledProcessError as e:
        output = e.stdout or ''
        if output == '' or 'external' in output:
            is_external = True
        else:
            print(f"Error checking crate {crate_name}: {e}")
    except (FileNotFoundError, json.JSONDecodeError) as e:
        output = show_result.stdout if show_result else ''
        # alr prints nothing (exit 0) for crates defined only externally
        if output.strip() == '' or 'external' in output:
            is_external = True
        else:
            print(f"Error checking crate {crate_name}: {e}")
    finally:
        crate_entry['binary'] = is_binary
        crate_entry['external'] = is_external

    # Initialize 'crates' dict if it doesn't exist
    if 'crates' not in context.data:
        context.data['crates'] = {}

    context.data['crates'][crate_name] = crate_entry


def list_crates(context: 'LasvContext') -> None:
    """
    Do nothing if context already contains a non-empty 'crates' list.
    Else list crates using `alr`, filter out binary crates, and store the
    result in context under 'crates' key.
    """

    if 'crates' in context.data and context.data['crates']:
        print("Crates already listed in context.")
        return

    try:
        result = subprocess.run(
            ["alr", "--format", "search", "--crates"],
            capture_output=True,
            text=True,
            check=True
        )
        crates_info = json.loads(result.stdout)
        print(f"Listed {len(crates_info)} crates using alr.")

    except (subprocess.CalledProcessError, FileNotFoundError,
            json.JSONDecodeError) as e:
        print(f"Error listing crates: {e}")
        context.data['crates'] = {}
        return

    # Initialize crates dict in context
    context.data['crates'] = {}

    # Go over crate.name and use `alr show` to check if it is binary. A crate
    # is binary if its 'origin' contains a 'case(*)' key.
    for crate in tqdm(crates_info, desc="Identifying source crates"):
        crate_name = crate.get('name')
        list_crate(context, crate_name)

    context.save()
    # Crates with binary or external set to True are not source crates:
    source_crates = {
        name: info for name, info in context.data['crates'].items()
        if not info.get('binary', False) and not info.get('external', False)
    }
    print(f"Found {len(source_crates)} source crates out of "
          f"{len(crates_info)}.")


def process_pairs(context: "LasvContext", pairs: list[tuple[str, str]],
                  redo: bool = False) -> None:
    """Diagnose exactly the given (crate, version) releases."""
    done = 0
    for crate, version in pairs:
        print(f"Processing {colors.crate(crate)}={version}")
        if crate in context.blacklist:
            print(f"   Skipping crate in blacklist: {crate}")
            continue
        list_crate(context, crate)
        done += releases.process_pair(context, crate, version, redo)
    print(f"Diagnosed {done} of {len(pairs)} pair(s).")


def process(
    context: "LasvContext", target_crate: str | None = None,
    list_only: bool = False, find_pairs: bool = False, redo: bool = False,
    pairs: list[tuple[str, str]] | None = None,
) -> None:
    """
    For each crate in context's 'crates' list (or only target_crate if given),
    find all pairs of consecutive releases and retrieve their sources.

    If list_only is True, skip pair detection and analysis.
    If find_pairs is True, find pairs but skip analysis.
    If redo is True, remove existing diagnosis and redo it.
    If pairs (crate, version) are given, diagnose exactly those releases
    against their previous ones, and nothing else.
    """

    crates_to_process = []
    if pairs:
        process_pairs(context, pairs, redo)
        return
    if target_crate:
        crates_to_process = [target_crate]
        list_crate(context, target_crate)
    else:
        crates_to_process = context.data.get('crates', [])

    if list_only:
        print(f"Listed {len(crates_to_process)} crate(s).")
        return

    total_pairs = 0
    failed: list[str] = []
    total_major = 0
    total_minor = 0
    total_patch = 0

    for crate in crates_to_process:
        if crate in context.blacklist:
            print(f"Skipping crate in blacklist: {crate}")
            continue
        print(f"Processing crate: {colors.crate(crate)}")
        try:
            pairs, major, minor, patch = releases.find_pairs(
                context, crate, find_pairs_only=find_pairs, redo=redo)
        except CostLimitReached:
            raise
        except Exception as e:  # pylint: disable=broad-exception-caught
            # One crate's unexpected failure must not end a long run
            print(colors.red(f"   Error processing {crate}: {e!r}"))
            failed.append(crate)
            continue
        total_pairs += pairs
        total_major += major
        total_minor += minor
        total_patch += patch

    if failed:
        print(colors.red(f"{len(failed)} crate(s) failed: "
                         f"{', '.join(failed)}"))
    print(f"Total release pairs: {total_pairs} ({total_major} major, "
          f"{total_minor} minor, {total_patch} patch)")
    failures = context.retrieve_failures()
    if failures:
        print(colors.red(f"{len(failures)} release(s) could not be "
                         "retrieved:"))
        for crate, version, message in failures:
            first_line = message.splitlines()[0] if message else ""
            print(colors.red(f"   {crate}={version}: {first_line}"))
