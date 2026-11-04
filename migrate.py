#!/usr/bin/env python3
"""Migrate Jira Cloud issues to GitHub Issues and a GitHub Project (v2).

Required environment variables:
  JIRA_BASE_URL      e.g. https://mbk-agile.atlassian.net
  JIRA_EMAIL         Atlassian account e-mail
  JIRA_API_TOKEN     Atlassian API token
  GH_TOKEN           GitHub PAT (repo + project scopes)
  TARGET_REPO        owner/repo that receives the issues
  JIRA_PROJECT_KEYS  comma separated Jira project keys (e.g. "ABC,XYZ")

Optional:
  PROJECT_OWNER      GitHub user/org owning the Project (default: TARGET_REPO owner)
  PROJECT_NUMBER     GitHub Project (v2) number; if empty, Projects are skipped
  DRY_RUN            "true" to only print what would happen (default: true)
  MAX_ISSUES         stop after N issues per run (0 = unlimited)
  CONFIG_FILE        default: config.json
  STATE_FILE         default: state/migrated.json
"""
import argparse
import json
import os
import sys
import time

import requests
from markdownify import markdownify

GITHUB_API = "https://api.github.com"
MAX_BODY = 65000
MAX_LABEL = 50


def env(name, default=None, required=False):
    value = os.environ.get(name, default)
    if required and not value:
        sys.exit(f"Environment variable {name} is required")
    return value


def to_md(html):
    return markdownify(html or "", heading_style="ATX").strip()


def truncate(text, limit=MAX_BODY):
    if len(text) <= limit:
        return text
    return text[: limit - 100] + "\n\n…(truncated, see original Jira issue)"


class Http:
    """requests wrapper with retry for rate limits / transient errors."""

    def __init__(self, session):
        self.s = session

    def request(self, method, url, **kw):
        for attempt in range(8):
            r = self.s.request(method, url, timeout=60, **kw)
            if r.status_code in (429, 502, 503, 504) or (
                r.status_code == 403 and ("rate limit" in r.text.lower() or "Retry-After" in r.headers)
            ):
                wait = int(r.headers.get("Retry-After", 0)) or 0
                reset = r.headers.get("x-ratelimit-reset")
                if not wait and reset and r.headers.get("x-ratelimit-remaining") == "0":
                    wait = max(int(reset) - int(time.time()), 1)
                wait = wait or min(60 * (attempt + 1), 300)
                print(f"  rate limited ({r.status_code}); sleeping {wait}s", flush=True)
                time.sleep(wait)
                continue
            return r
        r.raise_for_status()
        return r


class Jira:
    def __init__(self, base, email, token):
        s = requests.Session()
        s.auth = (email, token)
        s.headers["Accept"] = "application/json"
        self.base = base.rstrip("/")
        self.http = Http(s)

    def get(self, path, **params):
        r = self.http.request("GET", f"{self.base}{path}", params=params)
        r.raise_for_status()
        return r.json()

    def projects(self):
        start = 0
        while True:
            d = self.get("/rest/api/3/project/search", startAt=start, maxResults=50, orderBy="name")
            yield from d["values"]
            if d.get("isLast", True):
                break
            start += len(d["values"])

    def issues(self, project_key):
        token = None
        while True:
            params = {
                "jql": f'project = "{project_key}" ORDER BY created ASC',
                "maxResults": 100,
                "fields": "summary,status,issuetype,priority,assignee,reporter,labels,"
                "created,updated,parent,duedate,components,fixVersions,attachment,description",
                "expand": "renderedFields",
            }
            if token:
                params["nextPageToken"] = token
            d = self.get("/rest/api/3/search/jql", **params)
            yield from d.get("issues", [])
            token = d.get("nextPageToken")
            if not token or d.get("isLast"):
                break

    def comments(self, key):
        start = 0
        while True:
            d = self.get(f"/rest/api/3/issue/{key}/comment", startAt=start, maxResults=100,
                         expand="renderedBody", orderBy="created")
            yield from d.get("comments", [])
            start += len(d.get("comments", []))
            if start >= d.get("total", 0) or not d.get("comments"):
                break


