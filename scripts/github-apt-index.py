#!/usr/bin/env python3
# Copyright (C) 2026 Bob Rosbag <mail@bobrosbag.nl>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build a signed, index-only apt repository for .deb files on GitHub releases.

The repository holds only the indexes (Packages, Release, InRelease). The .deb
files stay where upstream published them: apt's mirror+ method fetches indexes
from the published site (type:index) and packages from github.com (type:deb),
using the mirrors.txt this script writes.

For every package in the configuration the script:

1. lists the GitHub releases of its repository (drafts skipped, pre-releases
   only when allowed) and picks the asset that matches the asset regex;
2. downloads each asset it has not seen before, verifies it against the
   SHA-256 that GitHub (asset digest) or the release (SHA256SUMS file)
   publishes, and checks Package and Architecture in its control file;
3. stores the control fields and checksums in state/<component>.json, which is
   committed, so the next run only downloads new releases;
4. keeps the newest `keep` versions per package.

Then it writes dists/<suite>/<component>/binary-<arch>/Packages(.gz) for every
component, the Release file, InRelease and Release.gpg, mirrors.txt and the
public key into the output directory.

Components listed in repository.disabled_components are switched off: their
packages are neither fetched nor published, but their configuration entries
and state file are left untouched, so removing the component from that list
switches it on again.

A package that fails keeps its previous state entries; the others are still
published. The exit code is 1 when anything failed, 0 otherwise.

Requires Python 3.11 or later (tomllib), dpkg-deb, dpkg and gpg.
"""

import argparse
import functools
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from email.utils import formatdate
from pathlib import Path

API_URL = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
DEB_HOST = os.environ.get("DEB_HOST", "https://github.com/")
USER_AGENT = "dev-jam-github-apt-index"
CHUNK = 1024 * 1024
# Fields from the deb's control file that do not belong in a Packages index
DROP_FIELDS = {"status", "config-version", "conffiles"}


class SkipAsset(Exception):
    """An asset that cannot be indexed (bad checksum, wrong package, ...)."""


def log(msg):
    print(msg, flush=True)


# --- HTTP ---------------------------------------------------------------

def http_open(url, headers=None, retries=3):
    """urlopen with a few retries for network errors and 5xx answers."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    for attempt in range(1, retries + 1):
        try:
            return urllib.request.urlopen(req, timeout=60)
        except urllib.error.HTTPError as exc:
            if exc.code < 500 or attempt == retries:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == retries:
                raise
        time.sleep(5 * attempt)
    raise RuntimeError("unreachable")


def api_get(path, token):
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with http_open(f"{API_URL}{path}", headers) as resp:
        return json.load(resp)


def download(url, dest):
    """Download url to dest; return its md5, sha1 and sha256 and its size."""
    hashes = {"md5": hashlib.md5(), "sha1": hashlib.sha1(), "sha256": hashlib.sha256()}
    size = 0
    with http_open(url) as resp, open(dest, "wb") as out:
        while chunk := resp.read(CHUNK):
            out.write(chunk)
            size += len(chunk)
            for h in hashes.values():
                h.update(chunk)
    return {name: h.hexdigest() for name, h in hashes.items()}, size


# --- Debian helpers -----------------------------------------------------

def version_cmp(a, b):
    """Compare two Debian versions with dpkg (the reference implementation)."""
    if a == b:
        return 0
    if subprocess.run(["dpkg", "--compare-versions", a, "gt", b]).returncode == 0:
        return 1
    return -1


def control_fields(deb):
    """Return the control file of a deb as an ordered list of (field, value)."""
    text = subprocess.run(["dpkg-deb", "--field", str(deb)], check=True,
                          capture_output=True, text=True).stdout
    fields = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if line[0] in " \t" and fields:
            name, value = fields[-1]
            fields[-1] = (name, f"{value}\n{line}")
        else:
            name, _, value = line.partition(":")
            fields.append((name.strip(), value.strip()))
    return fields


def field(fields, name):
    for key, value in fields:
        if key.lower() == name.lower():
            return value
    return None


# --- configuration and state ------------------------------------------------

