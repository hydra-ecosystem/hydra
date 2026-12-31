---
plan_key: config-authorization-hardening
slice_convention: hierarchical-v1
slice_inventory: {"executable": false, "path": "slices.json", "sha256": "302dabacb416769cd0fc1333e6f886f7d9df0a3e46a74114d1af2f2de568a14e"}
---

# Config authorization hardening: implementation plan

Status: the owner approved this plan on 2026-12-31. No slice is implemented yet.

This plan gives the engineering for the approved [requirements](requirements.md) and
[high-level design](high-level-design.md). The [slice inventory](slices.json) is the only
list of slices. The [overview](overview.md) shows it as a table.

## Rules for every slice

- It starts from the previous slice. The first one starts from pull request #3651.
- It has at most 750 added production lines, counted as below. When an estimate or the
  work shows more, stop and split the slice before continuing.
- It contains its tests, documentation and news. Nothing is left for a later slice, except
  what this plan assigns to a later slice.
- Checked operation is safe after each slice for what the slice covers. A default
  permission never comes before the safeguard that it needs.
- It is a separate pull request with its own review and pull request cycle. The owner sees
  the result before the next slice starts.
- Pull request #3655 and its follow-up branches are references. Code may be reused only
  where it fits this design, and it is reviewed as new code.

## Engineering contracts

### Policy table (slice 2)

`_GRANT_FIELDS` maps a list name to a row: `normalize(entry) -> str`, `defaults`, and
`page`, the link for messages. `_SETTINGS` names the two settings. `_EffectivePolicy`
has one value for each row and setting, and the registered plugin classes.

`_combine(inherited, value)` is the only combination rule:

| Inherited | Value | Result |
|---|---|---|
| any | `None` | inherited |
| any | `replace(x)` | `x` |
| any | `LEGACY` or unsafe | that value |
| unsafe | list | unsafe |
| `LEGACY` | list | defaults + list |
| list | list | both |

Default permissions stay a symbol in the policy, and are expanded when they are used. A
policy is immutable.

`_report(name, requests)` reads the effective policy. `LEGACY` warns once for each new set
of requests in a session. A list raises. The exception type of each existing check stays.
Requests are shown with `repr`, with at most 200 characters each.

`--info authorization` runs after the policy is set and before any config source or plugin
is loaded.

### Sessions (slice 3)

`_Session` holds the policy, the process id, the snapshots of Hydra's registries, and what
it must restore. `_SESSIONS` is the list of open sessions. `_SESSION_LOCK` is re-entrant,
covers opening and closing, and is renewed in a forked child. A forked child keeps the
sessions of its parent for the steps below, and never restores or closes them.

The context variable `_CONTEXT` holds the policy of the context, and whether the context
chose it or got it by first use. Every check calls `_policy_for_check()`:

1. A chosen policy is returned.
2. Otherwise the policies of the open sessions are compared, without registered classes.
   When they differ from each other, or from the stored policy, it raises. Registered
   classes count only for the context or session that registered them.
3. Otherwise a stored policy is returned, also when no session is open.
4. Otherwise the policy of the open session is stored and returned.
5. Otherwise, with no open session and nothing stored, it returns the default policy, and
   stores nothing.

A session or a block starts from the result of steps 1 to 5. When step 2 raises, a session
cannot open, and a block starts from `strict()`.

`with policy:` stores the chosen policy and restores the previous state on exit, also when
blocks end out of order. Closing a session restores its snapshots. When a newer session is
still open, that session takes over the restore.

A class that trusted code registers is added to the session, or to the block of the
context. While config is loaded, grants and registrations are refused in checked
operation, also from another thread. Hydra's functions that open a session, make a grant,
or register a plugin are never accepted as a config target.

A worker job calls `authorization_worker_context(bootstrap)` before it restores Hydra's
state. The bootstrap has the whole policy, with resolved entries, and the selected plugin
classes. A restore of the state without this context raises when a list is checked.

### Config sources (slice 4)

`_mark_typed(overrides)` is called for the command line and for `compose()`. It skips text
with `${`. `_Declaration` keeps for each search path element where it came from: Python,
an authorized plugin, a source option, a typed override, or config. One function checks
all elements before the first source is created, for loading, listing, `--info` and
completion.

