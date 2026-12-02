# Changelog

## v0.3.0

### New

- Remote data. `hm add URL` catalogs the files on a server without
  downloading them. HTTP(S), WebDAV, S3, SSH/SFTP and CyVerse are supported,
  and other services can be added as backend plugins.
- `hm download` fetches the files you select, after you approve the plan, and
  checks them against the checksums the server publishes.
- Private servers. Auth profiles (`--auth`), several sources in one catalog,
  and mirrors.
- `hm detect` suggests filename formats for a remote folder.
- `hm worktree add`, `list` and `remove`.
- `hm config` sets the commit author for one repository.
- `hm restore --staged` unstages paths without changing your files.
- Downloaded files are stored once in `.hm/objects` and linked into the
  worktree. `hm checkout` puts back the stored version of each file.
- `hm add --resort`, `--resort-all` and `--keep-sorted` answer the question
  `hm add` asks when a new format meets files that are already sorted, so the
  command can run in a script.
- `hm clone` accepts an existing empty folder as its destination.
- Three short tutorial notebooks in `demo/`; start with `demo/README.md`.

### Fixed

- A typed field such as `{snap:d}` now stores the value the type selects.
  Before, `{model}_{snap:d}.h5` could split a name like `MAD_a0.5_0001.h5`
  in the wrong place. Run `hm add` again to correct an existing catalog.
- An encoding rule applies to the field it names, not only to `aspin`.
- `hm set-config --encoding` refuses a rule that is not a valid pattern or
  has no group in brackets.
- `hm checkout` restores the right file when two versions have the same size
  and files are copies, not links.
- `hm init` no longer records the login and host name as the author of the
  first commit when Git has no identity set (#70).
- After `hm checkout COMMIT`, `hm branch NAME` and `hm checkout NAME` keep
  staged changes.
- `hm download PATH` reads the path from the current folder, like `hm add`.
- `hm download --output` refuses a folder inside `.hm`.
- `hm worktree add` refuses a folder that holds another branch or another
  repository, and `hm worktree list` shows branch names that contain `/`.
- A column whose values would read as infinity stays text.

### Known limits

- `hm add PATH` and `hm add ..` do not stage deletions (#68).
- Cloning a hub whose HEAD names a missing branch fails with a Git error
  (#69).
- A new repository starts with one commit made by `hm init` (#67).
- A whole number written with a decimal point in a file name, such as `1.0`,
  is stored as `1`. The path keeps the full name.
- Where downloads are copies instead of links, `hm status` does not list a
  changed copy of the same size when `.hm/objects` lacks the wanted version.
  `hm download` still replaces it.
- Windows is not tested.