def load_config(path):
    with open(path, "rb") as fh:
        cfg = tomllib.load(fh)
    repo = cfg["repository"]
    repo.setdefault("keep", 2)
    repo.setdefault("disabled_components", [])
    for comp in repo["disabled_components"]:
        if comp not in repo["components"]:
            sys.exit(f"config: disabled component {comp} is not in repository.components")
    # Components that are fetched and published; disabled ones are left alone
    repo["active_components"] = [c for c in repo["components"] if c not in repo["disabled_components"]]
    if not repo["active_components"]:
        sys.exit("config: every component is disabled")
    seen = set()
    for pkg in cfg.get("package", []):
        for key in ("id", "component", "repo", "asset"):
            if key not in pkg:
                sys.exit(f"config: package entry without '{key}': {pkg}")
        if pkg["component"] not in repo["components"]:
            sys.exit(f"config: {pkg['id']}: unknown component {pkg['component']}")
        if pkg["id"] in seen:
            sys.exit(f"config: duplicate package id {pkg['id']}")
        seen.add(pkg["id"])
        names = pkg.get("package", pkg["id"])
        pkg["package"] = [names] if isinstance(names, str) else list(names)
        pkg.setdefault("prerelease", False)
        pkg.setdefault("keep", repo["keep"])
        pkg.setdefault("sums", ["SHA256SUMS", "SHA256SUMS.txt"])
        pkg.setdefault("allow_unverified", False)
        pkg["asset_re"] = re.compile(pkg["asset"])
    return cfg


def load_state(state_dir, component):
    path = state_dir / f"{component}.json"
    if path.exists():
        with open(path) as fh:
            return json.load(fh)
    return {}


def save_state(state_dir, component, entries):
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / f"{component}.json"
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w") as fh:
        json.dump(entries, fh, indent=1, sort_keys=True)
        fh.write("\n")
    tmp.replace(path)


# --- release scanning -------------------------------------------------------

def published_sha256(release, asset, pkg, token):
    """The SHA-256 GitHub or the release publishes for asset, or None."""
    digest = asset.get("digest") or ""
    if digest.startswith("sha256:") and re.fullmatch(r"[0-9a-f]{64}", digest[7:]):
        return digest[7:]
    for sums in release.get("assets", []):
        if sums["name"] not in pkg["sums"]:
            continue
        with http_open(sums["browser_download_url"]) as resp:
            text = resp.read().decode("utf-8", "replace")
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].lstrip("*") == asset["name"]:
                if re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
                    return parts[0].lower()
    return None


def candidates(pkg, token):
    """Newest matching assets of a package, at most pkg['keep'], newest first."""
    releases = api_get(f"/repos/{pkg['repo']}/releases?per_page=30", token)
    found = []
    for rel in releases:
        if rel.get("draft") or (rel.get("prerelease") and not pkg["prerelease"]):
            continue
        for asset in rel.get("assets", []):
            if pkg["asset_re"].search(asset["name"]):
                found.append((rel, asset))
                break
        if len(found) >= pkg["keep"]:
            break
    return found


def index_asset(pkg, rel, asset, archs, token, workdir):
    """Download, verify and describe one asset; return its state entry."""
    url = asset["browser_download_url"]
    prefix = f"{DEB_HOST}{pkg['repo']}/releases/download/"
    if not url.startswith(prefix):
        raise SkipAsset(f"unexpected download URL {url}")
    expected = published_sha256(rel, asset, pkg, token)
    if expected is None and not pkg["allow_unverified"]:
        raise SkipAsset("no published SHA-256 (asset digest or SHA256SUMS)")
    deb = Path(workdir) / "asset.deb"
    try:
        sums, size = download(url, deb)
        if expected is not None and sums["sha256"] != expected:
            raise SkipAsset(f"SHA-256 mismatch: got {sums['sha256']}, published {expected}")
        try:
            fields = control_fields(deb)
        except subprocess.CalledProcessError:
            raise SkipAsset("not a valid deb") from None
    finally:
        deb.unlink(missing_ok=True)
    name, version, arch = field(fields, "Package"), field(fields, "Version"), field(fields, "Architecture")
    if not name or not version or not arch:
        raise SkipAsset("control file lacks Package, Version or Architecture")
    if name not in pkg["package"]:
        raise SkipAsset(f"deb is package {name}, expected {' or '.join(pkg['package'])}")
    if arch != "all" and arch not in archs:
        raise SkipAsset(f"deb is for architecture {arch}")
    fields = [(k, v) for k, v in fields if k.lower() not in DROP_FIELDS]
    # Filename is relative to DEB_HOST; store it unquoted, apt quotes it itself
    filename = urllib.parse.unquote(url[len(DEB_HOST):])
    return {
        "id": pkg["id"], "package": name, "version": version, "architecture": arch,
        "tag": rel["tag_name"], "verified": expected is not None,
        "control": fields, "filename": filename, "size": size,
        "md5": sums["md5"], "sha1": sums["sha1"], "sha256": sums["sha256"],
    }


