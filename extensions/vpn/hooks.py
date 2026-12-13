"""`vpn` extension hooks: the WireGuard register hook and tunnel diagnosis.

`settings()` runs first: `use:` picks a named VPN from `vpns:`, else from
`~/.glove/profiles/vpn.yml` (the `profiles` library), and lays it over the rest.

`launch_env()` runs on the host at `glove up`. With `register_hook` set it runs
that executable (it must live in the session's `local/`, which is never
mounted into the harness, or in `~/.glove/profiles/`: `profiles:<path>`) with
the account username and password on stdin, one per line, and `location` (if
set) as VPN_LOCATION in its environment, and reads `WIREGUARD_*=value` lines from its stdout:

    WIREGUARD_PRIVATE_KEY  → the gluetun compose secret (memory only)
    WIREGUARD_PUBLIC_KEY, WIREGUARD_ENDPOINT_IP, WIREGUARD_ENDPOINT_PORT,
    WIREGUARD_ADDRESSES    → gluetun's environment for this `compose up`

Progress goes to the hook's stderr (shown). Nothing it prints is written to a
file by glove. This is the contract of the v2 `VPN_WG_REGISTER` hook.

`diagnose()` explains a failed tunnel check: WireGuard is silent, so a dead
handshake is told apart by tun0's received-bytes counter.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from extensions.exitcheck.exitcheck import verify  # noqa: F401 (exit-confirmed: the exit gluetun publishes)
from extensions.profiles.profiles import PREFIX, choose, entry_check, library_file
from glove.api import HookContext, hook

WG_KEY = re.compile(r"^[A-Za-z0-9+/]{43}=\Z")
HOOK_KEYS = ("WIREGUARD_PRIVATE_KEY", "WIREGUARD_PUBLIC_KEY", "WIREGUARD_ENDPOINT_IP", "WIREGUARD_ENDPOINT_PORT",
             "WIREGUARD_ADDRESSES")


class VpnError(ValueError):
    pass


# A `vpns:` entry may set any setting but the choice itself, and `like` (the entry it is laid over)
_check_entries = entry_check(Path(__file__).parent / "extension.yml", "vpns", VpnError)


@hook
def settings(ctx: HookContext, given: dict[str, Any]) -> dict[str, Any]:
    """`use:` names a VPN in `vpns:`, else in `~/.glove/profiles/vpn.yml` (`default`: its `default:`),
    laid over the other settings; `vpns` goes, `use` stays. A library entry's `register_hook` is relative
    to the library's directory (`profiles:<path>`)."""
    return choose(given, ext="vpn", key="vpns", file="vpn.yml", check=_check_entries, error=VpnError,
                  paths=("register_hook",))


@hook
def contribute(ctx: HookContext) -> dict[str, Any]:
    s = ctx.settings
    # gluetun filters a named provider's server list; `custom` has none, and it
    # refuses a filter there ("no choice"): the endpoint (or the hook) is the server
    picked = [k for k in ("countries", "cities", "hostnames") if s.get(k)]
    if picked and s.get("provider") == "custom":
        fix = ("set `location:` instead (the hook gets it as VPN_LOCATION)" if s.get("register_hook")
               else "remove it (the endpoint is the server)")
        raise VpnError(f"vpn.{picked[0]} filters a gluetun provider's server list, and `custom` has none: {fix}")
    if s.get("location") and not s.get("register_hook"):
        raise VpnError("vpn.location is for the register_hook (it gets it as VPN_LOCATION); "
                       "a gluetun provider picks its server with `countries`, `cities` or `hostnames`")
    if s.get("register_hook"):
        if s.get("type") != "wireguard":
            raise VpnError("vpn.register_hook registers a WireGuard key: it needs `type: wireguard`")
        if s.get("provider") != "custom":
            raise VpnError("vpn.register_hook yields a custom WireGuard server: set `provider: custom`")
        if s.get("wireguard_key"):
            raise VpnError("vpn: set either `wireguard_key` or `register_hook`, not both")
        if not s.get("register_user") or not s.get("register_pass"):
            raise VpnError("vpn.register_hook needs `register_user` and `register_pass` (keychain:<service> refs)")
        if not str(s["register_hook"]).startswith(("local/", PREFIX)):
            raise VpnError("vpn.register_hook must be in the session's local/ directory (never mounted into the "
                           f"harness), e.g. local/register.sh, or {PREFIX}<path> in ~/.glove/profiles/ — got "
                           f"{s['register_hook']!r}")
    return {}


