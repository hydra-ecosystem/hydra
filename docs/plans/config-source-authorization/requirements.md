# Config source and plugin authorization

This revision contains the decisions of the 2026-12 design revision. The owner
agreed to it on 2026-12-30. The [high-level design](high-level-design.md) lists what it
changes. Document approval alone does not authorize implementation or a release. See
[current status](supporting/status.md) and [the decision
history](supporting/hld-api-discussion.md).

## Intended outcome

Allow applications and frameworks to control which configuration
sources Hydra may initialize during composition. A user must be able to supply
their own config locations to a framework that owns `hydra.main()`, without
editing the framework or installing a Python package.

Let trusted application, user, and platform setup also control which external
plugins Hydra imports and uses. Plugin discovery and source composition must
share the authorization lifecycle while keeping their permissions separate.

Let the same setup control what a config can make Hydra and its official plugins do
outside the application: which commands they run, which environment variables they
set, and where they write.

Permission must come from the application or its caller. A loaded configuration
must not grant itself permission to introduce additional config sources.
This applies to every configuration form, including YAML, dataclass configs,
and the DictConfig produced from them. Loading, importing or converting a
configuration does not give it authority to expand Hydra's policy.

## Problem and trust boundary

Hydra can load YAML from filesystem directories or Python packages, and can use
structured configs registered by Python code. Selecting `pkg://package` imports
the package, including its initializer. Selecting `structured://module` imports
that module for registration. Config-supplied `hydra.searchpath` entries currently
reach those imports through both `compose()` and `hydra.main()`.

Python code is trusted once the application or caller explicitly selects it as
a source. That code runs normally and can import dependencies or have other
effects. This feature controls Hydra's source-selection boundary; it does not
sandbox Python or prevent all behavior reachable through authorized code.
Hydra must distinguish config data registration from authorization changes at
its own APIs. Arbitrary Python execution remains outside the containment promise.
Permission identifies intended selection; it does not authenticate code resolved
through Python's import system or protect against replacement of Hydra itself.

Source authorization is separate from execution authorization for `instantiate()`
and Hydra-configured logging. Neither permission silently supplies the other.

## Scope

All config sources require authorization, including `file://`, `pkg://`,
`structured://`, and sources provided by custom plugins. Sources explicitly
declared by trusted initialization code, Hydra's built-in setup, dedicated user
selections, or authorized SearchPathPlugin declarations count as authorized.
Config-supplied additions must already have permission. This covers primary
configs and composition overrides, framework-owned entry points, and Compose.
Selecting an individual config or group within an authorized source does not
require a separate source grant.

Ordinary filesystem and package YAML loading remain supported, with the basic
containment checks specified in R10 for those sources.
A directory selection does not authorize Python package or module imports merely
because config files in that directory request them. The proposal does not
introduce process-wide filesystem isolation or an arbitrary-file-access policy.

Source authorization and containment are separate checks. Basic containment
checks config paths within a selected filesystem or package source even if that
source was selected explicitly by trusted initialization code.

The policy authorizes config search-path entries such as `pkg://foo.bar`.
These identify locations; the scheme selects the ConfigSource implementation.
Authorization of a custom implementation plugin remains a separate permission.

## Required behavior

### R1. Separate source selection from source permission

In checked operation, sources requested by loaded config content must already
be authorized. An explicit source selection from trusted initialization code,
or the CLI source flags `--config-dir` and `--config-path` both activates and
authorizes that source. Do not require callers to copy the same selection into a
permission list.

A literal `hydra.searchpath` override, on the CLI or in `compose(overrides=...)`,
requests a source but does not authorize it. The policy authorizes it when
`allowed_search_path_entries` grants it, or when `authorize_from_overrides` is
True. Override text can come from someone other than the application author, and
Hydra cannot tell who wrote it.

`AuthorizationPolicy.authorize_from_overrides` covers both `hydra.main()` and
Compose, and accepts:

- None (default): inherit. With nothing to inherit, an ungranted override source follows
  the source category: LEGACY allows it with a warning in 1.4; checked operation,
  including the 1.5 default, refuses it. The CLI source flags, `--authorize-plugin`,
  `--authorize-output-dir` and a typed output folder (R17) keep authorizing what they
  name.
- True: literal override text authorizes the sources it names, without a warning. Text
  that contains `${` does not.
- False: nothing on the command line or in Compose overrides authorizes anything,
  also when the category is LEGACY. A source from an override, `--config-dir` or
  `--config-path` needs a grant from Python. A folder in a typed `hydra.run.dir` or
  `hydra.sweep.dir` needs one too (R17). `--authorize-plugin` and
  `--authorize-output-dir` are always errors. False does not change a category that
  is unsafe, because nothing in it needs authorization.

An inner policy may set a different value; it is not a lock. The field does not
affect environment variables (R15) or commands (R16).

Only text that the person launching the application typed, or that the caller passed to
Compose, counts as an override here. Overrides produced by a sweeper, taken from
`hydra.overrides` or other config values, or loaded from a saved run are config-derived.
They never authorize anything, whatever the field's value. A rerun needs grants from the
current invocation. A multirun job reuses the sources and output folders that its
invocation authorized; the job's own overrides add none.

An override alias defined in config does not supply authorization, for a source or for
an output folder. Configuration-derived interpolated source values likewise cannot grant
themselves authority; this rule does not require adding new interpolation support. Track
the source of a declaration rather than treating all expanded overrides as
caller-authored. Merely being importable, installed, or already imported does not itself
grant permission for an additional source.