def update_package(pkg, entries, archs, token, workdir):
    """Bring the state entries of one package up to date. Return True on success."""
    try:
        found = candidates(pkg, token)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log(f"  {pkg['id']}: ERROR listing releases: {exc}; keeping previous entries")
        return False
    if not found:
        log(f"  {pkg['id']}: ERROR no release with an asset matching {pkg['asset']}; keeping previous entries")
        return False

    ok = True
    current = {url for url, e in entries.items() if e["id"] == pkg["id"]}
    wanted = set()
    for rel, asset in found:
        url = asset["browser_download_url"]
        wanted.add(url)
        if url in entries:
            continue
        try:
            entry = index_asset(pkg, rel, asset, archs, token, workdir)
        except SkipAsset as exc:
            log(f"  {pkg['id']}: SKIP {asset['name']} ({rel['tag_name']}): {exc}")
            wanted.discard(url)
            ok = False
            continue
        except (urllib.error.URLError, OSError) as exc:
            log(f"  {pkg['id']}: ERROR downloading {asset['name']}: {exc}")
            wanted.discard(url)
            ok = False
            continue
        entries[url] = entry
        note = "" if entry["verified"] else " (UNVERIFIED)"
        log(f"  {pkg['id']}: add {entry['package']} {entry['version']} {entry['architecture']}{note}")

    # Keep the newest pkg['keep'] versions of what upstream still offers; when a
    # download failed, older entries stay so the package never disappears.
    mine = sorted((u for u in entries if entries[u]["id"] == pkg["id"] and (u in wanted or u in current)),
                  key=functools.cmp_to_key(lambda a, b: version_cmp(entries[a]["version"], entries[b]["version"])),
                  reverse=True)
    keep = set([u for u in mine if u in wanted][:pkg["keep"]]) if ok else set(mine)
    for url in current - keep:
        e = entries.pop(url)
        log(f"  {pkg['id']}: drop {e['package']} {e['version']}")
    if ok and not any(entries[u]["id"] == pkg["id"] for u in entries):
        log(f"  {pkg['id']}: WARNING no version left")
    return ok


# --- publishing -------------------------------------------------------------

def stanza(entry):
    lines = [f"{k}: {v}" for k, v in entry["control"]]
    lines += [f"Filename: {entry['filename']}", f"Size: {entry['size']}",
              f"MD5sum: {entry['md5']}", f"SHA1: {entry['sha1']}", f"SHA256: {entry['sha256']}"]
    return "\n".join(lines) + "\n"