class GitHub:
    def __init__(self, token, repo, dry_run):
        s = requests.Session()
        s.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        self.http = Http(s)
        self.repo = repo
        self.dry_run = dry_run
        self.known_labels = None

    def rest(self, method, path, **kw):
        r = self.http.request(method, f"{GITHUB_API}{path}", **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"{method} {path} -> {r.status_code}: {r.text[:500]}")
        return r.json() if r.content else {}

    def gql(self, query, variables):
        r = self.http.request("POST", f"{GITHUB_API}/graphql", json={"query": query, "variables": variables})
        r.raise_for_status()
        d = r.json()
        if d.get("errors"):
            raise RuntimeError(f"GraphQL error: {d['errors']}")
        return d["data"]

    def ensure_labels(self, names):
        if self.known_labels is None:
            self.known_labels = set()
            page = 1
            while True:
                batch = self.rest("GET", f"/repos/{self.repo}/labels", params={"per_page": 100, "page": page})
                self.known_labels |= {l["name"].lower() for l in batch}
                if len(batch) < 100:
                    break
                page += 1
        for name in names:
            if name.lower() in self.known_labels:
                continue
            if not self.dry_run:
                r = self.http.request("POST", f"{GITHUB_API}/repos/{self.repo}/labels",
                                      json={"name": name, "color": "ededed"})
                if r.status_code not in (201, 422):
                    raise RuntimeError(f"label create failed: {r.status_code} {r.text[:200]}")
            self.known_labels.add(name.lower())

    def project(self, owner, number):
        q = """query($login:String!,$n:Int!){
          %s(login:$login){ projectV2(number:$n){ id title
            fields(first:50){ nodes{
              ... on ProjectV2SingleSelectField { id name options { id name } } } } } } }"""
        for kind in ("user", "organization"):
            try:
                data = self.gql(q % kind, {"login": owner, "n": int(number)})
            except RuntimeError:
                continue
            p = (data.get(kind) or {}).get("projectV2")
            if p:
                return p
        sys.exit(f"Project #{number} for {owner} not found (check token 'project' scope)")


def build_labels(issue, cfg):
    f = issue["fields"]
    labels = []
    if cfg.get("add_project_label", True):
        labels.append(f"jira:{issue['key'].split('-')[0]}")
    itype = (f.get("issuetype") or {}).get("name")
    if itype:
        labels.append(cfg.get("issue_type_labels", {}).get(itype, f"type:{itype}"))
    prio = (f.get("priority") or {}).get("name")
    if prio and cfg.get("add_priority_label", True):
        labels.append(f"priority:{prio}")
    for c in f.get("components") or []:
        labels.append(f"component:{c['name']}")
    labels += f.get("labels") or []
    out, seen = [], set()
    for l in labels:
        l = l[:MAX_LABEL]
        if l and l.lower() not in seen:
            seen.add(l.lower())
            out.append(l)
    return out


def build_body(issue, base):
    f, rf = issue["fields"], issue.get("renderedFields") or {}
    key = issue["key"]
    meta = [
        f"> **Migrated from Jira** [{key}]({base}/browse/{key})",
        f"> Type: {(f.get('issuetype') or {}).get('name', '-')} / "
        f"Status: {(f.get('status') or {}).get('name', '-')} / "
        f"Priority: {(f.get('priority') or {}).get('name', '-')}",
        f"> Reporter: {(f.get('reporter') or {}).get('displayName', '-')} / "
        f"Assignee: {(f.get('assignee') or {}).get('displayName', '-')}",
        f"> Created: {f.get('created', '-')} / Updated: {f.get('updated', '-')}",
    ]
    if f.get("duedate"):
        meta.append(f"> Due: {f['duedate']}")
    if f.get("fixVersions"):
        meta.append("> Fix versions: " + ", ".join(v["name"] for v in f["fixVersions"]))
    body = "\n".join(meta) + "\n\n" + (to_md(rf.get("description")) or "_(no description)_")
    if f.get("attachment"):
        body += "\n\n### Attachments (Jira)\n" + "\n".join(
            f"- [{a['filename']}]({a['content']})" for a in f["attachment"])
    return truncate(body)


