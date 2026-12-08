# VKGET

Self-hosted VK/VKVideo subscription manager for k3s.

Features:
- one-off URLs
- playlist/channel subscriptions
- initial "last N" newest videos first
- future discovery with remembered history
- duration and stop-word filtering
- hard 720p ceiling
- H.264 High@L4.0 + AAC-LC stereo MP4 for Samsung TV playback
- one active download at a time
- randomized discovery/retry scheduling
- SQLite persistence (`/data/vkget.db`)
- Telegram notifications
- subscription folder sorting
- `/mnt/downloads` host mount exposed as `/downloads`
- minimal 16-bit-inspired UI

## Storage

Kubernetes mounts the node's existing `/mnt/downloads` to `/downloads`.

vkget treats `/downloads` as ready when it is writable and marked as the real share. On a Kubernetes hostPath/PVC mount it writes `.vkget-share` itself on first check. If that marker is missing and `/downloads` is not a mount (the empty directory from the image), downloads stay paused so files are not written into ephemeral container storage.

Subscription downloads go in one folder named after the subscription:

`/downloads/{subscription}/{title} [{id}]-{YYYY-MM-DD}.mp4`

Files are remuxed or transcoded to a Samsung-safe MP4: H.264 High@L4.0, 8-bit 4:2:0, even dimensions up to 1280×720, AAC-LC stereo (48 kHz), `avc1` + faststart. HE-AAC, surround, `avc3`, high level, odd sizes, and VP9/AV1/Opus sources are converted.

One-off downloads use the uploader name, or `_single`. Placeholder leftovers (`Subscription`, `Unknown`, `NA`) are never used as folder names. The file title comes from yt-dlp, not the channel name. If the upload date is unknown, the `-{YYYY-MM-DD}` suffix is omitted instead of writing `NA`. When the downloader is idle, a completed file whose name is not yet in that shape is renamed, one file at a time, and its catalogue path is updated.

Retention deletes only a file path vkget stored on a completed download. The SUBS page sets a common keep period in days. Blank or `0` keeps files. A subscription can override that: blank uses the common policy, `0` keeps that subscription's files, and a positive number is days after the download finished. The catalogue row stays, marked `EXPIRED`, so the video is not downloaded again. Empty parent folders under `/downloads` are removed after a recorded file is pruned. Other files in `/downloads` are left alone. Deleting a subscription still drops its catalogue and leaves its files on disk.

## Database

Catalogue, queue, and VPN profile state live in a SQLite file. Default `DATABASE_URL` is `sqlite:////data/vkget.db`. Mount a durable volume at `/data` in Kubernetes (hostPath or PVC) so the file survives pod restarts.

vkget does not purge catalogue rows. File retention only deletes recorded files and marks those rows `EXPIRED` so the same video is not downloaded again. Subscriptions, history, filtered/ignored entries, and VPN profile metadata stay in SQLite; at this size that is intentional and fine to leave as-is.

## Cookies

Create a Kubernetes Secret containing a working Netscape-format `cookies.txt`.
It is mounted read-only at `/config/cookies.txt`.

## VK hosts

Playlist and channel **scans** use `vkvideo.ru` (including older rows stored as `vk.com/playlist/...`). Video **downloads** use `vk.com`. If a download fails, vkget retries the other host (`vk.com` ↔ `vkvideo.ru`). A failed vkvideo scan also falls back to `vk.com`.

Numeric `@club` / `@public` / `@event` / `@id` channel URLs are scanned as `playlist/<owner_id>_-2` first. yt-dlp’s `@handle` path currently fails with “Unable to extract cursor data” after VK dropped `var newCur`; the playlist form still lists the channel. Screen-name handles without an embedded id (`@shows`) still need a fixed yt-dlp.

Pasted URLs keep their host when saved. A `vkvideo.ru` subscription stays `vkvideo.ru` in the UI.

