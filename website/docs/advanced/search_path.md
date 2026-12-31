---
id: search_path
title: Config Search Path
---

import {ExampleGithubLink} from "@site/src/components/GithubLink"

The Config Search Path is an ordered list of sources Hydra searches for configs,
including the primary config and configs referenced by its Defaults List. It is
similar to the Python `PYTHONPATH`: the first source containing a requested config
wins.

Sources use prefixes such as `file://` and `pkg://`:

- `file://` points to a filesystem directory. A relative path is resolved from the
  current working directory; an absolute path is used as-is. Use `/` as the path
  separator on all operating systems.
- `pkg://` points to an importable Python package, using `.` between package
  names. The config package must be a regular package with an initializer,
  either `__init__.py` or a compiled extension. Include YAML configs as package
  data in the installed distribution.

A regular config package may live beneath a namespace parent, such as
`company.product_a.conf`. Give each distribution its own config package and add
it explicitly to the search path; a namespace package itself is not a supported
`pkg://` config root. For Cythonized applications, keeping the config package's
empty `__init__.py` uncompiled is the simplest packaging arrangement. Compiled
package initializers are also supported.

The application's initial config source normally precedes later additions such
as `--config-dir` and `hydra.searchpath`. These additions can supply missing
configs but cannot shadow a same-named config in an earlier source. A
`SearchPathPlugin` can explicitly change that order by prepending a source.

You can inspect the search path and the configurations loaded by Hydra via the `--info` flag:

```bash
$ python my_app.py --info searchpath
```

### Links in config folders

Hydra follows symbolic links and Windows junctions in config folders and config
packages, also when they lead outside the folder.

- A link can make Hydra read a file outside the config folder.
- Whoever can edit the target of a link can change your config.

Check the links in a folder before you use configs from someone you do not trust.
Following a link does not add its target to the search path.

A config path itself cannot be absolute or use `..` to leave the config folder.
Hydra checks the text of the path. It assumes that the file system is trusted and
that files and links do not change while Hydra reads them. For a package with its own
Python resource reader, Hydra trusts the reader to return the right data.

### Choosing initial config sources

The entry point determines the initial application sources:

| API | Path behavior |
| --- | --- |
| `@hydra.main(config_path=...)` | An absolute path is used as-is; a relative path is resolved from the location of the decorated function. |
| `initialize(config_path=...)` | An absolute path is used as-is; a relative path is resolved from the caller. |
| `initialize_config_dir(config_dir=...)` | Uses an absolute filesystem directory. |
| `initialize_config_module(config_module=...)` | Uses an importable Python package. |
| `config_search_path=[...]` on `@hydra.main()` or `initialize()` | Searches the supplied source URIs in order, after `config_path`. |

See the [Compose API](compose_api.md#initialization-methods) for the
initializers' signatures and examples. `config_search_path` accepts absolute
`file://` directories, importable `pkg://` packages, and `caller://` for the
caller's directory (`caller://conf` for its `conf` subdirectory). When the caller of
`@hydra.main()` is an imported module, `caller://` names its package. `caller://`
also works in the grants of an
[authorization policy](authorization.md#config-sources). It is not a config-source
scheme for `hydra.searchpath` or plugins. Unlike those mechanisms, `config_search_path`
requires `file://` paths to be absolute. The deprecated
`initialize_config_search_path()` accepts the same entries.

When the calling code is not in a file, for example in an interactive Python session or
`python -c`, a relative `config_path` is resolved from the current working directory.
`caller://` is an error there. A Jupyter notebook counts as a file.

The initial sources need no authorization, because Python code selects them. By default,
`--config-dir` and `--config-path` also authorize their source. A `hydra.searchpath` list
in a config or an override only requests sources. Under a checked
[authorization policy](authorization.md#config-sources), each one needs a grant.

### Adding sources with `hydra.searchpath`

Set `hydra.searchpath` in the primary config to find configs in additional
directories or Python packages. See [Adding config sources with
`hydra.searchpath`](search_path/hydra_searchpath.md) for the rules and an example.

### Adding `--config-dir` from the command line

Like `hydra.searchpath`, `--config-dir` adds a source after the initial config
sources, so it cannot shadow a same-named config there. A relative
`--config-dir` is resolved from the current working directory, not from the
location of the decorated function. It is searched before entries added by
`hydra.searchpath`. See the [command-line flags](hydra-command-line-flags.md)
for more information.

### Creating a `SearchPathPlugin`

<ExampleGithubLink text="ExampleSearchPathPlugin" to="examples/plugins/example_searchpath_plugin/"/>

Framework authors may want to add their configs to the search path automatically once their package is installed,
eliminating the need for any actions from the users.
This can be achieved using a `SearchPathPlugin`. Check the example plugin linked above for more details.
To change precedence programmatically, a plugin can prepend a config source.
For an organization-wide override of Hydra's own defaults, see
[Environment-specific overrides](../patterns/environment_specific_overrides.md).
