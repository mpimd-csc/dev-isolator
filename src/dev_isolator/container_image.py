"""Write and build the project image's Containerfile (ContainerImage).

The project's ``Containerfile`` inside the build context must be based
on a base image built from the Containerfiles bundled with dev-isolator
(see :class:`dev_isolator.base_image.BaseImage`): the single ``FROM``
instruction of the project's Containerfile must reference a base image
such as ``ubuntu:26.04``.

When the project image is built, the merged Containerfile (the project
Containerfile plus the trailing workdir block: ``USER`` of the host user
and ``WORKDIR /workspace``) is written into the build context and passed
to ``podman build`` with the project's image tag. By default the build
context is an empty temporary directory holding only that Containerfile
(the project sources stay on the host and are mounted at ``/workspace``
at run time); when ``build.local_context`` is set, the project's own
context directory is used instead so ``ADD``/``COPY`` instructions can
read the sources. A previous image replaced by the build is removed
afterwards (see
:func:`dev_isolator.podman_utils.remove_superseeded_image`).

Copyright (C) 2026 Martin Köhler

This program comes with ABSOLUTELY NO WARRANTY.
This is free software, and you are welcome to redistribute it
under certain conditions; see LICENSE for details.
SPDX-License-Identifier: GPL-3.0-or-later
"""

import os
from pathlib import Path
from .base_image import (BaseImage, host_username, packages_install_content)
from .podman_utils import get_image_id, remove_superseeded_image
from .package_sync import image_os_name
from .utils import dprint, Verbosity, get_verbosity
from .waitspinner import WaitSpinner
from tempfile import mkstemp, TemporaryDirectory
from tree_sitter import Language, Parser
import tree_sitter_containerfile
import podman.errors
import podman
import json
from .podman_utils import replace_from_images