Sources explicitly declared by trusted initialization and framework code must
remain usable without requiring a duplicate list of the same permissions.
Sources added programmatically by an authorized SearchPathPlugin are likewise
automatically authorized. This preserves platform activation through a
search-path plugin, including organization sources that supply higher-priority
`hydra/env` defaults, without introducing a separate platform activation system.

This authority comes from the authorized plugin's declaration. An ordinary
composed config value, an environment-profile name, or source precedence cannot
grant permission for an additional source. The HLD must define how plugin-added
sources and the built-in ConfigStore source participate without letting
config-supplied requests inherit that trust.

### R2. Preserve simple framework usage

A user can select a directory of YAML files using the framework's normal Hydra
CLI, without a package install, `__init__.py`, or an edit to framework Python code.
Users can activate and authorize a source directory at launch through the existing
source-selection flags. List-valued `hydra.searchpath` overrides activate
multiple sources that the policy grants, or any source when the application opts
in with `authorize_from_overrides=True`. A caller can also wrap a framework call
in its own policy: lists add to the framework's lists. A framework that must
not delegate uses `replace([...])` and `authorize_from_overrides=False`.

Uninstalled code exposed through an existing `PYTHONPATH` or editable checkout
must work when its config source is authorized. `PYTHONPATH` supplies import
availability, not authorization. Hydra must not silently add a config-selected
directory to Python's import path as a consequence of this feature.

Reuse `--config-path`, `--config-dir`, and explicit `hydra.searchpath` overrides.
Do not add the previously proposed `--config-source` flag. `--config-path` keeps
accepting `pkg://`, which imports the package. If this causes problems, it can be
deprecated and then blocked in a later release.

### R3. Support the same boundary in Compose

Add `config_search_path` to `hydra.main()` and `initialize()`, alongside optional
`config_path`. The primary source comes first, followed by the additional sources
in their listed order, before existing plugin adjustments. First match wins.
Explicit declarations add and authorize their sources. Existing single-source
initializers continue to authorize their supplied source. Preserve existing
plugin hooks and CLI insertion positions.

Deprecate `initialize_config_search_path()` as a compatibility adapter to
`initialize()`, with a warning and migration guidance, preserving ordered-source
and caller-relative URI behavior. Its removal release is not selected.

Compose source-selection overrides follow the same rule as CLI overrides (R1).
Config-derived selections require an existing grant in either path. A grant or
`authorize_from_overrides` value passed to one Compose call is call-scoped and
cannot authorize a later call. The field is inherited, so a value set for
`hydra.main()` also applies to Compose calls inside the application; documentation
says so. No additional Compose `config_search_path` parameter is needed.

### R4. Check before source initialization

In restricted operation, reject an undeclared source before
constructing or initializing that source, checking its availability, or importing
its selected package/module.
Do not perform an import to find out whether the source is authorized.

Loading an authorized source is not authority to expand permissions. Through
Hydra's grant-making APIs, a config-load/import operation must not install
additional grants or make authorizing plugin registrations. Registering config
data in ConfigStore remains allowed. This restriction applies at Hydra's own
boundaries; it does not promise to contain arbitrary imported Python code.

Equivalent URI spellings must not bypass the check. The HLD must explicitly
define source normalization and matching, including whether any descendant
permission exists; there is no wildcard or prefix permission for sources.
The decision must apply consistently to normal composition and inspection paths.

`allowed_search_path_entries` accepts what `config_search_path` accepts: absolute
`file://` directories, `pkg://`, `structured://`, schemes of custom sources, and
`caller://` paths relative to the file that creates the policy. Resolve `caller://` when
the policy is created; it is an error when the policy is not created in a file. Reject
bare and relative paths with an error that shows a valid form: the current directory can
change, and the same relative grant would approve different directories. A
`hydra.searchpath` entry in a config may still be relative; resolve it before checking
it.

### R5. Keep explicit opt-outs in the authorization policy

Export one `UNSAFE_DISABLE_AUTHORIZATION_CHECKS` constant for use independently in every
grant field of the policy (R8). The receiving field identifies the category whose
authorization checks are disabled. Support this explicit value in both 1.4 and 1.5.
Preserve the existing execution unsafe constant as a compatibility alias with its
existing behavior.

A source opt-out uses
`AuthorizationPolicy(allowed_search_path_entries=UNSAFE_DISABLE_AUTHORIZATION_CHECKS)`.
Pass it through the existing authorization argument or context. Do not add a separate
main/Compose unsafe-source flag. A single unsafe value does not warn. The opt-out
follows normal policy lifetime and restoration: an explicit Compose policy affects that
call; a main policy affects that invocation; initializer policy belongs to its session.

`AuthorizationPolicy.unsafe_disable_all_checks()` returns a policy that has the unsafe
value in every grant field. Like the unsafe execution value on its own, this also skips
the legacy execution-target blacklist. It sets `legacy_plugin_discovery=True` while
namespace scanning exists, so that plugins without an entry point still load. Because it
is easy to copy without thought, it emits a standard Python warning once per run, when
the policy first takes effect. Normal warning filters can silence it, and workers do not
repeat it: "Hydra's authorization checks are off. Configs can run any code. Use this
only with configs you trust."

Config content and config overrides cannot enable an opt-out. Disabling one
category's authorization does not disable another category's checks. Source
containment, plugin discovery settings and ordinary validity checks still apply.

