"""Detect and persist the packages installed inside the container.

When ``allow_install`` is enabled in ``config.yaml``, the container
user may install software with passwordless ``sudo`` (see the
``allow_install.containerfile.jinja2`` template appended to the base
image).  On exit of a session, the packages installed during that
session are recorded in the ``packages`` section of ``config.yaml``,
keyed by the OS name (the ``ID`` of ``/etc/os-release``, e.g.
``ubuntu``), and every other OS entry of that section is dropped, so
the configuration only keeps the OS actually being used (and minimally
tested).

The recorded packages are installed into the image on the next build
(see the ``install_packages.containerfile.jinja2`` template appended
to the project image's Containerfile).

Copyright (C) 2026 Martin Köhler

This program comes with ABSOLUTELY NO WARRANTY.
This is free software, and you are welcome to redistribute it
under certain conditions; see LICENSE for details.
SPDX-License-Identifier: GPL-3.0-or-later
"""

import re
import sys
from pathlib import Path

import podman
import yaml

from .constants import (BUNDLE_DIR, CONFIG_FILE_NAME, CONFIG_VERSION,
                        DEV_ISOLATOR_DIR)
from .podman_utils import short_lived_container
from .utils import dprint, Verbosity, search_path

#: Package managers recognized inside the container, in detection
#: order (see :func:`detect_container_package_manager`).
PACKAGE_MANAGERS = ("apt", "dnf", "zypper", "pacman")

#: Candidate commands listing the installed package names, per package
#: manager.  The first command that succeeds and reports at least one
#: package name is used: the preferred commands list the explicitly
#: installed packages where the package manager can tell, the fallback
#: lists every installed package (so the session diff still only
#: reports the newly installed ones).
_LIST_COMMANDS = {
    "apt": (["apt-mark", "showmanual"],),
    "dnf": (["dnf", "repoquery", "--userinstalled", "--qf", "%{name}"],
            ["rpm", "-qa", "--qf", "%{NAME}\\n"]),
    "zypper": (["rpm", "-qa", "--qf", "%{NAME}\\n"],),
    "pacman": (["pacman", "-Qet"],),
}

#: Matches the ``ID=`` line of ``/etc/os-release`` (but not ``ID_LIKE``).
_OS_RELEASE_ID_RE = re.compile(r"^ID=['\"]?([\w.+-]+)['\"]?\s*$", re.MULTILINE)

#: Matches a top-level ``packages:`` key of a YAML document.
_PACKAGES_KEY_RE = re.compile(r"^packages:\s*(?:#.*)?$")

#: Comment lines heading the ``packages`` section written by
#: :func:`update_config_packages`.
_PACKAGES_SECTION_COMMENT = (
    "# --- packages (recorded by dev-isolator) ---",
    "# Software installed inside the container (enabled by",
    "# ``allow_install: true``) and installed into the image on the",
    "# next build.  Only the entry of the OS actually used is kept;",
    "# adjust the package names by hand if an OS names them",
    "# differently.",
)


def image_os_name(image: str) -> str | None:
    """Return the OS name of a container image.

    Runs ``image`` in a short-lived podman container (see
    :func:`dev_isolator.podman_utils.short_lived_container`) and reads
    the ``ID`` of its ``/etc/os-release`` (see
    :func:`container_os_name`), e.g. ``ubuntu`` for ``ubuntu:26.04``.

    The image name cannot be used instead, since the distribution may
    be unclear in the name: a custom image may be named differently
    than the distribution it contains (or contain a different one
    than the name suggests).

    :param image: The image reference, e.g. ``ubuntu:26.04``.
    :returns: The lowercased OS name, e.g. ``ubuntu``, or ``None``
        when it cannot be determined.
    :raises RuntimeError: if the podman run or exec fails.
    """
    try:
        with short_lived_container(image) as container:
            return container_os_name(container)
    except podman.errors.APIError as e:
        raise RuntimeError(
            f"Podman API error while determining the OS of image "
            f"{image}: {e}") from e


def detect_container_package_manager(container) -> str | None:
    """Return the package manager available inside ``container``.

    Runs ``command -v <pm>`` inside the running ``container`` for
    every package manager of :data:`PACKAGE_MANAGERS` (in order) and
    returns the name of the first one found.

    :param container: A running podman container object.
    :returns: The package manager name (``apt``, ``dnf``, ``zypper``
        or ``pacman``), or ``None`` when none of them is available.
    """
    for package_manager in PACKAGE_MANAGERS:
        exit_code, _ = container.exec_run(
            ["sh", "-c", f"command -v {package_manager}"])
        if exit_code == 0:
            return package_manager
    return None


