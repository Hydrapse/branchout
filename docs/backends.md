# Backend boundaries

[Home](../README.md) · [中文说明](zh-CN.md) · [Tests](validation.md)

## Local directories

`start --repo PATH` copies an independent checkout. Each request records a digest over path, file type, mode and file content or relative symlink target. The store deduplicates identical trees. A restore makes a new writable tree and checks its digest. Reflinks are attempted per regular file on Linux. Unsupported filesystems use full copies. Directory traversal and hashing still scale with project size. There are no hard links between a writable tree and its snapshot.

A linked Git worktree, an external or absolute symlink, a socket or a device file will be rejected. Changes outside the project, open processes, timestamps, ACLs and external services are outside the restore contract. Use a dedicated trusted environment. A copy of an untrusted checkout cannot contain its behavior.

## Experimental Podman and Btrfs

This path uses SPROUT's `SandboxSession` with the `podman` backend. It requires a Linux host with working rootless Podman, an upstream-compatible Btrfs store, a built `sprout-runtime` binary, and a prepared OCI image containing Python 3 and your repository. Follow the [pinned upstream setup](https://github.com/RISE-X-Lab/SPROUT/tree/6b73b753d27d1829630f0f840e11d749f4f49dac). Branchout does not configure the host or build images.

Save your own JSON configuration outside the repository. Replace the example values with actual paths and a trusted image. Pin by digest when reproducibility matters.

```json
{
  "store": "/mnt/btrfs/sprout",
  "runtime_bin": "/opt/sprout/sprout-runtime",
  "image": "registry.example.org/team/project:experiment",
  "workdir": "/workspace",
  "cpus": 2,
  "memory_mb": 4096
}
```

The Btrfs directory is distinct from the Branchout metadata store. Before using a provider, check the container lifecycle with the opt-in test.

```bash
export BRANCHOUT_PODMAN_TEST=/absolute/path/to/backend.json
.venv/bin/python -m pytest -q tests/test_sandbox.py::test_real_podman
```

This test writes a unique file inside a fresh container, snapshots it, restores it in another container and checks for independent writes. It leaves SPROUT snapshots on disk. Use the same host and store throughout. The operator manages snapshot retention.

```bash
state="$(mktemp -d)"
./branchout.sh start --store "$state" --id root --agent codex \
  --model "$CODEX_MODEL" --api-base https://api.openai.com/v1 --key-env OPENAI_API_KEY \
  --podman-config "$BRANCHOUT_PODMAN_TEST" --prompt 'Inspect the failing tests.' \
  --check-argv '["python3","-m","pytest","-q"]'
```

The client stays on the host in an empty working directory. Repository MCP calls go through a local bridge to the guest. The guest runs a fixed Python dispatcher through SPROUT's command interface. Agent network access in the guest is disabled. The host client still needs access to the configured model provider. Supply instructions explicitly since the client has no host checkout to read. Check and grade argv must resolve inside the image.

A child creates a fresh container from the Btrfs root filesystem snapshot. Each grade uses another fresh container. A missing snapshot or initialization failure stops the run. There is no automatic switch to host execution. `verify` checks snapshot ID, presence and companion image config for this backend. It does not independently hash all guest bytes. Tool payloads must fit the guest command and output limits. Persistent processes, mounted volumes, external services and virtual machine memory are not restored. The physical backend has not been run on the release test machine.

## Native SPROUT Run Store

`queue` operates on a parent job **already in SPROUT's Run Store**. Its point ID comes from that server. A local `points` number or directory snapshot cannot be sent to this path. Provide `SPROUT_RUNSTORE_TOKEN` through the environment.

```bash
./branchout.sh queue --url "$RUNSTORE_URL" --from "$JOB_ID" \
  --point-id "$POINT_ID" --id trial-01 --count 32
```

This sends individual submissions for a recovery point marked available. Retries with the same parent, point, batch name and child index reuse the idempotency key. After a partially successful submission, retry with identical inputs while the point is available. Keep a new batch name for new work. The server is responsible for scheduling and results. `--hint` uses SPROUT's native `user-hint` continuation, whose lifetime follows SPROUT. Local one-request semantics apply only to the local adapters.

## Harbor

`./branchout.sh harbor-info /path/to/task` reads `task.toml`, `instruction.md` and the task layout using the pinned SPROUT parser. It returns instruction, image or Dockerfile, resources, network and verifier metadata. The parser accepts a subset of schema versions 1.0 through 1.4. It rejects unsupported fields and multi-service Compose tasks. This command performs no builds or execution. There is no end-to-end Harbor trial runner for these clients.
