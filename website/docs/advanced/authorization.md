---
id: authorization
title: Authorization
sidebar_label: Authorization
---

Hydra configs can ask Hydra to read more config sources, load plugins, call Python
targets, set environment variables, run commands and write files. Authorization decides which of these
requests Hydra honors. A
config file, an interpolated value or an environment value can only request
something. Permission comes from trusted Python code or, for config sources and
plugins, from the command line.

The options `--config-dir`, `--config-path`, `--authorize-plugin` and
`--authorize-output-dir` permit what they name, also when Python code passes a checked policy. An override does not: it asks for
something, like a config. See [Command line](#command-line) to change this. Do not build
these arguments from untrusted input. The command line cannot extend the execution
whitelist.

Authorization has independent categories:

| Category | Controls | Policy field |
| --- | --- | --- |
| Config sources | Directories and packages that config can add to the search path | `allowed_search_path_entries` |
| Plugins | Installed plugins Hydra may import and use | `allowed_plugins` |
| Execution | Python targets that `instantiate()` and logging configuration may call | `execution_whitelist` |
| Environment variables | Variables that a config sets for a job | `allowed_env_vars` |
| Commands | Commands that a config gives to a plugin | `allowed_commands` |
| Output folders | Folders where Hydra writes output and log files | `allowed_output_dirs` |

Permitting one category does not permit another. A config-source grant does not
let a config call a Python target, and disabling plugin checks does not
authorize logging handlers.

## The policy API

```python
from hydra.authorization import (
    LEGACY,
    UNSAFE_DISABLE_AUTHORIZATION_CHECKS,
    AuthorizationPolicy,
    replace,
)

policy = AuthorizationPolicy(
    allowed_search_path_entries=["pkg://my_app.extra_conf", "file:///opt/shared/conf"],
    allowed_plugins=["my_launcher"],
    execution_whitelist=["my_app.models.*"],
    allowed_env_vars=["OMP_NUM_THREADS"],
    allowed_commands=["module load cuda"],
    allowed_output_dirs=["/data/runs"],
)
```

Each field accepts:

- `None` (the default): inherit the value from the surrounding policy.
- A list of grants. Lists add to the inherited grants. A list also turns on
  checks for a category that is `LEGACY`. `[]` adds nothing; it does not clear
  inherited grants. A list does not turn checks back on when the surrounding
  policy is `UNSAFE_DISABLE_AUTHORIZATION_CHECKS`; use `replace()` for that.
- `replace([...])`: replace the inherited value for that category only, including
  `LEGACY` and the unsafe value. `replace([])` leaves no grants. Hydra still
  permits what needs no grant: its own plugins, the
  [declared config sources](#config-sources) and its
  [built-in logging components](execution_whitelist.md).
- `LEGACY`: keep the pre-authorization behavior (Hydra 1.4 only).
- `UNSAFE_DISABLE_AUTHORIZATION_CHECKS`: disable the checks of that category
  only. Use it only for trusted configs.

`legacy_plugin_discovery` controls the deprecated scan of the `hydra_plugins`
namespace. `None` scans only when `allowed_plugins` is
`LEGACY`. `False` never scans.
`True` requires `allowed_plugins` to be `LEGACY` or the unsafe value.

`authorize_from_overrides` decides what the [command line](#command-line) can permit.

A policy is a context manager. Policies nest; leaving a policy restores the
previous one.

```python
with AuthorizationPolicy(allowed_plugins=["my_launcher"]):
    ...
```

### All categories at once

- `AuthorizationPolicy.strict()` turns on every check of the installed release.
  A request without permission is an error. In Hydra 1.4 this equals the defaults
  of Hydra 1.5. It keeps the default permissions, and you can add your own around
  or inside it. To allow nothing, pass `replace([])` for each category. Like any
  list, it does not turn on a category that a surrounding policy disabled with the
  unsafe value.
- `AuthorizationPolicy.unsafe_disable_all_checks()` turns off every check, and also
  loads plugins that have no entry point. A config can then run code. Hydra warns
  about this once per run.

```python
with AuthorizationPolicy.strict():
    main()
```

### See the active policy

`--info authorization` prints each category, whether Hydra checks it, and where
each permission comes from. It reads no config and loads no plugin:

```text
$ python my_app.py --authorize-plugin my_launcher --info authorization
allowed_search_path_entries: warns only
allowed_plugins: checked
  hydra_plugins.hydra_joblib_launcher.joblib_launcher:JoblibLauncher (default)
  my_launcher (command line)
execution_whitelist: warns only
allowed_env_vars: warns only
allowed_commands: warns only
allowed_output_dirs: warns only
legacy_plugin_discovery: not set
authorize_from_overrides: not set
```

## Messages

When a config asks for something that has no permission, the message lists what it
asked for and links to the section about that category. Read there what the
permission means before you give it. If the application is not yours, ask its author.

```text
Hydra authorization: config sources that need permission:
  'pkg://shared_configs'
This is not allowed. See https://hydra.cc/docs/advanced/authorization/#config-sources
```

## Where to pass a policy

`@hydra.main()`, every initializer and `compose()` accept a keyword-only
`authorization` argument:

```python
@hydra.main(
    config_path="conf",
    config_name="config",
    authorization=AuthorizationPolicy(allowed_search_path_entries=[]),
)
def app(cfg): ...
```

- `@hydra.main(authorization=...)` applies to the whole invocation, including
  multirun jobs and logging, in the thread that runs it. Do not also
  pass the older `execution_whitelist` argument; put the whitelist in the policy
  instead.
- Calling the decorated function with a config, `app(cfg)`, runs the task directly
  and does not start an invocation. The policy then applies to that call.
- `initialize(authorization=...)` applies to the initialization session. A
  global `initialize()` keeps the policy until `GlobalHydra.instance().clear()`.
- `compose()` runs with the policy of the initialized session, in every thread.
  `compose(authorization=...)` applies to that call only, on top of the session
  policy and any surrounding policy.

:::warning

An initialization session captures the whole policy that is active when it
starts, not only its own `authorization` argument. If you call `initialize()`
as a function inside a `with AuthorizationPolicy(...)` or
`with execution_whitelist(...)` block, the captured policy stays active after
the block ends, until `GlobalHydra.instance().clear()`. This includes unsafe
values. Use `with initialize(...)` to limit the session.

:::

## Threads and jobs

A policy is active only in the thread that entered it, and only until it ends. A new
thread starts with the defaults of the installed Hydra: in Hydra 1.4 it only warns, also
when the application uses `strict()`. Copy the policy into the thread yourself:

```python
from contextvars import copy_context
from threading import Thread

Thread(target=copy_context().run, args=(work,)).start()
```

Use one copy for each thread. `asyncio` tasks and `asyncio.to_thread()` copy it without
your help. You can also enter a policy inside the thread:

```python
def work():
    with AuthorizationPolicy.strict():
        ...
```

When `@hydra.main()` or an initialization session ends, its policy ends everywhere, also
in the copies. A `with policy:` block that a thread copied stays active in that thread.

A job of a launcher always runs with exactly the policy of the run that started it, also in
another process or on another machine. Nothing in the config of the job can add a
permission. A thread that the job starts needs a copy, like any other thread. Code that
starts its own processes must enter a policy in them.

## Config sources

Hydra always permits the sources that trusted code or the command line declares:

- the `config_path` and `config_search_path` of `@hydra.main()` or an
  initializer, and the source of `initialize_config_dir()` or
  `initialize_config_module()`;
- `--config-dir` and `--config-path` on the command line;
- entries that a `SearchPathPlugin` adds, when the plugin policy permits that
  plugin.

`hydra.searchpath` only requests a source, in a config file and in an override. Under a
checked policy, Hydra refuses a requested source unless `allowed_search_path_entries`
grants it:

```python
policy = AuthorizationPolicy(
    allowed_search_path_entries=["pkg://shared_configs", "file:///opt/team/conf"]
)
```

Each entry is a full URI and names one exact location: an absolute `file://` directory,
a `pkg://` package, a `structured://` module, or `caller://conf` for a directory next to
the Python file that creates the policy. A path without a scheme is an error. A folder
that a [link](search_path.md#links-in-config-folders) in a config folder points to needs
its own entry before a config can use it as a source.

Hydra checks all sources before it reads or imports anything from them, and one message
lists all that it refuses.

Evaluate a source before you grant it. Do not copy every source that an
untrusted config requests into your policy. A `pkg://` source imports its
package, including the package's parent packages, and runs their normal Python
initialization.

### Additional initial sources

`@hydra.main()` and `initialize()` accept `config_search_path`, an ordered list
of sources searched after `config_path`; the first match wins, except between
`structured://` sources as described below:

```python
@hydra.main(
    config_path="conf",
    config_name="config",
    config_search_path=["caller://shared_conf", "pkg://my_framework.conf"],
)
def app(cfg): ...
```

Entries are absolute `file://` directories, `pkg://` packages,
`structured://module` modules that register configs, or `caller://` paths
relative to the declaring file or caller. All `structured://` sources read the
same `ConfigStore`. If several modules register the same name, the last
registration wins, whatever the source order.

## Command line

`authorize_from_overrides` in the policy decides what a person who runs the command, or
who passes overrides to `compose()`, can permit:

| Value | `hydra.searchpath=[...]` override | `--config-dir`, `--config-path` | Typed `hydra.run.dir`, `hydra.sweep.dir` | `--authorize-plugin`, `--authorize-output-dir` |
| --- | --- | --- | --- | --- |
| not set | asks | permit | permit | permit |
| `True` | permits what it names | permit | permit | permit |
| `False` | asks | ask | ask | are errors |

- Use `True` when the caller of the application chooses the config sources, and you trust
  every caller. It also applies to `compose()` calls inside the application.
- Use `False` when the arguments can come from someone else, for example from a web form.
  Hydra then refuses a source that the command line asks for and the policy does not
  list, also in Hydra 1.4 when the policy has no list of sources.

With `True`, only text that was typed on the command line or passed to `compose()` permits
a source, and only for that run or call. An override that contains `${`, an override
alias, a sweeper and a saved run never do.

```python
@hydra.main(
    config_path="conf",
    config_name="config",
    authorization=AuthorizationPolicy(authorize_from_overrides=True),
)
def app(cfg): ...
```

## Plugins

### Official plugins

These plugins of the Hydra project need no permission:

| Plugin | Package | From version |
| --- | --- | --- |
| [`colorlog`](../plugins/colorlog.md) | `hydra-colorlog` | 1.4.0rc5 |
| [`joblib`](../plugins/joblib_launcher.md) | `hydra-joblib-launcher` | 1.4.0rc5 |
| [`nevergrad`](../plugins/nevergrad_sweeper.md) | `hydra-nevergrad-sweeper` | 1.4.0rc5 |
| [`submitit_local`, `submitit_slurm`](../plugins/submitit_launcher.md) | `hydra-submitit-launcher` | 1.4.0rc5 |
| [`optuna`](../plugins/optuna_sweeper.md) | `hydra-optuna-sweeper` | 1.4.0rc5 |
| [`ax`](../plugins/ax_sweeper.md) | `hydra-ax-sweeper` | 1.4.0rc5 |
| [`rq`](../plugins/rq_launcher.md) | `hydra-rq-launcher` | 1.4.0rc5 |

Their settings cannot make them run code without a permission. The RQ launcher does not
start jobs while any category is checked. The Ray launchers are not in this list. Hydra
checks the package, its version and the
class in the installed metadata before it imports the plugin. An older release needs an
upgrade, or a permission like any other plugin. `replace([])` allows none of them. If
one of them is installed but broken, Hydra warns and continues without it.

Hydra trusts what the metadata says. This does not protect you from a harmful package
that you install.

### Other plugins

Select a plugin by its installed entry-point name or by `module:attribute`. A list adds to
the official plugins:

```python
AuthorizationPolicy(allowed_plugins=["my_launcher", "my_pkg.plugins:MySweeper"])
```

On the command line, `--authorize-plugin` adds selections. Repeat it or pass a
comma-separated list:

```shell
python my_app.py --authorize-plugin my_launcher --authorize-plugin a,b -m ...
```

Under a checked plugin policy, Hydra imports only the selected plugins, and only
after it checks them. In Hydra 1.4 the default is `LEGACY`, which loads every
installed plugin. Restricting only config sources or execution does not restrict
plugins; also pass `allowed_plugins=[]` or the plugins you need. If a surrounding policy
may be unsafe, pass `allowed_plugins=replace([...])`.
Plugins registered with `Plugins.instance().register()` from trusted code are
permitted within the active policy, until the session or `@hydra.main()`
invocation that registered them ends. A `compose()` call can use or narrow the
plugins of its initialization session. It cannot select plugins that the
session did not discover; initialize Hydra with that policy instead.

## Environment variables

[`hydra.job.env_set`](../configure_hydra/job.md#hydrajobenv_set) sets environment
variables for a job. Some variables change which code runs, for example `PATH`,
`PYTHONPATH` and `LD_PRELOAD`. List the exact names that a config may set:

```python
AuthorizationPolicy(allowed_env_vars=["OMP_NUM_THREADS", "RANK"])
```

Hydra checks the names and not the values, whoever wrote them, also in an override. There
are no wildcards. Hydra checks all names of all jobs before the first job starts, and
again in the job before it sets any of them. A sweeper that decides the next jobs from
earlier results checks each batch. A variable that already has the value needs no
permission, so `hydra.job.env_copy` needs none.

This list does not control which variables a config can read with `oc.env`.

## Commands

Some plugins run a command that a config supplies, for example the `setup` lines of the
[Submitit launcher](../plugins/submitit_launcher.md#commands). List each command that you
accept:

```python
AuthorizationPolicy(
    allowed_commands=["module load cuda", ["singularity", "exec", "my image", "python"]]
)
```

Hydra compares the complete text. There are no wildcards. A list of arguments is the same
permission as its shell text, which `shlex.join()` gives. A command can start any other
program, so read it before you allow it.

A plugin must ask for this check. Hydra does not find commands in a plugin that does not.
[Commands from a config](plugins/develop.md#commands-from-a-config) explains it to plugin
authors.

## Output folders

A config chooses where Hydra writes: the job folder, the sweep folder, the files in
`.hydra`, and log files. It could overwrite a file that another program runs. Hydra and
its official plugins write only in folders that have a permission, and in everything
beneath them. The default permissions are `outputs` and `multirun` in the working
directory where the application starts.

```python
AuthorizationPolicy(allowed_output_dirs=["/data/runs", "results", "caller://out"])
```

An entry is an absolute path, a `file://` URI, a path relative to the working directory
where the policy is created, or `caller://` for a folder next to the Python file. There
are no wildcards.

A person who runs the application can also permit a folder:

```shell
python my_app.py hydra.run.dir=/data/runs/first
python my_app.py --authorize-output-dir /data/runs
```

A typed `hydra.run.dir` or `hydra.sweep.dir` permits the folder that it names, when the
text has no `${`. You can repeat `--authorize-output-dir`. The folder `/` permits every
location, on Windows of one drive.

- Hydra checks the final location, after it resolves `..` and links, just before it
  creates or changes the file or folder.
- A relative folder does not count when a link in it leads outside the working directory.
  This includes `outputs`, `multirun` and a typed folder. Use an absolute path or
  `--authorize-output-dir` for such a folder.
- Do not permit a folder that Python or another program reads as input, for example the
  folder of your application. A config could then change your code.
- Some plugins give a folder to a library. Hydra checks this folder, and not what the
  library creates in it.
- The code of your application can write anywhere. Use
  [`authorize_output_path()`](plugins/develop.md#output-files) to apply the same check.

### Log files

A log handler writes only to files in a permitted folder, also a handler that
`execution_whitelist` permits. The handler `logging.FileHandler` of Python writes only
files that end in `.log` or `.txt`. The formatter of a handler must be a
`logging.Formatter`.

Hydra checks the setting `filename` before it creates the handler, and the file of every
`logging.FileHandler` or subclass after that. A rotated log file stays in the same folder.
Hydra cannot check these cases:

- a handler that builds its path in its own code: Hydra closes it after it opened the
  file;
- a handler that is no `logging.FileHandler` and has no setting `filename`.

## Launchers and workers

Launchers that run jobs in other processes install the caller's policy in each
worker. Under any non-`LEGACY` category, including an execution whitelist alone,
or with `legacy_plugin_discovery=False` or `authorize_from_overrides=False`, Hydra
refuses a launcher that does not support this before it starts any job. The Basic, Joblib and Submitit launchers
support it. See
[Launcher worker authorization](plugins/develop.md#launcher-worker-authorization).

## Hydra 1.4 and 1.5

In Hydra 1.4 every category defaults to `LEGACY`, which keeps the old
behavior. When `LEGACY` allows a config source or a plugin that a checked policy
would refuse, Hydra emits an `AuthorizationLegacyWarning` (a `FutureWarning`),
once for each request in an invocation or worker. The execution category warns at
each call. A list turns on the checks of its category now, and `strict()` those of
all categories.

In Hydra 1.5 every category defaults to its default permissions, and `LEGACY` is
rejected. Plugins have the [official plugins](#official-plugins) as default permission, and
output folders have `outputs` and `multirun`. The other categories have none.
The unsafe value remains available in every category.

## Execution

The `execution_whitelist` field is the same policy that the
[execution whitelist](execution_whitelist.md) documents. The
`hydra.utils.execution_whitelist()` context and the `execution_whitelist`
argument of `@hydra.main()` keep working.
