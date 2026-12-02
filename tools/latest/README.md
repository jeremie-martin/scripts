# latest

List the most recently modified files, newest at the bottom. Requires Python 3.12+.

```sh
ln -s "$(pwd)/tools/latest/latest" ~/.local/bin/latest
```

## Use

There are no options to remember for the common cases. Say what you want in
any order:

```sh
latest                      # the 10 newest files below here
latest mp4                  # the 10 newest mp4 files
latest image                # the 10 newest images of any format
latest image build 1d       # images under build/ from the last day
latest cpp 3                # the 3 newest C/C++ sources and headers
latest png jpg 3            # the 3 newest png or jpg files
latest video ~/renders all  # every video, newest last
```

| Word | Meaning |
| --- | --- |
| `mp4`, `png`, `csv`, ... | file extensions, case-insensitive |
| `image`, `video`, `audio` | common extensions of that kind (also `img`, `vid`) |
| `code`, `cpp`, `doc` | source files, C/C++ files (also `c++`), documents |
| `30m`, `2h`, `1d`, `1w` | only files modified within that long (`s m h d w`) |
| `5` | how many to show; the default is 10 |
| `all` | no limit |
| `build`, `~/renders` | directories to search; the default is the current one |

In a terminal each line shows age, modification date, size and path, with the
newest file last, next to the prompt. A first line says how many older files
matched but are not shown. In a pipe the output is bare paths in the same
order, one per line. A filename containing a newline spans multiple lines. For example:

```sh
mpv "$(latest video 1)"
latest png 2h all | xargs -d '\n' nsxiv
```

Hidden files and folders are skipped, and so are `node_modules`, `venv`,
`site-packages` and `__pycache__`: nobody's latest file lives there, and in a
home directory they hold most of the files. A folder named directly is always
searched (`latest ~/.config`, `latest app/node_modules`); `-a` searches
everything. Files ignored by Git are listed like any other, since build outputs
and renders are usually what you are looking for. Directory symlinks are not
followed.

The search visits all named roots before their subfolders, then visits each deeper level in turn.
Overlapping roots count each path once. Ctrl-C stops a long search and shows the
newest files found so far; the exit status is then 130.

A word is read as a count, an age, a known file type, an existing directory,
or else an extension, in that order. Write `./png` to mean a directory named
like a type. When nothing matches, the message states how the words were
understood (`latest: no biuld files under .`), which exposes typos. The exit
status is 1 when nothing matches and 2 for a usage error.

Tests: `uv run --no-project --with pytest pytest tools/latest/tests`.
