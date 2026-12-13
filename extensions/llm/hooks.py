"""`llm` extension hooks: provider routing and the model descriptor.

`contribute()` runs at plan time. It reads the provider catalog entry
(`providers/<name>.yml`, data only) and routes by `location`:

| location | endpoint `llm` forwards to                         | via network        |
|----------|----------------------------------------------------|--------------------|
| host     | host.docker.internal:<port>                        | glove-<id>-hostgw  |
| lan      | exactly the configured <host>:<port>               | glove-<id>-llm     |
| internet | the provider's HTTPS host:443 (TLS end to end)     | glove-<id>-llm     |

For `internet` the forwarder carries the provider's hostname as an alias on the
harness network, so the harness speaks TLS to the real name (correct SNI and
certificate) while it can still reach nothing else.

With a key the harness never holds it (`injected()`): its `llm` forwarder
leads to the `llm-auth` sidecar, which checks each request against the API's
paths (`allowed_paths()`), injects the key and dials the same target through
a second forwarder, `llm-upstream` (doing the TLS itself for `internet`). The
harness gets a dummy key. A Claude Code subscription token (`auth: oauth`)
also reaches Anthropic's account API at a fixed host a base URL can't
redirect, so for it the harness keeps the provider's real name and https:
llm-auth serves TLS as that name with a session CA the harness trusts
(`NODE_EXTRA_CA_CERTS`, from the read-only `llm-ca` channel), and the
catalog's `oauth.paths` (the account calls) join the allowlist.

`resolve()` runs at launch, after the forwarders are up. It resolves
`model: auto` (the single model `/v1/models` lists) and `capabilities: auto` (the
catalog's probes) through a throwaway container on the harness network — the
host never resolves or contacts the endpoint itself.

`settings()` runs before core reads any setting: `use:` picks a named target
from `models:` (else from `~/.glove/profiles/llm.yml`) and lays it over the
rest, so every other hook, and core, sees one flat `llm:` block.

`doctor()` (`glove check`, given core's `probe`) asks the server for its model
list, with no key, from a throwaway container dialling it as `llm-upstream`
would: it answers, and lists the model as `resolve()` needs it. The host does
not contact it either.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import yaml

from glove.api import HookContext, foreign_writer, glove_home, hook, is_secret_ref, scoped

PROVIDERS = Path(__file__).parent / "providers"
CATALOG_KEYS = frozenset({
    "name", "api", "host", "base_path", "default_port", "locations", "auth", "headers", "models_endpoint",
    "models_cursor", "dated_aliases", "probes", "defaults", "harnesses",
})
HEADER_NAME = re.compile(r"[A-Za-z0-9-]+")
HEADER_VALUE = re.compile(r"[\x20-\x7e]*")
CAPABILITY_KEYS = ("vision", "context_window", "max_tokens", "reasoning", "reasoning_levels")
# The reasoning efforts a model may accept (`reasoning_levels`), as the request names them
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
# What a harness sends to its model, per API, under the endpoint's base path
# (measured on each harness's audited version). The model list and the
# catalog's probe are added per provider (glove's resolve goes through llm-auth).
API_PATHS = {
    "anthropic-messages": [("POST", "/v1/messages"), ("POST", "/v1/messages/count_tokens"), ("HEAD", "/api/hello")],
    "openai-completions": [("POST", "/chat/completions")],
    "openai-responses": [("POST", "/responses")],  # pi-ai calls only responses.create (no retrieve/cancel)
    "mistral-conversations": [("POST", "/chat/completions"), ("POST", "/conversations")],
}
AUTH_PORT = 8080  # llm-auth's listener, and the harness's `llm` port for a cloud provider
# What a `models:` entry may set: any setting but the choice itself, `harnesses` (harness name →
# that harness's `harness` settings: a library entry serves every harness), and `like` (another
# entry it is laid over: a variant names its base instead of copying it)
ENTRY_KEYS = frozenset(yaml.safe_load((Path(__file__).parent / "extension.yml").read_text())["settings"]) - {
    "use", "models"} | {"harnesses", "like"}


class LlmError(ValueError):
    def __init__(self, msg: str, status: int | None = None) -> None:
        super().__init__(msg)
        self.status = status  # a server's HTTP status (0: no answer), when it caused this


def load_provider(name: str) -> dict[str, Any]:
    path = PROVIDERS / f"{name}.yml"
    if not path.is_file():
        known = sorted(p.stem for p in PROVIDERS.glob("*.yml"))
        raise LlmError(f"llm: unknown provider {name!r} (catalog: {known})")
    cat = yaml.safe_load(path.read_text()) or {}
    unknown = set(cat) - CATALOG_KEYS
    if unknown:
        raise LlmError(f"llm: provider {name!r} has unknown catalog keys {sorted(unknown)}")
    for k, v in [*_headers(cat).items(), *_headers((cat.get("auth") or {}).get("oauth")).items()]:
        if not HEADER_NAME.fullmatch(k) or not HEADER_VALUE.fullmatch(v):
            raise LlmError(f"llm: provider {name!r} has a bad header {k!r}")
    for p in ((cat.get("auth") or {}).get("oauth") or {}).get("paths") or []:
        if not (isinstance(p, list) and len(p) == 2 and str(p[1]).startswith("/")):
            raise LlmError(f"llm: provider {name!r} has a bad oauth path {p!r} (want [METHOD, /path])")
    return cat


def _headers(block: dict[str, Any] | None) -> dict[str, str]:
    """A catalog block's `headers`, as strings."""
    return {str(k): str(v) for k, v in ((block or {}).get("headers") or {}).items()}


