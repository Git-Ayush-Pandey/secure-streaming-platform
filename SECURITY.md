# Security Policy — Secure Real-Time Screen Streaming Platform

> **Last updated:** November 2026  
> **Maintainer:** Project author  
> **Scope:** Local-network deployment of the FastAPI backend, Windows streaming client, and React dashboard

---

## Table of Contents

1. [Overview](#1-overview)
2. [Threat Model](#2-threat-model)
3. [Security Controls](#3-security-controls)
4. [Trust Assumptions](#4-trust-assumptions)
5. [Known Limitations](#5-known-limitations)
6. [Cryptographic Primitives](#6-cryptographic-primitives)
7. [Attack Surface Analysis](#7-attack-surface-analysis)
8. [Incident Response](#8-incident-response)
9. [Future Hardening](#9-future-hardening)
10. [Responsible Disclosure](#10-responsible-disclosure)

---

## 1. Overview

This platform provides **authenticated, encrypted, low-latency screen streaming** over a local area network. It is designed for operator-supervised scenarios (e.g., remote device monitoring, screen sharing in controlled environments) where:

- Only explicitly approved client devices may stream.
- Streaming traffic must be confidential and tamper-evident.
- An administrator retains full visibility and revocation authority over all connected devices.
- The server and admin dashboard are operated on a trusted machine.

### Security Properties Provided

| Property | Mechanism |
|---|---|
| Device authentication | Ed25519 challenge-response (mutual) |
| Traffic confidentiality | AES-256-GCM per-session encryption |
| Traffic integrity | AES-GCM authentication tags |
| Replay prevention | Nonce tracking + timestamp skew checks |
| Session isolation | Per-session HKDF-derived keys (never reused) |
| Admin access control | Localhost-only binding + dashboard token |
| Key-at-rest protection | Windows DPAPI (falls back to `chmod 600` file) |
| Audit trail | Rotating structured log files |
| Resource protection | Per-IP rate limiting + session/connection caps |

---

## 2. Threat Model

### 2.1 System Actors

| Actor | Description |
|---|---|
| **Server** | The FastAPI backend running on a trusted Windows machine on the LAN |
| **Trusted client** | A Windows device that has been approved by the operator; holds a valid Ed25519 private key |
| **Operator** | A human who manages the admin dashboard (localhost only) |
| **Passive attacker** | A device on the same LAN that can observe but not modify traffic |
| **Active attacker** | A device on the same LAN that can observe, capture, replay, and inject UDP traffic |

### 2.2 Attacker Profile (Primary Threat)

The primary threat actor is **an adversary on the same local area network** who:

- Has no prior knowledge of session keys or Ed25519 private keys.
- Does **not** have physical access to the server machine.
- Has standard network tools: Wireshark, netcat, Scapy, etc.

### 2.3 What the Attacker CAN Do

| Capability | Notes |
|---|---|
| Observe all LAN traffic (packet capture) | UDP frames are visible on the wire |
| Replay previously captured UDP packets | Old frames can be re-sent verbatim |
| Send crafted or malicious UDP packets | Arbitrary bytes can be injected |
| Attempt to authenticate with fabricated public keys | Can try to register as a new device |
| Attempt to authenticate with stolen public keys | Public keys are not secret |
| Flood the server with authentication or UDP requests | Denial-of-service via volume |
| Attempt WebSocket connections to the backend port | Port is exposed on LAN |
| Attempt to connect to the admin dashboard port | Port binding controls access |

### 2.4 What the Attacker CANNOT Do

| Goal | Why It Fails |
|---|---|
| **Decrypt streaming traffic** | Session key is derived via X25519 ECDH and never transmitted; without the client's Ed25519 private key an attacker cannot complete ECDH |
| **Impersonate a trusted device** | Requires the device's Ed25519 private key to sign the challenge; the public key alone is insufficient |
| **Replay old frames successfully** | Each frame carries a monotonically increasing nonce; the server rejects nonces it has already seen, plus timestamp skew checks bound replays by time window |
| **Inject fake frames** | AES-256-GCM authentication tags are verified before the frame is processed; forged or modified frames fail tag verification and are discarded |
| **Access the admin dashboard remotely** | The dashboard HTTP port is bound to `127.0.0.1`; connections from any other IP are refused at the OS level |
| **Exhaust server resources without consequence** | Per-IP rate limiting throttles authentication attempts; session and connection caps prevent unbounded resource growth |

### 2.5 Out-of-Scope Threats

The following are explicitly **not** in scope for this threat model:

- Attackers with **physical access** to the server machine.
- Nation-state adversaries with capability to break AES-256-GCM or Ed25519.
- Compromised operating systems or hypervisors on the server.
- Supply-chain attacks on Python dependencies.
- Social engineering of the operator.

---

## 3. Security Controls

### 3.1 Identity Layer (Ed25519 PKI)

Each device generates a unique Ed25519 keypair on first run. The public key is submitted to the server during the initial connection. The server issues a 32-byte random challenge; the client signs it; the server verifies the signature.

**Key properties:**
- Authentication is mutual — the server also presents its Ed25519 public key, which the client can pin.
- Signing uses the Ed25519 private key, which never leaves the client machine.
- A device is only trusted after **explicit operator approval** via the dashboard (Trust-On-First-Use workflow with mandatory approval gate).
- Operators can approve, allow-once, reject, or permanently block any device.

**Server private key protection:**
- The server's Ed25519 private key is stored encrypted on disk using `BestAvailableEncryption` (AES-256-CBC with PBKDF2 passphrase).
- The passphrase itself is protected by **Windows DPAPI** (`CryptProtectData`), binding it to the Windows user account and machine. Even if the filesystem is copied, the DPAPI blob cannot be decrypted on another machine or under another user account.
- When `pywin32` is unavailable (non-Windows environments, CI), the passphrase falls back to a `chmod 600` binary file.
- **Automatic migration:** if an existing plain-file passphrase is detected and DPAPI becomes available, the passphrase is migrated to DPAPI and the plain file is deleted on first access.

### 3.2 Transport Layer (UDP Encryption)

All screen-frame traffic is transmitted over encrypted UDP.

| Property | Implementation |
|---|---|
| Confidentiality | AES-256-GCM encryption of every frame |
| Integrity | GCM authentication tag (128 bits) validated before processing |
| Replay protection | 96-bit random nonce tracked per session; duplicates rejected |
| Timestamp skew | Frame timestamps checked against server clock; frames outside the allowed skew window are dropped |
| AAD | Optional Additional Authenticated Data binds frames to their session context |

Frames that fail GCM authentication are **silently dropped** before any decryption work, preventing oracle attacks.

### 3.3 Session Layer (X25519 + HKDF)

Session keys are **never transmitted**. The key establishment protocol:

1. Server generates an ephemeral X25519 keypair for the session.
2. Server sends its X25519 public key to the authenticated client.
3. Client performs X25519 ECDH with the server's ephemeral public key and its own ephemeral private key.
4. Both sides independently derive the same 32-byte AES session key via `HKDF-SHA256` using the challenge bytes as salt and a fixed info string (`drone-stream-v1-aes-session`).
5. The ephemeral private keys are discarded after key derivation.

**Properties:**
- Forward secrecy: compromising the server's long-term Ed25519 private key does not reveal past session keys.
- Session isolation: each session uses a unique HKDF-derived key; keys are never reused across sessions.
- No session key material is written to disk.

### 3.4 Server Layer (FastAPI Backend)

| Control | Detail |
|---|---|
| Input validation | All WebSocket messages and UDP packets are validated before processing; malformed input is rejected early |
| Rate limiting | Per-IP authentication rate limiting; configurable thresholds |
| Session limits | Maximum concurrent sessions enforced; requests beyond the cap are rejected |
| Connection limits | Maximum simultaneous WebSocket connections per IP |
| Automatic cleanup | Expired sessions are periodically reaped; stale state does not accumulate |
| Structured logging | All security-relevant events (auth attempts, approvals, rejections, blocks, session lifecycle) logged with timestamps to rotating files |

### 3.5 Client Layer (Windows Streaming Client)

| Control | Detail |
|---|---|
| Local key storage | Ed25519 private key stored in a local directory; not transmitted |
| Screen capture scope | Only the designated screen is captured; no access to other processes |
| Encrypted output | Frames encrypted with the session key before transmission |

### 3.6 Admin Layer (Dashboard)

| Control | Detail |
|---|---|
| Localhost binding | Dashboard HTTP server bound to `127.0.0.1`; not reachable from the network |
| Dashboard token | A generated token is required to access the dashboard UI |
| WebSocket auth | Dashboard WebSocket connections require the token |
| Audit logging | All admin actions (approve, reject, block, revoke) are logged with timestamps |
| Attribution | Actions are associated with the authenticated dashboard session |

---

## 4. Trust Assumptions

The following must hold for the system's security guarantees to be valid:

| Assumption | Consequence if violated |
|---|---|
| The **server machine's OS** is not compromised | A compromised OS could extract keys from memory or intercept DPAPI calls |
| The **Ed25519 private key files** on client devices are protected by local OS access controls | Theft of a private key file allows device impersonation |
| The **operator** reviews device approval requests carefully | Approving a rogue device grants it streaming access |
| The **DPAPI passphrase file** is accessible only to the Windows user running the server | Key extraction requires either the user's Windows credentials or physical access + SYSTEM privileges |
| **Dependencies** (`cryptography`, `fastapi`, `uvicorn`, etc.) are obtained from trusted sources | Malicious packages could undermine all cryptographic guarantees |
| The **LAN itself** is not subject to attacker-controlled infrastructure (e.g., rogue DHCP server, ARP poisoning at the switch level) | ARP poisoning could allow MITM if TLS is not in use |
| The **admin's browser session** is not stolen | The dashboard token would allow full administrative access |

---

## 5. Known Limitations

The following are **honest, documented gaps** in the current security posture:

### 5.1 No TLS on the WebSocket Authentication Channel

The WebSocket connection used for device authentication (`ws://`) is **not encrypted with TLS**. This means:
- Authentication challenge and response (including the Ed25519 signature) are transmitted in plaintext at the transport layer.
- A passive LAN attacker can observe the challenge/response exchange.
- **Impact:** An attacker who can capture signatures could attempt offline cryptanalysis, though Ed25519 is designed to be safe even when signatures are observed. The session key is not exposed by this.
- **Planned fix:** Upgrade to `wss://` with a self-signed certificate or locally trusted CA (see Section 9).

### 5.2 Physical Access to the Server Machine

If an attacker gains physical access to the server machine (or remote code execution as the same Windows user), they can:
- Read DPAPI-protected blobs (DPAPI decrypts for the current user, not just the server process).
- Extract the passphrase and decrypt the server Ed25519 private key from disk.
- **Windows DPAPI mitigates** offline filesystem attacks (copying files to another machine) but does **not** protect against in-session attackers.

### 5.3 Network-Level Denial of Service

Rate limiting and connection caps defend against application-layer abuse. However:
- Flooding the server's UDP port with high-volume traffic can degrade stream quality even if packets are individually dropped.
- Network-level DoS (bandwidth exhaustion, ICMP floods) is out of scope and must be handled at the network/router layer.

### 5.4 Client Machine Compromise

Once a frame is decrypted by the client, it exists as plaintext in memory and may be rendered to the screen. If the client machine is compromised:
- Decrypted video content is accessible to malware running on the client.
- The client's Ed25519 private key may be exfiltrated, enabling device impersonation until the key is revoked.

### 5.5 Dashboard Token Confidentiality

The dashboard access token is a bearer token. If the server machine's browser session is compromised:
- The attacker gains full administrative access to the dashboard.
- **Mitigation:** The dashboard port is localhost-only; remote exploitation requires prior server compromise.

### 5.6 No External Certificate Authority

The system does not integrate with any external PKI or certificate authority. Trust is purely managed locally by the operator. There is no revocation infrastructure beyond the operator's manual block action.

### 5.7 No Role-Based Access Control

All authenticated dashboard users have equivalent administrative capability. There is no concept of read-only observers or limited-privilege operators.

---

## 6. Cryptographic Primitives

| Primitive | Algorithm | Key Size | Purpose | Rationale |
|---|---|---|---|---|
| Identity signing | Ed25519 | 256-bit | Device authentication challenge-response | High security margin, fast, deterministic, resistant to fault attacks |
| Key exchange | X25519 ECDH | 256-bit | Session key establishment | Constant-time, no cofactor issues, widely audited |
| Key derivation | HKDF-SHA256 | 256-bit output | Derive AES session key from ECDH shared secret | NIST-approved KDF; salt = session challenge for domain separation |
| Frame encryption | AES-256-GCM | 256-bit | Encrypt and authenticate UDP frames | NIST standard; hardware acceleration available; 128-bit auth tag |
| Nonce generation | `os.urandom(12)` | 96-bit | GCM nonce per frame | OS CSPRNG; 96-bit nonces are the GCM recommended size |
| Passphrase KDF | PBKDF2 (via `BestAvailableEncryption`) | — | Encrypt server private key PEM at rest | Standard PEM encryption supported by the `cryptography` library |
| DPAPI | Windows CNG (AES-256) | — | Protect passphrase blob on disk | OS-level, user-scoped protection; transparent hardware-backed on TPM-equipped machines |
| Heartbeat auth | HMAC-SHA256 | 256-bit | Authenticate UDP heartbeat packets | Symmetric MAC; keyed with session key |

All random values are generated using `os.urandom()`, which uses the operating system's cryptographically secure pseudorandom number generator (CSPRNG).

---

## 7. Attack Surface Analysis

### 7.1 Network Ports

| Port | Protocol | Binding | Purpose | Exposure |
|---|---|---|---|---|
| `8000` (default) | TCP/WebSocket | `0.0.0.0` or configurable | Device authentication, session control | LAN-exposed; authentication required |
| `9000` (default) | UDP | `0.0.0.0` or configurable | Encrypted screen frame transport | LAN-exposed; session key required |
| `8080` (default dashboard) | TCP/HTTP | `127.0.0.1` | Admin dashboard | Localhost only; token required |

### 7.2 Attack Vectors and Mitigations

| Attack Vector | Mitigation | Residual Risk |
|---|---|---|
| **Passive eavesdropping on UDP stream** | AES-256-GCM encryption; session key never transmitted | Minimal — ciphertext is computationally opaque |
| **UDP frame replay** | Per-session nonce tracking; timestamp skew window | Frames outside the nonce window or skew window are rejected |
| **UDP frame injection / modification** | GCM authentication tag validation; modified frames are dropped | None — tag forgery is computationally infeasible |
| **Rogue device registration** | TOFU with mandatory operator approval; device enters pending state | Operator error (approving rogue device) |
| **Device impersonation** | Ed25519 private key required to sign challenge | Key theft on client machine |
| **Authentication brute force** | Per-IP rate limiting on WebSocket auth endpoint | Slow brute force still possible within rate limit |
| **Dashboard access from LAN** | `127.0.0.1` binding; network-level rejection | None for remote access; localhost session theft |
| **Server key extraction via filesystem copy** | Windows DPAPI ties passphrase to user+machine | In-session attackers with same user context |
| **DoS via connection flooding** | Connection limits; session caps; rate limiting | High-volume floods can still degrade stream quality |
| **WebSocket protocol attacks** | FastAPI/uvicorn WebSocket handling; input validation | Unpatched vulnerabilities in dependencies |

### 7.3 Trust Boundaries

```
┌─────────────────────────────────────────────────────────┐
│                  SERVER MACHINE                          │
│  ┌────────────────────────────────────────────────────┐ │
│  │  Admin Dashboard (127.0.0.1 — localhost only)      │ │
│  │  ┌──────────────────────────────────────────────┐  │ │
│  │  │  FastAPI Backend                             │  │ │
│  │  │  - Ed25519 key management (DPAPI protected)  │  │ │
│  │  │  - Device trust registry                     │  │ │
│  │  │  - Session management                        │  │ │
│  │  └──────────────────────────────────────────────┘  │ │
│  └────────────────────────────────────────────────────┘ │
└──────────────────────────┬──────────────────────────────┘
                           │ LAN (untrusted)
              ┌────────────┴──────────────┐
              │                           │
   ┌──────────┴──────────┐   ┌────────────┴────────────┐
   │  Trusted Client      │   │   Potential Attacker     │
   │  (approved device)   │   │   (LAN observer/injector)│
   └─────────────────────┘   └─────────────────────────┘
```

**Trust boundary rules:**
- Everything inside the server machine boundary is trusted (OS, process memory).
- The LAN is **untrusted** — all traffic arriving from the LAN is treated as potentially hostile.
- The admin dashboard is inside the trust boundary (localhost only).

---

## 8. Incident Response

### 8.1 If a Client Device is Compromised

If a client device (streaming endpoint) is believed to be compromised:

1. **Immediately revoke the device** via the admin dashboard (block the device).
2. The device's Ed25519 public key is added to the block list; future authentication attempts will be rejected.
3. **Rotate the client's Ed25519 keypair:** delete the client's private key files and regenerate. Re-register with the server.
4. Review audit logs for the device's recent session history (timestamps, durations, source IPs).
5. If the client's private key may have been exfiltrated, treat any other device with the same key as also compromised.

### 8.2 If the Server Machine is Compromised

If an attacker has gained access to the server machine (local or remote code execution):

1. **Take the server offline immediately** — stop the FastAPI backend service.
2. **Rotate all keys:**
   - Delete `server_private.pem`, `server_public.pem`, `.key_passphrase.dpapi` (and `.key_passphrase` if present) from the keys directory.
   - On next server start, new keys are generated automatically.
3. **Invalidate all existing sessions** — all connected clients will need to re-authenticate after key rotation.
4. **Notify all device operators** — existing client public keys registered to the server are now untrusted (the attacker may have copied the trust registry).
5. **Regenerate the dashboard token.**
6. Review system logs for the scope of access.
7. Patch the vulnerability that allowed the compromise before bringing the server back online.

### 8.3 If the Dashboard Token is Stolen

1. Restart the backend server with a new dashboard token.
2. Review audit logs for unauthorized administrative actions (device approvals, etc.) during the exposure window.
3. Revoke and re-approve all devices approved during the exposure window if their legitimacy is uncertain.

### 8.4 Indicators of Compromise

| Indicator | Possible Meaning |
|---|---|
| Authentication failures from unknown source IPs | Reconnaissance or credential stuffing |
| Repeated authentication attempts for rejected/blocked devices | Active attacker probing |
| Unexpected device approvals in audit logs | Dashboard token compromise |
| `.key_passphrase` file present when DPAPI should have migrated it | Migration failure or manual tampering |
| `server_private.pem` modification timestamp changed unexpectedly | Possible key replacement |

---

## 9. Future Hardening

The following improvements are planned or recommended for future versions:

### 9.1 TLS for the WebSocket Authentication Channel (High Priority)

Upgrade the device authentication WebSocket from `ws://` to `wss://` using:
- A locally trusted self-signed certificate (or a certificate from a local CA managed with a tool like `mkcert`).
- Clients would pin the server's TLS certificate on first connection (TOFU for TLS).

**Impact:** Eliminates plaintext exposure of challenge-response exchanges; prevents passive LAN observation of authentication metadata.

### 9.2 Session Key Rotation

Implement periodic in-session key rotation for long-running streaming sessions:
- After a configurable number of frames or time interval, trigger a new X25519 exchange.
- Limits the amount of data encrypted under a single session key.

### 9.3 Enhanced DPAPI Scoping

Currently DPAPI is scoped to the **current user** (flag `0`). Future hardening could:
- Use `CRYPTPROTECT_LOCAL_MACHINE` (flag `4`) combined with an additional entropy secret for machine-scoped protection.
- Integrate with Windows Credential Manager or TPM-backed keys where hardware is available.

### 9.4 Client-Side Key Protection

Client Ed25519 private keys are currently stored as plain PEM files (with `chmod 600` best-effort). Future options:
- Protect client keys with DPAPI on Windows (same approach as the server passphrase).
- Use Windows Credential Manager or a hardware security key (FIDO2/WebAuthn) for client identity.

### 9.5 Role-Based Access Control for the Dashboard

Introduce operator roles (read-only observer vs. full admin) with per-role permissions enforced server-side.

### 9.6 Nonce Window Persistence

Currently, the nonce tracking set is in-memory. If the server restarts, old nonces are forgotten and replay attacks become possible within the timestamp skew window. Future hardening:
- Persist the most recent nonce per session to a durable store across restarts.
- Or reduce the timestamp skew window and rely on time-bounded replay protection.

### 9.7 Rate Limiting Persistence

Per-IP rate limiting state is currently in-memory. Consider persisting rate limit counters to Redis or a local store for resilience across server restarts.

---

## 10. Responsible Disclosure

If you discover a security vulnerability in this project:

1. **Do not publish exploit details publicly** before allowing time for remediation.
2. Open a **private** issue or contact the maintainer directly with:
   - The affected component (e.g., `crypto_service.py`, WebSocket auth handler).
   - A description of the vulnerability and its security impact.
   - Steps to reproduce the issue.
   - Any proof-of-concept code (kept private until patched).
3. Allow a reasonable remediation window (suggested: 90 days) before public disclosure.

---

## Appendix: Recommended Operational Practices

Before deploying or sharing this project:

- [ ] Verify `.gitignore` excludes all runtime secrets: `*.pem`, `.key_passphrase*`, `*.db`, `auth_token.txt`, `logs/`
- [ ] Rotate keys if they were ever accidentally committed to version control
- [ ] Use a unique, randomly generated dashboard token (do not use the default if one exists)
- [ ] Review the trusted device list periodically; revoke devices that are no longer in use
- [ ] Keep dependencies updated: `pip install --upgrade -r requirements.txt`
- [ ] Run the server as a dedicated non-admin Windows user account to limit DPAPI blast radius
- [ ] Enable Windows Defender or equivalent to detect key-extraction tooling

---

*This document is part of a security engineering portfolio project demonstrating applied cryptography, threat modeling, and secure system design on a local-network streaming platform.*
