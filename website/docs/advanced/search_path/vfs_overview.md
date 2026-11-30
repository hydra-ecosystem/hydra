---
id: vfs_overview
title: Config Loading as a Virtual Filesystem
---

Hydra's documentation introduces config groups, the search path, packages, ConfigStore, and plugins in
separate pages. This page ties them together with a single mental model: **config loading behaves like a
virtual filesystem (VFS)**.

The VFS is an explanatory metaphor, not a promise of general filesystem operations. A path such as
`/data_loader_config` addresses Hydra's config namespace, not the operating system's root directory, and
not every config has a filesystem path at all.

## The namespace and its paths

Configs live in a single logical namespace. A config group is a directory-like prefix in that namespace,
and a config name is a leaf. The Defaults List addresses configs by paths in this namespace:

```yaml title="config.yaml"
defaults:
  - data_loader_config: imagenet   # absolute path in the config namespace
  - /optimizer@model.optimizer: adam  # absolute path, placed in a package
```

Paths can be absolute (leading `/`) or relative. A relative path is resolved against the package of the
config that declares it; see [The Defaults List](../defaults_list.md) for the resolution rules.

## Source roots and the search path

The Config Search Path is an **ordered list of source roots**. Each root is exposed by a `ConfigSource`
backend identified by a scheme:

| Scheme | Backend | Root meaning |
| --- | --- | --- |
| `file://` | filesystem source | a directory on disk |
| `pkg://` | package source | an importable Python package |
| `structured://` | `StructuredConfigSource` | the in-memory `ConfigStore` registry |

When Hydra resolves a config path, it searches the roots **in order and the first match wins**. Matching
configs from later roots do **not** get merged into the first one. A config group can still have options
contributed by several roots, because each option is a distinct path within the group.

Sources exposed by `structured://` are backed by `ConfigStore`: `StructuredConfigSource.load_config()`
delegates directly to `ConfigStore.instance().load(...)`. Registering a config under a group and name with
`ConfigStore.store()` therefore makes it selectable through the same Defaults List and override mechanisms
as a YAML file on disk. Structured configs can supply either input configs or schemas; `ConfigStore` is
not limited to schemas.

You can inspect the effective roots at runtime:

```bash
$ python my_app.py --info searchpath
```

See [Config Search Path](../search_path.md) for how the initial roots are chosen by the entry
point, and [hydra.searchpath](hydra_searchpath.md) for adding roots explicitly.

## Composition and packages: finding versus placing

Two separate decisions are easy to conflate:

1. **Finding an input config** — the Defaults List selects an ordered list of input configs by their
   namespace paths, and the search path resolves each path to a source.
2. **Placing its contents** — a package determines where the selected config lands in the composed output
   config, using the `@` syntax (for example `@model.optimizer`).

A config can be found in a `file://` root and still be placed anywhere in the output via its package. See
[The Defaults List](../defaults_list.md) and [Packages](../overriding_packages.md) for the exact semantics.

## Plugins: backends versus root modifiers

The VFS is extensible in two distinct ways:

- A **`ConfigSource` plugin** implements a new backend and exposes configs under a new scheme, letting
  other storage systems take part in loading. See [ConfigSource plugins](../plugins/develop.md).
- A **`SearchPathPlugin`** does not provide a backend. It modifies the available roots and their order —
  for example by prepending a root so its configs take precedence. This is different from
  `hydra.searchpath`, which adds roots explicitly without reordering the application's initial source.

See [Plugins Overview](../plugins/intro.md) for the plugin model.

## A worked example

Suppose an application combines three kinds of roots:

```python title="my_app.py"
from dataclasses import dataclass
from hydra.core.config_store import ConfigStore
import hydra

@dataclass
class OptimizerConf:
    lr: float = 0.01
    momentum: float = 0.9

cs = ConfigStore.instance()
cs.store(group="optimizer", name="base", node=OptimizerConf)  # structured:// root

@hydra.main(version_base=None, config_path="conf", config_name="config")
def app(cfg): ...

if __name__ == "__main__":
    app()
```

```yaml title="conf/config.yaml"
defaults:
  - optimizer: base        # found via structured://, from ConfigStore
  - data_loader: imagenet  # found via file://, from conf/
  - override hydra/job_logging: custom  # found via pkg:// in a config package
```

Here `optimizer=base` is registered in memory, `data_loader=imagenet` is a YAML file on disk, and the job
logging override comes from a packaged config — yet the Defaults List addresses all three identically.
`--info searchpath` shows the roots that made this resolution possible.

## Summary

- The config namespace is a virtual filesystem; paths address configs, not OS files.
- The search path is an ordered list of `file://`, `pkg://`, and `structured://` source roots; first match wins.
- ConfigStore configs are exposed through `structured://` and behave like on-disk configs.
- The Defaults List finds input configs; packages place their contents in the output.
- `ConfigSource` plugins add backends; `SearchPathPlugin` changes roots and their order.
