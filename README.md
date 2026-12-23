# tarkan

Runs Claude Code on your own server, one isolated VM per ticket. You send a task,
turn your machine off and come back to a pull request.

Built on [Agent Substrate](https://ate.dev). A personal project, so expect rough edges.

<details>
<summary><b>How it works</b></summary>

```
your machine            server
tarkan task send  --->  dispatcher  --->  VM "proj-123": claude, your repo, postgres...
```

- **Agent**: a directory with an `agent.yaml` and a `Dockerfile`. Says what is in the VM
  and which sites it may reach.
- **Template**: a built agent, with a snapshot of the VM after its first boot.
- **Actor**: a VM started from that snapshot. Use one per ticket: it keeps its files and
  its conversation, and sleeps between tasks.

The VM never sees your tokens. It sends placeholders, and a gateway outside the VM swaps
in the real ones. Every host you did not allow is blocked.

</details>

<details>
<summary><b>Install the server</b></summary>

Linux with KVM, Docker, Go 1.27+, Python 3.11+ (with venv), kubectl and git. The default
three workers take about 20 GB of RAM.

```bash
git clone https://github.com/m4tz4w/tarkan ~/tarkan    # next to ~/.tarkan
cd ~/tarkan
./install.sh --check
./install.sh
```

Change the number and size of the workers in `~/.tarkan/config.yaml`, then:

```bash
tarkan apply
```

To keep the dispatcher running, install the service as described in
[dispatcher.service](dispatcher/dispatcher.service). It listens on the server's Tailscale
address.

</details>

<details>
<summary><b>Add an agent</b></summary>

`~/.tarkan/agents/coder/agent.yaml`

```yaml
space: private              # agents in one space share their secrets
access: [claude, github]
services: [postgres, redis] # optional, on localhost in the VM
resources: {cpu: 2, memory: 4Gi}
```

`~/.tarkan/agents/coder/Dockerfile`

```dockerfile
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y python3 git curl ca-certificates
RUN curl -fsSL https://claude.ai/install.sh | bash \
 && cp -L /root/.local/bin/claude /usr/local/bin/claude
RUN useradd -m agent
USER agent
RUN git clone https://github.com/you/project /home/agent/project
WORKDIR /home/agent/project
```

tarkan needs `python3`, `claude` and a user other than root in there. The rest is up to
your project.

```bash
tarkan apply                        # creates the space
tarkan secret set private/claude    # an API key from the Claude Console
tarkan secret set private/github    # a personal access token
tarkan build coder
```

Optional files next to the Dockerfile:

- `PROMPT.md`: added to Claude's system prompt
- `warmup.sh`: runs once during the build, before the snapshot. No internet.
- `setup.sh`: runs once in every new actor, before its first task

Existing actors stay on the build they started from.

</details>

<details>
<summary><b>On your machine</b></summary>

Python 3.11+ and Tailscale. In a clone of this repo:

```bash
python3 -m venv ~/.local/share/tarkan/venv
~/.local/share/tarkan/venv/bin/pip install -e .
mkdir -p ~/.local/bin ~/.config/tarkan
ln -s ~/.local/share/tarkan/venv/bin/tarkan ~/.local/bin/tarkan   # must be in PATH

echo 'http://<tailscale ip of the server>:8090' > ~/.config/tarkan/dispatcher
echo 'coder' > ~/.config/tarkan/agent      # the default agent
tarkan task check
```

To send work from Claude Code by saying "send it to the worker":

```bash
mkdir -p ~/.claude/skills
ln -s "$PWD/skills/send-to-worker" ~/.claude/skills/send-to-worker
```

</details>

<details>
<summary><b>Send work</b></summary>

```bash
tarkan task send proj-123 "Fix the failing login test and open a PR"
tarkan task send proj-123 --file plan.md
tarkan task status proj-123
tarkan task list
tarkan task cancel proj-123
```

The agent is the one named in a `.tarkan` file in your repo, or else in
`~/.config/tarkan/agent`. `--agent` overrides both.

Sending again to `proj-123` continues the same conversation. `--new` starts a fresh one
in the same VM.

The dispatcher keeps its task list in memory, so a restart empties it. The VMs and what
they pushed are not affected.

</details>

<details>
<summary><b>All commands</b></summary>

| | |
|---|---|
| `tarkan init` | create `~/.tarkan` (install.sh does it) |
| `tarkan apply` | workers and spaces, as in `~/.tarkan`; `--dry-run` only prints |
| `tarkan secret set SPACE/NAME` | save a token |
| `tarkan render AGENT` | show what an agent turns into, changes nothing |
| `tarkan build AGENT` | image, template, snapshot |
| `tarkan task ...` | `send`, `list`, `status`, `cancel`, `check` |

</details>

<details>
<summary><b>Your own blocks</b></summary>

`access` and `services` in `agent.yaml` name small YAML files, called blocks. The
[built-in ones](src/tarkan/blocks) are `claude`, `github`, `jira`, `postgres` and `redis`.
Put your own in `~/.tarkan/blocks/access/` or `~/.tarkan/blocks/services/`. One with the
name of a built-in block replaces it.

`~/.tarkan/blocks/access/gitlab.yaml`

```yaml
env:
  GITLAB_TOKEN: placeholder      # what the VM sees
egress:
- hosts: [gitlab.com]
  header: PRIVATE-TOKEN          # the gateway puts the real token here
  secret: gitlab/token           # tarkan secret set private/gitlab
```

</details>