def write_indexes(cfg, states, out):
    repo = cfg["repository"]
    suite_dir = out / "dists" / repo["suite"]
    files = []
    for comp in repo["active_components"]:
        entries = sorted(states[comp].values(),
                         key=functools.cmp_to_key(lambda a, b: (a["package"] > b["package"]) - (a["package"] < b["package"])
                                                  or version_cmp(a["version"], b["version"])))
        for arch in repo["architectures"]:
            rel_dir = Path(comp) / f"binary-{arch}"
            (suite_dir / rel_dir).mkdir(parents=True, exist_ok=True)
            # Architecture: all packages are listed in every binary-<arch> index
            text = "\n".join(stanza(e) for e in entries if e["architecture"] in (arch, "all")).encode()
            (suite_dir / rel_dir / "Packages").write_bytes(text)
            with gzip.GzipFile(suite_dir / rel_dir / "Packages.gz", "wb", mtime=0) as gz:
                gz.write(text)
            files += [rel_dir / "Packages", rel_dir / "Packages.gz"]

    release = [
        f"Origin: {repo['origin']}",
        f"Label: {repo['label']}",
        f"Suite: {repo['suite']}",
        f"Codename: {repo['suite']}",
        f"Date: {formatdate(usegmt=True)}",
        f"Architectures: {' '.join(repo['architectures'])}",
        f"Components: {' '.join(repo['active_components'])}",
        f"Description: {repo['description']}",
    ]
    for title, algo in (("MD5Sum", "md5"), ("SHA256", "sha256")):
        release.append(f"{title}:")
        for rel in files:
            data = (suite_dir / rel).read_bytes()
            release.append(f" {hashlib.new(algo, data).hexdigest()} {len(data):>16} {rel.as_posix()}")
    (suite_dir / "Release").write_text("\n".join(release) + "\n")
    return suite_dir


def sign(suite_dir, key):
    base = ["gpg", "--batch", "--yes", "--local-user", key, "--digest-algo", "SHA512"]
    subprocess.run(base + ["--clearsign", "-o", suite_dir / "InRelease", suite_dir / "Release"], check=True)
    subprocess.run(base + ["--armor", "--detach-sign", "-o", suite_dir / "Release.gpg", suite_dir / "Release"],
                   check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default="config.toml", type=Path)
    ap.add_argument("--state", default="state", type=Path, help="directory with <component>.json")
    ap.add_argument("--out", default="public", type=Path, help="directory to publish (emptied first)")
    ap.add_argument("--base-url", required=True, help="URL where --out is served, e.g. https://dev-jam.github.io/debian-external/")
    ap.add_argument("--gpg-key", help="key ID or fingerprint that signs Release")
    ap.add_argument("--unsigned", action="store_true", help="allow an unsigned repository (tests only)")
    ap.add_argument("--no-fetch", action="store_true", help="only rebuild the indexes from the state")
    ap.add_argument("--only", nargs="*", help="update only these package ids")
    args = ap.parse_args()

    if not args.gpg_key and not args.unsigned:
        sys.exit("--gpg-key is required (or --unsigned for tests)")
    cfg = load_config(args.config)
    repo = cfg["repository"]
    token = os.environ.get("GITHUB_TOKEN", "")
    states = {comp: load_state(args.state, comp) for comp in repo["active_components"]}
    for comp in repo["disabled_components"]:
        log(f"{comp}: component disabled; not fetched or published, state left as is")

    failed = []
    if not args.no_fetch:
        with tempfile.TemporaryDirectory() as workdir:
            for pkg in cfg.get("package", []):
                if args.only and pkg["id"] not in args.only:
                    continue
                if pkg["component"] in repo["disabled_components"]:
                    continue
                log(f"{pkg['component']}/{pkg['id']} ({pkg['repo']})")
                if not update_package(pkg, states[pkg["component"]], repo["architectures"], token, workdir):
                    failed.append(pkg["id"])
        for comp in repo["active_components"]:
            save_state(args.state, comp, states[comp])

    if args.out.exists():
        shutil.rmtree(args.out)
    args.out.mkdir(parents=True)
    suite_dir = write_indexes(cfg, states, args.out)
    if args.gpg_key:
        sign(suite_dir, args.gpg_key)
    else:
        log("WARNING: repository is unsigned")
    base = args.base_url if args.base_url.endswith("/") else args.base_url + "/"
    (args.out / "mirrors.txt").write_text(f"{base}\ttype:index\n{DEB_HOST}\ttype:deb\n")
    for extra in repo.get("publish_files", []):
        shutil.copy(extra, args.out / Path(extra).name)

    total = sum(len(s) for s in states.values())
    log(f"Published {total} debs in {len(repo['active_components'])} components to {args.out}")
    if failed:
        log(f"FAILED: {' '.join(failed)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
