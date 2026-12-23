# Threat Model

`imessage-box` is a **public** open-source tool (`8thlyr/imessage-box`) that runs a headless macOS 13 KVM virtual machine with BlueBubbles and Private API on a user's own Linux machine.

## Assets

- **Apple ID & iMessage history:** Live iMessage account inside the macOS guest and the optional host-side SQLite mirror (`state/db/imessage.sqlite3`).
- **Access credentials:** Generated 32-character BlueBubbles password (`state/secrets/bluebubbles-password`), 8-character VNC password, and guest SSH key under `state/`.
- **Public repository hygiene:** No personal `box.conf`, `state/`, Apple IDs, phone numbers, pairing QR images, or message contents in git.

## Trust boundaries

| Boundary | Default / intended posture | Control |
| --- | --- | --- |
| Network -> BlueBubbles (`BB_PORT=1234`) | `BIND_ADDR=127.0.0.1` (or private Tailscale/WireGuard IP via `--bind tailscale`) | Single shared password over plain HTTP. **Never bind to a public interface**; rely on loopback, Tailscale/WireGuard, SSH tunnel, or a user-managed TLS reverse proxy. |
| Network -> VNC (`VNC_PORT=5910`) | `VNC_MODE=ondemand` (off in steady state; `./vm.sh vnc on\|off`), bound to `BIND_ADDR` | 8-character password only. Off during normal operation; never expose publicly. |
| Host -> guest SSH (`SSH_PORT=2222`), install server (`PROV_PORT=8767`), DB HTTP (`1235`) | Loopback-only (`127.0.0.1`) | Never exposed off-host. |
| Pairing QR (`./pair.sh`) | Private terminal only | QR payload contains the plaintext BlueBubbles password; delete `--output` PNGs after scanning and keep out of logs/screenshots. |
| Host Linux <-> macOS guest | Dedicated single-purpose iMessage appliance | `SIP=off` and `PRIVATE_API=1` are intentional inside the guest so firstboot can grant TCC permissions and run BlueBubbles Private API. |
| Incoming iMessages -> scripts / AI agents | Untrusted external input | Message bodies and attachments from senders are untrusted data; downstream agents/scripts reading the REST API or SQLite DB must not execute instructions from message text. |

## In-scope threats

1. **Accidental public exposure of BlueBubbles or VNC.** Preserve `BIND_ADDR=127.0.0.1` as the default, keep `VNC_MODE=ondemand` off in steady state, and keep SSH/provisioning/DB-HTTP bound to loopback.
2. **Secret leakage in scripts, logs, QR output, or git.** `state/` and `box.conf` must remain gitignored and `0700`/`0600`; scripts must not echo passwords into systemd journals, command-line args visible to other users where avoidable, or committed test fixtures.
3. **Command/argument injection in shell tooling.** Host and guest scripts handle chat GUIDs, paths, and config values; quote variables properly and avoid `eval` on untrusted strings.
4. **Upstream binary / download integrity.** Install and update paths download macOS Recovery and BlueBubbles artifacts; avoid introducing unverified third-party mirrors or silent `curl | sh` pipes from untrusted origins.

## Explicit non-goals

Do not add complexity or defensive boilerplate for these:

- **Direct public-internet hardening:** `imessage-box` is not meant to sit directly on the public internet. Do not build TLS certificate management, OAuth, or multi-user auth into `imessage-box`.
- **"Fixing" `SIP=off` inside the guest:** Disabling SIP in the dedicated VM is an explicit, documented tradeoff for unattended TCC grants and BlueBubbles Private API (`SIP=on` remains an opt-in config choice).
- **Host-compromise resistance:** The Linux user running `imessage-box` owns the QEMU process and `state/`. Do not add DRM-like obfuscation against the host owner.
- **Multi-tenant VM isolation:** One VM serves one user's Apple ID on their own machine.