### R6. Make denial and migration understandable

A denial or migration warning identifies what was requested and the caller's
available way to authorize it, with the exact policy line and, where one exists,
the exact command-line flag. When several items are not authorized, one message
lists all of them that Hydra can see at that point. Hydra does not read an
unauthorized source to find more. An unknown plugin selector, or one that names a
missing module or class, produces a short error without a traceback unless
`HYDRA_FULL_ERROR` is set. It lists the installed plugin names and suggests a
close match. Diagnostics link to one web page explaining
source authorization and existing execution authorization, their different
effects, and examples for framework CLIs and Compose callers.

The guidance must not tell an application to copy every requested permission
from an untrusted config without evaluating it. It must explain that authorizing
a Python-backed source accepts the selected package/module's normal Python
initialization behavior, including parent-package imports.

The guidance states what authorization does not cover:

- It is not a sandbox. A config can read environment variables, and it supplies the
  values that the application uses, including any path that the application itself
  writes to. For stronger isolation, run the application in a container.
- `authorize_command` and `authorize_output_path` work only for code that calls
  them. Hydra cannot detect a plugin, handler or application that does not.
- Plugin authorization controls what Hydra loads. It does not protect from a
  malicious installed package. Granting a plugin by entry-point name trusts
  whichever installed package registers that name.
- By default, command-line flags can select sources and authorize plugins and output
  folders. Hydra cannot tell who chose the arguments. Set
  `authorize_from_overrides=False` when the application receives arguments from other
  people, for example when a service adds a visitor's text to the command, or a function
  starts the application with arguments from a config.
- `replace([...])` ignores outer grants. It does not stop Python code that runs
  inside the policy from adding its own.
- Links in config folders are followed. A link in a downloaded folder can make Hydra
  read a private YAML file, and its values can reach output or logs. Whoever can edit
  a link's target can change the config. A service that accepts uploaded folders should
  reject links when it unpacks them.
- In 1.4, each category is opted into separately. Setting one list does not turn on
  the others. Use `AuthorizationPolicy.strict()` to turn on all of them.

`--info authorization` shows each category, its state, what is authorized, and where
that came from: the defaults, a policy or the command line.

### R7. Permit a staged migration

Hydra 1.4 defaults each permission category to LEGACY, with visible deprecation warnings
and migration guidance. An explicit list, including `[]`, opts its category into checks,
including under inherited LEGACY. Warnings alone are not an enforcement boundary.

Hydra 1.5 rejects explicit LEGACY values. It defaults every category to an empty
grant list, with two exceptions: plugins, whose default grants Hydra's official
plugins (R11), and output folders, whose default grants `outputs` and `multirun`
(R17).
Trusted declarations and Hydra's built-in components remain
available. The shared explicit unsafe value remains supported in every category.

Absence of an unsafe opt-out must not be misrepresented as enforcement while a
category is LEGACY. The plugin LEGACY warning is needed only when Hydra loads
something that the default does not grant. Every category follows the same stages: a
warning by default in 1.4, an error in 1.4 once a list is given, and an error by
default in 1.5. Removing automatic namespace scanning is distinct from allowing
explicitly authorized classes under `hydra_plugins`.

`AuthorizationPolicy.strict()` returns a policy that turns on every check of the running
release, with the default grants and with errors instead of authorization warnings.
Other deprecation warnings stay warnings. In 1.4 this gives the 1.5 defaults. In a later
release it also turns on a check that is still in its warning stage. It follows the
normal combination rules: callers can add grants, and it leaves
`authorize_from_overrides` and an inherited unsafe value as they are.

Its docstring and documentation must prevent the reading that strict means nothing is
allowed. They state that the official plugins, `outputs` and `multirun` are still
allowed, that callers can add grants, and that `replace([])` in each category is the
full lockdown.

### R8. Share one authorization object across permission categories

Provide one authorization object that holds a separate permission list for each
category. Trusted callers can use that object as a context manager around
initialization, composition, and execution, or pass it explicitly to the relevant
Hydra interfaces. Source grants do not grant execution permission, and execution
grants do not grant source permission. Granting permission alone must not add a
source or change source lookup order.
Source and execution grants do not implicitly authorize external plugins.

Context-scoped permissions must support nesting and restoration, including after
exceptions, without becoming process-global grants. Export `AuthorizationPolicy`,
`replace`, `LEGACY` and `UNSAFE_DISABLE_AUTHORIZATION_CHECKS` from the regular
`hydra.authorization` module. Its grant fields are `allowed_search_path_entries`,
`allowed_plugins`, `execution_whitelist`, `allowed_env_vars` (R15), `allowed_commands`
(R16) and `allowed_output_dirs` (R17). It also has the settings
`authorize_from_overrides` (R1) and `legacy_plugin_discovery` (R14). The module also
exports `authorize_command` and `authorize_output_path`. The first permits
config-requested entries; `config_search_path` on main/initialize selects and authorizes
entries. Do not also provide a callable `hydra.authorization(...)` factory.

A policy passed to `hydra.main()` or an initializer also applies to threads that
the application starts during that invocation or session. A context-manager policy
applies to the context that entered it.

