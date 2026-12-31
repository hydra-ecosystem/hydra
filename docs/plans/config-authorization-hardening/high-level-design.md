# Config authorization hardening: high-level design

Status: the owner approved this design on 2026-12-31. The slices need their own approval
before implementation.
It implements these [requirements](requirements.md) on top of pull request #3651 and
extends the [base design](../config-source-authorization/high-level-design.md).

## In short

- One policy object, as today. It gains three lists and one setting.
- One internal table describes all lists. Combining, workers and messages loop over it.
- Each kind of request has one check, placed where Hydra is about to act.
- Every refusal goes through one reporting function: what was asked for, and a link.

## Public Python API

```python
from hydra.authorization import (
    AuthorizationPolicy,
    LEGACY,
    UNSAFE_DISABLE_AUTHORIZATION_CHECKS,
    authorize_command,
    authorize_output_path,
    replace,
)
```

```text
AuthorizationPolicy(
    *,
    allowed_search_path_entries=None,
    allowed_plugins=None,              # was: plugins
    execution_whitelist=None,
    allowed_env_vars=None,             # new
    allowed_commands=None,             # new
    allowed_output_dirs=None,          # new
    legacy_plugin_discovery=None,
    authorize_from_overrides=None,     # new
)
AuthorizationPolicy.strict()
AuthorizationPolicy.unsafe_disable_all_checks()

authorize_command(command: str | Sequence[str]) -> None
authorize_output_path(path: str | os.PathLike[str]) -> str
```

| List | Entry | Default permission |
|---|---|---|
| `allowed_search_path_entries` | `file:///abs`, `pkg://a.b`, `structured://m`, `caller://conf` | none |
| `allowed_plugins` | entry-point name, or `module:Class` | official plugins |
| `execution_whitelist` | `a.b.C`, `a.b.*` | none |
| `allowed_env_vars` | exact name: `OMP_NUM_THREADS` | none |
| `allowed_commands` | text, or a list of strings | none |
| `allowed_output_dirs` | relative, absolute, `file://` or `caller://` folder | `outputs`, `multirun` |

Values of every list: `None` inherits. A list adds and turns the check on. `replace([...])`
replaces, also the defaults. `LEGACY` warns (1.4 only).
`UNSAFE_DISABLE_AUTHORIZATION_CHECKS` turns the check off.

Every list follows the same stages. In Hydra 1.4 an unset list is `LEGACY`: a request
without permission works, with a warning. A list, also `[]`, makes it an error. In Hydra
1.5 an unset list holds only its default permission, and `LEGACY` is an error.

- `strict()` sets every list to `[]` and no setting. The default permissions stay. In 1.4
  this equals the defaults of 1.5. A list does not remove an inherited unsafe value, so
  `strict()` does not either.
- `unsafe_disable_all_checks()` sets every list to `UNSAFE_DISABLE_AUTHORIZATION_CHECKS`
  and `legacy_plugin_discovery=True`. It warns once per run, when it first takes effect.

Forms of an entry:

- A source entry must be a full URI. A bare or relative path is an error. `caller://` is
  resolved against the file that creates the policy, at that moment.
- A command list is stored as its `shlex.join` text. `["tool", "a b"]` and `"tool 'a b'"`
  are the same entry. Text is meant for an `sh` shell. `authorize_command` converts a list
  in the same way, and compares the whole text. A plugin that uses another shell passes
  the full list, with the shell in it.
- An output folder is resolved when the policy is created: a relative one against the
  working directory, `caller://` as for a source. `file://` needs an absolute local path.
  Another scheme or a malformed URI is an error at that moment.

## Command line

| Option | Effect |
|---|---|
| `--config-dir`, `--config-path` | as today: select and authorize a source |
| `--authorize-plugin NAME` | as in #3651 |
| `--authorize-output-dir DIR` | new: allow a folder and everything beneath it, so `/` allows every location (on Windows, one drive). Can be repeated |
| `hydra.run.dir=...`, `hydra.sweep.dir=...` | typed without `${`: also allow that folder |
| `--info authorization` | new: show the policy and where each permission comes from |

## What users see

A normal application needs nothing new:

```python
@hydra.main(config_path="conf", config_name="config")
def main(cfg): ...
```

The config sets a log file in `/var/log`. Hydra 1.4 runs the application and warns:

```text
The config wants to write to a location that needs permission:
  /var/log/app.log
Hydra 1.5 refuses this. See https://hydra.cc/docs/configure_hydra/workdir/#allowed-folders
```

After reading that page, the owner of the application adds one line:

```python
@hydra.main(..., authorization=AuthorizationPolicy(allowed_output_dirs=["/var/log/myapp"]))
```

The list turns this check into an error for every other folder. The other categories
still only warn. An application that wants every check now:

```python
with AuthorizationPolicy.strict():
    main()
```

A plugin author checks a command just before running it:

```python
command = ["module", "load", name]
authorize_command(command)
subprocess.run(command, check=True)
```

## Architecture

### One table of lists

