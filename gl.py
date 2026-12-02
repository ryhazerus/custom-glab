#!/usr/bin/env python3
"""gl - a small GitLab CLI with zero third-party dependencies.

Works with gitlab.com and self-hosted GitLab. Uses only the Python 3 stdlib.

Configuration (highest priority first):
  1. Command-line flags:  --host, --token
  2. Environment:         GITLAB_HOST, GITLAB_TOKEN, GITLAB_CA_BUNDLE, GITLAB_INSECURE=1
  3. Config file:         ~/.config/gl/config.json  (written by `gl auth login`)

The project is auto-detected from the `origin` git remote, or set with -R group/project.
"""

import argparse
import json
import os
import re
import ssl
import subprocess
import sys
import webbrowser
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

__version__ = "0.1.0"

CONFIG_PATH = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "gl", "config.json"
)


class GLError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def c(text, code):
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else str(text)


STATE_COLORS = {
    "opened": "32", "open": "32", "success": "32", "passed": "32", "merged": "35",
    "closed": "31", "failed": "31", "canceled": "90", "skipped": "90",
    "running": "34", "pending": "33", "created": "33", "manual": "36",
}


def state(s):
    return c(s, STATE_COLORS.get(str(s), "0"))


def ago(ts):
    if not ts:
        return ""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return ts
    secs = int((datetime.now(timezone.utc) - dt).total_seconds())
    for unit, n in (("y", 31536000), ("mo", 2592000), ("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= n:
            return f"{secs // n}{unit} ago"
    return "just now"


def trunc(s, n):
    s = str(s if s is not None else "").replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def table(rows, cols):
    """cols: list of (header, func(row) -> str, max_width or None)."""
    if not rows:
        print("(none)")
        return
    ansi = re.compile(r"\033\[[0-9;]*m")
    cells = [[trunc(f(r), w) if w else str(f(r) or "") for _, f, w in cols] for r in rows]
    widths = [max(len(ansi.sub("", h)), *(len(ansi.sub("", row[i])) for row in cells))
              for i, (h, _, _) in enumerate(cols)]
    print("  ".join(c(h.ljust(widths[i]), "1") for i, (h, _, _) in enumerate(cols)).rstrip())
    for row in cells:
        print("  ".join(v + " " * (widths[i] - len(ansi.sub("", v))) for i, v in enumerate(row)).rstrip())


def dump_json(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))


def git(*args):
    try:
        out = subprocess.run(["git", *args], capture_output=True, text=True, check=True)
        return out.stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def parse_remote(url):
    """Return (host, project_path) from a git remote URL, or (None, None)."""
    if not url:
        return None, None
    m = re.match(r"^[\w.-]+@([^:/]+):(?!\d+/)(.+?)(?:\.git)?/?$", url)  # git@host:group/proj.git
    if m:
        return m.group(1), m.group(2)
    p = urlparse(url)  # https://host/group/proj.git, ssh://git@host:2222/group/proj.git
    if p.hostname and p.path:
        return p.hostname, re.sub(r"\.git$", "", p.path.strip("/"))
    return None, None


def current_branch():
    b = git("rev-parse", "--abbrev-ref", "HEAD")
    if not b or b == "HEAD":
        raise GLError("not on a branch (use --branch/--ref)")
    return b


def kv_pairs(items):
    out = {}
    for item in items or []:
        if "=" not in item:
            raise GLError(f"expected key=value, got {item!r}")
        k, v = item.split("=", 1)
        out[k] = v
    return out


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

def load_config():
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"hosts": {}}
    except json.JSONDecodeError as e:
        raise GLError(f"bad config file {CONFIG_PATH}: {e}")


def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(CONFIG_PATH, 0o600)


def normalize_host(h):
    h = h.strip().rstrip("/")
    return h if re.match(r"^https?://", h) else "https://" + h


def host_key(h):
    return urlparse(normalize_host(h)).netloc


# --------------------------------------------------------------------------- #
# API client
# --------------------------------------------------------------------------- #

