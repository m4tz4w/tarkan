# tarkan

Runs AI coding agents in isolated VMs on Agent Substrate.

- **Server** (Linux): `./install.sh`. `tarkan` prepares agents, `dispatcher` runs them;
  `dispatcher/dispatcher.service` keeps `dispatcher serve` running and says how to install it.
- **Laptop**: only the `tarkan` CLI, to hand over tasks and look at them.

## On a laptop

Needs Python 3.11 or newer and Tailscale. In a clone of this repo:

```bash
python3 -m venv ~/.local/share/tarkan/venv
~/.local/share/tarkan/venv/bin/pip install -e .
mkdir -p ~/.local/bin ~/.config/tarkan
ln -s ~/.local/share/tarkan/venv/bin/tarkan ~/.local/bin/tarkan   # must be in PATH

echo 'http://<tailscale ip of the server>:8090' > ~/.config/tarkan/dispatcher
echo '<agent name>' > ~/.config/tarkan/agent
tarkan check
```

```bash
tarkan send proj-123 "Fix the typo in the README"   # or --file plan.md
tarkan status proj-123
tarkan tasks
tarkan cancel proj-123
```

To let Claude Code do it when you say "send it to the worker":

```bash
mkdir -p ~/.claude/skills
ln -s "$PWD/skills/send-to-worker" ~/.claude/skills/send-to-worker
```
