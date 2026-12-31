---
id: authorization
title: Authorization
sidebar_label: Authorization
---

Hydra configs can ask Hydra to read more config sources, load plugins and call
Python targets. Authorization decides which of these requests Hydra honors. A
config file, an interpolated value or an environment value can only request
something. Permission comes from trusted Python code. By default, the command-line
flags `--config-dir`, `--config-path` and `--authorize-plugin` also give permission
for what they name.

Hydra cannot tell who chose the command-line arguments. If other people can choose
them, set [`authorize_from_overrides=False`](#command-line-and-overrides). The command
line cannot extend the execution whitelist.

Authorization has three independent categories:

| Category | Controls | Policy field |
| --- | --- | --- |
| Config sources | Directories and packages that config can add to the search path | `allowed_search_path_entries` |
| Plugins | Installed plugins Hydra may import and use | `allowed_plugins` |
| Execution | Python targets that `instantiate()` and logging configuration may call | `execution_whitelist` |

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
    allowed_plugins=["my_app.plugins:MyLauncher"],
    execution_whitelist=["my_app.models.*"],
)
```

Each field accepts:

- `None` (the default): inherit the value from the surrounding policy.
- A list of grants. Lists add to the inherited grants. A list also turns on
  checks for a category that is `LEGACY`, and then adds to the default grants of
  the category. `[]` adds nothing; it does not clear inherited grants. A mapping
  is an error. A list does not turn checks back on when the surrounding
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
namespace. `None` inherits; without an inherited value, Hydra scans only when
`allowed_plugins` is `LEGACY`. `False` never scans. `True` scans only while
`allowed_plugins` is `LEGACY` or the unsafe value. `True` together with a list in
one policy is an error.

`authorize_from_overrides` decides what the command line and `compose()` overrides may
authorize. See [Command line and overrides](#command-line-and-overrides).

A policy is a context manager. Policies nest. Leaving a policy removes only that
policy, also when policies that were entered after it are still active. Leaving a
policy that is not active in the current context is a `RuntimeError`.

```python
with AuthorizationPolicy(allowed_plugins=["my_app.plugins:MyLauncher"]):
    ...