def load_json(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return default


def save_state(path, state):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list-jira-projects", action="store_true", help="list Jira spaces and exit")
    args = ap.parse_args()

    base = env("JIRA_BASE_URL", required=True).rstrip("/")
    jira = Jira(base, env("JIRA_EMAIL", required=True), env("JIRA_API_TOKEN", required=True))

    if args.list_jira_projects:
        for p in jira.projects():
            print(f"{p['key']}\t{p.get('projectTypeKey', '')}\t{p['name']}")
        return

    dry_run = env("DRY_RUN", "true").lower() in ("1", "true", "yes")
    repo = env("TARGET_REPO", required=True)
    keys = [k.strip() for k in env("JIRA_PROJECT_KEYS", required=True).split(",") if k.strip()]
    max_issues = int(env("MAX_ISSUES", "0") or 0)
    cfg = load_json(env("CONFIG_FILE", "config.json"), {})
    state_file = env("STATE_FILE", "state/migrated.json")
    state = load_json(state_file, {})
    delay = float(cfg.get("delay_seconds", 2))
    gh = GitHub(env("GH_TOKEN", required=True), repo, dry_run)

    project = status_field = None
    if env("PROJECT_NUMBER"):
        project = gh.project(env("PROJECT_OWNER") or repo.split("/")[0], env("PROJECT_NUMBER"))
        sf_name = cfg.get("status_field_name", "Status")
        status_field = next((n for n in project["fields"]["nodes"] if n and n.get("name") == sf_name), None)
        print(f"Project: {project['title']} ({project['id']}), status field: "
              f"{status_field['name'] if status_field else 'NOT FOUND'}")

    def status_option(jira_status, category):
        if not status_field:
            return None
        smap = cfg.get("status_map", {})
        target = smap.get(jira_status) or cfg.get("status_category_map", {}).get(category) or jira_status
        return next((o["id"] for o in status_field["options"] if o["name"].lower() == target.lower()), None)

    user_map = cfg.get("user_map", {})
    print(f"{'DRY RUN: ' if dry_run else ''}Jira {keys} -> {repo}")
    processed = 0

    for pk in keys:
        for issue in jira.issues(pk):
            key, f = issue["key"], issue["fields"]
            if key in state:
                continue
            if max_issues and processed >= max_issues:
                print(f"MAX_ISSUES={max_issues} reached; stopping")
                break
            processed += 1
            labels = build_labels(issue, cfg)
            data = {"title": f"[{key}] {f.get('summary', '')}"[:256], "body": build_body(issue, base),
                    "labels": labels}
            acc = (f.get("assignee") or {}).get("accountId")
            if acc in user_map:
                data["assignees"] = [user_map[acc]]
            comments = list(jira.comments(key))
            status = (f.get("status") or {}).get("name", "")
            category = ((f.get("status") or {}).get("statusCategory") or {}).get("key", "")
            print(f"{key}: '{f.get('summary')}' status={status} labels={labels} comments={len(comments)}")
            if dry_run:
                continue

            gh.ensure_labels(labels)
            gi = gh.rest("POST", f"/repos/{repo}/issues", json=data)
            entry = {"number": gi["number"], "id": gi["id"], "node_id": gi["node_id"],
                     "parent": (f.get("parent") or {}).get("key")}
            state[key] = entry
            save_state(state_file, state)

            for c in comments:
                author = (c.get("author") or {}).get("displayName", "unknown")
                gh.rest("POST", f"/repos/{repo}/issues/{gi['number']}/comments", json={
                    "body": truncate(f"**{author}** commented on {c.get('created')} (Jira):\n\n"
                                     f"{to_md(c.get('renderedBody'))}")})
                time.sleep(delay / 2)

            if project:
                item = gh.gql("""mutation($p:ID!,$c:ID!){addProjectV2ItemById(
                    input:{projectId:$p,contentId:$c}){item{id}}}""",
                              {"p": project["id"], "c": gi["node_id"]})["addProjectV2ItemById"]["item"]["id"]
                entry["project_item_id"] = item
                opt = status_option(status, category)
                if opt:
                    gh.gql("""mutation($p:ID!,$i:ID!,$f:ID!,$o:String!){updateProjectV2ItemFieldValue(
                        input:{projectId:$p,itemId:$i,fieldId:$f,value:{singleSelectOptionId:$o}}){
                        projectV2Item{id}}}""",
                           {"p": project["id"], "i": item, "f": status_field["id"], "o": opt})

            if category == "done":
                gh.rest("PATCH", f"/repos/{repo}/issues/{gi['number']}",
                        json={"state": "closed", "state_reason": "completed"})
            save_state(state_file, state)
            print(f"  -> #{gi['number']} {gi['html_url']}")
            time.sleep(delay)
        else:
            continue
        break

    if not dry_run and cfg.get("link_sub_issues", True):
        for key, e in state.items():
            parent = state.get(e.get("parent") or "")
            if not parent or e.get("linked"):
                continue
            r = gh.http.request("POST", f"{GITHUB_API}/repos/{repo}/issues/{parent['number']}/sub_issues",
                                json={"sub_issue_id": e["id"]})
            if r.status_code in (201, 422):
                e["linked"] = True
                print(f"{key}: linked as sub-issue of {e['parent']}")
            else:
                print(f"{key}: sub-issue link failed {r.status_code} {r.text[:200]}")
            save_state(state_file, state)
            time.sleep(delay / 2)

    print(f"Done. processed={processed}, total migrated={len(state)}")


if __name__ == "__main__":
    main()