Omitted or None fields inherit. Ordinary lists add grants; an empty list adds no grants
and does not clear an inherited list. `replace([...])` replaces inherited grants only
for its category; `replace([])` clears them, including default grants. What Hydra's
built-in components need stays available. A list under LEGACY enables checking. An
inherited unsafe value remains active under additive combination in every category and
can be replaced with `replace([...])`. Restore the outer policy on exit. Keep the
existing execution context's `reset=True` behavior.

Preserve trusted Python callers' ability to authorize an individual
`instantiate()` call or establish a local execution authorization context, even
when initialization or `hydra.main()` supplies a broader policy. Retain the
existing execution whitelist's additive and explicit-reset semantics during
migration. A local execution-only grant or reset must not change source
or plugin permissions, mutate the enclosing policy, or leak into subsequent calls.

Evolve the existing policy foundation rather than introduce a parallel policy
system. Retain the existing execution-whitelist APIs as execution-only adapters
to the same foundation; this feature does not deprecate them. Supplying both an
explicit `authorization=` policy and the old `execution_whitelist=` argument on
one call is an error. Require consolidation into the policy, rather than merge
precedence. Nested execution contexts and local instantiate grants remain valid.

The authorization API must not be callable through configuration-driven
`instantiate()`. Treat its public and canonical implementation identities as
non-whitelistable policy controls, including AuthorizationPolicy construction,
context-entry or mutation operations, its factory methods, the replace helper, and
the functions of R16 and R17. An ordinary exact
or wildcard execution grant must not permit these targets. Apply the existing
resolved-identity protections to aliases rather than relying on public spelling
alone. Preserve the separate explicit unsafe execution opt-out; this requirement
does not redefine what disabling all execution checks means.

### R9. Warn authors about legacy namespace discovery

When a plugin relies on legacy `hydra_plugins` namespace discovery, emit a visible
deprecation warning that identifies the plugin and directs its author to declare
a `hydra.plugins` entry point. Include the migration guide URL:
https://hydra.cc/docs/upgrades/1.3_to_1.4/plugin_discovery/.

A migrated plugin may keep its module under `hydra_plugins`. Do not warn merely
because of that module name when the plugin has a working entry point. Retain
legacy namespace support during the documented compatibility period; this
requirement does not select its removal release.

The migration guide must give plugin authors a usable packaging example, explain
one entry point per concrete plugin class, preserve config-registration imports,
and explain reinstalling the package and verifying discovery. A warning for an
unscannable editable install does not replace the warning for successfully loaded
legacy plugins.

### R10. Basic containment for filesystem and package config sources

Assume that the Python environment and filesystem are trusted and that paths
are not maliciously changed during a config operation. Under that assumption,
config-controlled paths must not use `..` or an absolute path to make Hydra's built-in
filesystem or package config sources read configuration content or list directories
outside the selected source root. Reject these escapes immediately in Hydra 1.4.

Resolve the source root against its initialization location. Resolve `..` in a
requested path by its text, before following links, so that `..` cannot step outside
through a link. Use path components rather than a textual prefix. Apply the rule
consistently to loading, config/group lookup, and directory listing, including
inspection and completion paths. Inability to establish containment must not allow an
unchecked read or listing.

Follow symlinks and Windows junctions, also when they lead outside the source root and
without a warning. Whoever can add a link to a selected folder can also add a config
file there, and a config reached through a link gets no extra authority. Following a
link does not authorize its target as a source.

For `pkg://`, the boundary is the selected package's resource root, rather than
the whole Python installation or archive. Archive-backed packages use resource-path
validation within that package's subtree, without extracting the archive. Config paths
must not escape to another package or another subtree in the same archive. Normal
package imports and their side effects remain trusted Python behavior outside
the config-resource containment promise.

Support the project's existing Python versions and operating systems. Do not add
directory locks, native platform bindings, or protection against concurrent path
replacement under this requirement. It does not authenticate config contents,
restrict Python imports or authorized code's file operations, or claim physical
file provenance through hard links. Custom config sources and resource loaders
remain trusted code; this feature does not mediate their internal Python
execution. The HLD must account for existing resource-loader compatibility rather
than assume every package resource has a filesystem path.

The source-authorization compatibility mode and the source opt-out must not
disable or postpone containment. Runtime
overhead should be assessed against existing path resolution; no benchmark or
performance guarantee is claimed by these requirements.

### R11. Authorize external plugins before discovery imports them

Establish the effective policy at `hydra.main()` and throughout the initialize
family before external plugin discovery imports code. For Compose, authorization
must be available during initialization; passing a policy only to `compose()`
cannot retrospectively authorize discovery. Application declarations, surrounding
authorization contexts, and dedicated user selections must support framework
users choosing plugins without editing framework code. Ordinary config content
and config overrides cannot grant plugin permission.

Compose must reject a plugin-policy change requiring discovery outside the
initialized selection, before imports, with guidance to authorize during
initialization. Reusing or narrowing the initialized selection remains supported.

In restricted operation, do not import an unauthorized external plugin merely to
discover its classes or determine whether it is allowed. A cached class or module
is not evidence of permission in the current context. Hydra's own built-in
plugins remain part of trusted Hydra setup, without duplicate caller grants.

Checked operation grants Hydra's official plugins by default. These are the plugins
maintained in the Hydra repository, identified by exact `module:Class`, not by
entry-point name. The default covers a plugin only when an installed distribution
declares that exact entry point and its version is at least the minimum that Hydra sets
for it. Read both from installed metadata, without importing the plugin. Plugins under
`examples/` are not official. The Ray launcher is
maintained in the repository but needs an explicit grant.

