# InnPRED documentation

This directory documents the data contract, runtime, operations and limits of InnPRED. Start with the repository [README](../README.md) for installation and the offline walkthrough, then use this index.

## Documents

| Document | Description |
| --- | --- |
| [design.md](design.md) | Feed JSON contract, timestamp and normalization semantics, currency isolation and conversion, history row schema, target and features, temporal holdout, expanding-window backtest, exclusions, clamp-aware metrics, residual bands, forecast bounds and `insufficient_data`. |
| [operations.md](operations.md) | Exhaustive TOML key reference with defaults and bounds, CLI modes and exit codes, dotenv behavior, daemon/cron/systemd, trusted hooks and sandbox controls, durability files, canonical output store, retention and troubleshooting. |
| [architecture.md](architecture.md) | Runtime topology: supervisor, broker, eight workers, message flow, checkpoints, duplicate suppression and the blotter/audit split. |
| [c-api.md](c-api.md) | Standalone C ABI v2: function contracts, argument shapes, return codes, memory ownership, feature column order, worked example, build/link/dynamic loading and non-goals. |
| [extraction-compatibility.md](extraction-compatibility.md) | Extraction compatibility matrix, evidence interpretation, synthetic fixtures versus authorized captures, and offline capture verification. |
| [scraping-engineering-report.md](scraping-engineering-report.md) | Scraping remediation scope, authorization and evidence, measured acceptance results and unresolved limitations. |
| [limitations.md](limitations.md) | Legal, data and operational limits, plus responsible-use guidance that applies even after the documented remedies. |

## Historical planning records

These files are retained as the authoritative work orders for earlier remediation runs. They describe planned work, not current user-facing behavior; prefer the documents above for operating guidance.

| Document | Description |
| --- | --- |
| [limitations-remediation-directive.md](limitations-remediation-directive.md) | Work order for the twelve-workstream limitations remediation run. |
| [limitations-followup-directive.md](limitations-followup-directive.md) | Follow-up remediation order for the second swarm run. |
| [scraping-remediation-directive.md](scraping-remediation-directive.md) | Work order for the comprehensive scraping-subsystem remediation run. |

## Suggested reading order

1. [design.md](design.md) — understand the inputs and the forecast before configuring anything.
2. [operations.md](operations.md) — configure and run a profile, then learn the recovery and retention model.
3. [architecture.md](architecture.md) — understand the process topology and failure behavior when operating a long-running supervisor.
4. [limitations.md](limitations.md) — read before acting on any forecast or scaling acquisition.
5. [extraction-compatibility.md](extraction-compatibility.md) and [scraping-engineering-report.md](scraping-engineering-report.md) — review the evidence when evaluating page extraction.
6. [c-api.md](c-api.md) — only if you are embedding the numeric routines.

## Related material outside this directory

- [Examples](../examples) — the offline file feed, history, occupancy and profile templates.
- [MCP and curl server](../addons/mcp/README.md) — optional remote control for profiles, acquisition, forecasts, supervisor controls, commit verification and capture inspection.