A playlist or channel can be subscribed once. `vk.com` and `vkvideo.ru` (including `www`, `m`, and `new`) are the same row, so the status board, scan schedule, and video catalogue are not doubled. A different playlist id is still its own subscription.

## Bot protection (optional FlareSolverr)

VK/vkvideo sometimes show a JavaScript/cookie challenge similar to Cloudflare. [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) drives a browser, tries to clear that challenge, and returns cookies.

FlareSolverr is expected in-cluster at `http://flaresolverr.flaresolverr.svc.cluster.local:8191`. That is the `FLARESOLVERR_URL` default; override it if needed, or set it empty to disable.

When a scan or download hits 403 / challenge-style errors, vkget asks FlareSolverr for cookies for that URL and retries yt-dlp with those cookies plus any existing `cookies.txt`.

This is a best-effort hook, not a guarantee. FlareSolverr is built for Cloudflare-like challenges. VK may use a different wall. A real browser session can still help when the block is cookie/JS based. It will not replace a logged-in `cookies.txt`, solve interactive CAPTCHAs, or lift rate limits.

Example sidecar/service (documentation only — not part of the bundled manifests):

```bash
docker run -d --name flaresolverr -p 8191:8191 ghcr.io/flaresolverr/flaresolverr:latest
```

On k3s, run FlareSolverr as a Deployment/Service; the ConfigMap already points at that in-cluster URL. No sidecar is required.

## Optional VPN routing

vkget supports optional VPN routing for yt-dlp downloads.

Supported VPN types:

- WireGuard
- OpenVPN

VPN configuration is managed from the web UI. When VPN is disabled, vkget downloads exactly as normal. When VPN is enabled, yt-dlp can use the selected VPN profile. If "Fallback to direct" is enabled and the VPN cannot connect or the VPN-routed download fails, vkget automatically retries using its normal direct connection.

Only yt-dlp download attempts use a SOCKS proxy on a dedicated `vkget-vpn-gateway` Deployment. That gateway is the only container with `NET_ADMIN` and `/dev/net/tun`. The vkget app container stays unprivileged. The gateway Service has no Ingress.

**State ownership:** SQLite holds policy (enabled, selected profile, fallback) and profile history. The gateway process holds the live tunnel and a session `holder` (`download` / `test` / `manual`). The `/vpn` page splits Policy / Live tunnel / Profiles so history is not shown as live status. Disable/Test/Disconnect are blocked only while `holder=download` (a download actually owns the tunnel), not merely because a queue row is `DOWNLOADING` after fallback-to-direct.

**WireGuard in-cluster quirks:** `DNS=` is stripped (openresolv cannot rewrite kubelet `resolv.conf`). `Table=`/`FwMark` are forced to `Table = off` so `wg-quick` does not set `net.ipv4.conf.all.src_valid_mark` (read-only in the pod). The gateway installs AllowedIPs routes via `ip route get` for the peer endpoint, keeping pod/service CIDRs (`VPN_PRESERVE_CIDRS`, default `10.42.0.0/16,10.43.0.0/16`) on the cluster network. App validates configs on save; the gateway re-sanitizes on connect for bring-up policy.

The UI `/vpn` page is the master switch and profile manager. Runtime ON/OFF is stored in the app database (`app_state`) and overrides the `VPN_ENABLED` environment default.

| Variable | Default | Meaning |
|---|---|---|
| `VPN_ENABLED` | `false` | Initial master switch if the UI has not saved a value |
| `VPN_FALLBACK_TO_DIRECT` | `true` | Retry the original direct downloader if VPN fails |
| `VPN_GATEWAY_URL` | in-cluster gateway `:8081` | Control API (`/connect`, `/disconnect`, `/status`) |
| `VPN_PROXY_URL` | in-cluster SOCKS `:1080` | Passed to yt-dlp as `--proxy` only while a tunnel is in use |
| `VPN_CONNECT_TIMEOUT` | `15` | Tunnel establishment timeout (seconds); not applied to video downloads |
| `VPN_VERIFY_TIMEOUT` | `10` | Exit-IP lookup timeout for the Test button |

