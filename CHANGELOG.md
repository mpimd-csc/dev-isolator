Version 0.1.3
=============

* The new ``image_name`` key of ``config.yaml`` fixes the project part
  of the image name (``dev-isolator:<image_name>--<tag>``) instead of
  deriving it from the slugified project path. Checkouts of the same
  project at different locations (or a moved project directory) then
  share one image and its build cache instead of rebuilding it per
  location. ``clean --local`` matches the image and its containers by
  the fixed name, independent of the current path.

Version 0.1.2
=============

* Fix the apt default install for the container 

Version 0.1.1
=============

* The new ``allow_install`` mode of ``config.yaml`` lets the agent (and
  the user) install software inside the sandbox: the container user gets
  passwordless ``sudo``, and when a session ends, the packages installed
  during that session are recorded in the ``packages`` section of the
  project's ``config.yaml`` (created when it does not exist yet), keyed
  by the OS used. On the next build, the recorded packages are installed
  into the image. Updating the section drops every entry but the one of
  the OS actually being used, so the OS-specific package lists do not
  drift apart.

Version 0.1
===========

* Initial Release, playground for the idea.
* The container name is suffixed with 8 random characters, so several
  containers of the same project can run in parallel.
* The ``clean`` subcommand now also stops, kills and removes the
  containers matching the removed images (by image id or by container
  name prefix), even when the image was already deleted.
* The ``addon.*`` files are jinja2 templates (``addon.<name>.jinja2``).
* The new ``opencode`` subcommand runs opencode inside the container
  and passes all following arguments (for example
  ``dev-isolator opencode --port 4096``) verbatim to it. Global
  verbosity flags work before the subcommand
  (``dev-isolator -vvv opencode``).
* The new ``target`` subcommand runs a predefined target command from
  the ``targets`` section of ``config.yaml`` inside the container (a
  bit like a predefined ``run``).  It takes only positional arguments:
  the first one names the target, all following ones are passed to the
  target's command, which is a jinja2 template in which they are
  available as ``args[0]``, ``args[1]``, ... and as ``all_args`` (all
  of them joined with spaces).  A placeholder marked with the
  ``optional`` filter is only used when the argument was given on the
  command line (the token holding it, and a preceding option token,
  is dropped otherwise); without the filter, the argument is
  mandatory.  The command may be a single command line (a string) or
  a script given line by line in a list; the script lines run line by
  line in one shell session, which stops at the first failing line.
* The new ``list-targets`` subcommand prints the target names defined
  in the ``targets`` section of the active ``config.yaml``, one per
  line, sorted alphabetically.
* Target commands may use shell operators and redirections (for
  example ``pytest 2>&1 | tee output.txt``): a rendered target line
  containing them is run through the shell, so they are interpreted
  instead of being passed as literal arguments. Ordinary tokens are
  quoted safely; operator tokens are left as is.
* Add WaitSpinner
* The merged Containerfile is written as a temporary file into the
  build context and removed afterwards, so podman-py does not copy it
  itself and leave stale ``.containerfile.*`` artifacts in the
  project directory.
* The README documents how to install the tool with ``pipx`` which
  provides both ``dev-isolator`` and ``di`` on the ``PATH``.
