"""Tests for the package sync of the ``allow_install`` mode: the
``allow_install`` and ``packages`` configuration keys, the on-exit
recording of the installed packages and the generated Containerfile
blocks.

SPDX-License-Identifier: GPL-3.0-or-later
"""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import dev_isolator.package_sync as package_sync
from dev_isolator.base_image import BaseImage, packages_install_content
from dev_isolator.config import Configuration
from dev_isolator.constants import (ADDON_DIR, BUNDLE_DIR, CONFIG_FILE_NAME,
                                    CONFIG_VERSION, DEV_ISOLATOR_DIR)
from dev_isolator.package_sync import (container_os_name,
                                       image_os_name,
                                       installed_packages,
                                       project_config_file,
                                       snapshot_installed_packages,
                                       sync_installed_packages,
                                       update_config_packages)

BUNDLED_CONFIG = BUNDLE_DIR / CONFIG_FILE_NAME


def make_config(tmp_path: Path, text: str) -> Configuration:
    """Return a :class:`Configuration` for ``text`` written to a
       temporary ``config.yaml``."""
    config_file = tmp_path / CONFIG_FILE_NAME
    config_file.write_text(text)
    return Configuration(config_file, [ADDON_DIR])


class FakeContainer:
    """Stand-in for a podman container answering ``exec_run``.

    ``commands`` maps the executed command to the ``(exit_code,
    output)`` the fake reports: a plain list command by its first
    token, a ``sh -c "<shell>"`` command by the shell string; an
    unknown command reports ``(1, b"")``.  Like a demultiplexed
    ``exec_run`` (see :func:`dev_isolator.package_sync`), the output
    is reported as a ``(stdout, stderr)`` tuple.
    """

    def __init__(self, commands: dict):
        self.commands = commands
        self.executed: list[list[str]] = []

    def exec_run(self, command, **kwargs):
        self.executed.append(command)
        key = command[2] if command[0] == "sh" else command[0]
        exit_code, stdout = self.commands.get(key, (1, b""))
        return exit_code, (stdout, b"")


class TestAllowInstall:
    """Test the ``allow_install`` key of ``config.yaml``."""

    def test_missing_key_disables_the_mode(self, tmp_path: Path):
        config = make_config(tmp_path, f"version: {CONFIG_VERSION}\n")
        assert config.allow_install() is False

    def test_true_enables_the_mode(self, tmp_path: Path):
        config = make_config(tmp_path, f"version: {CONFIG_VERSION}\n"
                                       "allow_install: true\n")
        assert config.allow_install() is True

    def test_non_boolean_key_is_rejected(self, tmp_path: Path):
        config = make_config(tmp_path, f"version: {CONFIG_VERSION}\n"
                                       "allow_install: yes-please\n")
        with pytest.raises(RuntimeError, match="allow_install"):
            config.allow_install()


class TestConfigPackages:
    """Test the ``packages`` key of ``config.yaml``."""

    def test_missing_key_means_no_packages(self, tmp_path: Path):
        config = make_config(tmp_path, f"version: {CONFIG_VERSION}\n")
        assert config.config_packages() == {}

    def test_packages_are_returned_per_os(self, tmp_path: Path):
        config = make_config(
            tmp_path, f"version: {CONFIG_VERSION}\n"
                      "packages:\n"
                      "  ubuntu:\n"
                      "    - htop\n"
                      "    - ninja-build\n")
        assert config.config_packages() == {"ubuntu": ["htop",
                                                       "ninja-build"]}

    def test_non_mapping_key_is_rejected(self, tmp_path: Path):
        config = make_config(tmp_path, f"version: {CONFIG_VERSION}\n"
                                       "packages: htop\n")
        with pytest.raises(RuntimeError, match="packages"):
            config.config_packages()

    def test_non_string_list_entry_is_rejected(self, tmp_path: Path):
        config = make_config(tmp_path, f"version: {CONFIG_VERSION}\n"
                                       "packages:\n"
                                       "  ubuntu: [1, 2]\n")
        with pytest.raises(RuntimeError, match="packages"):
            config.config_packages()


class TestImageOsName:
    """Test reading the OS name of an image from its os-release."""

    def test_id_is_read_from_the_image(self, monkeypatch):
        container = FakeContainer({
            "cat /etc/os-release 2>/dev/null || true":
                (0, b'NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="26.04"\n'),
        })

        @contextmanager
        def fake_container(image):
            assert image == "ubuntu:26.04"
            yield container

        monkeypatch.setattr(package_sync, "short_lived_container",
                            fake_container)
        assert image_os_name("ubuntu:26.04") == "ubuntu"

    def test_read_id_is_lowercased(self, monkeypatch):
        container = FakeContainer({
            "cat /etc/os-release 2>/dev/null || true":
                (0, b"ID=Ubuntu\n"),
        })

        @contextmanager
        def fake_container(image):
            yield container

        monkeypatch.setattr(package_sync, "short_lived_container",
                            fake_container)
        assert image_os_name("custom-image:1.0") == "ubuntu"

    def test_podman_error_raises_runtime_error(self, monkeypatch):
        import podman

        @contextmanager
        def failing_container(image):
            raise podman.errors.APIError("boom")
            yield  # pragma: no cover

        monkeypatch.setattr(package_sync, "short_lived_container",
                            failing_container)
        with pytest.raises(RuntimeError, match="OS of image"):
            image_os_name("bogus:1.0")


