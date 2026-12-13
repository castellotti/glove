# profiles

A library extension, never selected on its own. It owns the named entries a
session picks with `use:`: `llm` (`models:`, `~/.glove/profiles/llm.yml`) and
`vpn` (`vpns:`, `~/.glove/profiles/vpn.yml`) call its `choose` from their
`settings` hook, and require it only when `use:` is set. It renders nothing.

- **The pick.** `use: <name>` takes the session's own entry, else the
  library's; the entry is laid over the extension's other settings (mappings
  merge, a `null` removes, anything else replaces). A session entry replaces a
  library entry of the same name whole.
- **`default:`.** A library is a mapping of its entries (`models:`, `vpns:`)
  and an optional `default: <name>`, which `use: default` picks: the library's
  entry, even where the session has one of that name (an entry named `default`
  wins over it).
- **Entries.** `entry_check` builds the `check` both use: an entry sets only
  the extension's settings (but `use:` and the entries' key), `like` and any
  extra keys it names, and a secret only by reference.
- **`like: <name>`.** An entry is laid over another (one without its own
  `like`), so a variant names its base.
- **Paths.** A path setting the extension names (vpn: `register_hook`) is
  relative to the library's directory when it comes from the library: it
  reaches the extension as `profiles:<path>`, and `library_file` resolves it,
  refusing a path that leads out of `~/.glove/profiles/` or that another user
  can write.
- **Trust.** The library decides where a key goes and which hook runs, so it
  is refused when another user can write it, its directory, or (a symlink)
  where it leads or any directory above that.