An older release of an official plugin needs an upgrade or an explicit grant. The
message names the installed version, the minimum and the upgrade command. Raise the
minimum when a plugin receives a later security fix.

Skip official plugins that are not installed. Lists add to this
default, so `[]` permits the official plugins; `replace([...])` removes it, and
`replace([])` permits none. A list given in 1.4 behaves the same way. Document the
official plugins; do not export a public constant for them. A test keeps the list
equal to the repository's plugin entry points. Any other selector that does not
resolve is an error.

Explicit registration of a plugin class by trusted application setup authorizes
that class for use in the receiving scope. A config-load/import operation does
not gain this grant-making authority. Registration outside an initialization context
can establish an application baseline; registration inside one is scoped to it.
Explicit registration must not first trigger unrelated unauthorized discovery.
It does not authorize arbitrary config-selected execution targets. The HLD must
define plugin identities separately from source and execution permissions.
Use installed `hydra.plugins` entry-point names as the normal selector. Resolve
metadata and reject ambiguous names before importing plugin code. Also support
explicit `module:Class` selectors for plugins without an entry point. Python
policy lists and the CLI use the same selectors. Accept both comma-separated
values and repeated occurrences of `--authorize-plugin`. An ordinary explicit
grant covers the selected class. The shared unsafe value disables plugin
authorization while retaining plugin validation and discovery settings.

Check that a selected class has the expected plugin type before constructing it.

### R12. Restore Hydra-owned plugin state across initialization contexts

An initialization context must restore its previous Hydra-owned plugin registry
state, visibility, and permissions when it ends. The same cleanup is required
when initialization fails before context entry or an operation raises. Cached
registrations must not let a later, unrelated context use plugins or config-source
implementations that it has not authorized. Keep pre-existing application-level
registrations available when restoring the previous scope.

This requirement covers Hydra's registry and authorization lifecycle. It does
not unload Python modules or undo effects of trusted plugin imports, such as
arbitrary application-code mutations. The HLD must account for shared registry
state rather than assume Python context variables alone isolate it.

### R13. Propagate authorization before worker initialization

Multirun and launcher workers must receive the effective authorization through
trusted job/bootstrap state before plugin discovery, source initialization, or
composition. Preserve permission categories, namespace-discovery settings, and
their intended scope. Restoring singleton state must not trigger discovery before
the worker's policy is established. Job configuration or saved config data must not
become an authorization grant, and propagation must not silently broaden access.
Propagation covers every policy field. It assumes that the serialized job payload
is not changed on its way to the worker; it does not authenticate the payload.

The HLD must define the launcher integration contract and its migration guidance,
including how supported launchers retain policy across process boundaries.

### R14. Allow disabling legacy namespace discovery before import

Provide a policy switch to disable legacy `hydra_plugins` namespace discovery.
When enabled, Hydra must not import the namespace or walk its modules for that
discovery path, including during worker bootstrap. This does not prohibit an
authorized entry point or explicit registration merely because its module lives
under `hydra_plugins`. Normal imports made by trusted Python remain outside the
switch's scope.

Expose `legacy_plugin_discovery` on the policy. Its omitted value inherits;
automatic scanning is allowed by default only under the 1.4 LEGACY plugin
policy. The shared unsafe value does not itself enable namespace scanning;
an explicit scan request still needs a permissive plugin policy, and False
always disables the scan. Checked plugin selection never requires an
unrestricted namespace walk.
Once namespace discovery is removed, this switch may become a deprecated no-op.
Removing legacy authorization does not remove explicit `module:Class` use of
namespace packages; no package-namespace removal release is selected here.

### R15. Authorize environment variables that config sets

`hydra.job.env_set` can change which program or library a job runs, for example
through `PATH`, and so bypass the execution whitelist. Hydra may set a variable
from it only when `allowed_env_vars` contains its name. The field is a list of
exact names. It does not check values, and Hydra makes no callback to application
code. Check the names before setting any of them.

The check applies whoever wrote the value, including a command-line override,
because the merged config does not record it. `authorize_from_overrides` does not
change this. A variable that `hydra.job.env_copy` copies is exempt only for the value
copied from the launching environment.

### R16. Authorize commands that config influences

A config must not make Hydra or an official plugin run a command that the
application did not authorize. `allowed_commands` lists the authorized commands as
exact text, without wildcards.

`hydra.authorization.authorize_command(command)` checks one command. It is public, so
that other plugins can follow the same policy. It accepts the string or the argument
list that the caller is about to run. It allows, warns or raises. It does not return a
command, and it never changes what runs.

- Convert an argument list to text with `shlex.join` for comparison only. A string is
  compared as written. No normalization is applied.
- A string is always text for an `sh`-style shell. A plugin that uses another shell
  passes the full argument list, for example `["cmd", "/c", "..."]`.
- An entry in `allowed_commands` is a string or a list of strings. A list is converted
  the same way, so `["rm", "a b"]` and `"rm 'a b'"` are the same grant. Either form
  authorizes the command however the caller runs it. Documentation tells authors to pass
  a list instead of joining it by hand. Entries are converted when the policy is
  created. `["module", "load"]` as the whole field is two commands, so the refusal
  message prints the entry to paste, including its own brackets or quotes.

A plugin author decides what to do from what the config can change:

- What gets executed: pass the finished command, or the config-supplied part when the
  rest varies between runs, to `authorize_command`. Use this rule when in doubt.