class GitLab:
    def __init__(self, host, token, ca_bundle=None, insecure=False, timeout=30):
        self.host = normalize_host(host)
        self.api = self.host + "/api/v4"
        self.token = token
        self.timeout = timeout
        if insecure:
            self.ctx = ssl._create_unverified_context()
        else:
            self.ctx = ssl.create_default_context(cafile=ca_bundle) if ca_bundle else ssl.create_default_context()

    def request(self, method, path, params=None, data=None, raw=False):
        url = path if path.startswith("http") else self.api + "/" + path.lstrip("/")
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            clean = {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in clean.items()}
            if clean:
                url += ("&" if "?" in url else "?") + urlencode(clean, doseq=True)
        headers = {"Accept": "application/json", "User-Agent": f"gl-cli/{__version__}"}
        if self.token:
            headers["PRIVATE-TOKEN"] = self.token
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        req = Request(url, data=body, method=method, headers=headers)
        try:
            with urlopen(req, context=self.ctx, timeout=self.timeout) as resp:
                content = resp.read()
                hdrs = resp.headers
        except HTTPError as e:
            detail = e.read().decode(errors="replace")
            try:
                j = json.loads(detail)
                detail = j.get("message") or j.get("error") or detail
            except (ValueError, AttributeError):
                pass
            hint = ""
            if e.code == 401:
                hint = "  (check your token: `gl auth status`)"
            elif e.code == 404:
                hint = "  (not found, or no access)"
            raise GLError(f"{method} {path}: HTTP {e.code}: {detail}{hint}")
        except URLError as e:
            reason = e.reason
            hint = ""
            if isinstance(reason, ssl.SSLCertVerificationError):
                hint = "\n  hint: corporate CA? set GITLAB_CA_BUNDLE=/path/to/ca.pem or `gl auth login --ca-bundle ...`"
            raise GLError(f"cannot reach {self.host}: {reason}{hint}")
        if raw:
            return content.decode(errors="replace"), hdrs
        return (json.loads(content) if content.strip() else None), hdrs

    def get(self, path, **params):
        return self.request("GET", path, params)[0]

    def post(self, path, data=None):
        return self.request("POST", path, data=data or {})[0]

    def put(self, path, data=None):
        return self.request("PUT", path, data=data or {})[0]

    def delete(self, path):
        return self.request("DELETE", path)[0]

    def paginate(self, path, limit=None, **params):
        params.setdefault("per_page", min(100, limit) if limit else 100)
        page, out = 1, []
        while True:
            params["page"] = page
            data, hdrs = self.request("GET", path, params)
            if not isinstance(data, list):
                return data
            out.extend(data)
            if limit and len(out) >= limit:
                return out[:limit]
            nxt = hdrs.get("X-Next-Page")
            if not nxt:
                return out
            page = int(nxt)


# --------------------------------------------------------------------------- #
# Context: resolves host/token/project for a command
# --------------------------------------------------------------------------- #