class TestInstalledPackages:
    """Test listing the installed packages inside a (fake) container."""

    def test_apt_uses_apt_mark_showmanual(self):
        container = FakeContainer({
            "apt-mark": (0, b"htop\nninja-build\n"),
        })
        assert installed_packages(container, "apt") == ["htop",
                                                        "ninja-build"]

    def test_pacman_lines_are_reduced_to_names(self):
        container = FakeContainer({
            "pacman": (0, b"htop 3.3.0-1\nninja 1.12.1-1\n"),
        })
        assert installed_packages(container, "pacman") == ["htop", "ninja"]

    def test_dnf_falls_back_to_rpm(self):
        def exec_run(command, **kwargs):
            if command[0] == "dnf":
                return 1, (b"", b"")
            return 0, (b"htop\n", b"")

        container = SimpleNamespace(exec_run=exec_run)
        assert installed_packages(container, "dnf") == ["htop"]

    def test_failing_commands_yield_an_empty_list(self):
        container = FakeContainer({})
        assert installed_packages(container, "zypper") == []

    def test_duplicates_are_removed(self):
        container = FakeContainer({
            "apt-mark": (0, b"htop\nhtop\n"),
        })
        assert installed_packages(container, "apt") == ["htop"]


class TestContainerOsName:
    """Test reading the OS name from the container's os-release."""

    _OS_RELEASE = "cat /etc/os-release 2>/dev/null || true"

    def test_id_is_read_from_os_release(self):
        container = FakeContainer({
            self._OS_RELEASE:
                (0, b'NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="26.04"\n'),
        })
        assert container_os_name(container) == "ubuntu"

    def test_id_like_is_not_confused_with_id(self):
        container = FakeContainer({
            self._OS_RELEASE: (0, b"ID=opensuse-leap\nID_LIKE=opensuse\n"),
        })
        assert container_os_name(container) == "opensuse-leap"

    def test_id_is_lowercased(self):
        container = FakeContainer({
            self._OS_RELEASE: (0, b"ID=Ubuntu\n"),
        })
        assert container_os_name(container) == "ubuntu"

    def test_missing_os_release_returns_none(self):
        container = FakeContainer({})
        assert container_os_name(container) is None


class TestUpdateConfigPackages:
    """Test writing the ``packages`` section of ``config.yaml``."""

    def test_missing_file_is_created(self, tmp_path: Path):
        config_file = tmp_path / "sub" / CONFIG_FILE_NAME
        update_config_packages(config_file, "ubuntu", ["htop"])

        text = config_file.read_text()
        assert f"version: {CONFIG_VERSION}" in text
        assert "packages:" in text
        assert "  ubuntu:" in text
        assert "    - htop" in text
        # The created file is a valid configuration again.
        assert Configuration(config_file, []).config_packages() \
            == {"ubuntu": ["htop"]}

    def test_new_packages_are_merged_with_the_recorded_ones(
            self, tmp_path: Path):
        config_file = tmp_path / CONFIG_FILE_NAME
        update_config_packages(config_file, "ubuntu", ["htop"])
        update_config_packages(config_file, "ubuntu", ["ninja-build"])

        assert Configuration(config_file, []).config_packages() \
            == {"ubuntu": ["htop", "ninja-build"]}

    def test_entries_of_other_oses_are_dropped(self, tmp_path: Path):
        config_file = tmp_path / CONFIG_FILE_NAME
        config_file.write_text(
            f"version: {CONFIG_VERSION}\n"
            "packages:\n"
            "  ubuntu:\n"
            "    - htop\n"
            "  fedora:\n"
            "    - htop\n")

        update_config_packages(config_file, "fedora", ["ninja-build"])

        packages = Configuration(config_file, []).config_packages()
        assert packages == {"fedora": ["htop", "ninja-build"]}

    def test_other_sections_and_comments_are_preserved(self, tmp_path: Path):
        config_file = tmp_path / CONFIG_FILE_NAME
        config_file.write_text(
            "# my personal comments stay\n"
            f"version: {CONFIG_VERSION}\n"
            "addons:\n"
            "  - opencode\n"
            "\n"
            "# a comment of the packages section\n"
            "packages:\n"
            "  ubuntu:\n"
            "    - htop\n"
            "\n"
            "# trailing comments stay\n"
            "environment:\n"
            "  - EDITOR\n")

        update_config_packages(config_file, "ubuntu", ["htop"])
        text = config_file.read_text()

        assert "# my personal comments stay" in text
        assert "# trailing comments stay" in text
        assert "addons:" in text
        assert "  - opencode" in text
        assert "environment:" in text
        assert "  - EDITOR" in text
        assert "  - htop" in text

    def test_section_of_another_os_is_replaced(self, tmp_path: Path):
        config_file = tmp_path / CONFIG_FILE_NAME
        config_file.write_text(
            f"version: {CONFIG_VERSION}\n"
            "packages:\n"
            "  fedora:\n"
            "    - htop\n")

        update_config_packages(config_file, "ubuntu", ["ninja-build"])

        packages = Configuration(config_file, []).config_packages()
        assert packages == {"ubuntu": ["ninja-build"]}