- Only a value in a fixed command: keep it a value. Prefer an argument list without a
  shell; otherwise quote it for the shell in use. Reject line breaks, and values that
  the program would read as options.
- Nothing: no check. Authorizing the plugin covers its fixed commands.

Documentation says that each command is authorized separately, that a config can use a
subset or change the order, and which shell each official plugin uses. An official
plugin that has several commands reports all refused ones in one error or one warning.
Hydra provides an internal helper for this; the public function checks one command.

### R17. Write only inside authorized output folders

Hydra and its official plugins write output and log files only inside folders that the
application or its user authorized. Without this, a config could write to any file that
the user can write.

`allowed_output_dirs` lists folders and covers everything beneath them. The default
grants `outputs` and `multirun`. It accepts absolute `file://` and `caller://` folders.
Unlike the other path lists, it also accepts relative folders. An explicit relative
entry is resolved when the policy is created. The defaults are resolved against the
working directory when `hydra.main()` or the initializer starts. Workers receive the
resolved absolute folders.

A relative grant, default or explicit, does not apply when the folder is a link that
leads outside the working directory. A downloaded project could otherwise redirect
output. The message shows the `--authorize-output-dir` flag to use. Absolute and
`caller://` entries and that flag follow links. This rule follows the same stages.

On the command line, `--authorize-output-dir DIR` authorizes a folder and everything
beneath it, can be repeated, and applies to everything that this requirement covers. A
filesystem root authorizes everything beneath that root; on Windows this is one drive. A
typed `hydra.run.dir` or `hydra.sweep.dir` override authorizes the folder it names, but
only when the text contains no `${`. Text with an interpolation still works when the
result is inside an authorized folder. R1 defines what counts as typed.
`--experimental-rerun DIR` does not authorize writing into DIR.

Check the resolved final location of each file or directory that Hydra or an official
plugin creates, writes or changes the mode of, before it does so. Check a log handler
before it is constructed, because construction can create the file, and again after its
`.` properties are applied. Apply the check wherever a logging config constructs a
built-in handler, including under `formatters` and `filters`. Do not check individual
settings instead: `hydra.output_subdir`, `hydra.job.name` and `hydra.sweep.subdir` can
lead outside with `..`, and a log handler's `.` properties can replace its file name
after construction. Resolve links in both the location and the authorized folder. A
mismatch in letter case is a refusal. As in R10, assume that paths are not maliciously
changed during the operation.

A built-in log handler may open only a file whose name ends in `.log` or `.txt`, whether
or not the file exists. The name is the last part of the resolved path. A log file with
another name could be read as code. An application that needs another name authorizes
its own handler. This rule follows the same stages.

This covers Hydra's own files and the log handlers on Hydra's built-in list. It covers
Hydra's own callbacks that write files. It also covers the paths that official plugins
pass on, including Submitit `submitit_folder`, Joblib `temp_folder`, an Optuna SQLite
`storage`. It does not cover handlers that the
application added to `execution_whitelist`, or files that the application writes. Hydra
cannot check files that a library creates by itself. Documentation warns about
authorizing a handler whose file name comes from config.

`hydra.authorization.authorize_output_path(path)` performs this check for plugins,
handlers and applications. It returns the resolved path, so that the caller writes to
the path that was checked.

Documentation covers this on the pages that describe the output directory.

### R18. Make official plugins safe to authorize by default

Official plugins are authorized by default (R11), so authorizing one must not by itself
let a config run code that the application did not authorize.

- **Submitit:** each `setup` entry, `python` and each `srun_args` item go through
  `authorize_command` as separate commands. Each `additional_parameters` entry goes
  through it as `--key=value`, or as `--key` when the value is True, and its key may
  contain only letters, digits, `-` and `_`. Other text settings reject line breaks;
  this relies on Submitit quoting their values.
- **Optuna:** when `storage` is set, the plugin's automatic sampler grants leave out
  `optuna.samplers.CmaEsSampler`, also when it is nested in another sampler. The
  application must grant it through `execution_whitelist`. This may become specific to
  Optuna versions later.
- **Ax:** constraint and objective text accepts only names, numbers, `+ - * /` and
  `<=` or `>=`. Other text is an error in every mode.