class Ctx:
    def __init__(self, args):
        self.args = args
        self.cfg = load_config()
        remote_host, remote_path = parse_remote(git("remote", "get-url", args.remote or "origin"))
        self.remote_path = remote_path

        host = args.host or os.environ.get("GITLAB_HOST")
        if not host and remote_host:
            # Match the git remote host against configured hosts (also via ssh_host alias).
            for key, hc in self.cfg.get("hosts", {}).items():
                if remote_host in (key.split(":")[0], hc.get("ssh_host")):
                    host = hc.get("url") or key
                    break
        host = host or self.cfg.get("default_host") or "https://gitlab.com"
        hc = self.cfg.get("hosts", {}).get(host_key(host), {})

        token = args.token or os.environ.get("GITLAB_TOKEN") or os.environ.get("GITLAB_PRIVATE_TOKEN") or hc.get("token")
        ca = (os.environ.get("GITLAB_CA_BUNDLE") or hc.get("ca_bundle")
              or os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE"))
        insecure = os.environ.get("GITLAB_INSECURE") in ("1", "true") or hc.get("insecure", False)
        self.gl = GitLab(hc.get("url") or host, token, ca_bundle=ca, insecure=insecure)
        self._me = None

    @property
    def project_path(self):
        p = self.args.repo or self.remote_path
        if not p:
            raise GLError("no project: run inside a git repo with a GitLab origin, or pass -R group/project")
        return p

    @property
    def pid(self):
        return "projects/" + quote(self.project_path, safe="")

    def me(self):
        if self._me is None:
            self._me = self.gl.get("user")
        return self._me

    def user(self, name):
        return self.me()["username"] if name == "@me" else name

    def out(self, data):
        """Return True if JSON output was requested (and print it)."""
        if self.args.json:
            dump_json(data)
            return True
        return False


# --------------------------------------------------------------------------- #
# Commands: auth / misc
# --------------------------------------------------------------------------- #

def cmd_auth_login(ctx, a):
    import getpass
    host = normalize_host(a.hostname or input("GitLab URL (e.g. https://gitlab.corp.example): "))
    token = a.with_token or getpass.getpass(
        f"Personal access token (create at {host}/-/user_settings/personal_access_tokens, scope 'api'): ")
    entry = {"url": host, "token": token.strip()}
    if a.ca_bundle:
        entry["ca_bundle"] = os.path.abspath(os.path.expanduser(a.ca_bundle))
    if a.insecure:
        entry["insecure"] = True
    if a.ssh_host:
        entry["ssh_host"] = a.ssh_host
    gl = GitLab(host, entry["token"], entry.get("ca_bundle"), entry.get("insecure", False))
    me = gl.get("user")
    cfg = ctx.cfg
    cfg.setdefault("hosts", {})[host_key(host)] = entry
    if a.default or not cfg.get("default_host"):
        cfg["default_host"] = host
    save_config(cfg)
    print(f"Logged in to {host} as {c(me['username'], '1')}. Saved to {CONFIG_PATH}")


def cmd_auth_status(ctx, a):
    gl = ctx.gl
    print(f"host:    {gl.host}")
    print(f"token:   {'set (' + gl.token[:4] + '…)' if gl.token else c('not set', '31')}")
    print(f"project: {ctx.args.repo or ctx.remote_path or '-'}")
    try:
        me = gl.get("user")
        print(f"user:    {me['username']} ({me.get('name', '')})")
        v = gl.get("version")
        print(f"version: GitLab {v.get('version')}")
    except GLError as e:
        print(c(f"error:   {e}", "31"))
        sys.exit(1)


def cmd_whoami(ctx, a):
    me = ctx.me()
    if not ctx.out(me):
        print(f"{me['username']}  {me.get('name', '')}  <{me.get('email') or me.get('public_email') or ''}>")


def cmd_api(ctx, a):
    path = a.endpoint
    if ":id" in path or ":fullpath" in path:
        path = path.replace(":fullpath", quote(ctx.project_path, safe="")).replace(":id", quote(ctx.project_path, safe=""))
    if ":branch" in path:
        path = path.replace(":branch", quote(current_branch(), safe=""))
    data = dict(kv_pairs(a.field))
    for k, v in kv_pairs(a.raw_field).items():
        try:
            data[k] = json.loads(v)
        except ValueError:
            data[k] = v
    method = a.method or ("POST" if data else "GET")
    if method == "GET":
        if a.paginate:
            result = ctx.gl.paginate(path, **data)
        else:
            result = ctx.gl.request("GET", path, params=data)[0]
    else:
        result = ctx.gl.request(method, path, data=data or None)[0]
    if result is not None:
        dump_json(result)


# --------------------------------------------------------------------------- #
# Projects / branches
# --------------------------------------------------------------------------- #

def cmd_project_list(ctx, a):
    params = {"membership": True if not a.all else None, "search": a.search,
              "order_by": "last_activity_at", "simple": True, "owned": a.owned or None}
    rows = ctx.gl.paginate("projects", limit=a.limit, **params)
    if not ctx.out(rows):
        table(rows, [("PROJECT", lambda r: r["path_with_namespace"], 60),
                     ("ACTIVITY", lambda r: ago(r.get("last_activity_at")), None),
                     ("URL", lambda r: r["web_url"], None)])


def cmd_project_view(ctx, a):
    p = ctx.gl.get("projects/" + quote(a.project or ctx.project_path, safe=""))
    if ctx.out(p):
        return
    if a.web:
        return webbrowser.open(p["web_url"])
    print(c(p["path_with_namespace"], "1"))
    if p.get("description"):
        print(p["description"])
    print(f"\ndefault branch: {p.get('default_branch')}\nvisibility:     {p.get('visibility')}")
    print(f"stars/forks:    {p.get('star_count')}/{p.get('forks_count')}")
    print(f"ssh:            {p.get('ssh_url_to_repo')}\nhttp:           {p.get('http_url_to_repo')}")
    print(f"web:            {p['web_url']}")


def cmd_branch_list(ctx, a):
    rows = ctx.gl.paginate(ctx.pid + "/repository/branches", limit=a.limit, search=a.search)
    if not ctx.out(rows):
        table(rows, [("BRANCH", lambda r: r["name"] + (c(" (default)", "90") if r.get("default") else ""), None),
                     ("LAST COMMIT", lambda r: r["commit"]["title"], 60),
                     ("AUTHOR", lambda r: r["commit"]["author_name"], 20),
                     ("WHEN", lambda r: ago(r["commit"]["committed_date"]), None)])


# --------------------------------------------------------------------------- #
# Merge requests
# --------------------------------------------------------------------------- #

def _filters(ctx, a):
    return {"state": None if a.state == "all" else a.state,
            "author_username": ctx.user(a.author) if a.author else None,
            "assignee_username": ctx.user(a.assignee) if a.assignee else None,
            "labels": a.label, "search": a.search}


def cmd_mr_list(ctx, a):
    params = _filters(ctx, a)
    params["reviewer_username"] = ctx.user(a.reviewer) if a.reviewer else None
    if a.target:
        params["target_branch"] = a.target
    if a.global_:
        path = "merge_requests"
        params["scope"] = "all"
    else:
        path = ctx.pid + "/merge_requests"
    rows = ctx.gl.paginate(path, limit=a.limit, **params)
    if ctx.out(rows):
        return
    cols = [("!", lambda r: c(f"!{r['iid']}", "36"), None)]
    if a.global_:
        cols.append(("PROJECT", lambda r: r["references"]["full"].split("!")[0], 35))
    cols += [("TITLE", lambda r: ("[Draft] " if r.get("draft") else "") + r["title"], 60),
             ("BRANCH", lambda r: r["source_branch"], 30),
             ("AUTHOR", lambda r: r["author"]["username"], 16),
             ("STATE", lambda r: state(r["state"]), None),
             ("UPDATED", lambda r: ago(r["updated_at"]), None)]
    table(rows, cols)


def _mr_iid(ctx, a):
    if a.id:
        return str(a.id).lstrip("!")
    branch = current_branch()
    rows = ctx.gl.get(ctx.pid + "/merge_requests", source_branch=branch, state="opened")
    if not rows:
        raise GLError(f"no open MR for branch {branch!r}; pass an MR number")
    return str(rows[0]["iid"])


def cmd_mr_view(ctx, a):
    iid = _mr_iid(ctx, a)
    mr = ctx.gl.get(f"{ctx.pid}/merge_requests/{iid}")
    if a.web:
        return webbrowser.open(mr["web_url"])
    notes = None
    if a.comments:
        notes = [n for n in ctx.gl.paginate(f"{ctx.pid}/merge_requests/{iid}/notes", sort="asc")
                 if not n.get("system")]
    if ctx.out({**mr, "notes": notes} if notes is not None else mr):
        return
    print(c(f"!{mr['iid']} {mr['title']}", "1"))
    print(f"{state(mr['state'])}{' (draft)' if mr.get('draft') else ''} · {mr['author']['username']} wants "
          f"{c(mr['source_branch'], '36')} → {c(mr['target_branch'], '36')} · {ago(mr['created_at'])}")
    people = [("assignees", mr.get("assignees")), ("reviewers", mr.get("reviewers"))]
    for label, lst in people:
        if lst:
            print(f"{label}: {', '.join(u['username'] for u in lst)}")
    if mr.get("labels"):
        print("labels: " + ", ".join(mr["labels"]))
    pipe = mr.get("head_pipeline") or mr.get("pipeline")
    if pipe:
        print(f"pipeline: #{pipe['id']} {state(pipe['status'])}")
    print(f"merge status: {mr.get('detailed_merge_status') or mr.get('merge_status')}")
    try:
        ap = ctx.gl.get(f"{ctx.pid}/merge_requests/{iid}/approvals")
        names = [x["user"]["username"] for x in ap.get("approved_by", [])]
        print(f"approvals: {', '.join(names) or 'none'}" +
              (f" ({ap.get('approvals_left')} left)" if ap.get("approvals_left") else ""))
    except GLError:
        pass
    if mr.get("description"):
        print("\n" + mr["description"].strip())
    for n in notes or []:
        print(f"\n{c(n['author']['username'], '1')} · {ago(n['created_at'])}\n{n['body'].strip()}")
    print(f"\n{c(mr['web_url'], '90')}")


def cmd_mr_create(ctx, a):
    source = a.source or current_branch()
    if a.push:
        print(f"Pushing {source} to {a.remote_name}…", file=sys.stderr)
        if subprocess.run(["git", "push", "-u", a.remote_name, source]).returncode != 0:
            raise GLError("git push failed")
    target = a.target or ctx.gl.get(ctx.pid)["default_branch"]
    title = a.title or git("log", "-1", "--format=%s") or source
    desc = a.description
    if a.fill and desc is None:
        desc = git("log", "--format=- %s", f"{a.remote_name}/{target}..{source}") or None
    if a.draft and not re.match(r"^(draft:|\[draft\])", title, re.I):
        title = "Draft: " + title
    data = {"source_branch": source, "target_branch": target, "title": title, "description": desc,
            "remove_source_branch": a.remove_source_branch or None, "squash": a.squash or None,
            "labels": a.label}
    if a.assignee:
        data["assignee_ids"] = [_user_id(ctx, u) for u in a.assignee]
    if a.reviewer:
        data["reviewer_ids"] = [_user_id(ctx, u) for u in a.reviewer]
    mr = ctx.gl.post(ctx.pid + "/merge_requests", {k: v for k, v in data.items() if v is not None})
    if not ctx.out(mr):
        print(f"Created !{mr['iid']}: {mr['title']}\n{mr['web_url']}")
    if a.web:
        webbrowser.open(mr["web_url"])


def _user_id(ctx, username):
    username = ctx.user(username)
    users = ctx.gl.get("users", username=username)
    if not users:
        raise GLError(f"unknown user {username!r}")
    return users[0]["id"]


def cmd_mr_merge(ctx, a):
    iid = _mr_iid(ctx, a)
    data = {"squash": a.squash or None, "should_remove_source_branch": a.remove_source_branch or None,
            "merge_when_pipeline_succeeds": a.when_pipeline_succeeds or None}
    mr = ctx.gl.put(f"{ctx.pid}/merge_requests/{iid}/merge", {k: v for k, v in data.items() if v is not None})
    if not ctx.out(mr):
        msg = "set to merge when pipeline succeeds" if a.when_pipeline_succeeds else mr["state"]
        print(f"!{iid}: {msg}")


def cmd_mr_approve(ctx, a):
    iid = _mr_iid(ctx, a)
    ctx.gl.post(f"{ctx.pid}/merge_requests/{iid}/{'unapprove' if a.revoke else 'approve'}")
    print(f"!{iid}: {'approval revoked' if a.revoke else 'approved'}")


def _set_state(ctx, kind, iid, event):
    r = ctx.gl.put(f"{ctx.pid}/{kind}/{iid}", {"state_event": event})
    if not ctx.out(r):
        sym = "!" if kind == "merge_requests" else "#"
        print(f"{sym}{iid}: {state(r['state'])}")


def cmd_mr_close(ctx, a):
    _set_state(ctx, "merge_requests", _mr_iid(ctx, a), "close")


def cmd_mr_reopen(ctx, a):
    _set_state(ctx, "merge_requests", _mr_iid(ctx, a), "reopen")


def _read_body(a):
    if a.message is not None:
        return a.message
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise GLError("provide -m MESSAGE (or pipe text on stdin)")


def cmd_mr_note(ctx, a):
    iid = _mr_iid(ctx, a)
    n = ctx.gl.post(f"{ctx.pid}/merge_requests/{iid}/notes", {"body": _read_body(a)})
    if not ctx.out(n):
        print(f"Commented on !{iid}")


def cmd_mr_diff(ctx, a):
    iid = _mr_iid(ctx, a)
    try:
        diffs = ctx.gl.paginate(f"{ctx.pid}/merge_requests/{iid}/diffs")
    except GLError:  # older GitLab (< 15.7)
        diffs = ctx.gl.get(f"{ctx.pid}/merge_requests/{iid}/changes")["changes"]
    if ctx.out(diffs):
        return
    for d in diffs:
        print(c(f"diff --git a/{d['old_path']} b/{d['new_path']}", "1"))
        for line in (d.get("diff") or "").splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                line = c(line, "32")
            elif line.startswith("-") and not line.startswith("---"):
                line = c(line, "31")
            elif line.startswith("@@"):
                line = c(line, "36")
            print(line)


def cmd_mr_checkout(ctx, a):
    mr = ctx.gl.get(f"{ctx.pid}/merge_requests/{str(a.id).lstrip('!')}")
    branch = a.branch or mr["source_branch"]
    remote = ctx.args.remote or "origin"
    if git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") is not None:
        cmds = [["git", "checkout", branch], ["git", "pull", remote, f"merge-requests/{mr['iid']}/head"]]
    else:
        cmds = [["git", "fetch", remote, f"merge-requests/{mr['iid']}/head:{branch}"], ["git", "checkout", branch]]
    for cmd in cmds:
        if subprocess.run(cmd).returncode != 0:
            raise GLError(f"failed: {' '.join(cmd)}")


# --------------------------------------------------------------------------- #
# Issues
# --------------------------------------------------------------------------- #

def cmd_issue_list(ctx, a):
    params = _filters(ctx, a)
    if a.global_:
        path, params["scope"] = "issues", "all"
    else:
        path = ctx.pid + "/issues"
    rows = ctx.gl.paginate(path, limit=a.limit, **params)
    if ctx.out(rows):
        return
    cols = [("#", lambda r: c(f"#{r['iid']}", "36"), None)]
    if a.global_:
        cols.append(("PROJECT", lambda r: r["references"]["full"].split("#")[0], 35))
    cols += [("TITLE", lambda r: r["title"], 70),
             ("LABELS", lambda r: ",".join(r.get("labels") or []), 25),
             ("ASSIGNEE", lambda r: ",".join(u["username"] for u in r.get("assignees") or []), 16),
             ("STATE", lambda r: state(r["state"]), None),
             ("UPDATED", lambda r: ago(r["updated_at"]), None)]
    table(rows, cols)


def cmd_issue_view(ctx, a):
    i = ctx.gl.get(f"{ctx.pid}/issues/{a.id.lstrip('#')}")
    if a.web:
        return webbrowser.open(i["web_url"])
    notes = None
    if a.comments:
        notes = [n for n in ctx.gl.paginate(f"{ctx.pid}/issues/{i['iid']}/notes", sort="asc")
                 if not n.get("system")]
    if ctx.out({**i, "notes": notes} if notes is not None else i):
        return
    print(c(f"#{i['iid']} {i['title']}", "1"))
    print(f"{state(i['state'])} · opened by {i['author']['username']} {ago(i['created_at'])}")
    if i.get("assignees"):
        print("assignees: " + ", ".join(u["username"] for u in i["assignees"]))
    if i.get("labels"):
        print("labels: " + ", ".join(i["labels"]))
    if i.get("milestone"):
        print("milestone: " + i["milestone"]["title"])
    if i.get("description"):
        print("\n" + i["description"].strip())
    for n in notes or []:
        print(f"\n{c(n['author']['username'], '1')} · {ago(n['created_at'])}\n{n['body'].strip()}")
    print(f"\n{c(i['web_url'], '90')}")


def cmd_issue_create(ctx, a):
    data = {"title": a.title, "description": a.description, "labels": a.label, "confidential": a.confidential or None}
    if a.assignee:
        data["assignee_ids"] = [_user_id(ctx, u) for u in a.assignee]
    i = ctx.gl.post(ctx.pid + "/issues", {k: v for k, v in data.items() if v is not None})
    if not ctx.out(i):
        print(f"Created #{i['iid']}: {i['title']}\n{i['web_url']}")


def cmd_issue_close(ctx, a):
    _set_state(ctx, "issues", a.id.lstrip("#"), "close")


def cmd_issue_reopen(ctx, a):
    _set_state(ctx, "issues", a.id.lstrip("#"), "reopen")


def cmd_issue_note(ctx, a):
    iid = a.id.lstrip("#")
    n = ctx.gl.post(f"{ctx.pid}/issues/{iid}/notes", {"body": _read_body(a)})
    if not ctx.out(n):
        print(f"Commented on #{iid}")


# --------------------------------------------------------------------------- #
# CI / pipelines / jobs
# --------------------------------------------------------------------------- #

def _job_table(jobs):
    jobs = sorted(jobs, key=lambda j: j["id"])
    table(jobs, [("JOB", lambda j: j["id"], None), ("STAGE", lambda j: j["stage"], 20),
                 ("NAME", lambda j: j["name"], 45), ("STATUS", lambda j: state(j["status"]), None),
                 ("DURATION", lambda j: f"{int(j['duration'])}s" if j.get("duration") else "", None)])


def cmd_ci_list(ctx, a):
    rows = ctx.gl.paginate(ctx.pid + "/pipelines", limit=a.limit, ref=a.ref, status=a.status)
    if not ctx.out(rows):
        table(rows, [("PIPELINE", lambda r: r["id"], None), ("STATUS", lambda r: state(r["status"]), None),
                     ("REF", lambda r: r["ref"], 35), ("SHA", lambda r: r["sha"][:8], None),
                     ("SOURCE", lambda r: r.get("source", ""), None),
                     ("CREATED", lambda r: ago(r["created_at"]), None)])


def _pipeline_id(ctx, a):
    if a.id:
        return a.id
    ref = getattr(a, "ref", None) or current_branch()
    rows = ctx.gl.get(ctx.pid + "/pipelines", ref=ref, per_page=1)
    if not rows:
        raise GLError(f"no pipelines for {ref!r}")
    return rows[0]["id"]


def cmd_ci_view(ctx, a):
    pid = _pipeline_id(ctx, a)
    p = ctx.gl.get(f"{ctx.pid}/pipelines/{pid}")
    if a.web:
        return webbrowser.open(p["web_url"])
    jobs = ctx.gl.paginate(f"{ctx.pid}/pipelines/{pid}/jobs", include_retried=False)
    if ctx.out({**p, "jobs": jobs}):
        return
    print(c(f"Pipeline #{p['id']}", "1") + f"  {state(p['status'])}  {p['ref']} @ {p['sha'][:8]}  {ago(p['created_at'])}")
    print(c(p["web_url"], "90") + "\n")
    _job_table(jobs)


def cmd_ci_run(ctx, a):
    ref = a.ref or current_branch()
    variables = [{"key": k, "value": v} for k, v in kv_pairs(a.var).items()]
    p = ctx.gl.post(ctx.pid + "/pipeline", {"ref": ref, "variables": variables} if variables else {"ref": ref})
    if not ctx.out(p):
        print(f"Created pipeline #{p['id']} on {ref}: {p['web_url']}")


def cmd_ci_retry(ctx, a):
    pid = _pipeline_id(ctx, a)
    p = ctx.gl.post(f"{ctx.pid}/pipelines/{pid}/retry")
    if not ctx.out(p):
        print(f"Retried pipeline #{pid}: {state(p['status'])}")


def cmd_ci_cancel(ctx, a):
    pid = _pipeline_id(ctx, a)
    p = ctx.gl.post(f"{ctx.pid}/pipelines/{pid}/cancel")
    if not ctx.out(p):
        print(f"Canceled pipeline #{pid}: {state(p['status'])}")


def _resolve_job(ctx, job):
    if str(job).isdigit():
        return job
    pid = _pipeline_id(ctx, argparse.Namespace(id=None, ref=None))
    for j in ctx.gl.paginate(f"{ctx.pid}/pipelines/{pid}/jobs"):
        if j["name"] == job:
            return j["id"]
    raise GLError(f"no job named {job!r} in latest pipeline #{pid}")


def cmd_job_log(ctx, a):
    jid = _resolve_job(ctx, a.job)
    text, _ = ctx.gl.request("GET", f"{ctx.pid}/jobs/{jid}/trace", raw=True)
    # Strip GitLab section markers; keep colors only on a terminal.
    text = re.sub(r"section_(start|end):\d+:[\w.-]+(\[[^\]]*\])?\r?\x1b\[0K", "", text)
    if not USE_COLOR:
        text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
    if a.tail:
        text = "\n".join(text.splitlines()[-a.tail:])
    print(text)


def cmd_job_retry(ctx, a):
    j = ctx.gl.post(f"{ctx.pid}/jobs/{_resolve_job(ctx, a.job)}/retry")
    if not ctx.out(j):
        print(f"Retried as job {j['id']}: {state(j['status'])}")


def cmd_job_play(ctx, a):
    j = ctx.gl.post(f"{ctx.pid}/jobs/{_resolve_job(ctx, a.job)}/play")
    if not ctx.out(j):
        print(f"Started job {j['id']}: {state(j['status'])}")


def cmd_job_cancel(ctx, a):
    j = ctx.gl.post(f"{ctx.pid}/jobs/{_resolve_job(ctx, a.job)}/cancel")
    if not ctx.out(j):
        print(f"Job {j['id']}: {state(j['status'])}")


def cmd_browse(ctx, a):
    url = ctx.gl.host + "/" + ctx.project_path
    if a.what:
        url += {"mrs": "/-/merge_requests", "issues": "/-/issues", "ci": "/-/pipelines",
                "branches": "/-/branches", "settings": "/edit"}.get(a.what, "/-/" + a.what)
    print(url)
    webbrowser.open(url)


# --------------------------------------------------------------------------- #
# Argument parsing
# --------------------------------------------------------------------------- #

def build_parser():
    # Defaults are SUPPRESSed so a subcommand doesn't reset flags given before it
    # (e.g. `gl -R grp/proj mr list`); missing ones are filled with None in main().
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    g = common.add_argument_group("global options")
    g.add_argument("-R", "--repo", help="project path, e.g. group/subgroup/project (default: from git remote)")
    g.add_argument("--host", help="GitLab URL (default: matched from remote / config / GITLAB_HOST)")
    g.add_argument("--token", help="access token (default: GITLAB_TOKEN / config)")
    g.add_argument("--remote", help="git remote to detect the project from (default: origin)")
    g.add_argument("--json", action="store_true", help="output raw JSON")

    p = argparse.ArgumentParser(prog="gl", description="Minimal GitLab CLI (stdlib only).", parents=[common])
    p.add_argument("--version", action="version", version=f"gl {__version__}")
    sub = p.add_subparsers(dest="cmd", metavar="COMMAND")

    def group(name, help_, aliases=()):
        sp = sub.add_parser(name, help=help_, aliases=list(aliases), parents=[common])
        s = sp.add_subparsers(dest="sub", metavar="SUBCOMMAND")
        sp.set_defaults(func=lambda ctx, a, sp=sp: sp.print_help())
        return s

    def cmd(parent, name, func, help_, aliases=()):
        sp = parent.add_parser(name, help=help_, aliases=list(aliases), parents=[common])
        sp.set_defaults(func=func)
        return sp

    def list_filters(sp, states):
        sp.add_argument("-s", "--state", default="opened", choices=states)
        sp.add_argument("-a", "--author", help="username or @me")
        sp.add_argument("--assignee", help="username or @me")
        sp.add_argument("-l", "--label", help="comma-separated labels")
        sp.add_argument("--search")
        sp.add_argument("-g", "--global", dest="global_", action="store_true", help="across all projects")
        sp.add_argument("-n", "--limit", type=int, default=30)

    # auth
    s = group("auth", "log in / check credentials")
    sp = cmd(s, "login", cmd_auth_login, "save a host + token to the config file")
    sp.add_argument("--hostname", help="GitLab URL, e.g. https://gitlab.corp.example")
    sp.add_argument("--with-token", help="token (otherwise prompted)")
    sp.add_argument("--ca-bundle", help="PEM file with your corporate CA certificate(s)")
    sp.add_argument("--insecure", action="store_true", help="disable TLS verification (not recommended)")
    sp.add_argument("--ssh-host", help="ssh hostname used in git remotes if it differs from the web host")
    sp.add_argument("--default", action="store_true", help="make this the default host")
    cmd(s, "status", cmd_auth_status, "show which host/token/project is in use")

    cmd(sub, "whoami", cmd_whoami, "show the current user")

    sp = cmd(sub, "api", cmd_api, "raw API call, e.g. `gl api projects/:id/members`")
    sp.add_argument("endpoint", help="path under /api/v4; :id = current project, :branch = current branch")
    sp.add_argument("-X", "--method", type=str.upper)
    sp.add_argument("-f", "--field", action="append", help="key=value string param")
    sp.add_argument("-F", "--raw-field", action="append", help="key=value parsed as JSON (numbers, bools, …)")
    sp.add_argument("--paginate", action="store_true", help="fetch all pages (GET)")

    sp = cmd(sub, "browse", cmd_browse, "open the project in a browser")
    sp.add_argument("what", nargs="?", help="mrs | issues | ci | branches | settings | <path>")

    # projects / branches
    s = group("project", "projects", aliases=["repo"])
    sp = cmd(s, "list", cmd_project_list, "list your projects", aliases=["ls"])
    sp.add_argument("--search")
    sp.add_argument("--owned", action="store_true")
    sp.add_argument("--all", action="store_true", help="all visible projects, not just memberships")
    sp.add_argument("-n", "--limit", type=int, default=30)
    sp = cmd(s, "view", cmd_project_view, "show project details")
    sp.add_argument("project", nargs="?")
    sp.add_argument("-w", "--web", action="store_true")

    s = group("branch", "branches")
    sp = cmd(s, "list", cmd_branch_list, "list branches", aliases=["ls"])
    sp.add_argument("--search")
    sp.add_argument("-n", "--limit", type=int, default=50)

    # merge requests
    s = group("mr", "merge requests")
    sp = cmd(s, "list", cmd_mr_list, "list MRs", aliases=["ls"])
    list_filters(sp, ["opened", "merged", "closed", "all"])
    sp.add_argument("-r", "--reviewer", help="username or @me")
    sp.add_argument("-t", "--target", help="target branch")

    def mr_id(sp, required=False):
        sp.add_argument("id", nargs=None if required else "?", help="MR number (default: MR for current branch)")

    sp = cmd(s, "view", cmd_mr_view, "show an MR", aliases=["show"])
    mr_id(sp)
    sp.add_argument("-c", "--comments", action="store_true")
    sp.add_argument("-w", "--web", action="store_true")

    sp = cmd(s, "create", cmd_mr_create, "create an MR from the current branch", aliases=["new"])
    sp.add_argument("-t", "--title", help="default: last commit subject")
    sp.add_argument("-d", "--description")
    sp.add_argument("-s", "--source", help="source branch (default: current)")
    sp.add_argument("-b", "--target", help="target branch (default: project default)")
    sp.add_argument("--draft", action="store_true")
    sp.add_argument("--fill", action="store_true", help="description from commit list")
    sp.add_argument("--push", action="store_true", help="git push -u the branch first")
    sp.add_argument("--remote-name", default="origin", help="remote for --push/--fill")
    sp.add_argument("-l", "--label", help="comma-separated labels")
    sp.add_argument("--assignee", action="append", help="username or @me (repeatable)")
    sp.add_argument("--reviewer", action="append", help="username (repeatable)")
    sp.add_argument("--remove-source-branch", action="store_true")
    sp.add_argument("--squash", action="store_true")
    sp.add_argument("-w", "--web", action="store_true", help="open in browser after creating")

    sp = cmd(s, "merge", cmd_mr_merge, "merge an MR")
    mr_id(sp)
    sp.add_argument("--squash", action="store_true")
    sp.add_argument("-d", "--remove-source-branch", action="store_true")
    sp.add_argument("--when-pipeline-succeeds", "--auto", action="store_true")

    sp = cmd(s, "approve", cmd_mr_approve, "approve an MR")
    mr_id(sp)
    sp.add_argument("--revoke", action="store_true", help="remove your approval")

    for name, fn in (("close", cmd_mr_close), ("reopen", cmd_mr_reopen), ("diff", cmd_mr_diff)):
        mr_id(cmd(s, name, fn, f"{name} an MR" if name != "diff" else "show an MR's diff"))

    sp = cmd(s, "note", cmd_mr_note, "comment on an MR", aliases=["comment"])
    mr_id(sp)
    sp.add_argument("-m", "--message")

    sp = cmd(s, "checkout", cmd_mr_checkout, "check out an MR's branch locally", aliases=["co"])
    mr_id(sp, required=True)
    sp.add_argument("-b", "--branch", help="local branch name (default: MR source branch)")

    # issues
    s = group("issue", "issues")
    sp = cmd(s, "list", cmd_issue_list, "list issues", aliases=["ls"])
    list_filters(sp, ["opened", "closed", "all"])

    sp = cmd(s, "view", cmd_issue_view, "show an issue", aliases=["show"])
    sp.add_argument("id")
    sp.add_argument("-c", "--comments", action="store_true")
    sp.add_argument("-w", "--web", action="store_true")

    sp = cmd(s, "create", cmd_issue_create, "create an issue", aliases=["new"])
    sp.add_argument("-t", "--title", required=True)
    sp.add_argument("-d", "--description")
    sp.add_argument("-l", "--label")
    sp.add_argument("--assignee", action="append")
    sp.add_argument("--confidential", action="store_true")

    for name, fn in (("close", cmd_issue_close), ("reopen", cmd_issue_reopen)):
        cmd(s, name, fn, f"{name} an issue").add_argument("id")
    sp = cmd(s, "note", cmd_issue_note, "comment on an issue", aliases=["comment"])
    sp.add_argument("id")
    sp.add_argument("-m", "--message")

    # ci
    s = group("ci", "pipelines and jobs", aliases=["pipeline"])
    sp = cmd(s, "list", cmd_ci_list, "list pipelines", aliases=["ls"])
    sp.add_argument("--ref")
    sp.add_argument("--status")
    sp.add_argument("-n", "--limit", type=int, default=20)

    def pipe_id(sp):
        sp.add_argument("id", nargs="?", help="pipeline id (default: latest for --ref / current branch)")
        sp.add_argument("--ref")

    sp = cmd(s, "view", cmd_ci_view, "show a pipeline and its jobs", aliases=["status"])
    pipe_id(sp)
    sp.add_argument("-w", "--web", action="store_true")
    sp = cmd(s, "run", cmd_ci_run, "start a pipeline")
    sp.add_argument("--ref", help="default: current branch")
    sp.add_argument("--var", action="append", help="KEY=VALUE variable (repeatable)")
    pipe_id(cmd(s, "retry", cmd_ci_retry, "retry failed jobs in a pipeline"))
    pipe_id(cmd(s, "cancel", cmd_ci_cancel, "cancel a pipeline"))

    s = group("job", "CI jobs")
    sp = cmd(s, "log", cmd_job_log, "print a job's log", aliases=["trace"])
    sp.add_argument("job", help="job id, or job name in the latest pipeline of the current branch")
    sp.add_argument("--tail", type=int, help="only the last N lines")
    for name, fn in (("retry", cmd_job_retry), ("play", cmd_job_play), ("cancel", cmd_job_cancel)):
        cmd(s, name, fn, f"{name} a job").add_argument("job")

    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    for opt in ("repo", "host", "token", "remote"):
        setattr(args, opt, getattr(args, opt, None))
    args.json = getattr(args, "json", False)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        args.func(Ctx(args), args)
    except GLError as e:
        print(c("error: ", "31") + str(e), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
