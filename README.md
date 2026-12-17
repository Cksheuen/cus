# cus

A lightweight, config-driven provider switcher, usage aggregator, and adaptive concurrency/TPS governor for Claude Code (and optional Antigravity CLI/App multi-account isolation).

- **Zero hardcoded providers or secrets**: All custom / relay providers live strictly in your local `~/.config/subswitch/providers.json` (`0600`), never committed to the repository.
- **Shared native history**: Each provider profile keeps isolated auth, settings, and plugins while sharing `~/.claude/projects` so `/resume` works across providers.
- **Machine-global adaptive governor (`cus governor`)**: Loopback-only reverse proxy (`127.0.0.1:18672`) with FIFO admission, token bucket, AIMD/Vegas latency control, `429` cooldowns, `401/403` ban shield, and SSE token usage tracking — ideal for multi-agent / Swarm workloads.
- **Cross-platform**: Supports macOS (`launchd`) and Linux (`systemd --user`).

## Quick Start

```sh
git clone https://github.com/Cksheuen/cus.git ~/cus
cd ~/cus
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

mkdir -p ~/.local/bin
ln -sf ~/cus/subswitch.py ~/.local/bin/cus
ln -sf ~/cus/cusc ~/.local/bin/cusc
chmod +x ~/cus/subswitch.py ~/cus/cusc ~/cus/sagy ~/cus/sagyc
```

## Configure Local Providers (Not Committed)

Copy `providers.example.json` to `~/.config/subswitch/providers.json` (`chmod 600`) and edit with your own endpoints, models, and key sources, or use `cus add`:

```sh
# Example 1: Relay provider using a 0600 key file + custom auth header + governor
mkdir -p ~/.config/subswitch && chmod 700 ~/.config/subswitch
# Save your key into ~/.config/subswitch/relay.key (chmod 600)
cus add -cc --provider relay-main \
  --base-url https://relay.example.com \
  --model provider/primary-model \
  --key-file ~/.config/subswitch/relay.key \
  --auth-header x-relay-api-key \
  --governed

# Example 2: Provider reading API key from an environment variable
cus add -cc --provider custom-api \
  --base-url https://api.example.com/anthropic \
  --model my-model \
  --key-env MY_PROVIDER_API_KEY
```

Supported credential sources per provider entry in `~/.config/subswitch/providers.json`:
- `key_env`: Name of an environment variable holding the API key (never store raw keys in `providers.json`).
- `key_file`: Path to a local `0600` file containing the API key.
- `source`: `"codex:<section>"` to read credentials from `~/.codex/config.toml` `[model_providers.<section>]`.
- `auth_header` (optional): Custom HTTP header name (e.g. `"x-relay-api-key"`).
- `governed` (optional boolean): When `true` and local `cus governor` is healthy, automatically routes through `http://127.0.0.1:18672` with `x-cus-provider` tagging.

## Common Commands

```sh
cus list -cc                                 # List official accounts and configured providers
cus use -cc                                  # Interactive provider picker (TUI)
cus use -cc --provider relay-main            # Switch default provider non-interactively
cus run -cc --provider relay-main -- -p "hi" # One-shot launch with explicit provider
cusc                                         # Launch Claude Code with current selection
cus history -cc --search keyword             # Search shared transcript history
cus resume -cc --session UUID                # Resume a shared session
cus usage -cc --refresh --json               # Aggregate official account usage
```

## Adaptive Concurrency Governor (for Swarm / Parallel Agents)

```sh
# Start in foreground
cus governor --upstream https://relay.example.com --init-inflight 4 --max-inflight 8 --max-rps 2.5

# Install as persistent service (macOS LaunchAgent / Linux systemd --user)
cus governor --install --upstream https://relay.example.com --init-inflight 4 --max-inflight 8 --max-rps 2.5

# Check live RPM / TPS / TTFT / inflight / cooldown status
cus governor --status
cus governor --status --json

# Bypass governor for a single command
CUS_GOVERNOR=0 cus run -cc --provider relay-main -- -p "hi"

# Uninstall service
cus governor --uninstall
```

## Usage HTTP Endpoint (Optional)

```sh
cus serve-usage --port 18671 --min-interval 300
cus serve-usage --install
```

Exposes loopback-only `GET http://127.0.0.1:18671/usage` and `/agy-usage` (reads local cache only; background refresh is rate-limited).

## Tests

```sh
.venv/bin/python -m pytest -q tests
```
