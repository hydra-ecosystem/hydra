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

## Legacy namespace discovery

If you create a Plugin and want it to be discovered automatically by Hydra, keep the following things in mind:
- Namespace-discovered plugins can be either standalone packages or part of an
  existing package. They must be in the top-level `hydra_plugins` namespace.
- Do __NOT__ place an `__init__.py` file in `hydra_plugins` (doing so may break other installed Hydra plugins).
  
The plugin discovery process runs whenever Hydra starts. During plugin discovery, Hydra scans for plugins in all the submodules of `hydra_plugins`. Hydra will import each module and look for plugins defined in that module.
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

### Permission to load a plugin

An application must [allow your plugin](../authorization.md#other-plugins). In Hydra 1.4
it warns by default when the permission is missing, and Hydra 1.5 does not load the
plugin. Tell your users the entry-point name, and what your plugin does with text from a
config. A plugin that turns config text into code or commands gives this power to
everyone who can write the config.

### Commands from a config

When your plugin runs a command, or puts text into a command, and this text comes from a
config, check it first:

```python
from hydra.authorization import authorize_command

def launch(self, job_overrides, initial_job_idx):
    for command in self.setup:
        authorize_command(command)
    ...
```

- It returns when the application allows the command, warns in Hydra 1.4 when nothing is
  checked, and raises an error otherwise. It does not run or change the command.
- Call it just before you use the command, with the text that you really use.
- Text means a command for an `sh` shell. Pass a list of arguments when you do not use a
  shell. For another shell, pass the complete list, for example `["cmd", "/c", "dir"]`.
- Text that is only data in a fixed command needs no permission, but it must stay data.
  Quote it, and refuse line breaks and a leading `-` where they have a meaning.

### Output files

When your plugin creates or changes a file or folder that a config names, check it just
before, and write to the path that you get back:

```python
from pathlib import Path

from hydra.authorization import authorize_output_path

folder = Path(authorize_output_path(config.hydra.sweep.dir))
folder.mkdir(parents=True, exist_ok=True)
```

It resolves links, and warns or raises like the other checks. Check a folder also when you
give it to a library.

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

The policy applies to the job. Threads that the job starts need
[a copy of it](../authorization.md#threads-and-jobs). The context restores the
worker's previous policy and Hydra state when the job ends, also when it fails.
A reused worker therefore starts each job clean.
`Singleton.set_state()` refuses a restricted state when the context is not
active.

Hydra refuses a launcher that does not set the flag before it dispatches any
job. This happens when any authorization category is not `LEGACY`, or when
`legacy_plugin_discovery=False`. Launchers without support keep working only
when every category is `LEGACY` and namespace plugin discovery is allowed. The
flag is a statement by the launcher's own code. Installing or authorizing a
launcher does not set it.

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
- Run the included example app and make sure that the plugin is discovered:
```shell
$ python example/my_app.py --info plugins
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
