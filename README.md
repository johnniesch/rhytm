# HEXLINE: HEX + NIGHTLINE merged panel

One Railway service, two VPN engines, one subscription URL.

- **HEX** (PasarGuard + Xray, Python) stays the panel, the admin UI and the database of users.
- **NIGHTLINE** (Xray + sing-box, Node) runs inside the same container on `127.0.0.1:3000` and is mirrored from HEX users automatically.
- **HEXLINE bridge** (this repo's `hexline.py`, `hexline-sync.py`, `hexline_sub.py`) keeps both in step and merges the links.

## What you get

- One admin panel (HEX) for users, groups, quotas, expiry.
- Every HEX user also exists in NIGHTLINE (same username) with their quota and expiry.
- The merged subscription `/sub/<token>/hexline` (the user is found from the token) returns HEX's links plus that user's NIGHTLINE links (Xray REALITY/WS/XHTTP and sing-box AnyTLS/Hysteria2/TUIC…) in one base64 link list (v2rayNG, NekoBox, Hiddify, sing-box style clients). Clash-YAML clients need Nightline's own `/sub/<token>/clash` link.
- The normal HEX subscription `/sub/<token>` is untouched.

## Layout

```
Dockerfile              HEX image + Node + NIGHTLINE source
entrypoint.sh           HEX entrypoint + NIGHTLINE + sync loop
nginx.conf.template     HEX nginx + the /sub/<token>/hexline route
bootstrap.py            HEX owner service + the /hexline-sub/ handler
hexline.py              NIGHTLINE HTTP client + HEX->NIGHTLINE mirror
hexline-sync.py         background sync loop (HEXLINE_INTERVAL seconds)
hexline_sub.py          merges the two engines' links into one subscription
selftest.py             offline self-check of the mirror and the merge
nightline/              NIGHTLINE runtime (copied into /opt/nightline)
```

## Configuration (environment)

| Variable | Default | Meaning |
| --- | --- | --- |
| `NIGHTLINE_URL` | `http://127.0.0.1:3000` | NIGHTLINE panel address |
| `NIGHTLINE_ADMIN` / `NIGHTLINE_PASSWORD` | `hexline` / random | internal NIGHTLINE owner; the password is generated once in `/var/lib/pasarguard/nightline_admin_pass` unless you set it |
| `HEXLINE_SYNC` | `1` | mirror HEX users into NIGHTLINE |
| `HEXLINE_INTERVAL` | `120` | seconds between syncs |
| `HEXLINE_STATE` | `/var/lib/pasarguard/hexline.json` | mapping HEX username → NIGHTLINE id |

NIGHTLINE keeps its data in `/var/lib/pasarguard/nightline`, so one Railway volume serves both.

## Deploy

```bash
# from a folder containing this project and the NIGHTLINE source in ./nightline
railway up
```

Keep the volume mounted on `/var/lib/pasarguard` (HEX's volume) and the domain on port `8080`.

## Verify locally

```bash
python3 selftest.py      # mirror + merge checks, no network
```

The merge was also exercised against a live NIGHTLINE instance: HEX links + NIGHTLINE links in one body, with the HEX headers (`subscription-userinfo`) preserved and `Cache-Control: no-store` set.

## Notes and limits

- Matching is by username: rename a user in HEX and the mirror is recreated under the new name on the next sync.
- NIGHTLINE's own UI stays reachable on the internal port only; put it behind HEX's login if you want to expose it.
- The NIGHTLINE part of the subscription is skipped (HEX links only) when NIGHTLINE is down or the credentials are wrong; it never breaks the HEX subscription.
- Not tested in a real Railway container: the Docker build, nginx config and the PasarGuard side were validated statically and the bridge against a live NIGHTLINE.


## Changes in this fixed version

- NIGHTLINE listens on `127.0.0.1:3000` only (no clash with nginx on 8080).
- nginx routes `/nl-*` (WS/XHTTP configs), NIGHTLINE's own `/sub/<24-char>` and `/u/<token>` links; `?name=` is no longer lost or trusted.
- Dockerfile: Node 22, sing-box, mtg and routing data are included.
- Sync: ISO expiry dates, renewals, disable and delete are mirrored; tokens are renewed; one bad user does not stop the rest.
- UI: a **NIGHTLINE** entry in the HEX menu opens the Nightline panel at `/dash/nightline`, behind the HEX login and re-skinned in HEX colours. Its password cannot be changed there.

## Known limits

- Each engine counts its own traffic, so a user can use up to twice the quota in total.
- Not verified: `docker build`, `nginx -t`, gRPC edge, and the look of the re-skin in a browser.
