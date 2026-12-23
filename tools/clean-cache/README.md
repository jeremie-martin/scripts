# clean-cache

Preview cache sizes or run the installed tools' own cleanup commands.
Requires Bash and GNU coreutils.

```sh
make install-clean-cache
# Or link directly from the repository root
ln -s "$(pwd)/tools/clean-cache/clean-cache" ~/.local/bin/clean-cache
```

## Choose what to clean

Run as your normal user. Start with `clean-cache --all` for an overview.
Add `--apply` to run the actions for the same selection.

| Selection | Preview | Clean |
| --- | --- | --- |
| User only | `clean-cache` | `clean-cache --apply` |
| System only | `clean-cache --system` | `clean-cache --system --apply` |
| Both | `clean-cache --all` | `clean-cache --all --apply` |

Previews never invoke sudo. With `--all --apply`, user cleanup runs first.
Only the system package manager may prompt for sudo. If you cancel that
prompt, any user cleanup already completed stays in effect.

User mode prunes unused uv entries, purges pip downloads and wheels, and clears
the Go build cache. Missing tools and absent directories are skipped. Future
builds may need to download or compile files again.

## Busy caches

Before each cleanup, the script checks for activity. A busy cache is skipped
with a reason and, when available, a process name, PID and process age. Other
caches still run. The command exits with status 1 so you can retry later.

- uv uses a nonblocking `flock` probe on its existing lock file.
- pip and Go check for regular files open under the cache by the current
  user when `lsof` and `awk` are available. An open file may just be a reader.
- pacman cleanup waits for a later run if the transaction marker `db.lck`
  exists. Even a stale marker is left alone.
- APT cleanup skips a visible archive lock holder. An idle lock file is fine.

These checks are best effort. Process visibility, missing utilities and races
can prevent detection. The native tools still handle their own locking and
may wait or report errors. No process is stopped and no lock is forced.

## Output and measurement

Color is automatic in terminals. Set `NO_COLOR=1` for plain output.

On Arch, install `pacman-contrib` for
`paccache`, which keeps the three newest versions of each package in
`/var/cache/pacman/pkg`. On Ubuntu and Debian, `apt-get clean` clears
downloaded packages. The report measures the default APT archives directory
and excludes partial downloads. On Arch, measurements skip pacman's private
`download-XXXXXX` staging directories. They are left alone during cleanup.

Preview sizes include entries the tools may keep. With `--apply`, savings are
the measured drop in disk usage per cache and in total. Shared files and
concurrent writes can make the change in free disk space differ. A failed
command is reported and the script continues, then exits with status 1.

Run tests with `uv run --no-project --with pytest pytest tools/clean-cache/tests`.
