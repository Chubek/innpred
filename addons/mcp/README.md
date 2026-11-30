# InnPRED MCP and remote control

The add-on runs with Python 3.11+ and the standard library on Linux. Each instance manages one operator-selected TOML or InnML profile. Start with stdio from the repository root:

```sh
python3 -m addons.mcp.server --stdio --profile examples/profile-offline.toml
```

For an MCP client, set its command to python3, its working directory to the repository root, and its arguments to the arguments above. Remote clients use Streamable HTTP at the configured endpoint, MCP protocol version 2025-06-18, with POST JSON responses. Session IDs are unnecessary. GET streaming and browser-origin requests are disabled. With bearer authentication, configure the client's Authorization header as Bearer followed by the MCP secret.

## Install

```sh
./bin/deploy-mcp.sh --config InnPREDMCP.json --dry-run
./bin/deploy-mcp.sh --config InnPREDMCP.json --override postpone-init=false
```

The launcher honors `PYTHON` (default `python3`), adds the checkout to `PYTHONPATH`, and leaves the working directory unchanged, so relative `--config` and `--profile` paths resolve from where you invoke it.

The deployment bundle includes the InnML Python package. If any configured input uses InnML, [build and install the native reader](../../innml/README.md) on the destination. Put it on the service's PATH or deploy with `--innml-reader /absolute/path/to/innml-reader` (JSON key `innml_reader`). Pass `--profile` with the absolute destination path to your InnML profile and provision its modules and inputs there before deploying. TOML and JSON alone do not require the reader.

For an existing remote Linux account with a verified SSH known-hosts entry, working user systemd manager and Python on PATH:

```sh
./bin/deploy-mcp.sh --type ssh --address host.example --user timerlate \
  --host-kind ssh --host-key ~/.ssh/id_ed25519 --ssh-port 22 \
  --daemonize true --init-sys systemd --postpone-init false \
  --endpoint mcp --mcp-port 8888 --mcp-auth none \
  --reverse-proxy cloudflared --proxy-target control \
  --control-port 8833 --control-auth password --control-endpoint /mcp/cmd \
  --control-script addons/mcp/control/basic.sh --kronize-scraper true --scrape-delay 1h
```

The sample IP in the request is outside the IPv4 range. Supply your host's actual name or address. The host-key option selects the SSH **client identity** for ssh -i. A .pub identity requires the matching private key in the agent. Server identity is checked against known_hosts. Deployment bundles only the add-on, core Python modules, the selected control client script and offline example inputs. Set --profile to an absolute path already provisioned on the destination for your actual property, including its trusted scripts and data. Install Playwright separately there if your profile selects the optional browser.

Both deploy.sh in this directory and bin/deploy-mcp.sh accept the same flags. Run --help to list options. JSON keys accept hyphens or underscores. Precedence is defaults, JSON file, ordinary flags, then repeatable --override key=value. --dry-run prints resolved configuration without contacting the host. --type docker --address CONTAINER installs with docker exec. Use --init-sys none --daemonize false to run in the foreground. --postpone-init true installs files and, for systemd, writes units without starting them. To activate the selected services later, repeat deployment with --postpone-init false.

The destination account owns ~/.local/share/innpred-mcp with releases, a current symlink, persistent example data and mode-600 credentials.env. Credentials persist across redeployments. User services are innpred-mcp.service, optional innpred-scrape.timer, and optional innpred-tunnel.service. To inspect startup or find the Cloudflare quick tunnel URL, use journalctl --user -u innpred-tunnel.service or -u innpred-mcp.service. Install cloudflared on the destination before enabling the tunnel. User services that must survive logout need a persistent user manager. Use one scheduler per profile. The timer starts audited cycles at the chosen delay and InnPRED applies its own live refresh gate.

## Control

On the destination host:

```sh
cd ~/.local/share/innpred-mcp
set -a
. ./credentials.env
. ./current/control.env
set +a
./current/control.sh '{"command":"help"}'
curl --fail-with-body -u "innpred:$INNPRED_CONTROL_SECRET" \
  -H 'Content-Type: application/json' \
  -d '{"command":"diagnostics_read","arguments":{"kind":"audit","limit":5}}' \
  "$INNPRED_CONTROL_URL"
```

Use the authenticated HTTPS tunnel URL plus the configured path when calling from outside the host. The two listeners have independent ports, addresses and credentials. Defaults bind both to 127.0.0.1. Auth none requires loopback and a loopback Host header. Cloudflared publishes one authenticated listener. With --proxy-target auto it selects MCP when authenticated and control otherwise. For a private connection, SSH port forwarding also works. When binding an authenticated listener to a network interface directly, terminate TLS upstream before sending credentials over an untrusted network.