`caller://` in a policy uses the file that creates the policy. It is an error when there
is no such file. A rerun puts new overrides after the saved ones. Only the new ones are
marked.

### Plugins (slice 5)

`installed_plugins()` reads the entry points once: name, `module:Class`, package and
version. An entry point that cannot be read is skipped, with a warning when it is
requested. `_OFFICIAL` maps `module:Class` to the package and the minimum version:

| Entry point | Package | Slice |
|---|---|---:|
| `hydra_plugins.hydra_colorlog.colorlog:HydraColorlogSearchPathPlugin` | `hydra-colorlog` | 5 |
| `hydra_plugins.hydra_joblib_launcher.joblib_launcher:JoblibLauncher` | `hydra-joblib-launcher` | 5 |
| `hydra_plugins.hydra_nevergrad_sweeper.nevergrad_sweeper:NevergradSweeper` | `hydra-nevergrad-sweeper` | 5 |
| `hydra_plugins.hydra_submitit_launcher.submitit_launcher:LocalLauncher` | `hydra-submitit-launcher` | 6 |
| `hydra_plugins.hydra_submitit_launcher.submitit_launcher:SlurmLauncher` | `hydra-submitit-launcher` | 6 |
| `hydra_plugins.hydra_optuna_sweeper.optuna_sweeper:OptunaSweeper` | `hydra-optuna-sweeper` | 6 |
| `hydra_plugins.hydra_ax_sweeper.ax_sweeper:AxSweeper` | `hydra-ax-sweeper` | 6 |
| `hydra_plugins.hydra_rq_launcher.rq_launcher:RQLauncher` | `hydra-rq-launcher` | 6 |

The minimum is the version after `1.4.0rc4`, the last one without these changes. The slice
that adds a row raises the version of that plugin once. No release is made before all
slices land, so slice 7 does not raise it again. A small parser compares versions without
a new dependency. It accepts numbers with dots, and an optional `.devN`, `aN`, `bN` or
`rcN`, in this order before the final release. Any other or missing version is not
official. A plugin without a row needs an explicit permission.

The version of Hydra, and the Hydra version that the plugins require, change with the
release and not in a slice.

The default permission of `allowed_plugins` is the part of this table that is installed.

Selection happens before import. After import, Hydra checks that the class is the selected
one and has the expected plugin type, and then creates that same class.

### Environment variables and commands (slice 6)

`_authorize_env(env_set)` receives the resolved mapping that is then set. It compares each
value with `os.environ`, collects the names that would change and are not allowed, and
calls `_report` once. It runs for each job config in `Sweeper.validate_batch_is_legal`,
which composes every job before launch, and in `run_job` before the variables are set. A
single run only needs the second place. The Optuna sweeper does not call
`validate_batch_is_legal` today. This slice adds the call.

`authorize_command` normalizes the command and calls `_authorize_commands([...])`, which
reports all refused entries at once. The Submitit launcher calls `_authorize_commands` once
with every entry, before it creates the executor.

Of the official plugins, only Submitit puts text settings into a fixed command: the options
of `sbatch`. One helper in that plugin checks each of them. A line break is an error. A
leading `-` is an error where the value is an argument of its own. Submitit writes
`--key=value` today, so no current setting needs the second rule. A test goes over all text
settings of the config classes, so a new setting cannot be missed. It also puts a space and
a second option into each one, on the oldest supported Submitit release.

The Optuna sweeper replaces its `optuna.samplers.*` pattern by an exact list of the
samplers and sampler parts, such as crossovers, that its configs and documentation use. When
`storage` is set, the list has no `CmaEsSampler`. The check compares the resolved class of
each sampler, also of a nested one. The Ax sweeper parses constraint and objective text
with a small tokenizer, before it passes the text on.

The RQ and local Ray launchers cannot carry a policy yet. The base rule for launchers
makes them refuse while any list in the table is checked. Slice 6 adds the RQ row and tests
this refusal with each list.

### Output folders and logs (slice 7)