def installed_packages(container, package_manager: str) -> list[str]:
    """Return the package names currently installed in ``container``.

    Runs the listing commands of :data:`_LIST_COMMANDS` for
    ``package_manager`` inside the running ``container`` (via
    ``exec_run``; no root privileges needed) and returns the first
    non-empty result: the first whitespace-separated token of every
    output line (so ``pacman -Qet``'s ``name version`` lines are
    reduced to the package names).

    The exec output is demultiplexed (``demux=True``), so the frame
    headers podman interleaves into the combined stdout/stderr stream
    do not corrupt the package names.

    :param container: A running podman container object.
    :param package_manager: One of :data:`PACKAGE_MANAGERS`.
    :returns: The installed package names, without duplicates and in
        first-seen order; empty when every listing command failed.
    """
    names: list[str] = []
    for command in _LIST_COMMANDS[package_manager]:
        exit_code, output = container.exec_run(command, demux=True)
        if exit_code != 0:
            dprint(Verbosity.DEBUG,
                   f"Package listing command failed (exit code "
                   f"{exit_code}): {command}")
            continue
        stdout = output[0] if isinstance(output, tuple) else output
        if stdout is None:
            stdout = b""
        names = []
        for line in stdout.decode(errors="replace").splitlines():
            token = line.split()
            if token:
                names.append(token[0])
        if names:
            break
    # Remove duplicates, keeping the first-seen order.
    return list(dict.fromkeys(names))


def container_os_name(container) -> str | None:
    """Return the OS name of ``container``.

    Reads ``/etc/os-release`` inside the running ``container`` and
    returns its ``ID`` value in lowercase (e.g. ``ubuntu``, ``fedora``
    or ``opensuse-leap``), the same key used by the ``packages``
    section of ``config.yaml``.

    :param container: A running podman container object.
    :returns: The lowercased OS name, or ``None`` when it cannot be
        determined.
    """
    exit_code, output = container.exec_run(
        ["sh", "-c", "cat /etc/os-release 2>/dev/null || true"], demux=True)
    if exit_code != 0:
        return None
    stdout = output[0] if isinstance(output, tuple) else output
    if stdout is None:
        return None
    match = _OS_RELEASE_ID_RE.search(stdout.decode(errors="replace"))
    return match.group(1).lower() if match else None


def snapshot_installed_packages(container) -> tuple[str, set[str]] | None:
    """Return the baseline package snapshot of a starting session.

    Detects the package manager of ``container`` (see
    :func:`detect_container_package_manager`) and lists the currently
    installed packages (see :func:`installed_packages`).

    :param container: A running podman container object.
    :returns: The tuple ``(package_manager, installed names)``, or
        ``None`` when the container has no supported package manager.
    """
    package_manager = detect_container_package_manager(container)
    if package_manager is None:
        dprint(Verbosity.INFO,
               "No supported package manager found in the container; "
               "skipping the package sync")
        return None
    return package_manager, set(installed_packages(container,
                                                   package_manager))


def sync_installed_packages(config, container, snapshot) -> list[str]:
    """Record the packages installed during a session in
       ``config.yaml``.

    Compares the packages currently installed in ``container`` against
    the ``snapshot`` taken when the session started (see
    :func:`snapshot_installed_packages`) and writes the newly
    installed ones into the ``packages`` section of the project's
    ``config.yaml`` (see :func:`project_config_file` and
    :func:`update_config_packages`): the entry of the OS used (the
    ``ID`` of the container's ``/etc/os-release``) is merged with the
    new packages and every other OS entry is dropped.

    :param config: The active
        :class:`dev_isolator.config.Configuration`.
    :param container: The (still running) podman container of the
        session.
    :param snapshot: The snapshot returned by
        :func:`snapshot_installed_packages`, or ``None`` (in which
        case nothing is done).
    :returns: The newly installed package names (empty when none were
        installed).
    """
    if snapshot is None:
        return []
    package_manager, baseline = snapshot
    current = set(installed_packages(container, package_manager))
    new_packages = sorted(current - baseline)
    if not new_packages:
        dprint(Verbosity.INFO,
               "No packages were installed during the session")
        return []
    os_name = container_os_name(container)
    if not os_name:
        print("Warning: could not determine the OS of the container; "
              "the installed packages are not recorded", file=sys.stderr)
        return []
    config_file = project_config_file(config.config_file)
    update_config_packages(config_file, os_name, new_packages)
    print(f"Recorded {len(new_packages)} package(s) installed during "
          f"the session in {config_file} (packages.{os_name})")
    return new_packages