def _auth(s: dict[str, Any], cat: dict[str, Any], harness: str) -> tuple[dict[str, Any], dict[str, str]]:
    """The auth block for `s["auth"]` and the public headers a probe sends."""
    auth = cat.get("auth") or {}
    headers = _headers(cat)
    if s["auth"] != "oauth":  # the schema default (api-key) is always applied
        return auth, headers
    oauth = auth.get("oauth")
    if not oauth:
        raise LlmError(f"llm: provider {cat['name']!r} takes no `auth: oauth` (an API key only)")
    _require_harness(oauth.get("harnesses") or [], harness,
                     f"an {cat['name']} subscription token (`auth: oauth`)", "; use an API key")
    if not s.get("api_key"):
        raise LlmError("llm: `auth: oauth` needs `api_key: keychain:<service>` holding the token")
    headers.update(_headers(oauth))
    return {**auth, **oauth}, headers


def _require_harness(allowed: list[str], harness: str, what: str, hint: str = "") -> None:
    """Refuse `harness` unless `allowed` (a catalog `harnesses:`) names it."""
    if harness not in allowed:
        raise LlmError(f"llm: {what} is for harness {', '.join(allowed) or '(none)'} only, not {harness!r}{hint}")


def _split_endpoint(endpoint: str, default_port: int | None) -> tuple[str, int, str | None, str | None]:
    """(host, port, scheme, path) from `host:port` or a URL."""
    if "://" in endpoint:
        u = urlsplit(endpoint)
        if not u.hostname:
            raise LlmError(f"llm.endpoint {endpoint!r} has no host")
        port = u.port or (443 if u.scheme == "https" else 80)
        return u.hostname, port, u.scheme, (u.path.rstrip("/") or None)
    host, sep, port = endpoint.rpartition(":")
    if not sep:
        host, port = endpoint, str(default_port or "")
    if not host or not port.isdigit():
        raise LlmError(f"llm.endpoint must be host:port, got {endpoint!r}")
    return host.strip("[]"), int(port), None, None


def _base_path(path: str | None, cat: dict[str, Any]) -> str:
    """The endpoint URL's path, else the catalog's. It must end in the catalog's
    (`/v1`): the harness posts under it, the model list is under it minus that,
    so `…/openai` would pass `glove check` and fail every turn."""
    want = cat.get("base_path", "")
    if path is None:
        return want
    if not path.endswith(want):
        raise LlmError(f"llm: provider {cat['name']!r} takes the full API prefix as the endpoint URL's path, "
                       f"ending in {want!r} (<prefix>{want}), not {path!r}")
    return path


