# Config authorization hardening: requirements

Status: the owner approved these requirements on 2026-12-31. The architecture and the
slices need their own review and approval before any implementation.

## In short

With the checks on, a config from an author whom you do not trust cannot make Hydra or its
official plugins run code, or write files anywhere on the machine.

Without permission from the application or its user, a config cannot:

1. set environment variables;
2. run commands;
3. write outside the `outputs` and `multirun` folders;
4. add config sources, also not through an override.

Normal use of Hydra and its official plugins needs no added permission. Exceptions are Ray,
and RQ until it supports these checks. Hydra 1.4 warns by default. Hydra 1.5 gives an
error. The message says what needs permission and links to the documentation. `strict()`
turns all checks on, and `unsafe_disable_all_checks()` turns all of them off.

The rest of this document gives the details for reviewers and implementers.

This document covers the work on top of pull request #3651. It extends
[config source and plugin authorization](../config-source-authorization/requirements.md),
called "the base requirements" here. The base requirements stay valid, except where the
section [Changed base requirements](#changed-base-requirements) replaces them.

## Intended outcome

The base work controls which config sources and plugins Hydra loads. A config can still
affect the machine in other ways: it can set environment variables, supply commands to a
launcher, and choose where Hydra writes files. This work puts those under the same policy.
It also changes some base rules after a security review.

With the checks on and only the default permissions, a config from an untrusted author
cannot make Hydra or its official plugins run code, or write outside the output folders.

## Scope

In scope:

- new policy fields for environment variables, commands and output folders;
- limits on log files and log formatters;
- safe official plugins that work without an explicit grant;
- changed rules for overrides, config paths and links;
- two shortcuts that turn all checks on or off, and better messages.

Out of scope:

- A sandbox. Trusted Python code, authorized plugins and the application stay trusted.
- What a config reads. A config can read environment variables.
- Fresh processes that the application starts by itself, for example with the `spawn` or
  `forkserver` method of `multiprocessing`. They do not get the policy and must enter one
  of their own. A forked process keeps the policy of the thread that forked.
- Files that the application writes itself.
- Policy support in the RQ and local Ray launchers (#3652, #3653) and the removal of
  `ray_aws` (#3654). They are separate work for Hydra 1.4.
- Sharing a policy between threads. A policy is active only in the thread or task that
  entered it, and ends with it. A new thread has the defaults of the release, so in Hydra
  1.4 it only warns. An application copies the policy into a thread with Python's
  `contextvars.copy_context()`, or enters a policy there. The documentation says so.

## Common rules

### H1. The same stages for every category

Every permission category follows the same stages:

| Version and policy | Request without permission |
|---|---|
| Hydra 1.4, field not set | works, with a warning |
| Hydra 1.4, field is a list, also `[]` | error |
| Hydra 1.5, field not set | error |

Lists add to inherited permissions. `replace([...])` replaces them, including the
defaults. `UNSAFE_DISABLE_AUTHORIZATION_CHECKS` turns the checks of one category off.
Two categories have default permissions: official plugins (H4) and the output folders
`outputs` and `multirun` (H8).

Workers receive every policy field before they load plugins or configs. Values in a job
config never become permissions.

### H2. Overrides request, and do not authorize

A `hydra.searchpath` override requests a config source. It no longer authorizes it. The
rule is the same on the command line and in Compose. `--config-dir` and `--config-path`
still select and authorize a source.

The policy setting `authorize_from_overrides` changes this:

- Not set: as described above.
- `True`: an override authorizes the sources that it names.
- `False`: nothing on the command line or in Compose overrides authorizes anything. This
  includes `--config-dir`, `--config-path`, `--authorize-plugin` and the output folder
  options in H8. It applies also when the category is not checked yet.

Only text that a person typed on the command line, or that the caller passed to Compose,
counts as an override here. Text that contains `${` never authorizes. Overrides from a
sweeper, from config values or from a saved run never authorize. The setting does not
affect environment variables or commands.

### H3. Turn all checks on or off

- `AuthorizationPolicy.strict()` turns every check of the running release on, with the
  default permissions. In Hydra 1.4 this gives the defaults of 1.5. Its documentation says
  what it still allows and that `replace([])` in each category is the full lockdown. Like
  any list, it does not turn on a category that an enclosing policy turned off with the
  unsafe value. The documentation says this too.
- `AuthorizationPolicy.unsafe_disable_all_checks()` turns every check off. It also turns
  the old `hydra_plugins` discovery back on, so that plugins without an entry point load.
  It warns once per run.

## Plugins

### H4. Official plugins work without an explicit grant

Official plugins are the plugins in the Hydra repository that declare a `hydra.plugins`
entry point, except Ray. Plugins under `examples/` are not official. They are allowed by
default. Hydra recognizes them from installed metadata before it imports anything: the
exact entry point (`module:Class`), the package and a minimum version. An older release
needs an upgrade or an explicit grant. The message names the installed and the minimum
version. `replace([])` allows none of them. RQ is allowed by default too, but it refuses
to launch under checks until its follow-up work is done (H5).

A plugin gets this default only when it meets H5. No slice may ship a default permission
before the plugin meets H5.

A plugin that names a missing module, or that is installed but broken, must not stop
Hydra unless it is used. Hydra checks that a class has the expected plugin type before it
constructs it. An unknown name gives a short error that lists the installed plugins and
suggests a close match.

### H5. Official plugins do not give a config extra power

Allowing an official plugin must not let a config run code that the application did not
allow.

- Submitit: `python` and each entry of `setup`, `srun_args` and `additional_parameters`
  go through the command check in H7 separately. A config therefore cannot set them
  without permission.
- Every plugin: a value that is only data in a fixed command stays data. The plugin
  rejects line breaks, and a leading `-` where the program would read it as an option.
- Optuna: with `storage` set, `CmaEsSampler` needs an explicit permission in
  `execution_whitelist`, also when it is nested in another sampler.
- Ax: constraint and objective text accepts only names, numbers, `+ - * /`, `<=` and `>=`.
- RQ and local Ray refuse to launch while any category is checked, until their follow-up
  work is done.

## New categories

### H6. Environment variables

`allowed_env_vars` lists the exact names that a config may set through
`hydra.job.env_set`. Hydra checks all names before it sets any of them, before it submits
the first job and again in the job. It does not check values.

The check applies whoever wrote the value, also for a command-line override. A variable
that `hydra.job.env_copy` copies needs no permission for the copied value.

### H7. Commands

`allowed_commands` lists the commands that a config may supply, as exact text, without
wildcards. An entry is a string or a list of strings. Hydra compares a list by its
`shlex.join` text, so `"rm 'a b'"` and `["rm", "a b"]` are the same permission. A string is
text for an `sh` shell. A plugin that uses another shell passes the full list, for example
`["cmd", "/c", "dir"]`.

`hydra.authorization.authorize_command(command)` checks one command. It is public, so that
other plugins can follow the same policy. It allows, warns or raises. It never changes the
command. The message shows the exact command that needs permission.

Hydra cannot detect a plugin that does not call the check. The documentation says so. It
also tells plugin authors when to call it and which shell each official plugin uses.

### H8. Output folders

Hydra and its official plugins write output and log files only inside allowed folders.
`allowed_output_dirs` lists them. Each entry covers everything beneath it. The defaults
are `outputs` and `multirun`.

A user can also allow a folder on the command line:

- `--authorize-output-dir DIR`, which can be repeated;
- a typed `hydra.run.dir` or `hydra.sweep.dir`, when the text contains no `${`.

Hydra checks the final location of each file and directory, with links resolved, just
before it creates or changes it. This also covers folders built with `..`, Hydra's own
callbacks, and the paths that official plugins pass on: Submitit `submitit_folder`, Joblib
`temp_folder` and an Optuna SQLite `storage`.

An explicit relative entry is resolved when the policy is created. The defaults are
resolved when `hydra.main()` or the initializer starts. Workers get the resolved folders.
A relative folder does not apply when a link in it leads outside the working directory.
This covers entries, the defaults, and a typed `hydra.run.dir` or `hydra.sweep.dir`.
`--authorize-output-dir` follows links. The message says why the folder does not apply.

`hydra.authorization.authorize_output_path(path)` does the same check for plugins and
applications. It returns the resolved path to write to.

### H9. Log files and log formatters

- A log handler writes only to files inside an allowed output folder. This applies also to
  a handler that the application allows: permission for a handler is not permission for
  every location.
- A built-in log handler opens only files that end in `.log` or `.txt`. A handler that the
  application allows can use another ending.
- The documentation says what Hydra cannot check: an allowed handler that does not use a
  log file of Python's `logging.FileHandler`, or that builds the path in its own code.
- A log handler accepts only a `logging.Formatter` as its formatter.

## Config sources

### H10. Config paths and links

- Absolute paths and `..` above the source root stay errors, also in Hydra 1.4.
- Links in config folders are followed, also when they lead outside the folder. A linked
  folder does not become an authorized source.
- Hydra and `pkg://` configs work when an installer creates a package as links.
- `allowed_search_path_entries` accepts the forms of `config_search_path`, including
  `caller://`. A bare or relative path is an error, because its meaning would change with
  the working directory.
- A rerun uses a newly typed `hydra.searchpath`. The last override wins.

## Messages and documentation

### H11. Clear refusals

Users meet these checks one at a time, when a config asks for something new. The message
and the documentation teach the one permission that they need.

- A message says what the config asked for and that it needs permission. It links to the
  section of the documentation for that category. It lists everything that is not allowed
  at that point.
- A message does not show how to give the permission: no Python line and no command-line
  option to copy. It does not mention turning checks off. The documentation explains the
  risk and the ways to give permission.
- The documentation explains each check on the page of its topic, for example output
  folders on the output directory page. The getting-started pages do not need it.
- `--info authorization` shows each category, its state, what is allowed and why.
- The documentation says what the checks do not cover, as listed under
  [Scope](#scope), and recommends a container for stronger isolation.

## Changed base requirements

| Base | Change | Here |
|---|---|---|
| R1, R3, AC4 | A `hydra.searchpath` override no longer authorizes its source. | H2 |
| R4 | `caller://` is allowed in a grant. Bare and relative paths are errors. | H10 |
| R6 | A message names the request and links to the documentation. It no longer shows how to authorize. | H11 |
| R7, AC10 | Plugins and output folders have default permissions in 1.5. | H1, H4, H8 |
| R8 | The policy field `plugins` becomes `allowed_plugins`, before any release. | H4 |
| R10, AC17 to AC20 | Links that lead outside a config folder are followed. | H10 |
| R11, AC21 | Official plugins need no explicit grant. | H4 |
| R14 | The shortcut that turns all checks off also turns the old plugin discovery on. | H3 |

Review also found defects in the code of #3612 to #3651 against unchanged base
requirements. The implementation plan lists each one with its slice and its test.

## Delivery constraints

- No product code before the owner approves the architecture and the slices.
- A slice adds at most 750 production lines. The count excludes tests, blank lines and
  comment-only lines. A slice that would exceed the limit is split before work starts.
- One slice at a time. The owner sees the result of a slice before the next one starts.
- Every slice leaves the code safe and complete for what it covers.
- No Hydra 1.4 release candidate before all slices land.
- Pull request #3655 and the unpublished code are references only.

## Acceptance criteria

- **AC1:** For each category, tests show the three stages in H1, the effect of a list,
  `replace([...])` and the unsafe value, and the same result in a worker.
- **AC2:** An override does not authorize a source by default, does with `True`, and
  nothing on the command line does with `False`. Sweeper, config and rerun text never does.
- **AC3:** `strict()` in 1.4 behaves as the 1.5 defaults. `unsafe_disable_all_checks()`
  disables every category, turns the old plugin discovery on and warns once.
- **AC4:** An installed official plugin works under a checked policy. An old release, a
  different package with the same name, and a class of the wrong type are refused before
  Hydra imports or constructs them.
- **AC5:** With only the default permissions, no tested config value makes an official
  plugin run code. Ordinary settings keep working.
- **AC6:** A variable that is not allowed is refused before any variable is set and before
  the first job starts.
- **AC7:** A command that is not allowed is refused before it starts. The text and list
  forms match each other, and different commands never match.
- **AC8:** With only the default permissions, a config cannot make Hydra write outside
  `outputs` and `multirun`. Tests cover `..`, links, log handlers and Windows paths.
- **AC9:** A log file with another ending and a formatter of another type are refused. A
  handler that the application allows is refused outside the allowed folders.
- **AC10:** Links in config folders and packages work. Absolute paths and `..` above the
  root are refused.
- **AC11:** One message lists all refused items and links to the documentation section of
  each category. It contains no Python line, option or opt-out to copy.
- **AC12:** The documentation covers each category, the stages, the limits and the
  migration from Hydra 1.3.
- **AC13:** Each delivered slice stays within the size limit.
- **AC14:** The basic tutorial applications, and the official plugins with ordinary
  settings (not RQ and local Ray, see H5), run under `strict()` without any added
  permission.
