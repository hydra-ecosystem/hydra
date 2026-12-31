---
id: develop
title: Plugin development
sidebar_label: Plugin development
---

:::info
If you develop plugins, please join the <a href="https://hydra-framework.zulipchat.com/#narrow/stream/233935-Hydra-plugin.20dev.20announcements">Plugin developer announcement chat channel</a>.
:::


import GithubLink from "@site/src/components/GithubLink"

Hydra plugins must be registered before they can be used. Declare an entry
point in the `hydra.plugins` group for each plugin class, or call the
`register` method on Hydra's `Plugins` singleton. Hydra 1.4 also discovers
plugins in the `hydra_plugins` namespace for compatibility, but this method is
deprecated. See the [plugin discovery migration guide](/docs/upgrades/1.3_to_1.4/plugin_discovery).

## Entry point discovery

For example, in `setup.py`:

```python
setup(
    # ...
    entry_points={
        "hydra.plugins": [
            "my_launcher = my_package.my_launcher:MyLauncher",
        ]
    },
)
```

The target must be a concrete Hydra plugin class. Its module should also
register any associated Hydra configuration when imported. Plugin classes no
longer need to live in the `hydra_plugins` namespace. Keep expensive optional
dependencies out of module-level imports.

Users select your plugin with a [plugin policy](../authorization.md#plugins) by its
entry-point name or by `module:Class`. Choose a name that no other package is likely to
use, and document the `module:Class`. A config can construct your class only by a
`_target_` that leads to the class: its `__module__` and `__qualname__` must be true.

## Legacy namespace discovery

If you create a Plugin and want it to be discovered automatically by Hydra, keep the following things in mind:
- Namespace-discovered plugins can be either standalone packages or part of an
  existing package. They must be in the top-level `hydra_plugins` namespace.
- Do __NOT__ place an `__init__.py` file in `hydra_plugins` (doing so may break other installed Hydra plugins).
  
By default in Hydra 1.4, Hydra scans all the submodules of `hydra_plugins` whenever it starts. It does not scan them when the
[plugin policy](../authorization.md#plugins) checks plugins, or when it sets `legacy_plugin_discovery=False`.
Hydra imports each scanned module and looks for plugins defined in that module.
Any module under `hydra_plugins` that is slow to import will slow down the startup of __ALL__ Hydra applications.
Plugins with expensive imports can exclude individual files from Hydra's plugin discovery process by prefixing them with `_` (but not `__`).
For example, the file `_my_plugin_lib.py` would not be imported and scanned, while `my_plugin_lib.py` would be.

## Plugin registration via the `Plugins.register` method

Plugins can be manually registered by calling the `register` method on the instance of Hydra's `Plugins` singleton class.
```python
from hydra.core.plugins import Plugins
from hydra.plugins.plugin import Plugin

class MyPlugin(Plugin):
  ...

def register_my_plugin() -> None:
    """Hydra users should call this function before invoking @hydra.main"""
    Plugins.instance().register(MyPlugin)
```

A registration lasts as long as the scope that receives it: the innermost active
`AuthorizationPolicy` block, else the current `@hydra.main()` invocation or
initialization session, else the process. Do not register a plugin in the initializer of
a config package or in a `structured://` module. Hydra refuses that when any
authorization category is checked, and warns otherwise. The check does not cover threads
that such code starts. Also do not register further classes in the module of an
entry-point plugin: under a checked plugin policy Hydra ignores them and warns.

## Launcher worker authorization

A launcher that runs jobs in other processes or on other hosts must run each
job under the caller's authorization policy. Otherwise a worker could discover
plugins or load config sources that the caller did not authorize.

To support this, a launcher must do three things:

1. Set `supports_authorization_bootstrap = True` on the launcher class.
2. Send the `HydraContext` it received in `setup()` to the worker with the job.
   Its `authorization_bootstrap` value holds the caller's policy. Keep it
   separate from the job config, and pass it unchanged.
3. In the worker, wrap each job in `authorization_worker_context()`. Enter it
   before `Singleton.set_state()`, sweep config loading and logging setup:

```python
from hydra._internal.authorization import authorization_worker_context


def execute_job(hydra_context, config, overrides, singleton_state):
    with authorization_worker_context(hydra_context.authorization_bootstrap):
        Singleton.set_state(singleton_state)
        sweep_config = hydra_context.config_loader.load_sweep_config(
            config, overrides
        )
        ...  # run_job(...) as before
```

`authorization_worker_context()` is internal to Hydra in this release and may
move. The example launcher plugin does not implement this contract yet.

The policy also applies in threads that the job starts. The context restores the
worker's previous policy and Hydra state when the job ends, also when it fails. It
closes policies and sessions that the job left open. A reused worker therefore starts
each job clean.
A process runs one job at a time. The context refuses a job while another thread
has an open Hydra session. A job can start a launcher in its own thread, but not in
a new thread. Run jobs in separate processes.
`Singleton.set_state()` and `run_job()` refuse to continue when the caller's policy
restricts something and the context is not active.

Hydra refuses a launcher that does not set the flag before it constructs the
launcher or dispatches any job. This happens when any authorization category is not
`LEGACY`, or when a setting such as `legacy_plugin_discovery` is `False`. Launchers
without support keep working only when every category is `LEGACY` and no setting is
`False`. The flag is a statement by the launcher's own code. Hydra reads it from the
class, so set it as a class attribute, not in `__init__()` or as a property. Installing
or authorizing a launcher does not set it.

Launchers that inherit the `LauncherTestSuite` tests get checks for this
contract. For a launcher that sets the flag, the tests check that jobs run
under the caller's policy without a namespace scan, and that the caller's state
is restored. For a launcher that does not set the flag, the tests check that
Hydra refuses it before dispatch. These tests read the launcher's `_target_`,
and the sweeper's when the test overrides `hydra/sweeper`, from the config
registered in Hydra's `ConfigStore`.

## Getting started

The best way to get started developing a Hydra plugin is to base your new plugin on one of the example plugins:
- Copy the subtree of the relevant <GithubLink to="examples/plugins">example plugin</GithubLink> into a standalone project.
- Edit `setup.py`, rename the plugin module, and declare its entry point.
- Install the new plugin (Run this in the plugin directory: `pip install -e .`)
- Run the included example app and make sure that Hydra finds the plugin through its
  entry point. `--authorize-plugin` turns the `hydra_plugins` namespace scan off, so the
  command fails when the entry point does not work:
```shell
$ python example/my_app.py --authorize-plugin my_launcher --info plugins
Installed Hydra Plugins
***********************
        ...
        Launcher:
        ---------
                MyLauncher
        ...
```
- Run the example application to see that that your plugin is doing something.
- *[Optional]* Embed the plugin in your existing application or library. An
  entry-point plugin can use any importable package name.
- Hack on your plugin, Ensure that the recommended tests and any tests you want to add are passing.

For a `SearchPathPlugin` that provides organization-specific Hydra defaults,
see [Environment-specific overrides](../../patterns/environment_specific_overrides.md).