- **RQ and local Ray:** keep refusing to launch until they meet this requirement and
  R13, except when every category is LEGACY. That work is a follow-up that must be done
  before the Hydra 1.4.0 release (#3652, #3653). Hydra 1.4 removes `ray_aws` (#3654).

Tests for each official plugin, including Joblib, Nevergrad and Colorlog, try to turn
config values into code. Each plugin requires library versions for which these tests
pass. A new official plugin must meet this requirement before Hydra grants it by
default.

### R19. Keep a log formatter a formatter

A log handler accepts only a `logging.Formatter` as its formatter, however the config
sets it, including through a `.` property.  Values under `.` stay plain data; Hydra does
not resolve `ext://` or `cfg://` in them. Keep refusing the `{` format style.

## Observable acceptance criteria

- **AC1:** A framework-owned `hydra.main()` can compose a user's YAML directory
  without an installation step or source changes to the framework.
- **AC2:** Multiple explicitly authorized package/module config sources work,
  including code in an uninstalled source checkout made importable by the user.
- **AC3:** An undeclared source supplied by configuration is refused in restricted
  operation before initialization or availability checks. This covers filesystem,
  package, named structured, and custom sources, including pre-import refusal
  for sources that import Python. YAML, dataclass configs and their resulting
  DictConfig do not acquire grant authority from loading or conversion. Grant
  expansion attempted through Hydra APIs during config loading is rejected;
  registering config data in ConfigStore remains usable.
- **AC4:** A literal `hydra.searchpath` override, on the CLI or in Compose, activates a
  source that the policy grants. Without a grant, checked operation refuses it before
  import, 1.4 LEGACY warns, and `authorize_from_overrides=True` allows it, also in a
  Compose call inside `hydra.main()`. With False, also under LEGACY, `--config-dir`,
  `--config-path` and overrides need a Python grant, and `--authorize-plugin` and
  `--authorize-output-dir` are refused. By default `--config-path pkg://...` works
  without a grant. Overrides from a sweeper, `hydra.overrides`, another config value or
  a saved run never authorize a source. Config-defined aliases or interpolations cannot
  turn a config-derived selection into a grant. Prior imports do not supply permission.
  A call's declaration grant does not authorize an unrelated later Compose call.
- **AC5:** Explicitly authorized filesystem-YAML sources and previously registered
  structured configs remain usable. Selecting a YAML folder does not authorize
  a Python source requested by its contents.
- **AC6:** Main and initialize accept `config_search_path` alongside optional
  `config_path`, without duplicate permission entries. The primary source
  precedes the additional list, preserving list order and existing plugin/CLI
  behavior. The deprecated list initializer forwards with migration guidance.
- **AC7:** Source denial occurs before initialization, including cases where
  composition would later fail for an unrelated reason. Equivalent source URI
  spellings cannot evade a denial.
- **AC8:** Passing the shared unsafe value in an explicit Compose policy's
  `allowed_search_path_entries` field permits that call's otherwise undeclared
  entries; the next restricted call refuses them. Config data and overrides
  cannot enable it. Main/initializer/context use follows normal policy scope.
- **AC9:** Granting source permission or disabling source authorization does not
  authorize an otherwise denied instantiated target or logging target.
- **AC10:** In 1.4, LEGACY retains old selection behavior with deprecation
  warnings; explicit lists, including `[]`, enable checks under inherited LEGACY.
  In 1.5, explicit LEGACY is rejected and default grants are empty, except for the
  official plugins and the default output folders. Diagnostics state which
  checks apply and provide a documentation link and caller-specific example.
- **AC11:** A caller can use one authorization context for source checks during
  initialization/composition and execution checks during instantiate or logging.
  Each permission field works independently; source grants alone do not add
  sources or alter lookup order. Call-specific and nested-context execution
  grants retain their additive and explicit-reset behavior under an entry-point
  policy, without changing source grants or later calls' permissions.
- **AC12:** Nested authorization contexts restore their previous permissions on
  normal exit and exceptions. Lists add grants, while `replace([...])` replaces
  only its category; `[]` retains an inherited list and `replace([])` clears it.
  An additive list preserves an inherited unsafe value in any category;
  replacement can enable checks. No permission leaks into unrelated contexts.
- **AC13:** Existing execution-whitelist adapters retain execution-only behavior
  through the shared implementation. Supplying both a policy and the old
  execution argument on one call is an error before side effects, with guidance
  to consolidate. Local instantiate grants and nested execution contexts remain
  supported and do not silently authorize config sources.
  With execution checks enabled, instantiate rejects authorization-API targets
  even under exact grants or aliases, before they can create or enter a policy.
  The old execution unsafe constant aliases the shared value. No parallel
  main/Compose unsafe-source argument is introduced.
- **AC14:** A successfully discovered namespace-only plugin remains available and
  emits a visible deprecation warning identifying it and linking to the migration
  guide. A plugin with a working entry point does not receive that warning merely
  because its code remains in `hydra_plugins`.
- **AC15:** Following the migration guide lets a plugin author declare the entry
  point, retain configuration registration, reinstall, and verify discovery
  without relying on legacy namespace discovery.
- **AC16:** An authorized SearchPathPlugin can add an organization config source
  and supply higher-priority `hydra/env` defaults without a duplicate source grant.
  An additional undeclared source requested by ordinary composed configuration,
  including that environment profile's config, remains subject to authorization.
- **AC17:** Files and groups beneath a filesystem or package source root remain usable,
  also through links, including links that lead outside the root. In Hydra 1.4,
  traversal and absolute-path escapes produce an immediate error before config-content
  reads or directory listings through that source. Hydra and `pkg://` configs work when
  an installer creates the package as links.
- **AC18:** Traversal, absolute-path escapes, and sibling directories with a shared
  textual prefix are rejected, including `..` after a link. Applicable Windows drive and
  UNC cases are covered on Windows. Archive-backed package lookups cannot reach siblings
  outside the selected package's resource subtree, even inside the same archive.
- **AC19:** Config/group lookup and listing cannot bypass a refusal enforced during
  loading. A link to a directory does not authorize a config to select that directory as
  a source.
- **AC20:** Documentation states the stable-filesystem assumption and that links are
  followed. It does not claim protection against concurrent filesystem replacement.
- **AC21:** Unauthorized external plugins are refused before discovery imports
  them. Trusted application registration authorizes its class without unrelated
  unauthorized discovery; built-in Hydra plugins need no duplicate grants.
  Entry-point-name selectors work in policies and comma-separated or repeated
  CLI arguments. Ambiguous names fail before importing any candidate plugin.
  The shared unsafe plugin value permits otherwise unauthorized entry-point
  loads while retaining class validation and namespace discovery settings.
  Compose rejects changes requiring new discovery before importing anything.
- **AC22:** Normal context exit, exceptions, and failed initialization restore
  prior Hydra-owned plugin registry visibility and permissions. Later contexts
  cannot inherit authority merely from cached registrations or imports.
- **AC23:** Supported worker/bootstrap paths establish the effective policy
  before discovery and composition, without converting job config data into grants or
  broadening the originating permissions. This holds for every policy field. A policy
  given to `hydra.main()` or an initializer applies in threads that the application
  starts during it.
- **AC24:** Disabling legacy namespace discovery prevents Hydra's namespace-scan
  imports. Authorized entry-point plugins can still reside under `hydra_plugins`.
- **AC25:** Framework-owned `hydra.main()` and the initialize family accept the
  shared policy before source/plugin initialization. Execution-only local
  grants or resets do not change source or plugin permissions.
- **AC26:** Under a checked plugin policy an installed official plugin works without
  a grant, one that is not installed causes no error, and a different package that
  registers an official plugin's name is not granted by the default. A release below
  the minimum version is not granted by default, and the message says how to upgrade.
  `replace([])` refuses the official plugins. A class of the wrong plugin type is
  refused before it is constructed. An unknown selector lists the installed plugins.
- **AC27:** A variable in `hydra.job.env_set` that is not in `allowed_env_vars` warns
  and is set in 1.4 by default. Once the field is a list, and by default in 1.5, it is
  an error before any variable is set or the job starts. The value that `env_copy`
  copies is exempt. The check runs before the first job is submitted and again in the
  job. A variable set by a command-line override is checked too, also when
  `authorize_from_overrides=True`.
- **AC28:** A relative or bare path in `allowed_search_path_entries` is an error when
  the policy is created. A `caller://` entry keeps its meaning after the working
  directory changes, including through `hydra.job.chdir`.
- **AC29:** The authorization page states the limits listed in R6.
- **AC30:** A command that is not in `allowed_commands` warns and runs in 1.4 by
  default, and is refused before it starts once the field is a list or in 1.5. A list
  and its `shlex.join` text match each other, and different lists never match. A list in
  the policy behaves as its text.
- **AC31:** With only default grants, the hardening tests of R18 pass for every official
  plugin: no tested config value runs code. Ordinary settings of these plugins keep
  working. CMA-ES without `storage`, and other samplers with it, need no grant.
- **AC32:** With only default grants, a config cannot make Hydra write outside `outputs`
  and `multirun`, or make an official plugin pass on a path outside them. Tests cover
  `..` in each setting that forms a path, links beneath an output folder, a linked
  `outputs`, handlers built under `formatters`, handler properties, and drive, UNC and
  junction cases on Windows. A log file name that does not end in `.log` or `.txt` is
  refused. A folder given by policy, by `--authorize-output-dir` or by a typed
  `hydra.run.dir` works. 1.4 warns by default and still writes.
- **AC33:** A typed output folder whose text contains `${` does not authorize it.
  `authorize_output_path` returns the resolved path that it checked.
- **AC34:** A log handler with a formatter that is not a `logging.Formatter` is refused.
- **AC35:** Without an outer policy, `strict()` in 1.4 behaves as the 1.5 defaults do.
  Its documentation states what it still allows. `unsafe_disable_all_checks()` disables
  every category and warns once per run. Ray and RQ refuse with a clear message until
  they support policies.
- **AC36:** One message lists all unauthorized items that are visible at that point.
  `--info authorization` shows every category and its state.

## Constraints and exclusions

- Reuse existing source-selection and initialization mechanisms where possible.
  Do not introduce a second registry that callers must maintain in parallel with
  their config-source list without a demonstrated need.
- Organizations are responsible for arranging trusted startup authorization of
  their plugins through Hydra's general authorization interface. Designing an
  organization-specific automatic authorization or discovery mechanism is out of
  scope; organization membership or naming does not itself grant permission.
- Do not require config packages to reside in site-packages or require users to
  understand packaging. A `.pth` startup-execution argument does not establish
  that arbitrary importable development directories are already compromised.
- Do not interpret execution-target grants as source grants. Both permission
  categories may share an authorization object and context mechanism.
- Authorized plugins, custom source implementations, import hooks, registered
  resolvers, and authorized Python code remain trusted. This feature does not
  infer every custom plugin's import behavior or mediate its internal execution.
  The exact integration and honest limits must be documented by the HLD.
- Do not change supported Python versions, CI matrices, packaging, release
  automation, source lookup precedence, or existing execution-policy promises
  merely to implement this feature.
- Product documentation and a user-facing news fragment belong to the eventual
  implementation. These planning files alone are developer documentation.

## Approval boundary and next work

Acceptance of these requirements must explicitly cover all-source authorization,
framework usability, Compose boundary and unsafe option, shared authorization object,
plugin lifecycle and worker propagation, staged migration, the accepted basic
containment boundary, and authorization of environment variables, commands and output
folders. An accepted requirements document is not an architecture approval or an
implementation-ready plan.

The HLD must resolve major interfaces, matching/normalization, trusted source
provenance, migration activation, and operation scope. The implementation plan
must resolve the engineering details and own the only delivery slice inventory
and code estimates. See [process constraints](supporting/process.md),
[current status](supporting/status.md), and [research](supporting/research.md).