`_allowed_folders()` returns the resolved folders of the policy and the folders typed on
the command line. A session resolves its defaults when it opens. `authorize_output_path`
resolves the path with `os.path.realpath`, and compares with `os.path.commonpath` for each
folder. Both sides go through `os.path.normcase`, so letter case counts as it does on the
platform. A path on another drive is refused.

A relative folder is dropped when its text stays inside the working directory but its
resolved path does not. This covers entries, defaults and typed folders, not
`--authorize-output-dir`.

`_create_dir(path)` and `_open_output(path)` in `hydra/core/utils.py` check and then act.
Every writer in the design uses them, or calls `authorize_output_path` and uses its
result.

The logging configurator checks every handler, also one from `execution_whitelist`. Before
it creates the handler, it passes a `filename` setting to `authorize_output_path`, for the
`class` and the `()` form. When the resolved target is the built-in `logging.FileHandler`,
it also checks the ending at this point.

After the properties are set, it reads `handler.baseFilename` of every
`logging.FileHandler` instance, and `handler.formatter` of every handler that has one. When
this second check fails, it closes the handler. The rule for the ending applies only when
the type of the handler is exactly the built-in `logging.FileHandler`.

For Optuna, the plugin parses the URL with SQLAlchemy. Every SQLite driver with a file path
names a file. A URI file name is refused while the list is checked. The plugin passes on a
URL that it builds from the resolved path. Before the Submitit launcher changes the mode of
the sweep folder, it checks that folder.

## Defects to correct

Review found these defects in #3612 to #3651 against the base requirements.

| Defect | Slice |
|---|---|
| A config folder or an installation made of links does not work. | 1 |
| Long or special text from a config is not limited in messages. | 2 |
| Clearing `GlobalHydra`, restoring state or leaving a block out of order can lose a policy. | 3 |
| A thread of a worker job does not get the policy of the job. | 3 |
| A plugin class of the main script does not work in a multiprocessing worker. | 3 |
| Config can select functions that control Hydra. | 3 |
| The guard against grants during config loading misses other threads and `with` exits. | 3 |
| Registration while a source is imported fails when nothing is checked. | 3 |
| A refusal names only the first source. | 4 |
| A rerun ignores a typed `hydra.searchpath`. | 4 |
| An invalid entry point of an unused plugin stops Hydra. | 5 |
| A name with `:` in an entry point is not selected correctly. | 5 |
| A class of the wrong type is imported or created before the refusal. | 5 |

## Verification

Each slice runs its focused tests, the full core suite on Python 3.10 and 3.14, lint, and
the tests of each plugin that it changes. The GitHub matrix covers Windows and macOS. A
test that needs a platform feature is skipped only where the feature does not exist.

Slices 5 and 6 add tests that put code into each text setting of each official plugin, and
a `_target_` mapping into each setting of type `Any` or dict. They expect no execution.
Until slice 7, the documentation of `strict()` says that output folders are not checked
yet, and until slice 6 the same for variables and commands. Slice 7 ends with the
integrated check of AC14.

| Requirement | Slices |
|---|---|
| H1, H3, H11 | 2, and each slice for its own list |
| H2 | 4; output options in 7 |
| H4, H5 | 5, 6 |
| H6, H7 | 6 |
| H8, H9 | 7 |
| H10 | 1, 4 |

## Estimates

Added lines of the final result: nonblank, without comment-only lines, docstrings
included. Tests are separate. Documentation, news and design files do not count.

| Slice | Production | Tests |
|---:|---:|---:|
| 1 | 50–100 | 150–250 |
| 2 | 300–450 | 250–400 |
| 3 | 380–580 | 400–650 |
| 4 | 280–450 | 350–550 |
| 5 | 330–480 | 350–550 |
| 6 | 280–420 | 400–600 |
| 7 | 350–500 | 550–850 |
| **Total** | **1,970–2,980** | **2,450–3,850** |

Basis: the parked code has about 2,330 production lines for the same scope, measured in the
same way. The upper ends allow for the new session rules and for the full table of tests.
Slice 3 is the least certain one. When its work passes 650 lines, stop and move the transport
to workers into its own slice.
