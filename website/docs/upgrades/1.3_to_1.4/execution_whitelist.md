---
id: execution_whitelist
title: Execution whitelist
---

Hydra 1.4 deprecates resolving config-selected Python targets without an
execution whitelist supplied by trusted Python code. This applies to both
`hydra.utils.instantiate()` and Python logging configured by Hydra.

For the permanent security model and API guidance, see
[Execution whitelist](/docs/advanced/execution_whitelist).

## Migrate an application

Add the expected application and logging targets to `@hydra.main()`:

```python
import hydra

@hydra.main(
    config_path="conf",
    config_name="config",
    execution_whitelist=("my_app.*",),
)
def my_app(cfg):
    ...
```

Standard-library and Hydra targets require exact entries. Replace entries such
as `os.*` or `hydra.utils.*` with the specific targets the application needs.
Application and third-party package wildcards remain supported.

Hydra automatically permits targets used by its built-in logging
configurations. Add application-defined handlers, formatters, filters, queues,
and listeners explicitly.

The execution whitelist controls which logging components configuration can
select. It does not sandbox an authorized component's behavior. The
[output folders](/docs/advanced/authorization#log-files) control where log files can be.

## Migrate direct calls

Pass expected targets to direct `instantiate()` calls:

```python
from hydra.utils import instantiate

model = instantiate(
    cfg.model,
    _execution_whitelist_="my_app.models.*",
)
```

If a framework or helper calls `instantiate()` internally, wrap the call in a
trusted scope:

```python
from hydra.utils import execution_whitelist

with execution_whitelist("my_app.*"):
    framework_function(cfg)
```

## Explicit execution authorization

Trusted Python code can explicitly whitelist execution helpers, including code
evaluation, process launchers, loaders, callback dispatch, and ordinary callable
wrappers. This accepts the behavior their arguments can request. Direct access
to existing code or authorization state remains restricted. See
[Restricted targets](/docs/advanced/execution_whitelist/restricted_targets).

Explicitly authorizing an environment-mutating target accepts its process-wide
effect. Ordinary built-in file logging keeps working without application
permissions; other logging targets are not authorized by that default allowance.
All existing no-whitelist restrictions remain in place.

## Temporary legacy behavior

Hydra 1.4 warns when it resolves config-selected targets without an execution
whitelist. This legacy mode requires trusted configuration, as Hydra 1.3 does.
Its blacklist is not guaranteed to prevent all attacks and must not be relied
on as a security boundary.

Hydra 1.5 will remove legacy mode and its blacklist fallback. Applications must
provide an execution whitelist or explicitly disable checks. Protected-target
restrictions will remain when using a whitelist.

## Explicit unsafe opt-out

In Hydra 1.4 and 1.5, if unrestricted resolution is intentional and all relevant
configuration is trusted, pass `UNSAFE_DISABLE_EXECUTION_CHECKS` explicitly.
This disables both whitelist and blacklist checks and should not be used as a
routine migration.
See [Restricted targets](/docs/advanced/execution_whitelist/restricted_targets)
for the implications of disabling these checks.