Today #3651 repeats the three lists in several places. One table replaces that. Each row
has the name, how an entry is checked and stored, the default permissions, and the page
that a message links to. Combining policies, sending them to workers, `strict()`,
`unsafe_disable_all_checks()` and `--info authorization` loop over the table. A later
slice adds a list by adding a row and its check.

### Which policy applies

A policy is a scope. It is active in the thread or task that entered it, from its start
to its end. Nothing remains after it.

- `with policy:` is a scope. It adds to the policy that is active around it.
- `hydra.main()` and an initializer open a session. It is a scope with the policy that is
  active when it starts. The session of `hydra.main()` lasts until it returns. That of an
  initializer lasts until its `with` block ends, or until `GlobalHydra.clear()`.
- A job of a launcher is a scope with exactly the policy of the run that started it, also
  on another machine. Hydra sends the policy with the job. A value in the config of a job
  never adds a permission.
- Without a scope, the defaults of the release apply.

`compose()` uses the initialized Hydra. It runs with the policy of that session, also when
another thread or a later notebook cell calls it. This is the only place where a policy
reaches another thread, and only during the call. Other checks in that thread, for example
in `instantiate()`, use its own scopes.

A new thread starts without a scope in the standard build of Python. An application copies
the scopes into it in the standard way of Python, or enters a policy in it:

```python
Thread(target=contextvars.copy_context().run, args=(work,)).start()
```

`asyncio` copies them into each task. A copied block belongs to its thread or task. A
session or job that ended applies nowhere, also not in a copy. A forked process has the scopes of
the thread that forked. A process that starts fresh has none.

Hydra keeps the scopes in one context variable. This replaces the lookup through
`GlobalHydra` in #3651, where the policy of a session also reached other threads.

A class that trusted code registers as a plugin belongs to the innermost scope. Without a
scope it is registered for the process.

### One reporting function

Every refusal and every warning about a permission goes through one function. This
includes the messages for sources, plugins and execution targets in #3651, which today
tell the user what to add.

A message has, in this order: what the config asked for, one request per line; whether
Hydra allows it now and refuses it in 1.5, or refuses it now; the link to the page of the
category. Text from a config is escaped and limited in length. A message contains no
Python line, no option and no way to turn checks off. An old plugin release also shows
the installed and the minimum version. An unknown plugin name shows the installed names and
a close match.

`--info authorization` prints for each list: its name; its state, which is *checked*,
*warns only* or *off*; each entry; and where the entry comes from, which is *default*,
*Python* or *command line*. It also prints the two settings.

### Where each check is

| Request | Check |
|---|---|
| Config source | Before any source is created. All sources of a search path together. |
| Plugin | Selection from installed metadata, before import. Type and permission again on the class, before it is created. |
| Environment variable | All names together: before the launcher submits, and in the job before any variable is set. |
| Command | `authorize_command`, called by the plugin just before it uses the command. |
| Output path | `authorize_output_path`, called just before the file or folder is created or changed. |
| Log handler | Before it is created, and again after its `.` properties are set. |

### Overrides

Hydra marks an override as typed only where text enters: the command line of
`hydra.main()`, and the `overrides` argument of `compose()`. Everything else is unmarked:
sweeper output, config values, saved runs. Text with `${` is not marked. The mark is used
in two places: sources with `authorize_from_overrides=True`, and the folder in a typed
`hydra.run.dir` or `hydra.sweep.dir`.

`authorize_from_overrides=False` ignores all marks. `--authorize-plugin` and
`--authorize-output-dir` are then errors. A source from `--config-dir` or `--config-path`
needs a permission from Python.

### Official plugins

A table lists each official plugin: `module:Class`, package name, and minimum version. The
minimum is the first release that has the safeguard below, and never a release that exists
without it. Versions are compared as versions, not as text. A plugin without a readable
version is not official. The default permission of
`allowed_plugins` stands for this table. Hydra matches it against installed entry points
without importing anything. The slice that adds a safeguard also adds the row. The
implementation plan lists the exact entry points and packages.