```

`AuthorizationPolicy` cannot be subclassed.

### Turn on every check

`AuthorizationPolicy.strict()` turns on every check of the running Hydra release. A
request that is not allowed is then an error instead of a warning:

```python
@hydra.main(
    config_path="conf",
    config_name="config",
    authorization=AuthorizationPolicy.strict(),
)
def app(cfg): ...
```

Strict does not mean that nothing is allowed. Hydra's official plugins stay allowed.
Callers can add grants, because lists combine. An unsafe value of a surrounding
policy stays in effect. For the full lockdown, pass `replace([])` in every field.

### Turn off every check

`AuthorizationPolicy.unsafe_disable_all_checks()` passes the unsafe value in every
category and allows the namespace scan. A config can then run any code as the user
who runs the application. Hydra warns once for each `@hydra.main()` invocation or
initialization, and jobs in workers do not repeat the warning. Outside one, each `with`
block can warn:

```text
Hydra's authorization checks are off. Configs can run any code. Use this only with configs you trust.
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
  multirun jobs, logging and [threads](#threads-and-async-code). Do not also
  pass the older `execution_whitelist` argument; put the whitelist in the policy
  instead.
- Calling the decorated function with a config, `app(cfg)`, runs the task directly
  and does not start an invocation. The policy then applies only to the calling
  thread. [Enter the policy again](execution_whitelist/scopes.md#async-tasks-and-application-created-threads)
  in each thread that needs it.
- `initialize(authorization=...)` applies to the initialization session, in every
  thread. A global `initialize()` keeps the policy until
  `GlobalHydra.instance().clear()`. `Singleton.set_state()` and
  `GlobalHydra.set_instance()` do not end the session.
- `compose(authorization=...)` applies to that call only, on top of the session
  policy and any surrounding policy.

:::warning

An initialization session captures the whole policy that is active when it
starts, not only its own `authorization` argument. If you call `initialize()`
as a function inside a `with AuthorizationPolicy(...)` or
`with execution_whitelist(...)` block, the captured policy stays active after
the block ends, until `GlobalHydra.instance().clear()`. This includes unsafe
values. Use `with initialize(...)` to limit the session.

:::

### Threads and async code

An invocation of `@hydra.main()`, an initialization session and a launcher job each
open a session. The policy of the newest open session applies in every thread of the
process, also in threads that existed before. A thread that outlives the session gets
the default policy. A launcher job cannot start while another thread has an open
session.

A `with AuthorizationPolicy(...)` block applies only to the context that entered it.
Hydra combines it with the session as follows:

- In the context that opened the session, the normal rules apply. An additive list does
  not turn checks on when the session is unsafe.
- In another thread, a list combines with the grants of the session. When the session
  does not check a category, the policies of that thread decide the category alone. An
  additive list then turns checks on, also when the session is unsafe. A session that
  another thread opened therefore cannot turn off a check that this thread turned on.
  It also cannot turn a setting such as `authorize_from_overrides` on when this thread
  set it to `False`.
- A session created inside `asyncio.run()` counts as opened by another thread for the
  code outside it.

Use `replace([...])` when a thread must not use the grants of the session. Plugin
classes that trusted code passed to `Plugins.register()` in the session stay allowed.

## Config sources

Trusted Python code selects and authorizes a source in one step with:

- the `config_path` and `config_search_path` of `@hydra.main()` or an
  initializer, and the source of `initialize_config_dir()` or
  `initialize_config_module()`;
- entries that a `SearchPathPlugin` adds, when the plugin policy permits that
  plugin.

By default, `--config-dir` and `--config-path` do the same on the command line.
`--config-path` also accepts `pkg://`, which imports the package.

Everything else only requests a source. This includes a `hydra.searchpath` list in a
config and a `hydra.searchpath` override. Under a checked policy, Hydra refuses a
requested source unless `allowed_search_path_entries` grants it, an override authorizes
it with `authorize_from_overrides=True`, or the search path already contains the same
source from one of the selections above:

```python
policy = AuthorizationPolicy(
    allowed_search_path_entries=["pkg://shared_configs", "file:///opt/team/conf"]
)
```

A grant names one exact location in one of these forms:

| Form | Meaning |
| --- | --- |
| `file:///absolute/folder` | A folder. The path is absolute. On Windows, write `file:///C:/folder`. |
| `caller://relative/folder` | A folder relative to the file that creates the policy. |
| `pkg://package` | A Python package. |
| `structured://module` | A Python module that registers configs. |
| `scheme://...` | A source of a custom `ConfigSource` plugin. |

There are no wildcards. A path without a scheme and a relative `file://` path are
errors, because the current directory can change. Hydra resolves `caller://` when it
creates the policy. If the code that creates the policy is not in a file, for example in
an interactive Python session, `caller://` is an error. A config cannot use `caller://`.

A `hydra.searchpath` entry may be relative to the current directory. Hydra resolves it
before it compares it with the grants.

Hydra checks every source of a search path before it reads or imports any of them. One
message lists all sources that are not authorized, with the policy line to add. A grant
for a folder also covers what the
[links in that folder](search_path.md#links-in-config-folders) lead to, but it does
not let a config select the target of a link as a source.

Evaluate a source before you grant it. Do not copy every source that an
untrusted config requests into your policy. A `pkg://` source imports its
package, including the package's parent packages, and runs their normal Python
initialization.

### Command line and overrides

`authorize_from_overrides` applies to `@hydra.main()` and to `compose()`:

| | `None` (default) | `True` | `False` |
| --- | --- | --- | --- |
| `hydra.searchpath=[...]` override | Requests a source | Authorizes the source | Requests a source |
| `--config-dir`, `--config-path` | Authorize the source | Authorize the source | Request a source |
| `--authorize-plugin` | Authorizes the plugin | Authorizes the plugin | Always an error |

A requested source needs a grant from Python. In Hydra 1.4, when
`allowed_search_path_entries` is `LEGACY`, Hydra allows a requested source and warns. With
`False`, a source from the command line or from an override then needs a grant too. `False` does not
change a category that is `UNSAFE_DISABLE_AUTHORIZATION_CHECKS`.

With `True`, an override authorizes a source only when its text comes from the command
line or from the `overrides` argument of `compose()`. These never authorize a source:

- overrides from a sweeper, from `hydra.overrides` or from a saved run. A rerun needs
  the grants of the current invocation. Hydra cannot see that an application passes
  saved text to `compose()`;
- an override that uses an [override alias](override_aliases.md) of the config;
- an override whose text contains `${`.

Multirun jobs use the sources that the overrides of their invocation authorized.

A policy inherits this setting from the surrounding policy, and an inner policy can change
it. A value that you pass to `@hydra.main()` therefore also applies to `compose()` calls
inside the application.

Set `False` when the application receives arguments from other people. Examples are a
service that adds a visitor's text to the command, and a function that starts the
application with arguments from a config:

```python
@hydra.main(
    config_path="conf",
    config_name="config",
    authorization=AuthorizationPolicy(
        allowed_search_path_entries=["file:///opt/team/conf"],
        authorize_from_overrides=False,
    ),
)
def app(cfg): ...
```

### Add sources to a framework

A framework can own `@hydra.main()`. A user can still add a config folder without a change
to the framework, a package or an `__init__.py`:

```shell
framework_app --config-dir ./my_configs model=mine
```

Python code that calls the framework can wrap the call in its own policy. Its lists add
to the lists of the framework:

```python
from my_framework import framework_app

with AuthorizationPolicy(allowed_search_path_entries=["caller://my_configs"]):
    framework_app()
```

A framework that must decide alone uses `replace([...])` and
`authorize_from_overrides=False`.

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
relative to the declaring file or caller. `caller://` needs a calling file or module.
In an interactive session, use an absolute `file://` path. All `structured://` sources read the
same `ConfigStore`. If several modules register the same name, the last
registration wins, whatever the source order.

## Plugins

Under a checked plugin policy, Hydra imports only the plugins that the policy selects.
It decides this from the metadata of the installed packages, before it imports any of
them. [Hydra's own plugins](#official-plugins) need no grant. Select other plugins by
their `module:Class`, or by the name of their installed entry point:

```python
AuthorizationPolicy(allowed_plugins=["my_pkg.plugins:MyLauncher", "my_sweeper"])
```

Prefer `module:Class`. It names one class. A short name selects the class of whichever
installed package registers that name. A name that several classes share is an error,
and a name that contains `:` cannot be selected.

On the command line, `--authorize-plugin` adds selections, unless the application sets
`authorize_from_overrides=False`. Repeat it or pass a comma-separated list:

```shell
python my_app.py --authorize-plugin my_pkg.plugins:MyLauncher --authorize-plugin a,b -m ...
```

A selector that does not work is an error. The message suggests a close match and lists
the names of the installed plugins.

In Hydra 1.4 the default is `LEGACY`, which loads every installed plugin. Restricting
only config sources or execution does not restrict plugins; also pass
`allowed_plugins=[]` or the plugins you need. If a surrounding policy may be unsafe, pass
`allowed_plugins=replace([...])`.

Plugins registered with `Plugins.instance().register()` from trusted code are
permitted within the active policy, until the session or `@hydra.main()`
invocation that registered them ends. A `compose()` call can use or narrow the
plugins of its initialization session. It cannot select plugins that the
session did not discover; initialize Hydra with that policy instead.

Under a checked plugin policy, Hydra ignores a class that a plugin module registers
while Hydra imports it, and warns. Such a class needs its own entry point and grant.

A config chooses among the permitted plugins with `hydra/launcher` and `hydra/sweeper`.
Hydra refuses a plugin class of another type before it creates an object of that class.

Code that runs because Hydra loads configuration cannot make grants. Examples are the
initializer of a `pkg://` or `structured://` source, a dataclass default factory and a
resolver that Hydra calls while it composes. In such code, Hydra refuses
`Plugins.instance().register()`, refuses to enter or leave a policy or an
`execution_whitelist()` context. Such code can call `compose()`, but not for a config or
override that adds config sources, for example with `hydra.searchpath`. When every
category is `LEGACY`, it only warns. This check catches mistakes. It is not a security
boundary: a thread that the code starts, or code that runs later, is not covered.

### Official plugins

A checked plugin policy permits these plugins without a grant. They are maintained in
the Hydra repository:

| Package | Plugin classes |
| --- | --- |
| `hydra-ax-sweeper` | `AxSweeper` |
| `hydra-colorlog` | `HydraColorlogSearchPathPlugin` |
| `hydra-joblib-launcher` | `JoblibLauncher` |
| `hydra-nevergrad-sweeper` | `NevergradSweeper` |
| `hydra-optuna-sweeper` | `OptunaSweeper` |
| `hydra-rq-launcher` | `RQLauncher` |
| `hydra-submitit-launcher` | `LocalLauncher`, `SlurmLauncher` |

The Ray launchers need a grant. A plugin that is not installed is skipped. The RQ
launcher is permitted, but it cannot [launch jobs](#launchers-and-workers) under a
checked policy yet.

Hydra permits an official plugin only when all of these match the installed metadata:

- the package declares exactly this class as a `hydra.plugins` entry point;
- the package has the name in the table;
- the version of the package is at least the minimum that this Hydra release sets for the
  plugin. The minimum is 1.4.0rc4 for every plugin. Hydra raises it when a plugin gets a
  security fix;
- no other installed package declares the same class.

An older release needs an upgrade or an explicit grant. The message names the installed
version, the minimum and the upgrade command:

```shell
pip install -U "hydra-joblib-launcher>=1.4.0rc4"
```

The check of names and versions catches old releases. It does not protect you from a
malicious installed package: a package can claim any name and version, and code of an
installed package can run without Hydra. Install only packages that you trust.

`allowed_plugins=[...]` adds to the official plugins. `replace([...])` permits only the
plugins in its list, and `replace([])` permits no installed plugin.

## Launchers and workers

Launchers that run jobs in other processes install the caller's policy in each
worker. Under a checked plugin policy, a worker uses the plugins that the caller found
and does not search again. Under any non-`LEGACY` category, including an execution
whitelist alone, or with `legacy_plugin_discovery=False` or
`authorize_from_overrides=False`, Hydra refuses a launcher that does not support this before it starts any job. The Basic, Joblib and Submitit launchers
support it. See
[Launcher worker authorization](plugins/develop.md#launcher-worker-authorization).

## Hydra 1.4 and 1.5

In Hydra 1.4 every category defaults to `LEGACY`, which keeps the old
behavior. When `LEGACY` allows a config source or a plugin that `[]`
would refuse, Hydra emits one `AuthorizationLegacyWarning` (a `FutureWarning`)
per category in each invocation. The warning for config sources lists every source of
the search path that needs a grant. A later `compose()` call that asks for another source
warns again. The warning for plugins names the plugins that need
a grant or an upgrade. Multirun jobs do not repeat a warning, and shell completion prints
none. The execution category keeps its
existing [execution whitelist](execution_whitelist.md) warnings. Add explicit
grants to opt into checks now.

In Hydra 1.5 every category defaults to its default grants, as if you had passed `[]`
in Hydra 1.4, and `LEGACY` is rejected.
The unsafe value remains available in every category.

## Execution

The `execution_whitelist` field is the same policy that the
[execution whitelist](execution_whitelist.md) documents. The
`hydra.utils.execution_whitelist()` context and the `execution_whitelist`
argument of `@hydra.main()` keep working.

A config can never select the functions that control Hydra, also under `LEGACY` and
with an exact grant, unless the policy sets `execution_whitelist` to
`UNSAFE_DISABLE_AUTHORIZATION_CHECKS`. See
[Hydra's own controls](execution_whitelist/restricted_targets.md#hydras-own-controls).

## Show the active policy

`--info authorization` shows each policy field, its state, its grants and where each
grant comes from: the defaults, a policy or the command line. It does not compose the
config, so it also works when a config requests a source that Hydra refuses:

```text
$ python my_app.py --info authorization --config-dir /opt/team/conf

Authorization
*************
allowed_search_path_entries: checked (a request without a grant is an error)
    'pkg://shared_configs' (policy)
    'file:///opt/team/conf' (command line)
allowed_plugins: LEGACY (a request without a grant only warns)
execution_whitelist: LEGACY (a request without a grant only warns)
legacy_plugin_discovery: None (not set)
authorize_from_overrides: None (not set)
```

The sources that Python code selects, such as `config_path`, are not grants. Use
`--info searchpath` to see them.

## What authorization does not cover

- It is not a sandbox. A config can read environment variables. It also supplies the
  values that the application uses, including any path that the application writes to.
  For stronger isolation, run the application in a container.
- Plugin authorization controls what Hydra loads. It does not protect from a malicious
  installed package. If you grant a plugin by its entry-point name, you trust whichever
  installed package registers that name.
- By default, command-line flags can select sources and authorize plugins. Hydra cannot
  tell who chose the arguments. See
  [Command line and overrides](#command-line-and-overrides).
- `replace([...])` ignores the grants of surrounding policies. It does not stop Python
  code that runs inside the policy from adding its own.
- Hydra follows links in config folders. A link in a downloaded folder can make Hydra
  read a private YAML file, and its values can reach output or logs. Whoever can edit the
  target of a link can change the config. A service that accepts uploaded folders should
  reject links when it unpacks them.
- In Hydra 1.4, you turn on each category separately. A list for config sources does not
  turn on the checks for plugins or Python targets. Use
  [`AuthorizationPolicy.strict()`](#turn-on-every-check) to turn on all of them.