def hook_path(session_dir: Path, rel: str) -> Path:
    """The hook's real path; it must resolve inside `<session>/local/` (or, `profiles:<path>`, inside
    ~/.glove/profiles/, writable by you only, and outside the session directory), so a symlink cannot
    point it at something the agent can write (work/)."""
    if rel.startswith(PREFIX):
        try:
            path = library_file(rel, VpnError)
        except VpnError as e:
            raise VpnError(f"vpn.register_hook: {e}") from None
        if path.is_relative_to(session_dir.resolve()):  # a session kept under ~/.glove/profiles/
            raise VpnError(f"vpn.register_hook {rel!r} is inside the session directory ({path}): use local/")
    else:
        local = (session_dir / "local").resolve()
        path = (session_dir / rel).resolve()
        if not path.is_relative_to(local):
            raise VpnError(f"vpn.register_hook {rel!r} resolves outside the session's local/ directory ({path})")
    if not path.is_file() or not os.access(path, os.X_OK):
        raise VpnError(f"vpn.register_hook {path} is not an executable file")
    return path


def parse_hook_output(out: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        key, sep, value = line.partition("=")
        if not sep or key not in HOOK_KEYS:
            raise VpnError(f"the register hook printed an unexpected line (key {key!r}); it may print only "
                           f"{', '.join(HOOK_KEYS)}=value lines on stdout")
        values[key] = value
    missing = [k for k in HOOK_KEYS if not values.get(k)]
    if missing:
        raise VpnError(f"the register hook did not print {', '.join(missing)}")
    if not WG_KEY.match(values["WIREGUARD_PRIVATE_KEY"]):
        raise VpnError("the register hook's WIREGUARD_PRIVATE_KEY is not a WireGuard key (44-char base64)")
    if not values["WIREGUARD_ENDPOINT_PORT"].isdigit():
        raise VpnError("the register hook's WIREGUARD_ENDPOINT_PORT is not a port number")
    return values


@hook
def launch_env(ctx: HookContext, resolve_secret) -> dict[str, Any]:
    s = ctx.settings
    if not s.get("register_hook"):
        return {}
    if ctx.session_dir is None:
        raise VpnError("vpn.register_hook needs the session directory")
    hook = hook_path(Path(ctx.session_dir), str(s["register_hook"]))
    stdin = f"{resolve_secret(s['register_user'])}\n{resolve_secret(s['register_pass'])}\n"
    # VPN_LOCATION is the session's `location` only, never one inherited from the shell
    env = {k: v for k, v in os.environ.items() if k != "VPN_LOCATION"}
    if s.get("location"):
        env["VPN_LOCATION"] = s["location"]
    where = f", location {s['location']}" if s.get("location") else ""
    print(f"vpn: registering a fresh WireGuard key ({hook.name}{where})…", flush=True)
    try:
        r = subprocess.run([str(hook)], input=stdin, stdout=subprocess.PIPE, text=True, timeout=180,
                           cwd=hook.parent, env=env, check=False)
    except subprocess.TimeoutExpired as e:
        raise VpnError(f"the register hook {hook} timed out") from e
    finally:
        del stdin
    if r.returncode != 0:
        raise VpnError(f"the register hook {hook} failed (exit {r.returncode})")
    values = parse_hook_output(r.stdout)
    key = values.pop("WIREGUARD_PRIVATE_KEY")
    return {"secrets": {"wireguard_private_key": key}, "env": values}


@hook
def diagnose(ctx: HookContext, check: dict[str, Any], run) -> str | None:
    if check.get("service") != "gluetun":
        return None
    rc, rx = run("gluetun", ["cat", "/sys/class/net/tun0/statistics/rx_bytes"])
    if rc != 0 or not rx.strip().isdigit():
        return "gluetun has no tunnel interface: see its log lines above (credentials, provider or server)."
    if int(rx) == 0:
        hint = ("no WireGuard handshake: the VPN server never answered (tun0 received 0 bytes). "
                "The key was likely revoked or the server changed")
        if ctx.settings.get("register_hook"):
            return hint + "; `glove up` registers a new key each time, so check the hook and the account."
        return (hint + ": check the key/device with your VPN provider and store a new key with "
                "`glove keychain set <service>`. Also possible: this network blocks outbound UDP to the endpoint.")
    return f"the tunnel passes traffic (tun0 received {rx} bytes) but the check still failed."