For interactive Telnet control, enable --telnet-control true --telnet-port 8834, connect to 127.0.0.1:8834, enter the control secret when prompted, and send the same JSON commands one per line. For remote use, forward that loopback port over SSH. Telnet provides control of the running service. Installation uses SSH, local execution or Docker.

## Operations

MCP tools/list and the HTTP help command return the names, descriptions and argument schemas. Both interfaces operate on the same managed supervisor.

| Task | Tools |
| --- | --- |
| Inspect or update source, browser, budgets, dates, thresholds, schedule, model settings | profile_read, profile_update |
| Supply occupancy, history or market feed | input_read, input_write |
| Validate, compile or inspect the dependency graph of a configured InnML document | innml_check, innml_compile, innml_deps |
| Start an audited cycle or continuous scheduler, inspect it, stop it | cycle_start, service_start, service_status, service_stop |
| Inspect source capabilities, parse HTML, run individual acquisition stages | market_provider, page_parse, market_discover, market_collect, market_normalize |
| Inspect archived market snapshots and coverage | market_cycles, market_snapshot |
| Evaluate history or try occupancy and model changes on an archived market | history_backtest, model_fit, forecast_preview |
| Inspect forecasts, models, audit or ring events | diagnostics_read |
| Verify or repair committed outputs, the canonical store and the archived market | commit_verify, commit_repair |
| Inspect operator-supplied sanitized capture envelopes offline | capture_verify |

For example, send `{"command":"profile_update","arguments":{"changes":{"forecast":{"nights":2,"guest_counts":[2,3]},"model":{"l2":0.5}}}}`. Updates validate with the core profile loader before atomic replacement and rewrite TOML formatting. Filesystem paths, provider selection, credentials, executable hooks and the durable event/cycle/dedup/commit state files are operator settings provisioned on the host. Editable source settings include authorization attestation, evidence level, conversion declarations, coverage strategy, timestamp policy and hook controls; model settings include backtest folds and minimum training rows. Editable bounded-recovery settings are `paths.message_journal_tombstone_limit` (1–1000000, default 8192 acknowledgements), `paths.occupancy_events_rotation_files` (0–64, default 5), and `paths.occupancy_events_max_line_bytes` (1–16777216, default 1048576). Conversion tables are TOML inline-table arrays, validated by the core loader. Filesystem paths including capture and durability paths remain host-provisioned, not remotely editable. An attestation is not a grant of permission, and hook controls are not an adversarial security boundary. The control script is a deployment-selected **client** used by the timer. HTTP requests can invoke only catalogued operations. Run one server process for each profile. Job handles and manual-stage inputs are local to that process. Manual collection consumes the existing live request and refresh budgets. Manual normalization and forecast previews do not publish. Use cycle_start for a published, audited forecast, poll service_status, then inspect audit and forecast by cycle ID.

`commit_verify` compares forecast, model, audit, the archived market snapshot, the commit record and, when configured, the canonical SQLite row and market projection against one validated cycle record. `commit_repair` rebuilds drift from that record, refuses independently valid conflicting authorities, and requires the managed supervisor to be stopped; it cannot recover without a usable record. Both report the same JSON status as the `--verify` and `--repair` CLI modes. Independent files, databases, cursors and side effects remain separate transactions, so another repair can be needed after a crash. `capture_verify` inspects only the configured `source.compatibility_capture_dir`; each envelope must carry the literal `sanitized: true` operator attestation, and the conservative privacy screen cannot prove complete sanitization. It establishes no live compatibility and never reads the network. A missing capture directory reports `status: missing`.

### InnML

For a checkout with the reader built, start `python3 -m addons.mcp.server --stdio --profile examples/innml/profile-offline.innml`. These tools take an optional `kind`: `profile` (default), `market` (file-provider feed), `occupancy` (file-backed snapshot), or `history`. They use the paths configured by the operator; callers cannot supply paths or source text.

- `innml_check` validates the selected document against its InnPRED contract and reports `kind`, `status`, and `composed`. Check data inputs individually; checking the profile does not open them.
- `innml_compile` returns `kind`, evaluated `data`, and `composed`. Relative data paths retain their original spelling.
- `innml_deps` returns `kind` and deterministic `dependencies` with canonical `importer` and `imported` paths.

These tools do not start jobs, execute hooks, fetch market data, or write operational state. InnML errors retain their text and include a structured `diagnostic` under MCP `structuredContent` or in the HTTP control error body. For example, send `{"command":"innml_deps","arguments":{"kind":"market"}}` to the control endpoint.

`profile_read` and `input_read` return evaluated data from composed documents. `profile_update` and `input_write` can atomically replace validated literal InnML documents; they reject documents with declarations or imports. Edit composed sources on the host.
