# dev-jam external

An index-only apt repository for upstream `.deb` releases on GitHub. It holds
no packages: the published site (<https://dev-jam.github.io/debian-external/>)
contains only the signed indexes, and apt downloads every `.deb` straight from
the GitHub release where upstream published it.

This is the companion of the main repository
[`dev-jam/debian`](https://github.com/dev-jam/debian), which holds Bob
Rosbag's own packages.

## How it works

* `scripts/github-apt-index.py` reads `config.toml`, lists the GitHub releases
  of every configured project and downloads each new `.deb` once to verify it:
  * the SHA-256 must match what GitHub (the asset digest) or the release
    (`SHA256SUMS`, `SHA256SUMS.txt`) publishes, otherwise the asset is skipped;
  * the `Package` field must be the expected one, and the architecture must be
    `amd64` or `all`.
* The control fields and checksums go into `state/<component>.json`, which is
  committed, so later runs only download new releases. The newest two
  versions of each package are kept.
* The indexes (`Packages`, `Release`, `InRelease`, `Release.gpg`) list the
  SHA-256 of every `.deb`, so apt rejects a file that differs from the one
  that was verified.
* apt's [`mirror+`](https://manpages.debian.org/trixie/apt/apt-transport-mirror.1.en.html)
  method reads `mirrors.txt`: index files come from GitHub Pages
  (`type:index`), `.deb` files from `https://github.com/` (`type:deb`).
* The workflow in `.github/workflows/update.yml` runs every three hours, on
  manual dispatch and on pushes to the configuration, scripts or key. It signs
  with a key kept as the Actions secret `REPO_GPG_PRIVATE_KEY`; that key is
  used for nothing else. When a project fails, the others are still
  published and the run is marked failed.

## Components

Suite `trixie`, architecture `amd64`.

| Component | Contents |
| --- | --- |
| `apps` | Clementine (trixie build), fastfetch, FreeTube, geteduroam (CLI and GUI), Jan, MarkText, modulejail, Navidrome, PipeWeaver, Rescuezilla, systemctl-tui, systemd-manager-tui, Tartube (STRICT build), WinBoat, windows95, yserver |
| `artcraft` | Disabled (not published): the official ArtCraft apt repository works again. The entries stay in `config.toml` for now |

A component listed in `disabled_components` in `config.toml` is neither
fetched nor published; its entries and `state/<component>.json` stay, so it
can be switched on again by removing it from that list.

## Using it

Install `devjam-archive-keyring` from the main repository, or put
`dev-jam-external.asc` in `/usr/share/keyrings/` yourself, then:

```sh
sudo curl -fsSLo /etc/apt/sources.list.d/dev-jam-external.sources \
  https://dev-jam.github.io/debian-external/dev-jam-external.sources
sudo apt update
```

Leave out a component you do not want by editing the `Components:` line.

The packages are upstream builds, unchanged. You trust the upstream projects
and this repository's signing key. The repository is unofficial and not
affiliated with any of the projects it lists.

## Adding a package

Add a `[[package]]` entry to `config.toml` (the fields are explained at the top
of that file) and push. Projects whose releases publish no SHA-256 are not
accepted.

## License

The scripts and workflow are GPL-3.0-or-later; see `scripts/LICENSE`. The
packages carry their own licences.
