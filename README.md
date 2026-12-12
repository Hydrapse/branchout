# Branchout

[中文使用说明和能力边界](docs/zh-CN.md) · [Validation](docs/validation.md) · [Backends](docs/backends.md)

Branchout runs multiple continuations from one coding agent decision. It saves the conversation prefix together with the matching filesystem state. Pick a request, add an optional intervention, and let new Claude Code or Codex sessions explore the suffix independently. The parent may keep running.

**Status** — Research preview for trusted Linux environments. The local workflow uses official clients, a small set of repository tools, and [SPROUT](https://github.com/RISE-X-Lab/SPROUT/tree/6b73b753d27d1829630f0f840e11d749f4f49dac) checkpoint and journal code. It does not implement GRAFT training.

## Try it without an API key

On Linux with Git, Bash, uv, Node.js and npm, run the commands below from the project root. Setup needs network access and installs Python 3.12 dependencies and pinned clients locally. Use a fresh state directory for every demo.

```bash
bash setup.sh
state="$(mktemp -d)"
./branchout.sh demo-batch --store "$state" --agent codex \
  --live-fork --count 4 --parallel 2
./branchout.sh points --store "$state" parent
./branchout.sh verify --store "$state" branch-0001
cat "$state/batches/branch/report.json"
```

Switch `--agent codex` to `--agent claude` to test Claude Code in another empty store. To exercise native forks, a branch of a branch, a new user turn after completion, and upstream Requests tests, run `./branchout.sh demo --live-fork --store "$(mktemp -d)"`.

The demo holds the parent at request 4 after writing and reading a helper. Children restore that file and the two tool results, then edit and check the project. A deterministic local HTTP service chooses UTF-8 when given the hint and UTF-16 otherwise. The clients, MCP calls, file edits, sessions, and tests are real. The pass counts test plumbing only. They say nothing about model quality.

## What works

| Capability | Scope and validation |
| --- | --- |
| Local Claude Code and Codex | Tested with Claude Agent SDK 0.3.341 and Codex 0.177.1. Each ran 32 children with a peak of four concurrent children in the controlled test. No paid inference was tested. |
| Live or completed parent | Fork from a published request number. `fork --at end` adds another user turn. Nested forks work. |
| Interventions | One optional hint per child, attached to its first logical model request. Retries of that request retain it. Actions caused by a hint remain in history. |
| Verifier | A fixed command checks a fresh copy of each final state. A completed rollout and a passing grade are recorded separately. |
| Directory snapshots | New workspace per run, SHA-256 checks, Linux reflinks when available and full copies otherwise. No host isolation. |
| Podman/Btrfs | Experimental disk-only backend via SPROUT. The bridge was tested with a directory double. A real Podman/Btrfs host is still needed for validation. |
| Harbor | Read the subset of task metadata supported by the pinned SPROUT parser. No Harbor trial or plugin integration. |
| Remote queue | A separate submitter for **existing native SPROUT jobs**. PostgreSQL tests cover submission, deduplication and claiming. Local Claude/Codex runs cannot be placed on this queue. |
| Out of scope | Process memory, arbitrary pause/resume, halfway tool calls, model KV cache, remote side effects, distributed Claude/Codex workers, automatic policy optimization, slime and RL training. |

## Run your own experiment

Use a trusted, self-contained checkout with no private material. The initial copy includes ignored files, untracked files and Git metadata. Keep the store outside the checkout. Model calls to your endpoint may incur charges. The adapters use explicit provider configuration and never import browser or subscription logins.

For Codex, set `CODEX_MODEL` and `OPENAI_API_KEY` in the environment. Choose a project with a meaningful verifier.

```bash
state="$(mktemp -d)"
repo=/absolute/path/to/trusted/project
api=https://api.openai.com/v1
./branchout.sh start --store "$state" --id base --repo "$repo" \
  --agent codex --model "$CODEX_MODEL" --api-base "$api" --key-env OPENAI_API_KEY \
  --prompt 'Fix text body length. Preserve bytes and seekable streams.'
./branchout.sh points --store "$state" base
```

For Claude Code, use `--agent claude --model "$CLAUDE_MODEL" --api-base https://api.anthropic.com --key-env ANTHROPIC_API_KEY`. Reuse the same provider and key setting for forks. A compatible endpoint must stream full Anthropic Messages or OpenAI Responses requests. Keep native session data in the same store.

Choose an existing number from `points`. Request 4 means *before* the fourth model response, with all earlier tool results closed. To branch while `start` is running, use the same store in another shell and set `--wait` to the maximum seconds to wait for publication.

```bash
./branchout.sh batch --store "$state" --from base --at 4 --id trial \
  --count 4 --parallel 2 --wait 60 --api-base "$api" --key-env OPENAI_API_KEY \
  --hint 'Count UTF-8 bytes.' --hint '' --hint 'Check partial streams.' --hint '' \
  --grade-argv '["python3","-m","pytest","-q"]'
./branchout.sh trace --store "$state" trial-0001 --at 1
./branchout.sh fork --store "$state" --from trial-0001 --at end \
  --id review --prompt 'Review the change against the task.' \
  --api-base "$api" --key-env OPENAI_API_KEY
```

Omit `--hint` for unconditioned sampling. A single hint applies to all children, or supply exactly one per child, using an empty string for control. For just one continuation, use `fork --from base --at 4 --hint '...'` with the same store, API base and key options. `--max-steps` limits distinct model requests and `--timeout` bounds client time per child. Defaults are 40 requests and 300 seconds. No automatic retry of failed children. An incomplete batch exits with code 2. A nonzero verifier exit records a failed grade while preserving the rollout.

## What gets restored

```mermaid
flowchart TD
    A["Agent tool results"] --> B{"All calls closed?"}
    B -->|No| C["Reject cut"]
    B -->|Yes| D["Bind prefix, settings and disk state"]
    D --> E["Publish numbered point"]
    E --> F["Parent requests next decision"]
    E --> G["Restore a fresh child"]
    G --> H["Rebuild history and apply optional hint"]
    H --> I["Run suffix"]
    I --> J["Verify a disposable copy"]
    I --> B
```

The model relay records the messages or input, selected request settings and tool results. SPROUT supplies `Checkpointer`, `Snapshot`, `JournalWriter`, `read_prefix` and rollback validation. Branchout binds their outputs and publishes a point only after a successful capture. Changed metadata, missing tool results, or an unavailable snapshot stop recovery. The client adapters use Claude `forkSession` or Codex `thread/fork` and `thread/inject_items` where applicable. Early cuts can start a fresh session with a reconstructed prefix. These are logical continuations. They do not preserve hidden client state or guarantee identical model outputs.

## Trust and operations

- Directory mode copies files. Project code, hooks and tests can still act with the host user's permissions. Run only trusted projects in a dedicated environment. Use operator-controlled, preferably external, verifiers. `--check-argv` exposes one fixed check to the agent. `--grade-argv` runs separately after completion. Each check has a 60 second limit.
- The model-facing tools are `list_files`, `read_file`, `write_file`, `replace_text` and optional `run_check`. Arbitrary shell access and arbitrary MCP tools are outside this adapter's scope. Compaction, incomplete history or unsupported tool changes can prevent a fork.
- Stores include source copies, logs, prompts, responses, hints and native client state. Protect them like the original project. Never publish a store. Keep the original paths and client versions for repeat runs. Full hashing and directory copies can dominate large workloads. No automatic snapshot garbage collection or multi-tenant scheduling is provided.
- See [validation and replay](docs/validation.md) for test commands, [backend setup](docs/backends.md) for optional integrations, and [the Chinese guide](docs/zh-CN.md) for the decision-boundary example.

## License

[Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for attribution. SPROUT, Requests, the Claude Agent SDK and Codex are installed separately under their respective terms. Branchout is an independent project.
