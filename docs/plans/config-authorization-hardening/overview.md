# Config authorization hardening: overview

## Goals

A config from an author whom you do not trust cannot make Hydra or its official plugins
run code, or write outside the allowed folders. Normal use needs no added permission. See
the [requirements](requirements.md).

## Design in short

The existing policy object gains three lists: environment variables, commands and output
folders. Hydra checks each request just before it acts. A policy is a scope of one thread.
A message says what needs permission and links to a page. See the
[high-level design](high-level-design.md).

## Implementation in short

Seven slices on top of #3651, one pull request each, one at a time. No slice has more than
750 production lines. See the [implementation plan](implementation-plan.md).

## Slices

<!-- awd:slice-table:start -->
| Status | Slice ID | Short description | Production lines | Test lines |
| --- | --- | --- | ---: | ---: |
| ⏳ Pending | `config-authorization-hardening/1` | Follow links in config folders; refuse absolute paths and '..'. | 50–100 | 150–250 |
| ⏳ Pending | `config-authorization-hardening/2` | One table for all lists, one message format, strict() and --info authorization. | 300–450 | 250–400 |
| ⏳ Pending | `config-authorization-hardening/3` | A policy is a scope of one thread and ends with it; a job gets the policy of its run. | 200–350 | 350–600 |
| ⏳ Pending | `config-authorization-hardening/4` | A hydra.searchpath override asks for a source and no longer approves it. | 280–450 | 350–550 |
| ⏳ Pending | `config-authorization-hardening/5` | Recognize official plugins from metadata; allow Colorlog, Joblib and Nevergrad. | 330–480 | 350–550 |
| ⏳ Pending | `config-authorization-hardening/6` | Check environment variables and commands; allow Submitit, Optuna, Ax and RQ. | 280–420 | 400–600 |
| ⏳ Pending | `config-authorization-hardening/7` | Write only inside allowed folders; limit log files and formatters. | 350–500 | 550–850 |
| | **Project total** | Current slices; replaced parents excluded. | **1,790–2,750** | **2,400–3,800** |
<!-- awd:slice-table:end -->

## Next step

The owner approved the requirements, the design and the plan on 2026-12-31, and changed the
rule for threads on 2027-01-01. Slices 1 and 2 are done (#3658, #3659). Slice 3 is next.

Base design: [config source and plugin authorization](../config-source-authorization/overview.md).