class TestProjectConfigFile:
    """Test finding the config file the packages are synced into."""

    def test_bundled_config_falls_back_to_the_project_directory(
            self, tmp_path: Path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / DEV_ISOLATOR_DIR).mkdir()

        target = project_config_file(BUNDLED_CONFIG)

        assert target == tmp_path / DEV_ISOLATOR_DIR / CONFIG_FILE_NAME

    def test_without_devisolator_directory_it_is_created(
            self, tmp_path: Path, monkeypatch):
        monkeypatch.chdir(tmp_path)

        target = project_config_file(BUNDLED_CONFIG)

        assert target == tmp_path / DEV_ISOLATOR_DIR / CONFIG_FILE_NAME
        assert (tmp_path / DEV_ISOLATOR_DIR).is_dir()

    def test_project_config_is_used_as_is(self, tmp_path: Path):
        config_file = tmp_path / CONFIG_FILE_NAME

        assert project_config_file(config_file) == config_file.resolve()

    def test_sub_configuration_is_used_as_is(self, tmp_path: Path):
        config_file = (tmp_path / DEV_ISOLATOR_DIR / "gpu"
                       / CONFIG_FILE_NAME)

        assert project_config_file(config_file) == config_file.resolve()


class TestSyncInstalledPackages:
    """Test the session-end sync of the installed packages."""

    def make_config(self, tmp_path: Path) -> Configuration:
        return make_config(tmp_path, f"version: {CONFIG_VERSION}\n"
                                     "allow_install: true\n")

    def test_nothing_new_installs_nothing(self, tmp_path: Path):
        config = self.make_config(tmp_path)
        container = FakeContainer({
            "apt-mark": (0, b"base-package\n"),
        })
        snapshot = ("apt", {"base-package"})
        text_before = config.config_file.read_text()

        new = sync_installed_packages(config, container, snapshot)

        assert new == []
        assert config.config_file.read_text() == text_before

    def test_newly_installed_packages_are_recorded(self, tmp_path: Path):
        config = self.make_config(tmp_path)
        container = FakeContainer({
            "apt-mark": (0, b"base-package\nhtop\n"),
            "cat /etc/os-release 2>/dev/null || true": (0, b"ID=ubuntu\n"),
        })
        snapshot = ("apt", {"base-package"})

        new = sync_installed_packages(config, container, snapshot)

        assert new == ["htop"]
        assert Configuration(config.config_file, []).config_packages() \
            == {"ubuntu": ["htop"]}

    def test_snapshot_without_package_manager_is_skipped(self, tmp_path: Path):
        config = self.make_config(tmp_path)
        text_before = config.config_file.read_text()

        assert sync_installed_packages(config, None, None) == []
        assert config.config_file.read_text() == text_before

    def test_snapshot_detects_the_package_manager(self):
        # The detection runs ``sh -c "command -v <pm>"``; the fake
        # answers only for ``sh``.
        def exec_run(command, **kwargs):
            if command[:2] == ["sh", "-c"]:
                if "apt" in command[2]:
                    return 0, (b"/usr/bin/apt\n", b"")
                return 1, (b"", b"")
            return 0, (b"", b"")

        container = SimpleNamespace(exec_run=exec_run)

        snapshot = snapshot_installed_packages(container)
        assert snapshot == ("apt", set())

    def test_container_without_package_manager(self):
        container = FakeContainer({})
        assert snapshot_installed_packages(container) is None


class TestSudoBlockInBaseImage:
    """Test the passwordless sudo block of the base image build."""

    def config_with(self, tmp_path: Path, allow_install: str) -> BaseImage:
        config = make_config(tmp_path, f"version: {CONFIG_VERSION}\n"
                                       f"allow_install: {allow_install}\n")
        return BaseImage(config)

    def test_allow_install_appends_the_sudo_block(self, tmp_path: Path):
        base = self.config_with(tmp_path, "true")
        merged = base.merged_container_file_content("FROM ubuntu:26.04\n")

        assert "allow_install" in merged
        assert "NOPASSWD: ALL" in merged
        assert "/etc/sudoers.d/" in merged

    def test_without_allow_install_no_sudo_block(self, tmp_path: Path):
        base = self.config_with(tmp_path, "false")
        merged = base.merged_container_file_content("FROM ubuntu:26.04\n")

        assert "NOPASSWD" not in merged


class TestPackagesInstallBlock:
    """Test the generated package install block."""

    def test_packages_are_rendered_for_all_package_managers(self):
        content = packages_install_content(["htop", "ninja-build"],
                                           username="tester")

        assert "USER root" in content
        assert "USER tester" in content
        assert "apt install --yes htop ninja-build" in content
        assert "dnf install -y htop ninja-build" in content
        assert "zypper --non-interactive install htop ninja-build" \
            in content
        assert "pacman -Sy --noconfirm htop ninja-build" in content
