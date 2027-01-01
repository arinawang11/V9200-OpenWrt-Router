# Contributing

**English** | [简体中文](CONTRIBUTING.zh-CN.md)

## Before Reporting an Issue

Check the symptom-to-fix matrix in [`docs/en/troubleshooting.md`](docs/en/troubleshooting.md) first — most known field issues are documented there.

When opening an issue, please attach:

1. Host kernel version: `uname -a`
2. Switch driver version: `lsmod | grep ice_sw` or `dmesg | grep ice_sw`
3. Interface list: `ip link show` (**sanitized first**)
4. Relevant check outputs from `docs/en/troubleshooting.md`
5. Relevant log excerpts (`nat.log` / `dnsmasq.log`)

## Strictly Prohibited Submissions

PRs containing any of the following will be closed immediately:

| Category | Reason |
|---|---|
| Real private/public IPs, MACs, or hostnames | Privacy & security |
| Private keys, TLS certs, credentials, or hashes | Security |
| Vendor firmware (`.stk` / `.bin` / `.img`) | No redistribution rights |
| NDA / confidential vendor documents, internal doc IDs, or proprietary SDK code | Legal & NDA compliance |
| Decompiled / disassembled proprietary artifacts | Legal risk |
| Vendor binaries (`natd`, `HWM.EXE`, etc.) | No redistribution rights; submit build scripts/patches instead |

`.gitignore` catches common mistakes, but **always scan your staged diff before committing**:

```sh
git diff --cached | grep -nE '([0-9]{1,3}\.){3}[0-9]{1,3}|([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}'
```

## Coding Style

- **Shell**: POSIX `sh` without bashisms; every script must be **idempotent**.
- **Configuration**: environment-specific values live in env/config files, never hardcoded.
- **Comments**: explain **why**, not just **what**.
- **Docs**: keep English (`docs/en/*.md`) and Simplified Chinese (`docs/*.md`) documentation in sync.

## Pull Request Workflow

1. Fork → feature branch
2. Self-verify: `sh -n` on shell scripts, `python3 -m py_compile` on Python scripts, `node --check` on Web UI JS, plus live-hardware validation
3. Clearly state in the PR description which layer changed, why, and how it was verified
