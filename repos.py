#!/usr/bin/env python3
"""repos.py -- create GitHub repositories and change their visibility from a
JSON manifest.

Design rules (the author's):
  * Standard library only. It never runs git or gh, never reads or writes git
    credentials, so it cannot interfere with git or git_wrapper.
  * It never deletes a repository. There is no delete code in this file.
  * It never prints the token. Every message is scrubbed of it.
  * Dry run by default: `plan` shows what would happen, `apply` needs --yes.
  * Making something public needs --allow-public, on top of --yes.

Token: environment variable GITHUB_TOKEN, or the file
~/.config/minervarr/github_token (must be mode 600).

Commands:
  whoami            who the token belongs to and its scopes (no token shown)
  export            write a manifest from what exists on GitHub
  plan   MANIFEST   what would change (touches nothing)
  apply  MANIFEST   do it (needs --yes)
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

API = os.environ.get("GITHUB_API", "https://api.github.com").rstrip("/")
TOKEN_FILE = os.path.expanduser("~/.config/minervarr/github_token")
CREATE_PAUSE = float(os.environ.get("REPOS_CREATE_PAUSE", "20"))
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_TOKEN = ""


def scrub(text):
    return text.replace(_TOKEN, "***") if _TOKEN else text


def die(msg, code=2):
    print("error: " + scrub(str(msg)), file=sys.stderr)
    sys.exit(code)


def load_token(required=True):
    global _TOKEN
    t = os.environ.get("GITHUB_TOKEN", "").strip()
    if not t and os.path.exists(TOKEN_FILE):
        mode = os.stat(TOKEN_FILE).st_mode & 0o777
        if mode & 0o077:
            die("%s has mode %o; run: chmod 600 %s" % (TOKEN_FILE, mode, TOKEN_FILE))
        with open(TOKEN_FILE) as f:
            t = f.read().strip()
    if not t and required:
        die("no token: set GITHUB_TOKEN or create %s (mode 600)" % TOKEN_FILE)
    _TOKEN = t
    return t


def call(method, path, body=None):
    """One API call. Returns (status, json, headers)."""
    req = urllib.request.Request(API + path, method=method)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "repos-manifest-tool")
    if _TOKEN:
        req.add_header("Authorization", "Bearer " + _TOKEN)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data=data, timeout=60) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None), r.headers
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            j = json.loads(raw)
        except ValueError:
            j = {"message": raw.decode("utf-8", "replace")[:200]}
        return e.code, j, e.headers
    except urllib.error.URLError as e:
        die("cannot reach %s: %s" % (API, e.reason))


def need(status, j, what):
    if status >= 300:
        msg = (j or {}).get("message", "")
        extra = ""
        if isinstance(j, dict) and j.get("errors"):
            extra = " " + json.dumps(j["errors"])[:200]
        die("%s failed (HTTP %d): %s%s" % (what, status, msg, extra))


def whoami():
    s, j, h = call("GET", "/user")
    need(s, j, "whoami")
    return j["login"], h.get("X-OAuth-Scopes", "")


def list_remote(owner, login):
    """All repos owned by `owner`, keyed by lower-case name."""
    out, page = {}, 1
    while True:
        if owner == login:
            path = "/user/repos?per_page=100&affiliation=owner&page=%d" % page
        else:
            path = "/orgs/%s/repos?per_page=100&page=%d" % (owner, page)
        s, j, _ = call("GET", path)
        need(s, j, "listing repositories")
        for r in j:
            if r["owner"]["login"].lower() == owner.lower():
                out[r["name"].lower()] = r
        if len(j) < 100:
            return out
        page += 1


def load_manifest(path):
    with open(path) as f:
        m = json.load(f)
    owner = m.get("owner")
    if not owner or not NAME_RE.match(owner):
        die("manifest: missing or bad 'owner'")
    seen = set()
    for r in m.get("repos", []):
        n = r.get("name", "")
        if not NAME_RE.match(n) or n in (".", ".."):
            die("manifest: bad repository name %r" % n)
        if n.lower() in seen:
            die("manifest: duplicate name %r" % n)
        seen.add(n.lower())
        if r.get("visibility") not in ("public", "private"):
            die("manifest: %s needs visibility public|private" % n)
    return m


def make_plan(m, remote):
    """Pure function: list of actions. Touches nothing."""
    acts = []
    for r in m["repos"]:
        key = r["name"].lower()
        want_private = r["visibility"] == "private"
        ex = remote.get(key)
        if ex is None:
            if r.get("crear", False):
                acts.append({"op": "create", "repo": r})
            continue
        if ex["private"] != want_private:
            acts.append({"op": "visibility", "name": ex["name"],
                         "private": want_private, "was": ex["private"]})
        patch = {}
        for k in ("description", "homepage"):
            if k in r and (ex.get(k) or "") != (r[k] or ""):
                patch[k] = r[k]
        if "archivado" in r and bool(ex.get("archived")) != bool(r["archivado"]):
            patch["archived"] = bool(r["archivado"])
        if patch:
            acts.append({"op": "update", "name": ex["name"], "patch": patch})
    return acts


def describe(a, owner):
    if a["op"] == "create":
        r = a["repo"]
        return "CREATE   %-34s %s (empty, no README, no licence)" % (r["name"], r["visibility"])
    if a["op"] == "visibility":
        return "VISIBLE  %-34s %s -> %s" % (a["name"], "private" if a["was"] else "public",
                                           "private" if a["private"] else "public")
    return "UPDATE   %-34s %s" % (a["name"], ", ".join(sorted(a["patch"])))


def goes_public(a):
    if a["op"] == "create":
        return a["repo"]["visibility"] == "public"
    return a["op"] == "visibility" and not a["private"]


def run_action(a, owner, login):
    if a["op"] == "create":
        r = a["repo"]
        body = {"name": r["name"], "private": r["visibility"] == "private",
                "auto_init": False}
        for k in ("description", "homepage"):
            if r.get(k):
                body[k] = r[k]
        path = "/user/repos" if owner.lower() == login.lower() else "/orgs/%s/repos" % owner
        s, j, h = call("POST", path, body)
        if s in (403, 429) and "rate limit" in (j or {}).get("message", "").lower():
            wait = h.get("Retry-After") if h else None
            die("GitHub asks to slow down creating repositories (rate limit)%s. "
                "Nothing else was done; run the same command again later."
                % (" - retry after %s s" % wait if wait else ""), 75)
        need(s, j, "creating " + r["name"])
        time.sleep(CREATE_PAUSE)
        return j
    path = "/repos/%s/%s" % (owner, a["name"])
    body = {"private": a["private"]} if a["op"] == "visibility" else a["patch"]
    s, j, _ = call("PATCH", path, body)
    need(s, j, "updating " + a["name"])
    return j


def cmd_whoami(_):
    load_token()
    login, scopes = whoami()
    print("token belongs to: %s" % login)
    print("scopes: %s" % (scopes or "(fine-grained token: no scopes header)"))


def cmd_export(args):
    load_token(required=bool(args.private))
    owner = args.owner
    if args.private:
        login, _ = whoami()
        remote = list_remote(owner, login)
    else:
        remote, page = {}, 1
        while True:
            s, j, _ = call("GET", "/users/%s/repos?per_page=100&type=owner&page=%d" % (owner, page))
            need(s, j, "listing public repositories")
            for r in j:
                remote[r["name"].lower()] = r
            if len(j) < 100:
                break
            page += 1
    repos = []
    for r in sorted(remote.values(), key=lambda r: r["name"].lower()):
        e = {"name": r["name"], "visibility": "private" if r["private"] else "public",
             "description": r.get("description") or "", "crear": False}
        if r.get("archived"):
            e["archivado"] = True
        repos.append(e)
    out = {"owner": owner, "repos": repos}
    with open(args.out, "w") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print("wrote %d repositories to %s%s" % (len(repos), args.out,
          "" if args.private else " (public ones only; use --private with a token for all)"))


def cmd_plan_apply(args, apply):
    load_token()
    m = load_manifest(args.manifest)
    owner = m["owner"]
    login, _ = whoami()
    remote = list_remote(owner, login)
    acts = make_plan(m, remote)
    listed = {r["name"].lower() for r in m["repos"]}
    extra = sorted(r["name"] for k, r in remote.items() if k not in listed)
    if extra:
        print("on GitHub but not in the manifest (never touched): %d" % len(extra))
    if not acts:
        print("nothing to do")
        return
    blocked = [a for a in acts if goes_public(a) and not args.allow_public]
    for a in acts:
        mark = "  [needs --allow-public]" if a in blocked else ""
        print(describe(a, owner) + mark)
    if not apply:
        print("\ndry run: nothing was changed. Run `apply --yes` to do it.")
        return
    if not args.yes:
        print("\nnot applied: add --yes")
        return
    done = []
    for a in acts:
        if a in blocked:
            continue
        run_action(a, owner, login)
        done.append(a)
        print("done: " + describe(a, owner))
    for a in done:
        if a["op"] == "create":
            n = a["repo"]["name"]
            print("\nto push the existing code (run it yourself):")
            print("  git remote add origin https://github.com/%s/%s.git" % (owner, n))
            print("  git push -u origin <branch>")
    if blocked:
        print("\nskipped %d change(s) that make something public (no --allow-public)" % len(blocked))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("whoami")
    e = sub.add_parser("export")
    e.add_argument("--owner", required=True)
    e.add_argument("--out", default="repos.json")
    e.add_argument("--private", action="store_true", help="use the token, include private repos")
    for c in ("plan", "apply"):
        s = sub.add_parser(c)
        s.add_argument("manifest")
        s.add_argument("--allow-public", action="store_true")
        if c == "apply":
            s.add_argument("--yes", action="store_true")
    args = p.parse_args()
    if args.cmd == "whoami":
        cmd_whoami(args)
    elif args.cmd == "export":
        cmd_export(args)
    else:
        cmd_plan_apply(args, args.cmd == "apply")


if __name__ == "__main__":
    main()