| Plugin | Safeguard |
|---|---|
| `colorlog`, `joblib`, `nevergrad` | None for code. Tests confirm it. Their output paths are covered by the check of output folders. |
| `submitit_local`, `submitit_slurm` | `python`, each `setup` line and each `srun_args` item go through `authorize_command`. So does each `additional_parameters` entry, as `--key=value`; its key has only letters, digits, `-` and `_`. `python` and `setup` are passed as text, the others as a list with one item. One message lists all refused entries. Other text rejects line breaks. |
| `optuna` | The plugin allows an exact list of the samplers and sampler parts that its configs use, instead of `optuna.samplers.*`. With `storage` set, the list has no `CmaEsSampler`. The check uses the resolved class, also for a nested sampler. |
| `ax` | Constraint and objective text has only names, numbers, `+ - * /`, `<=` and `>=`. Anything else is an error in every mode. |
| `rq` | In the table, but refuses to launch while any list is checked (#3653). |
| `ray`, `ray_aws` | Not in the table. `ray` also refuses while any list is checked (#3652). `ray_aws` is removed separately (#3654). |

A value that is only data in a fixed command rejects line breaks, and a leading `-` where
the program would read it as an option.

### Environment variables

A variable in `hydra.job.env_set` needs no permission when it already has that value in
the process that sets it. This covers `env_copy`, which writes the current value into the
same mapping. In the basic, Joblib and Submitit launchers, the process that sets the
variables also composes the job config, so a copied value is always the current one.

Hydra checks all names together and sets none when one is refused. The check uses the same
resolved values that are then set.

### Output folders

`authorize_output_path` resolves the path and every allowed folder, with links, and
compares whole path parts. It returns the resolved path, and the caller writes there.

| Writer | What it creates |
|---|---|
| Hydra job | the job folder; the files in `hydra.output_subdir`; file logs |
| Basic sweeper and launcher | the sweep folder; `multirun.yaml` |
| Hydra callbacks | the files that they save |
| Launcher plugins | the sweep folder, also its mode; the folder passed on as `submitit_folder` or `temp_folder` |
| Ax, Nevergrad, Optuna | `optimization_results.yaml`; for Optuna, the file of an SQLite `storage` |

Hydra checks a path that it passes to a library. It cannot check what the library creates
beneath it. The job folder is absolute before `hydra.job.chdir` takes effect, so a change
of directory does not move it.

`outputs` and `multirun` become absolute when `hydra.main()` or the initializer starts.
Workers receive absolute folders. A relative folder does not count when resolving its links
moves it outside the working directory. This holds for entries, for the defaults, and for a
typed `hydra.run.dir` or `hydra.sweep.dir`. A typed `../out` has no such link and counts.
`--authorize-output-dir` names a folder explicitly, so its links are followed.

The plugin parses an Optuna `storage` URL with SQLAlchemy. Every SQLite driver counts as a
file. A URI file name is refused while the list is checked. The plugin passes on a URL with
the resolved path.

The documentation warns against allowing a folder that Python or another tool reads as
input, such as the folder of the application itself.

### Log handlers

Hydra's own logging configurator already creates every handler. It checks each one twice:

1. Before it creates the handler, it checks the `filename` setting, if there is one. For
   the built-in handler this includes the ending.
2. After the `.` properties are set, it checks the file name and the formatter that the
   handler really has, for every `logging.FileHandler` or subclass. A refused handler is
   closed.

| Check | Built-in handler | Handler from `execution_whitelist` |
|---|---|---|
| Inside an allowed folder | yes | yes |
| Ending `.log` or `.txt` | yes | no |
| Formatter is a `logging.Formatter` or subclass | yes | yes |

The checks go by the type of the handler, however the config names it. On Windows, a `:`
in the name of a log file is refused.

A handler without a formatter is accepted.

The application trusts the code of a handler that it allows, but the config still chooses
the file. A handler of another type that has no `filename` setting is not checked. A
handler that builds its path in its own code is checked only after it opened the file. The
documentation lists both limits.

### Workers

The policy travels as one value that contains the whole table, with resolved folders. It
is installed before the job restores Hydra's state. A launcher that cannot carry it
refuses while any list is checked. This is the base rule, applied to every row.

### Config paths and links

One text rule covers file and package sources: an absolute path, or `..` above the root,
is refused before any file access. Links are followed. This replaces the comparison of
resolved paths in slices 1 and 2.

A rerun keeps the saved overrides and adds the newly typed ones after them. For
`hydra.searchpath`, the last one wins. Only the newly typed one counts as typed.

## Compatibility and migration

- `AuthorizationPolicy(plugins=...)` becomes `allowed_plugins=`. It was never released.
- Hydra 1.4 warns by default. No application stops working because of a permission.
- A refused `..` or absolute config path is an error in 1.4, as in the base design.
- The upgrade guide gets one entry with links to the topic pages.

## Choices and alternatives

| Choice | Alternative | Why |
|---|---|---|
| Check the final path before each write | Check the settings that form a path | Settings combine in many ways, also through links. The final path is one rule. |
| Commands as exact text | Patterns | A pattern for shell text is easy to get wrong. |
| No values for environment variables | Check values too | The list stays short. The application decides which names are safe. |
| Messages link to a page | Print the line to add | People should read the risk first. It also removes quoting for several shells. |
| A policy is a scope of one thread | Share the policy of a session with all threads | No thread can change the policy of another one, and an ended policy cannot spread. |

## Requirement coverage

| Requirement | Section |
|---|---|
| H1 | One table of lists; Workers |
| H2 | Overrides |
| H3 | Public Python API; One table of lists |
| H4 | Official plugins; Where each check is |
| H5 | Official plugins; Where each check is |
| H6 | Environment variables |
| H7 | Public Python API; Where each check is |
| H8 | Output folders; Command line |
| H9 | Log handlers |
| H10 | Config paths and links |
| H11 | One reporting function; What users see; Command line |

## Open engineering work for the detailed plan

None of these changes the public API.

1. How each launcher carries the policy, for launchers that are not part of Hydra.
2. The defects of #3612 to #3651, each with a slice and a test.
3. The order of the slices, with line estimates of at most 750 production lines each.