### Local checks

Unit tests (no live VPN):

```bash
python -m unittest tests.test_vpn
```

Real tunnel (needs `/dev/net/tun` and `NET_ADMIN`):

```bash
docker build -t vkget-vpn-gateway:local vpn-gateway
docker run --rm --cap-add=NET_ADMIN --device /dev/net/tun \
  -p 8081:8081 -p 1080:1080 vkget-vpn-gateway:local
# POST {"type":"openvpn"|"wireguard","config":"..."} to http://127.0.0.1:8081/connect
# then: curl --proxy socks5://127.0.0.1:1080 https://ifconfig.co/json
```

## System check

The `/system` page inspects components inside the vkget container:

- image build SHA (`VKGET_GIT_SHA`)
- yt-dlp (installed version vs the latest GitHub release)
- ffmpeg / ffprobe
- cookies file
- download storage
- database
- Python runtime

It does not upgrade binaries in the running pod.

**YT-DLP status**

- `OK` — the installed (or image) version matches GitHub, or GitHub could not be reached
- `UPDATE` — GitHub has a newer release than this image
- `TIMEOUT` / `ERROR` — the live `yt-dlp --version` probe failed. That is not an update. On a small ARM node the zipapp can exceed the probe window; vkget then uses `YTDLP_VERSION` baked into the image.

**Automated updates (hands-off)**

Four pieces only — Dependabot config plus three Actions workflows (`test`, `publish`, `deps-bump`) and a small `auto-merge` helper:

1. Dependabot opens weekly **grouped** PRs (pip, GitHub Actions, each Docker context). A daily **Dependency bump** job opens a PR when Dockerfile pins for yt-dlp / microsocks are behind.
2. **Auto-merge** enables squash auto-merge on those PRs once **`pytest`** is green (repo: Allow auto-merge; branch protection requires `pytest`; Settings → Actions → General → allow Actions to create/approve PRs).
3. **Publish** builds `linux/arm64` images to GHCR (`:latest` + `:<short-sha>`), then keeps the newest **10** tagged versions of each package (also runs weekly / manual cleanup-only via workflow_dispatch).
4. **homeLab** Renovate updates `apps/vkget` image tag+digest pins; Flux rolls the cluster. Do not use untagged `:latest` in the Deployment.

Manual bumps still work: change `YTDLP_VERSION` in the Dockerfile (currently `2026.12.06`), merge to `main`, wait for Publish, then Renovate/Flux on homeLab.

`/healthz` stays a cheap liveness probe and does not call GitHub.

## Deploy

Production GitOps lives in **[BogdanovJ/homeLab](https://github.com/BogdanovJ/homeLab)** (`apps/vkget`). This repo’s [`k8s/`](k8s/) tree is a reference/bootstrap example only — Flux does not deploy the cluster from it.

Cluster pins are explicit tag+digest lines in homeLab, e.g. `ghcr.io/bogdanovj/vkget:latest@sha256:…`. Renovate updates the digest after each Publish. GHCR cleanup keeps the newest tagged image versions only — untagged child manifests are left alone (deleting them breaks OCI indexes / ImagePullBackOff). Publish also disables buildx provenance/SBOM so fewer untagged siblings are created.

**Day-to-day:** merge to `main` here (or let auto-merge land a dependency PR), wait for Publish on GHCR, then Renovate + Flux on homeLab. Confirm `/system` IMAGE SHA matches the homeLab pin.

**First-time / reference manifests in this repo:**

1. Ensure `/data` (SQLite) and `/downloads` are durable mounts on the storage node.
2. Create SOPS secrets from the examples in `k8s/` (or homeLab equivalents).
3. Set the storage node selector.
4. Apply via homeLab Flux (`apps/vkget`), not by expecting this repo’s `kustomization.yaml` `newTag` to drive production.