def route(settings: dict[str, Any], cat: dict[str, Any]) -> dict[str, Any]:
    """Where the forwarder dials and what the harness sees."""
    locations = cat.get("locations") or []
    location = settings.get("location") or ("internet" if locations == ["internet"] else None)
    if location is None:
        raise LlmError(f"llm: set `location` (one of {locations}) for provider {cat['name']!r}")
    if location not in locations:
        raise LlmError(f"llm: provider {cat['name']!r} supports location {locations}, not {location!r}")
    if settings.get("route", "direct") != "direct":
        raise LlmError("llm.route: egress is not implemented yet — cloud inference dials direct (untunnelled)")
    endpoint = settings.get("endpoint")
    if location == "internet":
        if endpoint:
            host, port, scheme, path = _split_endpoint(endpoint, 443)
        elif cat.get("host"):
            host, port, scheme, path = cat["host"], 443, "https", None
        else:
            raise LlmError(f"llm: provider {cat['name']!r} needs `endpoint` (a URL) for location internet")
        scheme = scheme or ("https" if port == 443 else "http")
        base_path = _base_path(path, cat)
        return {"location": location, "host": host, "port": port, "listen_port": port, "scheme": scheme,
                "base_path": base_path, "alias": host, "scope": "cloud"}
    if not endpoint:
        raise LlmError(f"llm: set `endpoint` (host:port) for location {location!r}")
    host, port, scheme, path = _split_endpoint(endpoint, cat.get("default_port"))
    if scheme == "https":
        raise LlmError("llm: an https endpoint needs location: internet (TLS is passed through by name)")
    if location == "host" and host not in LOCAL_HOSTS:
        raise LlmError(
            f"llm: location host means a server on this Mac — endpoint must be 127.0.0.1:<port>, got {host!r}"
        )
    if location == "lan" and host in LOCAL_HOSTS:
        raise LlmError("llm: a loopback endpoint is location: host, not lan")
    base_path = _base_path(path, cat)
    return {"location": location, "host": host, "port": port, "listen_port": port, "scheme": "http",
            "base_path": base_path, "alias": None, "scope": "local" if location == "host" else "lan"}


def injected(settings: dict[str, Any]) -> bool:
    """The key goes to `llm-auth`, not the harness (as the manifest's `when:`)."""
    return bool(settings.get("api_key"))


def allowed_paths(cat: dict[str, Any], base_path: str, extra: list | None = None) -> list[list[str]]:
    """[method, path] pairs llm-auth lets through: the API's paths under
    `base_path`, the model list and the capability probe under the server's
    root (`base_path` minus the catalog's own), and `extra` (the catalog's
    `oauth.paths`, under the root)."""
    root = _server_root(base_path, cat)
    paths = [(m, base_path + p) for m, p in API_PATHS[cat["api"]]]
    paths += [(str(m).upper(), root + str(p)) for m, p in extra or []]
    paths.append(("GET", root + cat.get("models_endpoint", "/v1/models").split("?", 1)[0]))
    probe = (cat.get("probes") or {}).get("capabilities")
    if probe:
        paths.append((probe.get("method", "GET").upper(), root + probe["path"].split("?", 1)[0]))
    return [list(p) for p in dict.fromkeys(paths)]


def _server_root(base: str, cat: dict[str, Any]) -> str:
    """`base` (a base URL or path) without the catalog's base path: where the
    model list and the probe live (`resolve` and llm-auth's allowlist agree)."""
    return base.removesuffix(cat.get("base_path") or "")


def _hostport(host: str, port: int, scheme: str) -> str:
    """`host`, with `:port` unless it is the scheme's default."""
    return host if port == {"https": 443, "http": 80}.get(scheme) else f"{host}:{port}"


def _capabilities(settings: dict[str, Any], cat: dict[str, Any]) -> dict[str, Any]:
    caps = dict(cat.get("defaults") or {})
    explicit = settings.get("capabilities")
    if isinstance(explicit, dict):
        unknown = set(explicit) - set(CAPABILITY_KEYS)
        if unknown:
            raise LlmError(f"llm.capabilities: unknown keys {sorted(unknown)} (known: {list(CAPABILITY_KEYS)})")
        caps.update(explicit)
    levels = caps.get("reasoning_levels")
    if levels is not None and not (isinstance(levels, list) and levels and all(
            isinstance(e, str) and e in REASONING_EFFORTS for e in levels)):
        raise LlmError(f"llm.capabilities.reasoning_levels must list some of {list(REASONING_EFFORTS)}, "
                       f"got {levels!r}")
    return {k: caps.get(k) for k in CAPABILITY_KEYS}