class ContainerImage:
    """Write and build the project image's Containerfile.

    A ContainerImage is created for a build context together with the
    paths of the project's own ``Containerfile``, the project's
    ``config.yaml`` and the addon search paths. Before anything else,
    the ``FROM`` instruction of the project Containerfile identifies
    the dev-isolator base image to use, and that base image is built
    (see :class:`dev_isolator.base_image.BaseImage`).

    :attr base_image: The
        :class:`dev_isolator.base_image.BaseImage` this Containerfile
        is based on, created on initialization (built during
        :meth:`build`).
    """

    def __init__(self, context_dir, container_file, config, image_name):
        """Set up the container file and its base image.

        :param context_dir: Path to the build context directory; the
            temporary merged Containerfile is written here during the
            build.
        :param container_file: Path to the project's ``Containerfile``
            inside the build context.
        :param config: The project's
            :class:`dev_isolator.config.Configuration`, determining the
            enabled addons of the base image build.
        :param image_name: Tag used for the built project image (see
            :meth:`dev_isolator.container_manager.ContainerDefintion.
            image_name`).
        :raises FileNotFoundError: if ``container_file`` does not
            exist.
        :raises RuntimeError: if the Containerfile does not contain
            exactly one ``FROM`` instruction or does not use a
            dev-isolator image as base.
        """
        self.context_dir = Path(context_dir)
        self.container_file = Path(container_file)
        self.image_name = image_name
        self.config = config

        if not self.container_file.is_file():
            raise FileNotFoundError(f"Containterfile {self.container_file}"
                                    " not found.")

        result = self.get_from_image(self.container_file)
        if len(result) != 1:
            raise RuntimeError("The supplied Containerfile contains more than"
                               " one FROM statement.")
        result = result[0]
        base_image_name = result.get("image", "xxx")
        base_image_tag = result.get("tag", None)

        self.from_image_name = f"{base_image_name}{base_image_tag}"
        self.base_image = BaseImage(self.config)

    def _write_container_file(self, directory):
        """Write the used Containerfile for the image build.

        The used Containerfile starts with the content of the
        project's ``Containerfile``, appends the package install block
        for the packages the ``packages`` section of ``config.yaml``
        declares for the OS being used (see
        :mod:`dev_isolator.package_sync`) and then the trailing
        workdir block: a comment marker, the host user as default user
        (same username as on the host, see
        :func:`dev_isolator.base_image.host_username`) and
        ``WORKDIR /workspace``. At ``Verbosity.TRACE`` the content is
        printed to stdout.

        The file is created directly inside the build context, so
        podman-py does not copy it itself (its own copy,
        ``.containerfile.<random>``, would be left behind as an
        artifact in the build context). The content is fsynced, so it
        reaches disk before podman reads the file during the build.

        :returns: The tuple ``(fd, temp_container_file)`` of the
            open file descriptor of the written file and its path.
        """
        # Setup final Containerfile
        file_content = self.container_file.read_text(encoding="utf-8")
        file_content = replace_from_images(file_content,
                                           self.base_image_name)
        file_content = str(file_content)

        # Packages declared in the ``packages`` section of config.yaml
        # for the OS being used (see dev_isolator.package_sync).  The
        # OS is read from the base image's /etc/os-release (only when
        # packages are declared, so a plain build starts no container).
        packages_by_os = self.config.config_packages()
        if packages_by_os:
            packages = packages_by_os.get(
                image_os_name(self.from_image_name), [])
        else:
            packages = []
        if packages:
            dprint(Verbosity.INFO,
                   f"Appending {len(packages)} package(s) from "
                   "config.yaml to the Containerfile")
            file_content += "\n\n# --- packages from config.yaml ---\n"
            file_content += packages_install_content(packages)
            file_content = file_content.rstrip("\n") + "\n"

        file_content += "\n\n# --- workdir ---\n"
        file_content += f"USER {host_username()}\n"
        file_content += "WORKDIR /workspace\n"

        if get_verbosity() >= Verbosity.TRACE:
            for line in file_content.splitlines():
                print(f"[Containerfile] {line}")

        fd, temp_name = mkstemp(dir=directory,
                                prefix=".containerfile.")
        temp_container_file = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(file_content)
                # Make sure the content reaches disk before podman
                # reads the file during the build.
                fp.flush()
                os.fsync(fp.fileno())
        except BaseException:
            temp_container_file.unlink(missing_ok=True)
            raise
        return fd, temp_container_file

    def _safe_container_file(self, content):
        """Keep a generated Containerfile for debugging a failure.

        Writes ``content`` to the current working directory as
        ``Containerfile-fail-<random>`` and reports the kept name in an
        error message. Used when the image build fails and the build was
        requested with ``keep_container_file=True`` (see
        :meth:`dev_isolator.container_manager.ContainerDefintion.
        build_container`).
        """
        fd, temp_name = mkstemp(dir=os.getcwd(),
                                prefix="Containerfile-fail-")
        os.close(fd)
        Path(temp_name).write_text(content, encoding="utf-8")
        dprint(Verbosity.ERROR, "Kept generated Containerfile as "
                                f"{temp_name}")

    def build(self, keep_container_file=False):
        """Build the image defined by this container file.

        The used Containerfile is written by
        :meth:`_write_container_file` directly into the build
        context, passed to ``podman build`` with the
        ``self.image_name`` tag, and removed again after the build.

        If an image with the same tag existed before, it is removed
        after the build - but only when the build replaced it, i.e.
        its image id changed - so no old image is left as a dangling
        artifact in podman.

        :param keep_container_file: Keep the generated Containerfile
            in the current directory when the build fails (see
            :meth:`_safe_container_file`).
        :returns: The built podman image.
        :raises RuntimeError: if the podman build fails.
        """
        tag = self.image_name
        _, self.base_image_name, _ = (self.base_image.build(
                                      self.from_image_name))

        if self.config.build_get_local_context():
            temp_dir_object = None
            build_image_dir = self.context_dir
        else:
            temp_dir_object = TemporaryDirectory(ignore_cleanup_errors=True)
            build_image_dir = temp_dir_object.name

        fd, temp_container_file = self._write_container_file(build_image_dir)

        dprint(Verbosity.INFO, f"Using build context {build_image_dir}")
        dprint(Verbosity.INFO, "Created temporary Containerfile "
                               f"{temp_container_file}")

        try:
            with podman.PodmanClient() as client:
                previous_id = get_image_id(client, tag)
                dprint(Verbosity.INFO, "Building image ...")
                with WaitSpinner(f"Building image {tag}"):
                    image, build_logs = client.images.build(
                        path=str(build_image_dir),
                        dockerfile=str(temp_container_file),
                        tag=tag,
                        pull=True,
                        nocache=self.config.build_get_nocache()
                    )
                remove_superseeded_image(client, previous_id, image.id, tag)
        except podman.errors.BuildError as e:
            if keep_container_file:
                self._safe_container_file(
                    temp_container_file.read_text(encoding="utf-8"))
            raise RuntimeError(f"Failed to build image {tag}: {e}") from e
        except podman.errors.APIError as e:
            if keep_container_file:
                self._safe_container_file(
                    temp_container_file.read_text(encoding="utf-8"))
            raise RuntimeError(f"Podman API error while building {tag}: {e}") \
                from e
        finally:
            temp_container_file.unlink(missing_ok=True)
            if temp_dir_object is not None:
                temp_dir_object.cleanup()

        if get_verbosity() >= Verbosity.TRACE:
            for entry in build_logs:
                if isinstance(entry, bytes):
                    entry = json.loads(
                        entry.decode(errors='replace').strip())
                for stream in entry.get("stream", "").splitlines():
                    dprint(Verbosity.TRACE, f"[build] {stream}")

        dprint(Verbosity.INFO, f"Built image {image.id} tagged {tag}")
        return image

    def get_from_image(self, filename):
        """Return the ``FROM`` instructions of a Containerfile.

        Parses ``filename`` with the tree-sitter Containerfile
        grammar and returns one entry per ``FROM`` instruction.

        :param filename: Path to the Containerfile to parse.
        :returns: A list of dicts with the keys ``image`` (the image
            name without tag), ``tag`` (the ``:tag`` part including
            the colon, or ``None``), ``digest`` (the ``@digest``
            part, or ``None``) and ``alias`` (the name after ``AS``,
            or ``None``).
        """
        source = Path(filename).read_bytes()
        language = Language(tree_sitter_containerfile.language())
        parser = Parser(language)
        tree = parser.parse(source)

        results = []

        def visit(node):
            """Append the data of one ``FROM`` instruction (if any)
               and recurse into its children."""
            if node.type == "from_instruction":
                image_spec = next(
                    (
                        child
                        for child in node.named_children
                        if child.type == "image_spec"
                    ),
                    None,
                )

                if image_spec is not None:

                    def field_text(field):
                        """Return the raw text of an ``image_spec``
                           child field, or ``None``."""
                        child = image_spec.child_by_field_name(field)
                        if child is None:
                            return None
                        return source[child.start_byte:child.end_byte].decode()

                    alias_node = node.child_by_field_name("as")

                    results.append({
                        "image": field_text("name"),
                        "tag": field_text("tag"),
                        "digest": field_text("digest"),
                        "alias": (
                            source[alias_node.start_byte:alias_node.end_byte]
                            .decode()
                            if alias_node is not None
                            else None
                        ),
                    })

            for child in node.named_children:
                visit(child)

        visit(tree.root_node)
        return results