def project_config_file(active_config_file) -> Path:
    """Return the project-local ``config.yaml`` to sync packages into.

    The active configuration file is returned when it belongs to the
    project (a file inside the project's ``.devisolator`` directory,
    including its sub-configurations).  When the ``config.yaml``
    bundled with dev-isolator is active instead, the project's own
    ``.devisolator/config.yaml`` is used — created (with its
    directory) when it does not exist yet, as demanded by the
    ``allow_install`` mode.

    :param active_config_file: Path of the active ``config.yaml``.
    :returns: The resolved path of the project's ``config.yaml``.
    """
    active = Path(active_config_file).resolve()
    if BUNDLE_DIR.resolve() not in active.parents:
        return active
    di_path = search_path(DEV_ISOLATOR_DIR)
    if di_path:
        return di_path / CONFIG_FILE_NAME
    base = Path.cwd() / DEV_ISOLATOR_DIR
    base.mkdir(parents=True, exist_ok=True)
    return base / CONFIG_FILE_NAME


def update_config_packages(config_file: Path, os_name: str,
                           packages: list[str]) -> None:
    """Set the ``packages`` entry of ``os_name`` in ``config.yaml``.

    The entry of ``os_name`` is set to the merged, sorted list of the
    previously recorded packages and the newly installed ``packages``;
    every other OS entry of the ``packages`` section is removed, so
    the section only keeps the OS actually being used.

    The file is edited as text (only the ``packages`` section is
    replaced), so the user's comments in the rest of the file are
    preserved.  A missing file is created with the required
    ``version`` key and the new ``packages`` section.

    :param config_file: Path of the ``config.yaml`` to update.
    :param os_name: The OS name key, e.g. ``ubuntu``.
    :param packages: The newly installed package names.
    """
    config_file = Path(config_file)
    text = config_file.read_text(encoding="utf-8") \
        if config_file.is_file() else None

    recorded: list[str] = []
    if text:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise RuntimeError(
                f"Invalid config file {config_file}: {e}") from e
        section = data.get("packages") if isinstance(data, dict) else None
        if isinstance(section, dict) and isinstance(section.get(os_name),
                                                    list):
            recorded = [name for name in section[os_name]
                        if isinstance(name, str)]
    merged = sorted(set(recorded) | set(packages))

    lines = (text or f"version: {CONFIG_VERSION}\n").splitlines()
    head, tail = _split_packages_section(lines)
    section = _packages_section_lines(os_name, merged)
    new_lines = head
    if new_lines and new_lines[-1].strip():
        new_lines.append("")
    new_lines.extend(section)
    if tail:
        new_lines.append("")
        new_lines.extend(tail)

    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    dprint(Verbosity.DEBUG,
           f"Wrote packages.{os_name} = {merged} to {config_file}")


def _split_packages_section(lines: list[str]) -> tuple[list[str],
                                                        list[str] | None]:
    """Split ``lines`` around the top-level ``packages:`` section.

    :param lines: The lines of the ``config.yaml`` text.
    :returns: The tuple ``(head, tail)`` of the lines before the
        ``packages:`` key and the lines after its section (the section
        itself, including its comment and continuation lines, is
        dropped); ``tail`` is ``None`` when there is no ``packages:``
        key or it is the last section.  A comment line counts as part
        of the section only when indented section content follows it;
        a comment heading the next top-level key (or one at the end of
        the file) is kept.
    """
    for index, line in enumerate(lines):
        if _PACKAGES_KEY_RE.match(line):
            end = index + 1
            while end < len(lines):
                stripped = lines[end].strip()
                if not stripped:
                    end += 1
                    continue
                if not stripped.startswith("#") \
                        and not lines[end][:1].isspace():
                    break  # the next top-level key
                if stripped.startswith("#"):
                    look = end
                    while look < len(lines) \
                            and (not lines[look].strip()
                                 or lines[look].strip().startswith("#")):
                        look += 1
                    if look >= len(lines) or not lines[look][:1].isspace():
                        break  # the comment heads the next key (or EOF)
                end += 1
            return lines[:index], lines[end:] or None
    return lines, None


def _packages_section_lines(os_name: str,
                            packages: list[str]) -> list[str]:
    """Return the lines of the regenerated ``packages`` section.

    :param os_name: The OS name key, e.g. ``ubuntu``.
    :param packages: The sorted package names of that OS.
    :returns: The comment and ``packages:`` mapping lines.
    """
    lines = list(_PACKAGES_SECTION_COMMENT)
    lines.append("packages:")
    lines.append(f"  {os_name}:")
    lines.extend(f"    - {name}" for name in packages)
    return lines