# --- several targets: `use:` / `models:` -----------------------------------------


def _overlay(base: dict[str, Any], top: dict[str, Any]) -> dict[str, Any]:
    """`top` over `base`: mappings merge, a null removes the key, anything else replaces."""
    out = dict(base)
    for k, v in top.items():
        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict):  # a null inside removes, even with nothing to merge with
            out[k] = _overlay(out[k] if isinstance(out.get(k), dict) else {}, v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _library() -> tuple[Path, dict[str, Any]]:
    """`~/.glove/profiles/llm.yml`'s `models:`. It decides where a key goes: only you may change it."""
    path = glove_home() / "profiles" / "llm.yml"
    try:
        for p in (path.parent, path):
            if p.exists() and (why := foreign_writer(p.stat())):
                raise LlmError(f"{p}: {why}; refusing to read it")
        doc = (yaml.safe_load(path.read_text()) if path.is_file() else None) or {}
    except (OSError, yaml.YAMLError) as e:
        raise LlmError(f"{path}: {e}") from e
    if not isinstance(doc, dict) or set(doc) - {"models"} or not isinstance(lib := doc.get("models") or {}, dict):
        raise LlmError(f"{path}: must be a mapping with one key, `models:` (name → settings)")
    return path, {str(n): e for n, e in lib.items()}  # a YAML name like `2024` reads as a number


def _check_entries(where: str, entries: dict[str, Any]) -> None:
    """Every entry, chosen or not: a mapping of known settings, a key only by reference (core
    checks the chosen one's values as a flat `llm:` block)."""
    for n, entry in entries.items():
        if not isinstance(entry, dict):
            raise LlmError(f"{where}.{n} must be a mapping of settings")
        if bad := sorted(set(entry) - ENTRY_KEYS):
            raise LlmError(f"{where}.{n}: unknown setting(s) {bad} (known: {sorted(ENTRY_KEYS)})")
        per = entry.get("harnesses")
        if per is not None and not (isinstance(per, dict) and all(isinstance(v, dict) for v in per.values())):
            raise LlmError(f"{where}.{n}.harnesses must map a harness name to its settings")
        if isinstance(key := entry.get("api_key"), str) and not is_secret_ref(key):
            raise LlmError(f"{where}.{n}.api_key is a secret: use a reference (keychain:<service> | env:<VAR>)")


@hook
def settings(ctx: HookContext, given: dict[str, Any]) -> dict[str, Any]:
    """`use:` names a target in `models:`, else in the library (`_library`); it is laid over the
    other settings (`_overlay`). `models` goes, `use` stays (doctor names it). Without `use:` the
    settings pass as given and the library is not read (a typo there breaks only its users)."""
    mine = {} if given.get("models") is None else given["models"]
    if not isinstance(mine, dict):
        raise LlmError("llm.models must be a mapping (name → settings)")
    mine = {str(n): e for n, e in mine.items()}
    rest, use = {k: v for k, v in given.items() if k != "models"}, given.get("use")
    if use is None:
        if mine:
            raise LlmError(f"llm.models is set but llm.use is not: pick one of {sorted(mine)}")
        return rest
    if isinstance(use, bool) or not isinstance(use, str | int):
        raise LlmError(f"llm.use must be a name from llm.models, got {use!r}")
    path, lib = _library()
    _check_entries("llm.models", mine)
    _check_entries(f"{path}: models", lib)
    pool = {**lib, **mine}
    if (entry := pool.get(name := str(use))) is None:  # a session entry replaces the library's whole
        raise LlmError(f"llm.use: {name!r} is not in models (session: {sorted(mine)}; {path}: {sorted(lib)})")
    entry = dict(entry)
    if (like := entry.pop("like", None)) is not None:
        base = pool.get(str(like))
        if base is None or str(like) == name or "like" in base:
            where = "llm.models" if name in mine else f"{path}: models"
            raise LlmError(f"{where}.{name}.like: {like!r} must name another entry, one without `like`")
        entry = _overlay(base, entry)
    if (own := (entry.pop("harnesses", None) or {}).get(ctx.harness)) is not None:  # this harness's only
        entry["harness"] = _overlay(entry.get("harness") or {}, own)
    return _overlay({**rest, "use": name}, entry)


@hook
def contribute(ctx: HookContext) -> dict[str, Any]:
    s = ctx.settings
    cat = load_provider(s["provider"])
    if "harnesses" in cat:  # else any harness
        _require_harness(cat["harnesses"] or [], ctx.harness, f"provider {cat['name']!r} ({cat['api']})")
    auth, headers = _auth(s, cat, ctx.harness)
    if auth.get("required") and not s.get("api_key"):
        raise LlmError(f"llm: provider {cat['name']!r} needs `api_key: keychain:<service>`")
    r = route(s, cat)
    session = ctx.session["id"]
    if r["location"] == "host":
        target: dict[str, Any] = {"host_port": r["port"]}
    else:
        target = {"address": f"{r['host']}:{r['port']}", "via": "llm"}
    observe = {"tool": "llm", "scope": r["scope"]}
    # The harness's side: the provider's name and https (an alias) for a cloud
    # provider, else the forwarder's own name.
    serve_tls = injected(s) and s["auth"] == "oauth"  # a subscription keeps the provider's name
    if serve_tls and r["scheme"] != "https":
        raise LlmError("llm: `auth: oauth` needs the provider over https (location internet)")
    alias = r["alias"] if not injected(s) or serve_tls else None
    port = AUTH_PORT if injected(s) and not alias and r["location"] == "internet" else r["listen_port"]
    base = (f"{r['scheme']}://{_hostport(alias, port, r['scheme'])}" if alias
            else f"http://{scoped(session, 'llm')}:{port}")
    endpoints = {"llm": {"port": port, "harness": True, "target": target, "aliases": [alias] if alias else [],
                         "observe": observe}}
    inject = None
    if injected(s):
        # harness → llm (forwarder) → llm-auth (serving TLS as the alias, if any) → llm-upstream → target
        endpoints["llm"]["target"] = {"service": "llm-auth", "network": "llmauth", "port": AUTH_PORT}
        endpoints["llm-upstream"] = {"port": r["port"], "harness": False, "target": target,
                                     "listen_networks": ["llmauth"], "observe": observe}
        inject = {
            "upstream": f"{scoped(session, 'llm-upstream')}:{r['port']}",
            "tls_name": r["host"] if r["scheme"] == "https" else "",
            "serve_tls": serve_tls,
            "host": _hostport(r["host"], r["port"], r["scheme"]),
            "allow": json.dumps(allowed_paths(cat, r["base_path"], auth.get("paths") if serve_tls else None)),
            "port": AUTH_PORT,
        }
    exports = {
        "base_url": base + r["base_path"],
        "api": cat["api"],
        "model": s.get("model") or "auto",
        "api_key_secret": "api_key" if s.get("api_key") else None,
        "auth_header": auth.get("header", "Authorization"),
        "auth_scheme": auth.get("scheme", "Bearer"),
        "api_key_kind": s["auth"],
        "api_key_injected": inject is not None,
        "inject": inject,
        "probe_headers": headers,
        "capabilities": _capabilities(s, cat),
        "capabilities_auto": s.get("capabilities") == "auto",
        "capabilities_explicit": sorted(s["capabilities"]) if isinstance(s.get("capabilities"), dict) else [],
        "extra_models": list(s.get("extra_models") or []),
        "location": r["location"],
        "provider": cat["name"],
    }
    return {"endpoints": endpoints, "exports": exports}


@hook
def launch_env(ctx: HookContext, resolve_secret) -> dict[str, Any]:
    """The key, resolved in memory at `glove up`, for llm-auth only."""
    s = ctx.settings
    if not injected(s):
        return {}
    key = resolve_secret(s["api_key"]).strip()
    if not key:
        raise LlmError("llm.api_key resolves to an empty value")
    return {"env": {"LLM_AUTH_KEY": key}}


# --- launch-time resolution ---------------------------------------------------


def json_path(doc: Any, path: str) -> Any:
    """`$.a.b[0].c` (dotted keys and integer indexes only)."""
    if not path.startswith("$"):
        raise LlmError(f"probe path must start with $, got {path!r}")
    cur = doc
    for key, idx in re.findall(r"\.([A-Za-z0-9_-]+)|\[(\d+)\]", path[1:]):
        if key:
            cur = cur.get(key) if isinstance(cur, dict) else None
        else:
            cur = cur[int(idx)] if isinstance(cur, list) and int(idx) < len(cur) else None
        if cur is None:
            return None
    return cur


def _extract(doc: Any, spec: Any) -> Any:
    if isinstance(spec, str):
        return json_path(doc, spec)
    value = json_path(doc, spec["path"])
    if "contains" in spec:
        return isinstance(value, list) and spec["contains"] in value
    if "equals" in spec:
        return value == spec["equals"]
    return value


MAX_MODEL_PAGES = 20


def _model_ids(cat: dict[str, Any], root: str, probe) -> tuple[list[str], set[str]]:
    """Every id the models endpoint lists, and every alias it lists for them
    (llama.cpp's router: `aliases` on a model object), following a paginated
    list (`has_more` + `last_id`, the catalog's `models_cursor` names the parameter)."""
    endpoint, cursor = cat.get("models_endpoint", "/v1/models"), cat.get("models_cursor")
    url, ids, aliases = root + endpoint, [], set()
    for _ in range(MAX_MODEL_PAGES):
        status, text = probe(url)  # core retries while a forwarder is still starting
        if status != 200:
            raise LlmError(f"llm: {cat['name']} did not answer {endpoint} (HTTP {status}): "
                           f"{text.strip()[:200]} — is the server running and reachable at the configured endpoint?",
                           status)
        try:
            doc = json.loads(text)
            models = [m for m in (doc.get("data") or []) if isinstance(m, dict)]
        except (ValueError, AttributeError) as e:
            raise LlmError(f"llm: {endpoint} returned non-JSON: {text[:200]}") from e
        ids += [m["id"] for m in models if isinstance(m.get("id"), str)]
        aliases.update(a for m in models if isinstance(m.get("aliases"), list)
                       for a in m["aliases"] if isinstance(a, str))
        if not (cursor and doc.get("has_more") and doc.get("last_id")):
            return ids, aliases
        url = f"{root}{endpoint}{'&' if '?' in endpoint else '?'}{cursor}={quote(str(doc['last_id']))}"
    raise LlmError(f"llm: {endpoint} listed more than {MAX_MODEL_PAGES} pages")


def _served(model: str, ids: list[str], aliases: set[str], cat: dict[str, Any]) -> bool:
    """`model` is listed as an id or an alias, or (`dated_aliases`) a dated
    snapshot `<model>-YYYYMMDD` is."""
    return model in ids or model in aliases or (bool(cat.get("dated_aliases")) and any(
        re.fullmatch(re.escape(model) + r"-\d{8}", i) for i in ids))


def _pick_model(model: str, ids: list[str], aliases: set[str], cat: dict[str, Any]) -> str:
    """`model` as the server lists it: `auto` is the one model listed; an id or
    alias must be listed, unless the server lists none (it is taken at its word)."""
    if model == "auto":
        if len(ids) != 1:
            raise LlmError(f"llm: model: auto needs exactly one model at {cat.get('models_endpoint', '/v1/models')}, "
                           f"found {ids or 'none'} — set `model:` to one of them")
        return ids[0]
    if ids and not _served(model, ids, aliases, cat):
        listed = f"available: {ids}" + (f"; aliases: {sorted(aliases)}" if aliases else "")
        raise LlmError(f"llm: model {model!r} is not served ({listed})")
    return model


@hook
def resolve(ctx: HookContext, exports: dict[str, Any], probe) -> tuple[dict[str, Any], list[str]]:
    """Resolve `model: auto` / `capabilities: auto`. Returns (exports, notes).
    `probe(url, method=, body=)` → (status, text) via a throwaway container holding
    no key (llm-auth adds it)."""
    cat = load_provider(ctx.settings["provider"])
    root = _server_root(exports["base_url"], cat)
    notes: list[str] = []
    out = dict(exports)
    ids, aliases = _model_ids(cat, root, probe)
    out["model"] = _pick_model(exports["model"], ids, aliases, cat)
    if exports["model"] == "auto":
        notes.append(f"model: auto → {out['model']}")
    caps = dict(exports["capabilities"])
    spec = (cat.get("probes") or {}).get("capabilities")
    if spec:
        path = spec["path"].replace("{model}", quote(out["model"], safe="/"))
        body = None
        if spec.get("body"):
            body = json.loads(json.dumps(spec["body"]).replace("{model}", out["model"]))
        status, text = probe(root + path, method=spec.get("method", "GET"), body=body)
        if status == 200:
            doc = json.loads(text)
            probed = {k: _extract(doc, spec[k]) for k in CAPABILITY_KEYS if k in spec}
            probed = {k: v for k, v in probed.items() if v is not None}
            # Explicit settings win; the probe fills every key you did not set.
            explicit = set(exports.get("capabilities_explicit") or [])
            for k in explicit & set(probed):
                if probed[k] != caps.get(k):
                    notes.append(f"warning: capabilities.{k} is {caps.get(k)!r} but the server reports "
                                 f"{probed[k]!r} — keeping your explicit setting")
            filled = {k: v for k, v in probed.items() if k not in explicit}
            caps.update(filled)
            if filled:
                notes.append("capabilities probed → " + ", ".join(f"{k}={v}" for k, v in sorted(filled.items())))
            for k in sorted(set(CAPABILITY_KEYS) & set(spec) - explicit - set(probed)):
                notes.append(f"warning: the server did not report {k}; using the default {caps.get(k)!r} — "
                             f"set `capabilities: {{{k}: …}}` if that is wrong")
        elif exports.get("capabilities_auto"):
            raise LlmError(f"llm: capability probe {path} failed (HTTP {status}); set `capabilities:` explicitly")
    elif exports.get("capabilities_auto"):
        notes.append(f"capabilities: auto → provider {cat['name']!r} has no probe; using catalog defaults")
    out["capabilities"] = caps
    return out, notes


def server_check(s: dict[str, Any], cat: dict[str, Any], r: dict[str, Any], probe) -> tuple[str, str, str]:
    """The server answers its model list and lists `model` as `resolve()` needs
    it, asked with no key: with `api_key` set, a 401/403 still shows it answers."""
    root = f"{r['scheme']}://{_hostport(r['host'], r['port'], r['scheme'])}{_server_root(r['base_path'], cat)}"
    want = s.get("model") or "auto"
    try:
        ids, aliases = _model_ids(cat, root, probe)
        model = _pick_model(want, ids, aliases, cat)
    except LlmError as e:
        if e.status in (401, 403) and s.get("api_key"):
            return "llm server", "ok", f"answers at {root} (HTTP {e.status} without the key; glove adds it)"
        proxy = " (glove dials it direct, never through a proxy)" if e.status == 0 else ""
        return "llm server", "fail", f"{root}: {e}{proxy}"
    if want == "auto":
        return "llm server", "ok", f"answers at {root}; model auto → {model}"
    return "llm server", "ok", f"answers at {root}; " + (f"serves {model}" if ids else
                                                        f"lists no models, so {model} is not checked")


@hook
def doctor(ctx: HookContext, probe) -> list[tuple[str, str, str]]:
    s = ctx.settings
    try:
        cat = load_provider(s["provider"])
        r = route(s, cat)
    except LlmError as e:
        return [("llm", "fail", str(e))]
    checks = [("llm", "ok", f"{s['provider']} at {r['location']} {r['host']}:{r['port']}"
                         + (f" (use {s['use']})" if s.get("use") else ""))]
    if probe:
        checks.append(server_check(s, cat, r, probe))
    return checks
